from __future__ import annotations

from contextlib import redirect_stdout
from fractions import Fraction
import io
import json
from pathlib import Path
import re
import shutil
import subprocess
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from cutpoint_lab import video_exporter
from cutpoint_lab.export.smart_cut import (
    BackendMetrics,
    SmartCutError,
    SmartCutResult,
    SmartRangePlan,
    _execute_backend_with_timeout,
    _expected_frame_count,
    _worker_main,
    _validate_backend_ranges,
    entry_rasl_indexes,
    export_smart_cut,
    make_fast_video_cutter,
    plan_smart_range,
    summarize_cut_segments,
)


class SmartRangePlanningTest(unittest.TestCase):
    def test_non_keyframe_start_reencodes_only_to_first_keyframe_inside_range(self) -> None:
        result = plan_smart_range(1250, 2900, [0, 1000, 2000, 3000])

        self.assertEqual(
            result,
            SmartRangePlan(
                mode="hybrid",
                start_ms=1250,
                end_ms=2900,
                head_end_ms=2000,
                body_start_ms=2000,
            ),
        )

    def test_start_exactly_on_keyframe_uses_copy_without_zero_length_head(self) -> None:
        result = plan_smart_range(2000, 2900, [0, 1000, 2000, 3000])

        self.assertEqual(
            result,
            SmartRangePlan(
                mode="copy",
                start_ms=2000,
                end_ms=2900,
                head_end_ms=None,
                body_start_ms=2000,
            ),
        )

    def test_keyframe_equal_to_end_falls_back_to_full_range_transcode(self) -> None:
        result = plan_smart_range(1250, 2000, [0, 1000, 2000])

        self.assertEqual(result.mode, "transcode")
        self.assertIsNone(result.head_end_ms)
        self.assertIsNone(result.body_start_ms)

    def test_range_shorter_than_gop_falls_back_to_full_range_transcode(self) -> None:
        result = plan_smart_range(1250, 1800, [0, 1000, 2000])

        self.assertEqual(result.mode, "transcode")

    def test_no_keyframe_falls_back_to_full_range_transcode(self) -> None:
        result = plan_smart_range(1250, 2900, [])

        self.assertEqual(result.mode, "transcode")

    def test_invalid_range_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "end_ms"):
            plan_smart_range(2000, 2000, [2000])


class HevcRaslPolicyTest(unittest.TestCase):
    def test_only_entry_cra_contiguous_rasl_prefix_is_selected(self) -> None:
        # VPS/SPS/PPS, entry CRA, its RASL prefix, first trailing frame,
        # then a later CRA whose RASL pictures must remain untouched.
        nal_types = [32, 33, 34, 21, 9, 8, 1, 21, 9, 8, 1]

        self.assertEqual(entry_rasl_indexes(nal_types), (4, 5))

    def test_non_rasl_after_entry_cra_stops_prefix_scan(self) -> None:
        self.assertEqual(entry_rasl_indexes([21, 9, 1, 8, 9]), (1,))

    def test_idr_entry_and_missing_cra_need_no_rasl_handling(self) -> None:
        self.assertEqual(entry_rasl_indexes([20, 9, 8, 1]), ())
        self.assertEqual(entry_rasl_indexes([32, 33, 34, 1, 9]), ())


class SmartCutBackendAdapterTest(unittest.TestCase):
    def test_cut_segment_summary_separates_reencoded_and_copied_duration(self) -> None:
        segments = [
            SimpleNamespace(
                require_recode=True,
                start_time=Fraction(5, 4),
                end_time=Fraction(2, 1),
            ),
            SimpleNamespace(
                require_recode=False,
                start_time=Fraction(2, 1),
                end_time=Fraction(29, 10),
            ),
            SimpleNamespace(
                require_recode=True,
                start_time=Fraction(31, 10),
                end_time=Fraction(18, 5),
            ),
        ]

        result = summarize_cut_segments(segments)

        self.assertEqual(result.reencoded_duration_ms, 1250)
        self.assertEqual(result.copied_duration_ms, 900)

    def test_backend_rejects_non_increasing_ranges_before_export(self) -> None:
        with self.assertRaisesRegex(SmartCutError, "strictly increasing"):
            _validate_backend_ranges(
                [
                    {"start_ms": 1000, "end_ms": 2000},
                    {"start_ms": 3000, "end_ms": 4000},
                    {"start_ms": 1000, "end_ms": 2000},
                ]
            )
        with self.assertRaisesRegex(SmartCutError, "strictly increasing"):
            _validate_backend_ranges(
                [
                    {"start_ms": 1000, "end_ms": 2000},
                    {"start_ms": 1000, "end_ms": 2000},
                ]
            )

    def test_expected_frames_include_nonzero_media_start_time(self) -> None:
        self.assertEqual(
            _expected_frame_count(
                [90_000, 135_000, 180_000, 225_000],
                Fraction(1, 90_000),
                Fraction(1, 1),
                [{"start_ms": 0, "end_ms": 1000}],
            ),
            2,
        )

    def test_fast_video_cutter_adds_ultrafast_without_losing_x265_parameters(self) -> None:
        class BaseCutter:
            def init_encoder(self) -> None:
                self.encoding_options = {
                    "crf": "22",
                    "x265-params": "repeat-headers=1:info=0",
                }

        fast_cutter = make_fast_video_cutter(BaseCutter)
        cutter = fast_cutter.__new__(fast_cutter)
        cutter.init_encoder()

        self.assertEqual(cutter.encoding_options["preset"], "ultrafast")
        self.assertEqual(
            cutter.encoding_options["x265-params"],
            "repeat-headers=1:info=0",
        )

    def test_backend_failure_is_wrapped_as_smart_cut_error(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch(
                "cutpoint_lab.export.smart_cut._execute_backend",
                side_effect=ImportError("smartcut missing"),
            ),
        ):
            with self.assertRaisesRegex(SmartCutError, "smartcut missing"):
                export_smart_cut(
                    "source.mov",
                    [{"start_ms": 1000, "end_ms": 2000}],
                    Path(tmp) / "out.mp4",
                )

    def test_success_returns_probe_and_backend_metrics(self) -> None:
        metrics = BackendMetrics(
            reencoded_duration_ms=750,
            copied_duration_ms=9250,
            expected_frame_count=300,
        )

        def fake_execute(_source, _ranges, output):
            Path(output).write_bytes(b"mp4")
            return metrics

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch(
                "cutpoint_lab.export.smart_cut._execute_backend",
                side_effect=fake_execute,
            ),
            patch(
                "cutpoint_lab.export.smart_cut._probe_output",
                return_value={
                    "duration_ms": 10_000,
                    "codec": "hevc",
                    "codec_tag": "hev1",
                    "frame_count": 300,
                },
            ),
        ):
            result = export_smart_cut(
                "source.mov",
                [{"start_ms": 1000, "end_ms": 11_000}],
                Path(tmp) / "out.mp4",
            )

        self.assertEqual(
            result,
            SmartCutResult(
                duration_ms=10_000,
                range_count=1,
                codec="hevc",
                codec_tag="hev1",
                frame_count=300,
                reencoded_duration_ms=750,
                copied_duration_ms=9250,
            ),
        )

    def test_silent_frame_loss_rejects_temp_output_and_preserves_existing_file(self) -> None:
        metrics = BackendMetrics(
            reencoded_duration_ms=750,
            copied_duration_ms=9250,
            expected_frame_count=300,
        )

        def fake_execute(_source, _ranges, output):
            Path(output).write_bytes(b"partial")
            return metrics

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch(
                "cutpoint_lab.export.smart_cut._execute_backend",
                side_effect=fake_execute,
            ),
            patch(
                "cutpoint_lab.export.smart_cut._probe_output",
                return_value={
                    "duration_ms": 10_000,
                    "codec": "hevc",
                    "codec_tag": "hev1",
                    "frame_count": 299,
                },
            ),
        ):
            output = Path(tmp) / "out.mp4"
            output.write_bytes(b"existing")
            with self.assertRaisesRegex(SmartCutError, "frame count"):
                export_smart_cut(
                    "source.mov",
                    [{"start_ms": 1000, "end_ms": 11_000}],
                    output,
                )
            self.assertEqual(output.read_bytes(), b"existing")

    def test_missing_source_audio_track_rejects_temp_output(self) -> None:
        metrics = BackendMetrics(
            reencoded_duration_ms=750,
            copied_duration_ms=9250,
            expected_frame_count=300,
            expected_audio_track_count=1,
        )

        def fake_execute(_source, _ranges, output):
            Path(output).write_bytes(b"video-only")
            return metrics

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch(
                "cutpoint_lab.export.smart_cut._execute_backend",
                side_effect=fake_execute,
            ),
            patch(
                "cutpoint_lab.export.smart_cut._probe_output",
                return_value={
                    "duration_ms": 10_000,
                    "codec": "hevc",
                    "codec_tag": "hev1",
                    "frame_count": 300,
                    "audio_track_count": 0,
                },
            ),
        ):
            with self.assertRaisesRegex(SmartCutError, "audio track count"):
                export_smart_cut(
                    "source.mov",
                    [{"start_ms": 1000, "end_ms": 11_000}],
                    Path(tmp) / "out.mp4",
                )

    def test_timeout_worker_preserves_expected_audio_track_count(self) -> None:
        worker_payload = {
            "reencoded_duration_ms": 750,
            "copied_duration_ms": 9250,
            "expected_frame_count": 300,
            "duration_tolerance_ms": 50,
            "expected_audio_track_count": 1,
        }
        completed = SimpleNamespace(
            returncode=0,
            stdout=json.dumps(worker_payload),
            stderr="",
        )

        with patch(
            "cutpoint_lab.export.smart_cut.subprocess.run",
            return_value=completed,
        ):
            metrics = _execute_backend_with_timeout(
                Path("source.mov"),
                [{"start_ms": 1000, "end_ms": 11_000}],
                Path("out.mp4"),
                timeout_seconds=60,
            )

        self.assertEqual(metrics.expected_audio_track_count, 1)

    def test_worker_serializes_expected_audio_track_count(self) -> None:
        metrics = BackendMetrics(
            reencoded_duration_ms=750,
            copied_duration_ms=9250,
            expected_frame_count=300,
            duration_tolerance_ms=50,
            expected_audio_track_count=2,
        )
        stdout = io.StringIO()

        with (
            patch(
                "cutpoint_lab.export.smart_cut._execute_backend",
                return_value=metrics,
            ),
            patch(
                "cutpoint_lab.export.smart_cut.sys.argv",
                ["worker", "source.mov", "out.mp4", "[]"],
            ),
            redirect_stdout(stdout),
        ):
            _worker_main()

        self.assertEqual(
            json.loads(stdout.getvalue())["expected_audio_track_count"],
            2,
        )

    def test_partial_backend_failure_preserves_existing_output(self) -> None:
        def fake_execute(_source, _ranges, output):
            Path(output).write_bytes(b"partial")
            raise SmartCutError("backend stopped")

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch(
                "cutpoint_lab.export.smart_cut._execute_backend",
                side_effect=fake_execute,
            ),
        ):
            output = Path(tmp) / "out.mp4"
            output.write_bytes(b"existing")
            with self.assertRaisesRegex(SmartCutError, "backend stopped"):
                export_smart_cut(
                    "source.mov",
                    [{"start_ms": 1000, "end_ms": 11_000}],
                    output,
                )
            self.assertEqual(output.read_bytes(), b"existing")


class VideoExporterSmartCutFallbackTest(unittest.TestCase):
    def _call(self, *, encoder: str = "libx264") -> dict:
        return video_exporter._export_with_smart_fallback(
            "ffmpeg",
            Path("source.mov"),
            [{"start_ms": 1000, "end_ms": 11_000}],
            {"strategy": "hybrid_valley"},
            Path("out.mp4"),
            Path("work"),
            60,
            encoder,
            ["-c:v", encoder],
            2,
        )

    def test_smart_cut_success_skips_full_reencode_and_keeps_manifest_shape(self) -> None:
        smart_result = SmartCutResult(
            duration_ms=10_000,
            range_count=1,
            codec="hevc",
            codec_tag="hev1",
            frame_count=300,
            reencoded_duration_ms=750,
            copied_duration_ms=9250,
        )
        with (
            patch.object(
                video_exporter,
                "export_smart_cut",
                return_value=smart_result,
            ) as smart_export,
            patch.object(
                video_exporter,
                "_export_with_hardware_fallback",
            ) as fallback,
        ):
            manifest = self._call()

        smart_export.assert_called_once_with(
            Path("source.mov"),
            [{"start_ms": 1000, "end_ms": 11_000}],
            Path("out.mp4"),
            timeout_seconds=60,
        )
        fallback.assert_not_called()
        self.assertEqual(manifest["export_method"], "smart_cut")
        self.assertIsNone(manifest["fallback_from"])
        self.assertEqual(manifest["encoder"], "libx265")
        self.assertEqual(manifest["range_count"], 1)
        self.assertEqual(manifest["ranges"], [{"start_ms": 1000, "end_ms": 11_000}])
        self.assertEqual(manifest["frame_count"], 300)
        self.assertEqual(manifest["reencoded_duration_ms"], 750)
        self.assertEqual(manifest["copied_duration_ms"], 9250)
        for key in (
            "source_video",
            "output_video",
            "strategy",
            "duration_ms",
            "segments",
            "concat_list",
            "workers",
        ):
            self.assertIn(key, manifest)

    def test_smart_cut_error_falls_back_once_to_full_libx264_reencode(self) -> None:
        fallback_manifest = {
            "encoder": "libx264",
            "range_count": 1,
            "duration_ms": 10_000,
        }
        with (
            patch.object(
                video_exporter,
                "export_smart_cut",
                side_effect=SmartCutError("unsupported source"),
            ),
            patch.object(
                video_exporter,
                "_export_with_hardware_fallback",
                return_value=fallback_manifest,
            ) as fallback,
        ):
            manifest = self._call()

        fallback.assert_called_once()
        self.assertEqual(manifest["export_method"], "full_reencode")
        self.assertEqual(manifest["fallback_from"], "smart_cut")
        self.assertEqual(manifest["reencoded_duration_ms"], 10_000)
        self.assertEqual(manifest["copied_duration_ms"], 0)

    def test_explicit_hardware_encoder_bypasses_smart_cut(self) -> None:
        fallback_manifest = {
            "encoder": "h264_videotoolbox",
            "range_count": 1,
            "duration_ms": 10_000,
        }
        with (
            patch.object(video_exporter, "export_smart_cut") as smart,
            patch.object(
                video_exporter,
                "_export_with_hardware_fallback",
                return_value=fallback_manifest,
            ) as fallback,
        ):
            manifest = self._call(encoder="h264_videotoolbox")

        smart.assert_not_called()
        fallback.assert_called_once()
        self.assertIs(manifest, fallback_manifest)

    def test_explicit_software_encoder_bypasses_smart_cut(self) -> None:
        fallback_manifest = {
            "encoder": "libx265",
            "range_count": 1,
            "duration_ms": 10_000,
        }
        with (
            patch.object(video_exporter, "export_smart_cut") as smart,
            patch.object(
                video_exporter,
                "_export_with_hardware_fallback",
                return_value=fallback_manifest,
            ) as fallback,
        ):
            manifest = self._call(encoder="libx265")

        smart.assert_not_called()
        fallback.assert_called_once()
        self.assertIs(manifest, fallback_manifest)

    def test_public_explicit_libx264_bypasses_smart_cut(self) -> None:
        fallback_manifest = {
            "encoder": "libx264",
            "range_count": 1,
            "duration_ms": 10_000,
        }
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(video_exporter, "_required_tool", return_value="ffmpeg"),
            patch.object(video_exporter, "ffprobe_duration_ms", return_value=20_000),
            patch.object(video_exporter, "_export_with_smart_fallback") as smart,
            patch.object(
                video_exporter,
                "_export_with_hardware_fallback",
                return_value=fallback_manifest,
            ) as fallback,
        ):
            manifest = video_exporter.export_video_plan(
                "source.mov",
                {"ranges": [{"start_ms": 1000, "end_ms": 11_000}]},
                Path(tmp) / "out.mp4",
                work_dir=Path(tmp) / "work",
                encoder="libx264",
            )

        smart.assert_not_called()
        fallback.assert_called_once()
        self.assertIs(manifest, fallback_manifest)


def _hevc_test_tools_available() -> bool:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        return False
    result = subprocess.run(
        [ffmpeg, "-hide_banner", "-encoders"],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=30,
    )
    return "libx265" in result.stdout


@unittest.skipUnless(
    _hevc_test_tools_available(),
    "ffmpeg/ffprobe with libx265 is required",
)
class SmartCutOpenGopIntegrationTest(unittest.TestCase):
    _tmpdir: tempfile.TemporaryDirectory
    _source: Path

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmpdir = tempfile.TemporaryDirectory()
        cls._source = Path(cls._tmpdir.name) / "source-open-gop.mp4"
        subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=duration=4:size=160x120:rate=10",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=4:sample_rate=48000",
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-c:v",
                "libx265",
                "-preset",
                "ultrafast",
                "-x265-params",
                (
                    "log-level=error:keyint=10:min-keyint=10:scenecut=0:"
                    "open-gop=1:bframes=4:b-adapt=0:repeat-headers=1:"
                    "pools=1:frame-threads=1"
                ),
                "-pix_fmt",
                "yuv420p",
                "-tag:v",
                "hvc1",
                "-c:a",
                "aac",
                "-ar",
                "48000",
                "-ac",
                "2",
                "-shortest",
                str(cls._source),
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmpdir.cleanup()

    def test_fixture_contains_cra_and_rasl_nal_units(self) -> None:
        trace = subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "trace",
                "-i",
                str(self._source),
                "-map",
                "0:v:0",
                "-c:v",
                "copy",
                "-bsf:v",
                "trace_headers",
                "-f",
                "null",
                "-",
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=60,
        )
        nal_types = [
            int(match.group(1))
            for match in re.finditer(
                r"nal_unit_type[^=]*=\s*(\d+)",
                trace.stderr,
            )
        ]

        self.assertIn(21, nal_types, "fixture must contain CRA_NUT")
        self.assertTrue(
            {8, 9}.intersection(nal_types),
            "fixture must contain RASL pictures",
        )

    def test_hybrid_and_short_range_splice_is_decodable_and_frame_exact(self) -> None:
        ranges = [
            {"start_ms": 250, "end_ms": 2750},
            {"start_ms": 3100, "end_ms": 3600},
        ]
        output = Path(self._tmpdir.name) / "hybrid-and-short.mp4"

        result = export_smart_cut(self._source, ranges, output)

        expected_frames = self._count_source_frames(ranges)
        self.assertEqual(result.range_count, 2)
        self.assertEqual(result.codec, "hevc")
        self.assertEqual(result.codec_tag, "hev1")
        self.assertEqual(result.frame_count, expected_frames)
        self.assertGreater(result.reencoded_duration_ms, 0)
        self.assertGreater(result.copied_duration_ms, 0)
        self.assertAlmostEqual(result.duration_ms, 3000, delta=100)

        decode = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(output),
                "-f",
                "null",
                "-",
            ],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=60,
        )
        self.assertEqual(decode.returncode, 0, decode.stderr)
        self.assertNotRegex(
            decode.stderr,
            r"(?i)(RPS|POC|Could not find ref|Error constructing)",
        )

    def _count_source_frames(self, ranges: list[dict[str, int]]) -> int:
        probe = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_frames",
                "-show_entries",
                "frame=best_effort_timestamp_time",
                "-of",
                "json",
                str(self._source),
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
        frames = json.loads(probe.stdout).get("frames") or []
        timestamps_ms = [
            round(float(frame["best_effort_timestamp_time"]) * 1000)
            for frame in frames
        ]
        return sum(
            start <= timestamp < end
            for start, end in (
                (item["start_ms"], item["end_ms"]) for item in ranges
            )
            for timestamp in timestamps_ms
        )


if __name__ == "__main__":
    unittest.main()
