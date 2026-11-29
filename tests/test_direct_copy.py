from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from cutpoint_lab.export import direct_copy
from cutpoint_lab.export.direct_copy import (
    SourceMedia,
    VideoPacket,
    assert_duration_within_frame,
    build_direct_copy_segment_cmd,
    classify_entry_rasl,
    plan_direct_copy_ranges,
    parse_hevc_nal_types,
    snap_timestamp,
    write_actual_ranges,
)
from cutpoint_lab.models import Transcript, TranscriptSegment
from cutpoint_lab.subtitle_exporter import edited_subtitle_cues


def _packets(*, end: int = 400, gop: int = 100, frame: int = 10) -> list[VideoPacket]:
    return [
        VideoPacket(
            pts=tick,
            dts=tick - 2 * frame,
            duration=frame,
            flags="K__" if tick % gop == 0 else "___",
            nal_types=(21,) if tick % gop == 0 else (1,),
        )
        for tick in range(0, end, frame)
    ]


class SnapStrategyTest(unittest.TestCase):
    def test_supports_nearest_before_and_after(self) -> None:
        keys = [0, 100, 300, 500]

        self.assertEqual(snap_timestamp(240, keys, "nearest"), 300)
        self.assertEqual(snap_timestamp(200, keys, "nearest"), 100)
        self.assertEqual(snap_timestamp(240, keys, "before"), 100)
        self.assertEqual(snap_timestamp(240, keys, "after"), 300)

        with self.assertRaisesRegex(ValueError, "snap strategy"):
            snap_timestamp(240, keys, "sideways")

    def test_collapsed_short_range_uses_nearest_single_gop(self) -> None:
        packets = _packets()
        ranges = [
            {"start_ms": 1100, "end_ms": 1500, "source_segment_ids": ["short-a"]},
            {"start_ms": 1110, "end_ms": 1490, "source_segment_ids": ["short-b"]},
        ]

        for strategy in ("nearest", "before", "after"):
            with self.subTest(strategy=strategy):
                planned = plan_direct_copy_ranges(
                    ranges,
                    packets,
                    time_base=(1, 100),
                    duration_ticks=400,
                    snap_strategy=strategy,
                )

                self.assertEqual(len(planned), 2)
                self.assertEqual(
                    [(item.start_pts, item.snapped_end_pts) for item in planned],
                    [(100, 200), (100, 200)],
                )
                self.assertTrue(all(item.short_range_expanded for item in planned))
                self.assertEqual([item.source_range_index for item in planned], [0, 1])
                self.assertEqual([item.expected_video_packets for item in planned], [10, 10])

    def test_end_snap_can_select_eof_after_last_keyframe(self) -> None:
        packets = _packets()

        for strategy in ("nearest", "after"):
            with self.subTest(strategy=strategy):
                planned = plan_direct_copy_ranges(
                    [{"start_ms": 1000, "end_ms": 3900}],
                    packets,
                    time_base=(1, 100),
                    duration_ticks=400,
                    snap_strategy=strategy,
                )

                self.assertEqual(planned[0].start_pts, 100)
                self.assertEqual(planned[0].snapped_end_pts, 400)
                self.assertEqual(planned[0].end_packet_index, len(packets))


class RaslClassificationTest(unittest.TestCase):
    def test_only_classifies_lower_pts_rasl_at_selected_entry(self) -> None:
        packets = [
            VideoPacket(100, 70, 10, "K__", (21,)),
            VideoPacket(80, 80, 10, "___", (39, 9)),
            VideoPacket(90, 90, 10, "___", (39, 8)),
            VideoPacket(110, 100, 10, "___", (1,)),
            VideoPacket(200, 170, 10, "K__", (21,)),
            VideoPacket(180, 180, 10, "___", (9,)),
            VideoPacket(190, 190, 10, "___", (8,)),
            VideoPacket(210, 200, 10, "___", (1,)),
        ]

        self.assertEqual(classify_entry_rasl(packets, 0), (1, 2))
        self.assertEqual(classify_entry_rasl(packets, 4), (5, 6))
        # 只分析指定入口；第一个片段中的内部 CRA/RASL 不会被入口过滤规则吞掉。
        self.assertNotIn(5, classify_entry_rasl(packets, 0))

    def test_rejects_non_rasl_lower_pts_packet_after_cra(self) -> None:
        packets = [
            VideoPacket(100, 70, 10, "K__", (21,)),
            VideoPacket(90, 80, 10, "___", (1,)),
        ]

        with self.assertRaisesRegex(ValueError, "RASL"):
            classify_entry_rasl(packets, 0)

    def test_parses_length_prefixed_hevc_nal_types(self) -> None:
        nal_cra = bytes([(21 << 1), 1, 0xAA])
        nal_rasl = bytes([(9 << 1), 1, 0xBB, 0xCC])
        packet = (
            len(nal_cra).to_bytes(4, "big")
            + nal_cra
            + len(nal_rasl).to_bytes(4, "big")
            + nal_rasl
        )

        self.assertEqual(parse_hevc_nal_types(packet, 4), (21, 9))

        with self.assertRaisesRegex(ValueError, "length-prefixed"):
            parse_hevc_nal_types(packet[:-1], 4)


class DurationValidationTest(unittest.TestCase):
    def test_accepts_less_than_one_frame_and_rejects_one_frame(self) -> None:
        assert_duration_within_frame(
            expected_seconds=3.5,
            actual_seconds=3.539,
            frame_seconds=0.04,
            label="segment 1",
        )

        with self.assertRaisesRegex(RuntimeError, "segment 1.*expected=.*actual=.*delta="):
            assert_duration_within_frame(
                expected_seconds=3.5,
                actual_seconds=3.54,
                frame_seconds=0.04,
                label="segment 1",
            )

    def test_audio_source_rejects_video_only_segment(self) -> None:
        packets = _packets(end=200)
        planned = plan_direct_copy_ranges(
            [{"start_ms": 0, "end_ms": 1000}],
            packets,
            time_base=(1, 100),
            duration_ticks=200,
        )[0]
        media = SourceMedia(
            video_packets=tuple(packets),
            video_time_base=(1, 100),
            video_duration_ticks=200,
            frame_rate=(10, 1),
            audio_time_base=(1, 48_000),
            nal_length_size=4,
            max_gop_ticks=100,
        )

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(direct_copy, "_run_checked"),
            patch.object(
                direct_copy,
                "_probe_media_summary",
                return_value=direct_copy.MediaSummary(1.0, 1.0, 10, None),
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "no audio stream"):
                direct_copy._export_and_probe_segment(
                    "ffmpeg",
                    "ffprobe",
                    Path(tmp) / "source.mov",
                    planned,
                    Path(tmp) / "segment.mp4",
                    media,
                    10,
                )


class SegmentCommandTest(unittest.TestCase):
    def test_concat_entry_uses_absolute_path(self) -> None:
        escaped = direct_copy._concat_escape(Path("work/segment_001.mp4"))

        self.assertTrue(Path(escaped).is_absolute())

    def test_builds_copy_only_command_with_dynamic_rasl_and_end_filters(self) -> None:
        packets = [
            VideoPacket(100, 70, 10, "K__", (21,)),
            VideoPacket(80, 80, 10, "___", (9,)),
            VideoPacket(90, 90, 10, "___", (8,)),
            *[
                VideoPacket(tick, tick - 20, 10, "___", (1,))
                for tick in range(110, 200, 10)
            ],
            VideoPacket(200, 170, 10, "K__", (21,)),
        ]
        segment = plan_direct_copy_ranges(
            [{"start_ms": 1000, "end_ms": 2000}],
            packets,
            time_base=(1, 100),
            duration_ticks=210,
            snap_strategy="nearest",
        )[0]
        media = SourceMedia(
            video_packets=tuple(packets),
            video_time_base=(1, 100),
            video_duration_ticks=210,
            frame_rate=(10, 1),
            audio_time_base=(1, 48_000),
            nal_length_size=4,
            max_gop_ticks=100,
        )

        command = build_direct_copy_segment_cmd(
            "ffmpeg",
            Path("source.mov"),
            segment,
            Path("segment.mp4"),
            media,
        )
        rendered = " ".join(command)

        self.assertIn("-c copy", rendered)
        self.assertIn("-copypriorss:v 0", rendered)
        self.assertIn("lt(pts\\,0)+gte(dts\\,70)", rendered)
        self.assertIn("DTS+20", rendered)
        self.assertIn("-bsf:a", command)
        self.assertNotIn("libx264", rendered)
        self.assertNotIn("videotoolbox", rendered)

    def test_probe_separates_extradata_from_packet_metadata_query(self) -> None:
        extradata = bytearray(23)
        extradata[21] = 3
        extradata[22] = 0
        stream_payload = {
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "codec_name": "hevc",
                    "time_base": "1/100",
                    "start_pts": 900,
                    "duration_ts": 200,
                    "avg_frame_rate": "10/1",
                    "extradata": f"\n00000000: {bytes(extradata).hex()}  ................\n",
                },
                {
                    "index": 1,
                    "codec_type": "audio",
                    "codec_name": "aac",
                    "time_base": "1/48000",
                },
            ]
        }
        packet_payload = {
            "packets": [
                {"stream_index": 0, "pts": 900, "dts": 880, "duration": 10, "size": 8, "pos": 0, "flags": "K__"},
                {"stream_index": 0, "pts": 1000, "dts": 980, "duration": 10, "size": 8, "pos": 8, "flags": "K__"},
            ]
        }
        responses = [
            Mock(stdout=json.dumps(stream_payload)),
            Mock(stdout=json.dumps(packet_payload)),
        ]
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(direct_copy.subprocess, "run", side_effect=responses) as run,
            patch.object(
                direct_copy,
                "_annotate_access_point_nal_types",
                side_effect=lambda source, packets, length_size: [
                    VideoPacket(**{**packet.__dict__, "nal_types": (20,)})
                    for packet in packets
                ],
            ),
        ):
            source = Path(tmp) / "source.mov"
            source.write_bytes(b"\0" * 16)
            media = direct_copy.probe_direct_copy_source(source)

        self.assertEqual(len(media.video_packets), 2)
        self.assertEqual(
            [(packet.pts, packet.dts) for packet in media.video_packets],
            [(0, -20), (100, 80)],
        )
        self.assertEqual(run.call_count, 2)
        first_command = run.call_args_list[0].args[0]
        second_command = run.call_args_list[1].args[0]
        self.assertIn("-show_data", first_command)
        self.assertNotIn("-show_packets", first_command)
        self.assertIn("-show_packets", second_command)
        self.assertNotIn("-show_data", second_command)


class ActualRangesTest(unittest.TestCase):
    def test_video_exporter_imports_in_a_fresh_interpreter(self) -> None:
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "from cutpoint_lab.video_exporter import export_video_plan",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        self.assertEqual(result.returncode, 0, result.stderr)

    def test_writeback_preserves_requested_ranges_and_metadata(self) -> None:
        requested = {
            "strategy": "hybrid_valley",
            "ranges": [
                {
                    "start_ms": 1100,
                    "end_ms": 2500,
                    "source_segment_ids": ["s1"],
                    "adjustment_reason": "hybrid_valley",
                }
            ],
        }
        planned = plan_direct_copy_ranges(
            requested["ranges"],
            _packets(),
            time_base=(1, 100),
            duration_ticks=400,
            snap_strategy="nearest",
        )

        actual = write_actual_ranges(requested, planned)

        self.assertEqual(requested["ranges"][0]["start_ms"], 1100)
        self.assertEqual(requested["ranges"][0]["end_ms"], 2500)
        self.assertEqual(requested["ranges"][0]["source_segment_ids"], ["s1"])
        self.assertEqual(requested["actual_ranges"], actual)
        self.assertEqual(actual[0]["source_segment_ids"], ["s1"])
        self.assertEqual(actual[0]["adjustment_reason"], "hybrid_valley")
        self.assertEqual(actual[0]["requested_start_ms"], 1100)
        self.assertEqual(actual[0]["requested_end_ms"], 2500)
        self.assertEqual(actual[0]["source_range_index"], 0)
        self.assertGreater(actual[0]["end_ms"], actual[0]["start_ms"])

    def test_path_writeback_keeps_original_ranges(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plan_path = Path(tmp) / "clip_plan.json"
            original = {"ranges": [{"start_ms": 0, "end_ms": 2500, "source_segment_ids": ["s1"]}]}
            plan_path.write_text(json.dumps(original), encoding="utf-8")
            planned = plan_direct_copy_ranges(
                original["ranges"],
                _packets(),
                time_base=(1, 100),
                duration_ticks=400,
                snap_strategy="nearest",
            )

            write_actual_ranges(plan_path, planned)
            persisted = json.loads(plan_path.read_text(encoding="utf-8"))

        self.assertEqual(persisted["ranges"], original["ranges"])
        self.assertEqual(len(persisted["actual_ranges"]), 1)

    def test_subtitles_prefer_actual_ranges_for_cursor_timing(self) -> None:
        transcript = Transcript(
            source_video="source.mp4",
            duration_ms=5000,
            selected_segment_ids=["s1", "s2"],
            segments=[
                TranscriptSegment(id="s1", start_ms=1000, end_ms=1500, text="first"),
                TranscriptSegment(id="s2", start_ms=3000, end_ms=3500, text="second"),
            ],
        )
        plan = {
            "ranges": [
                {"start_ms": 1000, "end_ms": 2000, "source_segment_ids": ["s1"]},
                {"start_ms": 3000, "end_ms": 4000, "source_segment_ids": ["s2"]},
            ],
            "actual_ranges": [
                {"start_ms": 900, "end_ms": 2100, "source_segment_ids": ["s1"]},
                {"start_ms": 2900, "end_ms": 4100, "source_segment_ids": ["s2"]},
            ],
        }

        cues = edited_subtitle_cues(transcript, plan)

        self.assertEqual([(cue.start_ms, cue.end_ms) for cue in cues], [(100, 600), (1300, 1800)])

    def test_subtitles_find_actual_ranges_in_nested_clip_plan(self) -> None:
        transcript = Transcript(
            source_video="source.mp4",
            duration_ms=3000,
            selected_segment_ids=["s1"],
            segments=[
                TranscriptSegment(id="s1", start_ms=1000, end_ms=1500, text="nested"),
            ],
        )
        plan = {
            "clip_plan": {
                "ranges": [{"start_ms": 1000, "end_ms": 1500, "source_segment_ids": ["s1"]}],
                "actual_ranges": [
                    {"start_ms": 900, "end_ms": 1600, "source_segment_ids": ["s1"]}
                ],
            }
        }

        cues = edited_subtitle_cues(transcript, plan)

        self.assertEqual([(cue.start_ms, cue.end_ms) for cue in cues], [(100, 600)])

    def test_video_exporter_routes_explicit_copy_without_reencode_fallback(self) -> None:
        from cutpoint_lab import video_exporter

        manifest = {"encoder": "copy", "actual_ranges": [{"start_ms": 0, "end_ms": 1000}]}
        with patch.object(direct_copy, "export_direct_copy_plan", return_value=manifest) as direct:
            result = video_exporter.export_video_plan(
                "source.mov",
                {"ranges": [{"start_ms": 0, "end_ms": 1000}]},
                "output.mp4",
                encoder="copy",
            )

        self.assertEqual(result, manifest)
        direct.assert_called_once()

    def test_full_export_validates_every_segment_and_writes_back_after_final_check(self) -> None:
        packets = _packets()
        plan = {
            "ranges": [
                {"start_ms": 0, "end_ms": 1000},
                {"start_ms": 1000, "end_ms": 2000},
                {"start_ms": 2000, "end_ms": 3000},
            ]
        }
        planned = plan_direct_copy_ranges(
            plan["ranges"],
            packets,
            time_base=(1, 100),
            duration_ticks=400,
        )
        media = SourceMedia(
            video_packets=tuple(packets),
            video_time_base=(1, 100),
            video_duration_ticks=400,
            frame_rate=(10, 1),
            audio_time_base=None,
            nal_length_size=4,
            max_gop_ticks=100,
        )
        segment_summary = direct_copy.MediaSummary(1.0, 1.0, 10, None)
        final_summary = direct_copy.MediaSummary(3.0, 3.0, 30, None)

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(
                direct_copy,
                "_export_and_probe_segment",
                return_value=segment_summary,
            ) as export_segment,
            patch.object(
                direct_copy,
                "_run_checked",
                side_effect=lambda command, timeout: Path(command[-1]).touch(),
            ),
            patch.object(
                direct_copy,
                "_probe_media_summary",
                return_value=final_summary,
            ),
        ):
            root = Path(tmp)
            manifest = direct_copy._export_direct_copy_with_work_dir(
                ffmpeg="ffmpeg",
                ffprobe="ffprobe",
                source=root / "source.mov",
                output=root / "output.mp4",
                clip_plan=plan,
                plan=plan,
                planned=planned,
                media=media,
                work=root,
                timeout_seconds=10,
                max_workers=2,
            )

        self.assertEqual(export_segment.call_count, 3)
        self.assertEqual(manifest["range_count"], 3)
        self.assertEqual(manifest["video_packets"], 30)
        self.assertEqual(len(plan["actual_ranges"]), 3)

    def test_final_packet_mismatch_does_not_write_actual_ranges(self) -> None:
        packets = _packets(end=200)
        plan = {"ranges": [{"start_ms": 0, "end_ms": 1000}]}
        planned = plan_direct_copy_ranges(
            plan["ranges"],
            packets,
            time_base=(1, 100),
            duration_ticks=200,
        )
        media = SourceMedia(
            video_packets=tuple(packets),
            video_time_base=(1, 100),
            video_duration_ticks=200,
            frame_rate=(10, 1),
            audio_time_base=None,
            nal_length_size=4,
            max_gop_ticks=100,
        )

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(
                direct_copy,
                "_export_and_probe_segment",
                return_value=direct_copy.MediaSummary(1.0, 1.0, 10, None),
            ),
            patch.object(
                direct_copy,
                "_run_checked",
                side_effect=lambda command, timeout: Path(command[-1]).touch(),
            ),
            patch.object(
                direct_copy,
                "_probe_media_summary",
                return_value=direct_copy.MediaSummary(1.0, 1.0, 9, None),
            ),
        ):
            root = Path(tmp)
            with self.assertRaisesRegex(RuntimeError, "packet count mismatch"):
                direct_copy._export_direct_copy_with_work_dir(
                    ffmpeg="ffmpeg",
                    ffprobe="ffprobe",
                    source=root / "source.mov",
                    output=root / "output.mp4",
                    clip_plan=plan,
                    plan=plan,
                    planned=planned,
                    media=media,
                    work=root,
                    timeout_seconds=10,
                    max_workers=1,
                )

        self.assertNotIn("actual_ranges", plan)

    def test_output_install_failure_does_not_write_actual_ranges(self) -> None:
        packets = _packets(end=200)
        plan = {"ranges": [{"start_ms": 0, "end_ms": 1000}]}
        planned = plan_direct_copy_ranges(
            plan["ranges"],
            packets,
            time_base=(1, 100),
            duration_ticks=200,
        )
        media = SourceMedia(
            video_packets=tuple(packets),
            video_time_base=(1, 100),
            video_duration_ticks=200,
            frame_rate=(10, 1),
            audio_time_base=None,
            nal_length_size=4,
            max_gop_ticks=100,
        )

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(
                direct_copy,
                "_export_and_probe_segment",
                return_value=direct_copy.MediaSummary(1.0, 1.0, 10, None),
            ),
            patch.object(
                direct_copy,
                "_run_checked",
                side_effect=lambda command, timeout: Path(command[-1]).touch(),
            ),
            patch.object(
                direct_copy,
                "_probe_media_summary",
                return_value=direct_copy.MediaSummary(1.0, 1.0, 10, None),
            ),
            patch.object(direct_copy.os, "replace", side_effect=OSError("install failed")),
        ):
            root = Path(tmp)
            with self.assertRaisesRegex(OSError, "install failed"):
                direct_copy._export_direct_copy_with_work_dir(
                    ffmpeg="ffmpeg",
                    ffprobe="ffprobe",
                    source=root / "source.mov",
                    output=root / "output.mp4",
                    clip_plan=plan,
                    plan=plan,
                    planned=planned,
                    media=media,
                    work=root,
                    timeout_seconds=10,
                    max_workers=1,
                )

        self.assertNotIn("actual_ranges", plan)

    def test_subtitle_cursor_does_not_accumulate_fractional_range_rounding(self) -> None:
        transcript = Transcript(
            source_video="source.mp4",
            duration_ms=4000,
            selected_segment_ids=["s1", "s2"],
            segments=[
                TranscriptSegment(id="s1", start_ms=500, end_ms=600, text="first"),
                TranscriptSegment(id="s2", start_ms=2500, end_ms=2600, text="second"),
            ],
        )
        plan = {
            "actual_ranges": [
                {"start_ms": 0.2, "end_ms": 1000.8, "source_segment_ids": ["s1"]},
                {"start_ms": 2000.2, "end_ms": 3000.8, "source_segment_ids": ["s2"]},
            ]
        }

        cues = edited_subtitle_cues(transcript, plan)

        self.assertEqual([(cue.start_ms, cue.end_ms) for cue in cues], [(500, 600), (1500, 1600)])


if __name__ == "__main__":
    unittest.main()
