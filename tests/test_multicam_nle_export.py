from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import xml.etree.ElementTree as ET

from cutpoint_lab.contracts import SCHEMA_MULTICAM_PLAN, SCHEMA_MULTICAM_SYNC, validate_contract
from cutpoint_lab.plugin_runner import run_plugin

REPO_ROOT = Path(__file__).resolve().parents[1]
NLE_DIR = REPO_ROOT / "plugins" / "nle_export"
if str(NLE_DIR) not in sys.path:
    sys.path.insert(0, str(NLE_DIR))

import canonical_timeline  # noqa: E402
import jianying_exporter  # noqa: E402
import otio_exporter  # noqa: E402
import worker as nle_worker  # noqa: E402


VALID_COMPAT_STATUSES = {"preserved", "approximated", "baked", "unsupported"}
REQUIRED_COMPAT_CAPABILITIES = {
    "sync_timing",
    "drift_handling",
    "stacked_tracks",
    "discrete_audio",
    "audio_mute_state",
    "markers",
    "redaction_mode",
}


def _build_multicam_fixtures(
    root: Path,
    *,
    redaction_status: str = "confirmed",
    drift_ppm: float = 46.0,
    include_program_mix: bool = True,
    include_scratch_track: bool = False,
) -> tuple[dict, dict, dict]:
    """构造通过契约校验的三机位同步清单、导播方案与可选 handoff 测试夹具。"""

    cam_c_file = root / "机位C_全景.mov"
    cam_a_p1 = root / "cam_a_part1.mov"
    cam_a_p2 = root / "cam_a_part2.mov"
    cam_b_file = root / "cam_b_guest.mov"
    iso_host = root / "A1_host.wav"
    iso_guest = root / "A2_guest.wav"
    prog_mix = root / "A3_program_mix.wav"
    scratch_wav = root / "cam_c_scratch.wav"

    for fp, payload in (
        (cam_c_file, b"cam-c-wide"),
        (cam_a_p1, b"cam-a-part1"),
        (cam_a_p2, b"cam-a-part2"),
        (cam_b_file, b"cam-b-guest"),
        (iso_host, b"iso-host-wav"),
        (iso_guest, b"iso-guest-wav"),
        (prog_mix, b"program-mix-ref"),
        (scratch_wav, b"camera-scratch"),
    ):
        fp.write_bytes(payload)

    program_tracks: list[dict] = [
        {"track_id": "host", "role": "host", "path": str(iso_host), "offset_us": 0, "duration_ms": 90000},
        {"track_id": "guest", "role": "guest", "path": str(iso_guest), "offset_us": 0, "duration_ms": 90000},
    ]
    if include_scratch_track:
        program_tracks.append(
            {
                "track_id": "cam_c_scratch",
                "role": "scratch",
                "path": str(scratch_wav),
                "offset_us": 0,
                "duration_ms": 90000,
                "is_camera_scratch": True,
            }
        )

    multicam_sync = {
        "schema_version": SCHEMA_MULTICAM_SYNC,
        "project_id": "mc-demo-01",
        "topology": "iso_mics",
        "master_clock": {
            "reference_audio_path": str(iso_host),
            "sample_rate": 48000,
            "fps_num": 25,
            "fps_den": 1,
            "session_duration_ms": 90000,
        },
        "angles": [
            {
                "camera_id": "cam_c",
                "role": "wide",
                "clips": [
                    {
                        "clip_id": "cam_c_01",
                        "path": str(cam_c_file),
                        "source_duration_ms": 90000,
                        "offset_us": 0,
                        "session_start_ms": 0,
                        "session_end_ms": 90000,
                        "reliable": True,
                        "width": 1920,
                        "height": 1080,
                        "drift_ppm": 0.0,
                    }
                ],
            },
            {
                "camera_id": "cam_a",
                "role": "host",
                "clips": [
                    {
                        "clip_id": "cam_a_01",
                        "path": str(cam_a_p1),
                        "source_duration_ms": 30000,
                        "offset_us": 0,
                        "session_start_ms": 0,
                        "session_end_ms": 30000,
                        "reliable": True,
                        "width": 1920,
                        "height": 1080,
                        "drift_ppm": drift_ppm,
                    },
                    {
                        # 真实 20s 换电池停录缺口：[30000, 50000)
                        "clip_id": "cam_a_02",
                        "path": str(cam_a_p2),
                        "source_duration_ms": 40000,
                        "offset_us": 50_000_000,
                        "session_start_ms": 50000,
                        "session_end_ms": 90000,
                        "reliable": True,
                        "width": 1920,
                        "height": 1080,
                        "drift_ppm": drift_ppm,
                    },
                ],
            },
            {
                "camera_id": "cam_b",
                "role": "guest",
                "clips": [
                    {
                        "clip_id": "cam_b_01",
                        "path": str(cam_b_file),
                        "source_duration_ms": 90000,
                        "offset_us": 0,
                        "session_start_ms": 0,
                        "session_end_ms": 90000,
                        "reliable": True,
                        "width": 1920,
                        "height": 1080,
                        "drift_ppm": -12.0,
                    }
                ],
            },
        ],
        "audio_routing": {
            "camera_audio_policy": "mute_all_cameras",
            "program_tracks": program_tracks,
        },
    }

    multicam_plan: dict = {
        "schema_version": SCHEMA_MULTICAM_PLAN,
        "project_id": "mc-demo-01",
        "cut_name": "ep01",
        "sync_manifest_sha256": "a" * 64,
        "fps_num": 25,
        "fps_den": 1,
        "output_duration_ms": 20000,
        "target_size": [1920, 1080],
        "package_mode": "trusted-edit",
        "source_spans": [
            {
                "span_index": 0,
                "session_start_ms": 5000,
                "session_end_ms": 15000,
                "out_start_ms": 0,
                "out_end_ms": 10000,
                "speed": 1.0,
            },
            {
                "span_index": 1,
                "session_start_ms": 55000,
                "session_end_ms": 65000,
                "out_start_ms": 10000,
                "out_end_ms": 20000,
                "speed": 1.0,
            },
        ],
        "redaction_zones": [
            {
                "zone_id": "red_01",
                "session_start_ms": 60000,
                "session_end_ms": 64000,
                "status": redaction_status,
                "action": "mute",
                "forbid_reaction_reuse": True,
            }
        ],
        "shots": [
            {
                "shot_id": "shot_0001",
                "camera_id": "cam_c",
                "output_start_ms": 0,
                "output_end_ms": 4000,
                "sync_mode": "locked",
                "cut_type": "establish",
                "reason_text": "开场全景建立空间关系",
                "locked_by_human": False,
                "pieces": [
                    {
                        "clip_id": "cam_c_01",
                        "media_path": str(cam_c_file),
                        "output_start_ms": 0,
                        "output_end_ms": 4000,
                        "source_start_ms": 5000,
                        "source_end_ms": 9000,
                        "session_start_ms": 5000,
                        "session_end_ms": 9000,
                        "drift_compensated_us": 0,
                    }
                ],
            },
            {
                "shot_id": "shot_0002",
                "camera_id": "cam_a",
                "output_start_ms": 4000,
                "output_end_ms": 14000,
                "sync_mode": "locked",
                "cut_type": "speaker",
                "reason_text": "主持人提问特写（跨 Paper Edit 接缝拆双 piece）",
                "locked_by_human": True,
                "pieces": [
                    {
                        "clip_id": "cam_a_01",
                        "media_path": str(cam_a_p1),
                        "output_start_ms": 4000,
                        "output_end_ms": 10000,
                        "source_start_ms": 9000,
                        "source_end_ms": 15000,
                        "session_start_ms": 9000,
                        "session_end_ms": 15000,
                        "drift_compensated_us": 460,
                    },
                    {
                        "clip_id": "cam_a_02",
                        "media_path": str(cam_a_p2),
                        "output_start_ms": 10000,
                        "output_end_ms": 14000,
                        "source_start_ms": 5000,
                        "source_end_ms": 9000,
                        "session_start_ms": 55000,
                        "session_end_ms": 59000,
                        "drift_compensated_us": 2530,
                    },
                ],
            },
            {
                "shot_id": "shot_0003",
                "camera_id": "cam_b",
                "output_start_ms": 14000,
                "output_end_ms": 20000,
                "sync_mode": "locked",
                "cut_type": "speaker",
                "reason_text": "嘉宾回应特写",
                "locked_by_human": False,
                "pieces": [
                    {
                        "clip_id": "cam_b_01",
                        "media_path": str(cam_b_file),
                        "output_start_ms": 14000,
                        "output_end_ms": 20000,
                        "source_start_ms": 59000,
                        "source_end_ms": 65000,
                        "session_start_ms": 59000,
                        "session_end_ms": 65000,
                        "drift_compensated_us": -720,
                    }
                ],
            },
        ],
        "markers": [
            {"name": "第一章 开场", "output_start_ms": 0, "duration_ms": 0, "color": "BLUE", "kind": "chapter", "note": "主话题"},
            {"name": "核心金句", "output_start_ms": 5000, "duration_ms": 2000, "color": "YELLOW", "kind": "quote", "note": "关键观点"},
            {"name": "串音复核", "output_start_ms": 10000, "duration_ms": 800, "color": "RED", "kind": "camera_review", "note": "人工抽检"},
            {"name": "[敏感打码] 未公开企业名", "output_start_ms": 15000, "duration_ms": 4000, "color": "PURPLE", "kind": "redaction", "note": "口头提示打码"},
        ],
    }
    if include_program_mix:
        multicam_plan["program_mix_path"] = str(prog_mix)

    handoff = {
        "project_id": "mc-demo-01",
        "cut_name": "ep01",
        "audio": {"program_mix_path": str(prog_mix)} if include_program_mix else {},
    }
    return multicam_sync, multicam_plan, handoff


class MulticamNleExportTests(unittest.TestCase):
    def test_fixtures_pass_strict_contract_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mc_sync, mc_plan, _ = _build_multicam_fixtures(Path(tmp))
            self.assertEqual(validate_contract(mc_sync, SCHEMA_MULTICAM_SYNC), [])
            self.assertEqual(validate_contract(mc_plan, SCHEMA_MULTICAM_PLAN), [])

    def test_stacked_vs_flat_layout_across_all_four_nle_formats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mc_sync, mc_plan, handoff = _build_multicam_fixtures(root)

            # ---- A. Stacked 布局 ----
            tl_stacked, sync_none = canonical_timeline.build_multicam_canonical_timeline(
                mc_sync,
                mc_plan,
                handoff=handoff,
                layout="stacked",
                project_dir=root,
            )
            self.assertIsNone(sync_none)
            # V1 放全景 cam_c（1 段），extra_video_tracks 放 cam_a（2 段）和 cam_b（1 段）
            self.assertEqual(len(tl_stacked.v1_aroll), 1)
            self.assertEqual(tl_stacked.v1_aroll[0].metadata["camera_id"], "cam_c")
            self.assertEqual(len(tl_stacked.extra_video_tracks), 2)
            self.assertEqual(tl_stacked.extra_video_tracks[0][0], "V2 Cam A (host)")
            self.assertEqual(len(tl_stacked.extra_video_tracks[0][1]), 2)
            self.assertEqual(tl_stacked.extra_video_tracks[1][0], "V3 Cam B (guest)")
            self.assertEqual(len(tl_stacked.extra_video_tracks[1][1]), 1)

            # 校验原片 Source Handles 与完整 metadata 字段
            cam_a_clip = tl_stacked.extra_video_tracks[0][1][0]
            self.assertEqual(cam_a_clip.source_start_ms, 9000)
            self.assertEqual(cam_a_clip.source_end_ms, 15000)
            self.assertEqual(cam_a_clip.available_duration_ms, 30000)
            self.assertEqual(cam_a_clip.timeline_start_ms, 4000)
            self.assertEqual(cam_a_clip.timeline_end_ms, 10000)
            self.assertEqual(cam_a_clip.metadata["shot_id"], "shot_0002")
            self.assertEqual(cam_a_clip.metadata["cut_type"], "speaker")
            self.assertIn("主持人", cam_a_clip.metadata["reason_text"])
            self.assertEqual(cam_a_clip.metadata["drift_compensated_us"], 460)
            self.assertTrue(cam_a_clip.metadata["locked_by_human"])

            # 全部视频片段必须 muted=True（规避 Resolve 多轨内嵌音频 Bug）
            all_video_clips = list(tl_stacked.v1_aroll) + [c for _, cs in tl_stacked.extra_video_tracks for c in cs]
            self.assertTrue(all(c.muted is True for c in all_video_clips))

            # 1) OTIO 解析校验
            otio_path = root / "stacked" / "project.otio"
            otio_res = otio_exporter.export_otio(tl_stacked, otio_path)
            otio_obj = json.loads(otio_path.read_text(encoding="utf-8"))
            self.assertEqual(otio_obj["OTIO_SCHEMA"], "Timeline.1")
            track_names = [t["name"] for t in otio_obj["tracks"]["children"]]
            self.assertEqual(otio_res["track_count"], len(track_names))
            self.assertIn("V2 Cam A (host)", track_names)
            self.assertIn("V3 Cam B (guest)", track_names)
            self.assertIn("A2 Voice (guest)", track_names)
            self.assertIn("A3 Program Mix Ref", track_names)
            # 验证 V2/V3 紧接在 V1 之后
            self.assertEqual(track_names[0], "V1 A-Roll (Dialogue)")
            self.assertEqual(track_names[1], "V2 Cam A (host)")
            self.assertEqual(track_names[2], "V3 Cam B (guest)")

            # 2) FCPXML v1.10 解析校验
            fcpxml_path = root / "stacked" / "project.fcpxml"
            otio_exporter.export_fcpxml(tl_stacked, fcpxml_path)
            fcp_root = ET.fromstring(fcpxml_path.read_text(encoding="utf-8"))
            self.assertEqual(fcp_root.tag, "fcpxml")
            fcp_lanes = {el.attrib.get("lane") for el in fcp_root.iter("asset-clip") if "lane" in el.attrib}
            self.assertTrue({"1", "2", "-1", "-2", "-3"}.issubset(fcp_lanes))
            # 视频素材资产 hasAudio="0"
            v_assets = [a for a in fcp_root.findall("./resources/asset") if a.attrib.get("hasVideo") == "1"]
            self.assertGreaterEqual(len(v_assets), 3)
            self.assertTrue(all(a.attrib.get("hasAudio") == "0" for a in v_assets))

            # 3) FCP7 XML (xmeml v5) 解析校验
            xmeml_path = root / "stacked" / "project.xml"
            xmeml_res = otio_exporter.export_xmeml(tl_stacked, xmeml_path)
            self.assertEqual(xmeml_res["format"], "xmeml")
            self.assertEqual(xmeml_res["version"], "5")
            x_root = ET.fromstring(xmeml_path.read_text(encoding="utf-8"))
            self.assertEqual(x_root.tag, "xmeml")
            self.assertEqual(x_root.attrib["version"], "5")
            seq = x_root.find("sequence")
            self.assertIsNotNone(seq)
            self.assertEqual(seq.findtext("rate/timebase"), "25")
            self.assertEqual(seq.findtext("rate/ntsc"), "FALSE")
            v_tracks = seq.findall("media/video/track")
            a_tracks = seq.findall("media/audio/track")
            self.assertEqual(len(v_tracks), 3)
            self.assertEqual(len(a_tracks), 3)
            # 每个 clipitem 必有 start/end/in/out/file/pathurl
            for ci in seq.findall(".//clipitem"):
                for tag in ("start", "end", "in", "out"):
                    self.assertIsNotNone(ci.findtext(tag))
                pathurl = ci.findtext("file/pathurl")
                self.assertTrue(pathurl and pathurl.startswith("file://"))

            # 4) 剪映明文堆叠草稿校验
            jy_dir = root / "stacked" / "jianying_draft"
            jy_res = jianying_exporter.export_jianying_draft(tl_stacked, jy_dir)
            jy_content = json.loads(Path(jy_res["draft_content_path"]).read_text(encoding="utf-8"))
            self.assertEqual(jy_content["materials"]["video_effects"], [])
            self.assertEqual(jy_content["materials"]["text_templates"], [])
            self.assertEqual(jy_content["materials"]["material_animations"], [])
            jy_v_tracks = [t for t in jy_content["tracks"] if t["type"] == "video"]
            jy_a_tracks = [t for t in jy_content["tracks"] if t["type"] == "audio"]
            self.assertEqual(len(jy_v_tracks), 3)
            self.assertEqual(len(jy_a_tracks), 3)
            # 所有视频片段静音 volume=0.0
            for vt in jy_v_tracks:
                for seg in vt["segments"]:
                    self.assertEqual(seg["volume"], 0.0)
                    self.assertTrue(seg["visible"])

            # ---- B. Flat 布局 ----
            tl_flat, _ = canonical_timeline.build_multicam_canonical_timeline(
                mc_sync,
                mc_plan,
                handoff=handoff,
                layout="flat",
                project_dir=root,
            )
            self.assertEqual(len(tl_flat.v1_aroll), 4)
            self.assertEqual(tl_flat.extra_video_tracks, [])
            flat_otio = otio_exporter.build_otio_dict(tl_flat)
            flat_video_tracks = [t for t in flat_otio["tracks"]["children"] if t["kind"] == "Video"]
            # V1 + V2 B-Roll + V3 Overlay + T1 Subtitles = 4（无扩展视频轨）
            self.assertEqual(len(flat_video_tracks), 4)
            flat_xmeml = ET.fromstring(otio_exporter.build_xmeml_string(tl_flat))
            self.assertEqual(len(flat_xmeml.findall("sequence/media/video/track")), 1)
            flat_jy, _, _ = jianying_exporter.build_jianying_draft_payloads(tl_flat, draft_dir=root / "flat_jy")
            self.assertEqual(len([t for t in flat_jy["tracks"] if t["type"] == "video"]), 1)

    def test_tiny_clock_drift_46ppm_preserved_and_portable_reanchor_bound(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mc_sync, mc_plan, handoff = _build_multicam_fixtures(root, drift_ppm=46.0)

            # 1. portable-reanchor 模式：保持 speed=1.0 并计算最大漂移残差上界 |drift_ppm| * 1e-6 * dur / 2
            tl_reanchor, _ = canonical_timeline.build_multicam_canonical_timeline(
                mc_sync,
                mc_plan,
                handoff=handoff,
                layout="stacked",
                drift_mode="portable-reanchor",
                project_dir=root,
            )
            cam_a_clips = tl_reanchor.extra_video_tracks[0][1]
            self.assertTrue(all(abs(c.speed - 1.0) < 1e-9 for c in cam_a_clips))
            # cam_a 最长 piece 为 6000ms，46 ppm * 1e-6 * 6000 / 2 = 0.138 ms
            expected_bound = round(46.0 * 1e-6 * 6000 / 2.0, 4)
            self.assertAlmostEqual(
                tl_reanchor.metadata["multicam"]["max_drift_residual_ms"],
                expected_bound,
                places=4,
            )
            # speed==1.0 时 OTIO 不输出 LinearTimeWarp，FCPXML 不输出 timeMap
            otio_reanchor = otio_exporter.build_otio_dict(tl_reanchor)
            v2_track = next(t for t in otio_reanchor["tracks"]["children"] if t["name"] == "V2 Cam A (host)")
            v2_clips = [ch for ch in v2_track["children"] if ch["OTIO_SCHEMA"] == "Clip.1"]
            self.assertEqual(v2_clips[0]["effects"], [])
            fcp_reanchor = ET.fromstring(otio_exporter.build_fcpxml_string(tl_reanchor))
            self.assertEqual(list(fcp_reanchor.iter("timeMap")), [])

            # 2. native-retime 模式：source = session - offset，故 +46 ppm -> d(source)/d(session) = 1 - 46e-6 = 0.999954！
            tl_retime, sync_retime = canonical_timeline.build_multicam_canonical_timeline(
                mc_sync,
                mc_plan,
                handoff=handoff,
                layout="stacked",
                drift_mode="native-retime",
                include_sync_map=True,
                project_dir=root,
            )
            cam_a_retime = tl_retime.extra_video_tracks[0][1][0]
            self.assertEqual(cam_a_retime.speed, round(1.0 - 46.0 * 1e-6, 7))
            self.assertAlmostEqual(cam_a_retime.speed, 0.999954, places=7)
            # SYNC_MAP 同步序列也使用一致的负号速度
            self.assertIsNotNone(sync_retime)
            self.assertAlmostEqual(sync_retime.extra_video_tracks[0][1][0].speed, 0.999954, places=7)

            otio_retime = otio_exporter.build_otio_dict(tl_retime)
            v2_rt = next(t for t in otio_retime["tracks"]["children"] if t["name"] == "V2 Cam A (host)")
            v2_rt_clips = [ch for ch in v2_rt["children"] if ch["OTIO_SCHEMA"] == "Clip.1"]
            self.assertEqual(len(v2_rt_clips[0]["effects"]), 1)
            eff = v2_rt_clips[0]["effects"][0]
            self.assertEqual(eff["OTIO_SCHEMA"], "LinearTimeWarp.1")
            self.assertAlmostEqual(eff["time_scalar"], 0.999954, places=7)

            # FCPXML 必须生成合法 <timeMap> 且终点 value != time，并严格遵循 DTD 顺序（timeMap 在 adjust-* 之前）
            fcp_retime = ET.fromstring(otio_exporter.build_fcpxml_string(tl_retime))
            tmaps = list(fcp_retime.iter("timeMap"))
            self.assertGreaterEqual(len(tmaps), 2)
            pts = tmaps[0].findall("timept")
            self.assertEqual(len(pts), 2)
            self.assertNotEqual(pts[1].attrib["time"], pts[1].attrib["value"])

            # xmeml 也必须保留高精度 Time Remap 百分比（99.9954%）
            xmeml_retime = ET.fromstring(otio_exporter.build_xmeml_string(tl_retime))
            speed_vals = [
                el.findtext("parameter/value")
                for el in xmeml_retime.findall(".//filter/effect")
                if el.findtext("effectid") == "timeremap"
            ]
            self.assertIn("99.9954", speed_vals)

    def test_native_retime_anchors_source_start_at_piece_start_not_midpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mc_sync, mc_plan, handoff = _build_multicam_fixtures(root, drift_ppm=46.0)
            # 构造长片 10 分钟 piece（session 1000s..1600s），piece 原先以中点 1300s 重锚：
            # mid_off_us = 46 * 1300 = 59800us -> 60ms -> midpoint source_start_ms = 999_940；
            # 起点 1000s 精确偏移为 46 * 1000 = 46000us -> 46ms -> start source_start_ms = 999_954。
            cam_a_clip = mc_sync["angles"][1]["clips"][0]
            cam_a_clip["source_duration_ms"] = 2_000_000
            cam_a_clip["session_start_ms"] = 0
            cam_a_clip["session_end_ms"] = 2_000_000
            cam_a_clip["offset_us"] = 0
            cam_a_clip["anchors"] = [
                {"session_ms": 0, "source_ms": 0, "offset_us": 0, "reliable": True},
                {"session_ms": 2_000_000, "source_ms": 1_999_908, "offset_us": 92_000, "reliable": True},
            ]
            mc_plan["output_duration_ms"] = 600_000
            mc_plan["shots"] = [
                {
                    "shot_id": "shot_long",
                    "camera_id": "cam_a",
                    "output_start_ms": 0,
                    "output_end_ms": 600_000,
                    "sync_mode": "locked",
                    "cut_type": "speaker",
                    "locked_by_human": False,
                    "pieces": [
                        {
                            "clip_id": "cam_a_01",
                            "media_path": cam_a_clip["path"],
                            "output_start_ms": 0,
                            "output_end_ms": 600_000,
                            "session_start_ms": 1_000_000,
                            "session_end_ms": 1_600_000,
                            "source_start_ms": 999_940,  # 中点重锚旧值
                            "source_end_ms": 1_599_940,
                            "drift_compensated_us": 59_800,
                        }
                    ],
                }
            ]
            tl_rt, _ = canonical_timeline.build_multicam_canonical_timeline(
                mc_sync,
                mc_plan,
                handoff=handoff,
                layout="flat",
                drift_mode="native-retime",
                project_dir=root,
            )
            clip = tl_rt.v1_aroll[0]
            self.assertEqual(clip.speed, 0.999954)
            self.assertEqual(clip.source_start_ms, 999_954)
            self.assertEqual(clip.source_end_ms, 1_599_926)

    def test_zero_double_audio_playback_and_scratch_audio_policy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mc_sync, mc_plan, handoff = _build_multicam_fixtures(
                root,
                include_program_mix=True,
                include_scratch_track=True,
            )
            tl, _ = canonical_timeline.build_multicam_canonical_timeline(
                mc_sync,
                mc_plan,
                handoff=handoff,
                layout="stacked",
                project_dir=root,
            )

            # topology=iso_mics 时相机 scratch 音轨必须被过滤掉，仅剩 A1 host + A2 guest + A3 Program Mix Ref
            audio_names = ["A1 Voice"] + [name for name, _ in tl.extra_audio_tracks]
            self.assertEqual(audio_names, ["A1 Voice", "A2 Voice (guest)", "A3 Program Mix Ref"])
            self.assertTrue(all(c.enabled and not c.muted for c in tl.a1_voice))
            self.assertTrue(all(c.enabled and not c.muted for c in tl.extra_audio_tracks[0][1]))
            mix_clips = tl.extra_audio_tracks[1][1]
            self.assertEqual(len(mix_clips), 1)
            self.assertTrue(mix_clips[0].muted)
            self.assertFalse(mix_clips[0].enabled)

            # 1) OTIO：原生顶层 Clip.1 "enabled" 字段 + metadata.talkcut 双重保证防双重播放
            otio_obj = otio_exporter.build_otio_dict(tl)
            by_name = {t["name"]: t for t in otio_obj["tracks"]["children"]}
            a1_clip = by_name["A1 Voice"]["children"][0]
            a2_clip = by_name["A2 Voice (guest)"]["children"][0]
            a3_clip = by_name["A3 Program Mix Ref"]["children"][0]
            self.assertIs(a1_clip["enabled"], True)
            self.assertIs(a2_clip["enabled"], True)
            self.assertIs(a3_clip["enabled"], False)
            # 视频轨片段虽 muted（静音机内音），但视频画面本身必须保持 enabled=True
            v1_clip = by_name["V1 A-Roll (Dialogue)"]["children"][0]
            self.assertIs(v1_clip["enabled"], True)
            a1_meta = a1_clip["metadata"]["talkcut"]
            a2_meta = a2_clip["metadata"]["talkcut"]
            a3_meta = a3_clip["metadata"]["talkcut"]
            self.assertTrue(a1_meta["enabled"] and not a1_meta["muted"])
            self.assertTrue(a2_meta["enabled"] and not a2_meta["muted"])
            self.assertTrue(a3_meta["muted"] and not a3_meta["enabled"])

            # 2) FCPXML：lane="-1" / "-2" 启用，lane="-3" 禁用且 -96dB
            fcp_root = ET.fromstring(otio_exporter.build_fcpxml_string(tl))
            lane_m1 = [el for el in fcp_root.iter("asset-clip") if el.attrib.get("lane") == "-1"]
            lane_m2 = [el for el in fcp_root.iter("asset-clip") if el.attrib.get("lane") == "-2"]
            lane_m3 = [el for el in fcp_root.iter("asset-clip") if el.attrib.get("lane") == "-3"]
            self.assertTrue(lane_m1 and all(el.attrib.get("enabled") != "0" for el in lane_m1))
            self.assertTrue(lane_m2 and all(el.attrib.get("enabled") != "0" for el in lane_m2))
            self.assertEqual(len(lane_m3), 1)
            self.assertEqual(lane_m3[0].attrib.get("enabled"), "0")
            self.assertEqual(lane_m3[0].find("adjust-volume").attrib["amount"], "-96dB")

            # 3) xmeml：A1/A2 <enabled>TRUE</enabled>，A3 <enabled>FALSE</enabled> + Level=0.0
            x_root = ET.fromstring(otio_exporter.build_xmeml_string(tl))
            x_audio_tracks = {tr.attrib["name"]: tr for tr in x_root.findall("sequence/media/audio/track")}
            self.assertEqual(x_audio_tracks["A1 Voice"].findtext("enabled"), "TRUE")
            self.assertEqual(x_audio_tracks["A2 Voice (guest)"].findtext("enabled"), "TRUE")
            self.assertEqual(x_audio_tracks["A3 Program Mix Ref"].findtext("enabled"), "FALSE")
            self.assertEqual(x_audio_tracks["A3 Program Mix Ref"].findtext("clipitem/enabled"), "FALSE")
            self.assertEqual(
                x_audio_tracks["A3 Program Mix Ref"].findtext("clipitem/filter/effect/parameter/value"),
                "0.0",
            )

            # 4) Jianying：A1/A2 volume > 0 & visible=True，A3 volume == 0.0 & visible=False & attribute=1
            jy_content, _, _ = jianying_exporter.build_jianying_draft_payloads(tl, draft_dir=root / "jy")
            jy_audio = {t["name"]: t for t in jy_content["tracks"] if t["type"] == "audio"}
            self.assertEqual(jy_audio["A1 Voice"]["attribute"], 0)
            self.assertGreater(jy_audio["A1 Voice"]["segments"][0]["volume"], 0.0)
            self.assertTrue(jy_audio["A1 Voice"]["segments"][0]["visible"])
            self.assertEqual(jy_audio["A2 Voice (guest)"]["attribute"], 0)
            self.assertGreater(jy_audio["A2 Voice (guest)"]["segments"][0]["volume"], 0.0)
            self.assertEqual(jy_audio["A3 Program Mix Ref"]["attribute"], 1)
            self.assertEqual(jy_audio["A3 Program Mix Ref"]["segments"][0]["volume"], 0.0)
            self.assertFalse(jy_audio["A3 Program Mix Ref"]["segments"][0]["visible"])

            # topology=camera_only 时才允许相机参考音轨上音频轨
            mc_sync["topology"] = "camera_only"
            tl_cam_only, _ = canonical_timeline.build_multicam_canonical_timeline(
                mc_sync,
                mc_plan,
                handoff=handoff,
                project_dir=root,
            )
            cam_only_names = ["A1 Voice"] + [name for name, _ in tl_cam_only.extra_audio_tracks]
            self.assertTrue(any("scratch" in n for n in cam_only_names))

    def test_four_color_markers_including_purple_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mc_sync, mc_plan, handoff = _build_multicam_fixtures(root)
            tl, _ = canonical_timeline.build_multicam_canonical_timeline(
                mc_sync,
                mc_plan,
                handoff=handoff,
                project_dir=root,
            )

            colors = [m.color for m in tl.markers]
            self.assertEqual(colors, ["BLUE", "YELLOW", "RED", "PURPLE"])
            purple = next(m for m in tl.markers if m.color == "PURPLE")
            self.assertEqual(purple.kind, "redaction")

            # OTIO
            otio_obj = otio_exporter.build_otio_dict(tl)
            otio_colors = [m["color"] for m in otio_obj["tracks"]["markers"]]
            self.assertEqual(otio_colors, ["BLUE", "YELLOW", "RED", "PURPLE"])

            # FCPXML
            fcp_root = ET.fromstring(otio_exporter.build_fcpxml_string(tl))
            fcp_markers = list(fcp_root.iter("marker"))
            self.assertEqual(len(fcp_markers), 4)
            self.assertTrue(any("[PURPLE:redaction]" in m.attrib.get("note", "") for m in fcp_markers))

            # xmeml
            x_root = ET.fromstring(otio_exporter.build_xmeml_string(tl))
            x_markers = x_root.findall("sequence/marker")
            self.assertEqual(len(x_markers), 4)
            purple_x = next(m for m in x_markers if "[PURPLE:redaction]" in (m.findtext("comment") or ""))
            self.assertEqual(purple_x.findtext("color/red"), "156")
            self.assertEqual(purple_x.findtext("color/green"), "39")
            self.assertEqual(purple_x.findtext("color/blue"), "176")

            # Jianying
            jy_content, _, _ = jianying_exporter.build_jianying_draft_payloads(tl, draft_dir=root / "jy")
            jy_colors = [m["color"] for m in jy_content["extra_info"]["talkcut_markers"]]
            self.assertEqual(jy_colors, ["BLUE", "YELLOW", "RED", "PURPLE"])

    def test_sync_map_preserves_battery_swap_recording_gaps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mc_sync, mc_plan, handoff = _build_multicam_fixtures(root)
            prog_tl, sync_tl = canonical_timeline.build_multicam_canonical_timeline(
                mc_sync,
                mc_plan,
                handoff=handoff,
                include_sync_map=True,
                project_dir=root,
            )
            self.assertIsNotNone(sync_tl)
            self.assertEqual(sync_tl.name, f"{prog_tl.name}_SYNC_MAP")
            self.assertEqual(sync_tl.duration_ms, 90000)

            # Cam A 在 session 坐标保留真实 20s 换电池停录空洞：[0..30000] 与 [50000..90000]
            cam_a_sync = sync_tl.extra_video_tracks[0][1]
            self.assertEqual(len(cam_a_sync), 2)
            self.assertEqual((cam_a_sync[0].timeline_start_ms, cam_a_sync[0].timeline_end_ms), (0, 30000))
            self.assertEqual((cam_a_sync[1].timeline_start_ms, cam_a_sync[1].timeline_end_ms), (50000, 90000))

            # OTIO 中两个片段之间必有精确 20s * 25fps = 500 帧的 Gap.1
            sync_otio = otio_exporter.build_otio_dict(sync_tl)
            v2 = next(t for t in sync_otio["tracks"]["children"] if t["name"] == "V2 Cam A (host)")
            self.assertEqual([c["OTIO_SCHEMA"] for c in v2["children"]], ["Clip.1", "Gap.1", "Clip.1"])
            self.assertEqual(v2["children"][1]["source_range"]["duration"]["value"], 500.0)

            # xmeml 中分卷起止帧精确保留 750 -> 1250 的 500 帧空洞
            sync_xmeml = ET.fromstring(otio_exporter.build_xmeml_string(sync_tl))
            v2_x = next(
                t for t in sync_xmeml.findall("sequence/media/video/track") if t.attrib["name"] == "V2 Cam A (host)"
            )
            cis = v2_x.findall("clipitem")
            self.assertEqual(len(cis), 2)
            self.assertEqual(cis[0].findtext("end"), "750")
            self.assertEqual(cis[1].findtext("start"), "1250")

            # SYNC_MAP 同时包含独立音轨
            self.assertEqual(len(sync_tl.a1_voice), 1)
            self.assertEqual(len(sync_tl.extra_audio_tracks), 1)

    def test_sanitized_mode_honest_gate_rejects_raw_media_with_active_redactions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mc_sync, mc_plan, handoff = _build_multicam_fixtures(root, redaction_status="pending")

            # 1) pending 红区硬阻断
            with self.assertRaisesRegex(ValueError, "sanitized 模式禁止导出未确认的 pending 敏感红区"):
                canonical_timeline.build_multicam_canonical_timeline(
                    mc_sync,
                    mc_plan,
                    handoff=handoff,
                    package_mode="sanitized",
                    project_dir=root,
                )
            with self.assertRaisesRegex(ValueError, "sanitized 模式禁止导出未确认的 pending 敏感红区"):
                nle_worker.run_nle_export(
                    {
                        "multicam_sync": mc_sync,
                        "multicam_plan": mc_plan,
                        "handoff": handoff,
                        "package_mode": "sanitized",
                        "out_dir": str(root / "out_blocked_pending"),
                        "formats": ["otio"],
                    }
                )

            # 2) confirmed + review 同样硬阻断
            mc_plan["redaction_zones"][0]["status"] = "confirmed"
            mc_plan["redaction_zones"][0]["action"] = "review"
            with self.assertRaisesRegex(ValueError, "confirmed"):
                canonical_timeline.build_multicam_canonical_timeline(
                    mc_sync,
                    mc_plan,
                    handoff=handoff,
                    package_mode="sanitized",
                    project_dir=root,
                )

            # 3) confirmed + mute 仍属有效红区：引用未脱敏原片（未验证脱敏媒体）必须诚实拒绝！
            mc_plan["redaction_zones"][0]["action"] = "mute"
            with self.assertRaisesRegex(ValueError, "sanitized 模式禁止导出引用未脱敏原片的非破坏 NLE 工程"):
                canonical_timeline.build_multicam_canonical_timeline(
                    mc_sync,
                    mc_plan,
                    handoff=handoff,
                    package_mode="sanitized",
                    project_dir=root,
                )
            with self.assertRaisesRegex(ValueError, "sanitized 模式禁止导出引用未脱敏原片的非破坏 NLE 工程"):
                nle_worker.run_nle_export(
                    {
                        "multicam_sync": mc_sync,
                        "multicam_plan": mc_plan,
                        "handoff": handoff,
                        "package_mode": "sanitized",
                        "copy_media": True,
                        "out_dir": str(root / "out_blocked_raw"),
                        "formats": ["otio"],
                    }
                )

            # 4) 0 有效红区（全部 dismissed）但尝试导出原始 SYNC_MAP：必须禁止！
            mc_plan["redaction_zones"][0]["status"] = "dismissed"
            mc_plan["markers"][3]["note"] = "绝密客户报价1000万"
            mc_plan["markers"][0]["excerpt"] = "不应该泄漏的敏感摘要"
            with self.assertRaisesRegex(ValueError, "SYNC_MAP"):
                canonical_timeline.build_multicam_canonical_timeline(
                    mc_sync,
                    mc_plan,
                    handoff=handoff,
                    package_mode="sanitized",
                    include_sync_map=True,
                    project_dir=root,
                )

            # 5) 0 有效红区 + 无 SYNC_MAP：允许导出，且剥离敏感 excerpt / redaction marker 注释
            tl_ok, sync_none = canonical_timeline.build_multicam_canonical_timeline(
                mc_sync,
                mc_plan,
                handoff=handoff,
                package_mode="sanitized",
                include_sync_map=False,
                project_dir=root,
            )
            self.assertIsNone(sync_none)
            self.assertEqual(tl_ok.metadata["multicam"]["package_mode"], "sanitized")
            purple_mk = next(m for m in tl_ok.markers if m.color == "PURPLE")
            self.assertEqual(purple_mk.note, "")
            self.assertTrue(all("绝密客户报价" not in m.note and "不应该泄漏" not in m.note for m in tl_ok.markers))

    def test_fcpxml_dtd_child_ordering_timemap_before_adjustments_and_markers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mc_sync, mc_plan, handoff = _build_multicam_fixtures(root, drift_ppm=46.0)
            # 给 V1（cam_c）也注入非零漂移与 transform，验证 spine + connected video + audio 全覆盖
            mc_sync["angles"][0]["clips"][0]["drift_ppm"] = 46.0
            mc_plan["source_spans"][0]["speed"] = 1.1
            tl, _ = canonical_timeline.build_multicam_canonical_timeline(
                mc_sync,
                mc_plan,
                handoff=handoff,
                layout="stacked",
                drift_mode="native-retime",
                project_dir=root,
            )
            tl.v1_aroll[0].transform = canonical_timeline.TransformSpec(
                mode="focus",
                crop_rect=(120, 0, 1280, 1080),
                scale=1.25,
                offset_x_norm=0.1,
                offset_y_norm=0.0,
            )
            xml_text = otio_exporter.build_fcpxml_string(tl)
            fcp_root = ET.fromstring(xml_text)

            checked_clips = 0
            for clip_el in fcp_root.iter("asset-clip"):
                tags = [child.tag for child in list(clip_el)]
                if "timeMap" in tags:
                    checked_clips += 1
                    tm_idx = tags.index("timeMap")
                    for adj_tag in ("adjust-transform", "adjust-volume"):
                        if adj_tag in tags:
                            self.assertLess(
                                tm_idx,
                                tags.index(adj_tag),
                                f"FCPXML DTD 违例：<timeMap> 必须在 <{adj_tag}> 之前，实际子元素顺序={tags}",
                            )
                    if "adjust-transform" in tags and "adjust-volume" in tags:
                        self.assertLess(tags.index("adjust-transform"), tags.index("adjust-volume"))
                    if "marker" in tags:
                        first_marker_idx = tags.index("marker")
                        for earlier in ("timeMap", "adjust-transform", "adjust-volume"):
                            if earlier in tags:
                                self.assertLess(tags.index(earlier), first_marker_idx)
            # 确认至少覆盖了 V1 spine、V2/V3 扩展视频轨、以及变速音频轨
            self.assertGreaterEqual(checked_clips, 4)

    def test_late_start_iso_audio_preserves_leading_gap_and_true_duration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mc_sync, mc_plan, handoff = _build_multicam_fixtures(root, include_program_mix=False)
            # 晚开机 2s 的 8s ISO WAV（offset_us=+2_000_000, source_duration_ms=8000）
            # 落在覆盖 session [0, 10000) -> output [0, 10000) 的单个 span 上
            late_wav = root / "late_guest.wav"
            late_wav.write_bytes(b"late-iso-wav")
            mc_sync["master_clock"]["session_duration_ms"] = 10000
            mc_sync["audio_routing"]["program_tracks"] = [
                {
                    "track_id": "host",
                    "role": "host",
                    "path": str(root / "A1_host.wav"),
                    "offset_us": 0,
                    "source_duration_ms": 10000,
                },
                {
                    "track_id": "guest_late",
                    "role": "guest",
                    "path": str(late_wav),
                    "offset_us": 2_000_000,
                    "source_duration_ms": 8000,
                },
            ]
            mc_plan["output_duration_ms"] = 10000
            mc_plan["source_spans"] = [
                {
                    "span_index": 0,
                    "session_start_ms": 0,
                    "session_end_ms": 10000,
                    "out_start_ms": 0,
                    "out_end_ms": 10000,
                    "speed": 1.0,
                }
            ]
            mc_plan["shots"] = [
                {
                    "shot_id": "shot_0001",
                    "camera_id": "cam_c",
                    "output_start_ms": 0,
                    "output_end_ms": 10000,
                    "sync_mode": "locked",
                    "cut_type": "establish",
                    "locked_by_human": False,
                    "pieces": [
                        {
                            "clip_id": "cam_c_01",
                            "media_path": str(root / "机位C_全景.mov"),
                            "output_start_ms": 0,
                            "output_end_ms": 10000,
                            "session_start_ms": 0,
                            "session_end_ms": 10000,
                            "source_start_ms": 0,
                            "source_end_ms": 10000,
                            "drift_compensated_us": 0,
                        }
                    ],
                }
            ]

            tl, sync_tl = canonical_timeline.build_multicam_canonical_timeline(
                mc_sync,
                mc_plan,
                handoff=handoff,
                include_sync_map=True,
                project_dir=root,
            )
            self.assertEqual(len(tl.extra_audio_tracks), 1)
            late_clips = tl.extra_audio_tracks[0][1]
            self.assertEqual(len(late_clips), 1)
            c = late_clips[0]
            self.assertEqual((c.timeline_start_ms, c.timeline_end_ms), (2000, 10000))
            self.assertEqual((c.source_start_ms, c.source_end_ms), (0, 8000))
            self.assertEqual(c.available_duration_ms, 8000)

            # OTIO 中必须先有 2s (50 帧 @ 25fps) Gap.1，再接 8s (200 帧) Clip.1，且 available_range == 200 帧
            otio_obj = otio_exporter.build_otio_dict(tl)
            a2_track = next(t for t in otio_obj["tracks"]["children"] if t["name"] == "A2 Voice (guest)")
            self.assertEqual([ch["OTIO_SCHEMA"] for ch in a2_track["children"]], ["Gap.1", "Clip.1"])
            self.assertEqual(a2_track["children"][0]["source_range"]["duration"]["value"], 50.0)
            self.assertEqual(a2_track["children"][1]["source_range"]["start_time"]["value"], 0.0)
            self.assertEqual(a2_track["children"][1]["source_range"]["duration"]["value"], 200.0)
            self.assertEqual(
                a2_track["children"][1]["media_reference"]["available_range"]["duration"]["value"],
                200.0,
            )

            # SYNC_MAP 中同样保持 [2000, 10000) -> source [0, 8000), available_duration_ms == 8000
            self.assertIsNotNone(sync_tl)
            sync_late = sync_tl.extra_audio_tracks[0][1][0]
            self.assertEqual((sync_late.timeline_start_ms, sync_late.timeline_end_ms), (2000, 10000))
            self.assertEqual((sync_late.source_start_ms, sync_late.source_end_ms), (0, 8000))
            self.assertEqual(sync_late.available_duration_ms, 8000)

            # 完全落在晚开机前的 span [0, 1500) 必须被跳过（0 片段）
            mc_plan["source_spans"] = [
                {
                    "span_index": 0,
                    "session_start_ms": 0,
                    "session_end_ms": 1500,
                    "out_start_ms": 0,
                    "out_end_ms": 1500,
                    "speed": 1.0,
                }
            ]
            tl_empty_iso, _ = canonical_timeline.build_multicam_canonical_timeline(
                mc_sync,
                mc_plan,
                handoff=handoff,
                project_dir=root,
            )
            self.assertEqual(tl_empty_iso.extra_audio_tracks[0][1], [])

    def test_worker_multicam_all_formats_sync_map_and_compatibility_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mc_sync, mc_plan, handoff = _build_multicam_fixtures(root)
            out_dir = root / "multicam_nle_out"
            res_json = root / "plugin_out.json"

            with mock.patch.dict(os.environ, {"CUTPOINT_PLUGIN_PYTHON_NLE_EXPORT": sys.executable}):
                res = run_plugin(
                    "nle_export",
                    ["--action", "export"],
                    input_payload={
                        "schema_version": "talkcut.plugin_req/v1",
                        "action": "export",
                        "params": {
                            "multicam_sync": mc_sync,
                            "multicam_plan": mc_plan,
                            "handoff": handoff,
                            "layout": "stacked",
                            "package_mode": "trusted-edit",
                            "include_sync_map": True,
                            "drift_mode": "portable-reanchor",
                            "project_dir": str(root),
                            "out_dir": str(out_dir),
                            "formats": ["all"],
                            "copy_media": True,
                        },
                    },
                    output_path=res_json,
                    repo_root=REPO_ROOT,
                    check=True,
                )

            self.assertTrue(res.ok)
            data = res.output_data["data"]
            exported_formats = {item["format"] for item in data["exports"]}
            self.assertEqual(exported_formats, {"otio", "fcpxml", "xmeml", "edl", "jianying_draft"})

            # PROGRAM 与 SYNC_MAP 文件全部落盘且良构
            for fname in (
                "project.otio",
                "project.fcpxml",
                "project.xml",
                "project.edl",
                "sync_map.otio",
                "sync_map.fcpxml",
                "sync_map.xml",
                "sync_map.edl",
                "nle_export_report.json",
                "compatibility_report.json",
            ):
                self.assertTrue((out_dir / fname).is_file(), f"缺少产出文件: {fname}")
            self.assertTrue((out_dir / "jianying_draft" / "draft_content.json").is_file())
            self.assertTrue((out_dir / "sync_map_jianying_draft" / "draft_content.json").is_file())
            self.assertEqual(len(data["sync_map_exports"]), 5)

            # 校验 --copy-media 已将多机位全部音视频素材打包至 media/
            media_files = list((out_dir / "media").iterdir())
            self.assertGreaterEqual(len(media_files), 6)

            # 校验 compatibility_report.json 结构与合法状态枚举
            compat_path = Path(data["compatibility_report_path"]).resolve()
            self.assertEqual(compat_path, (out_dir / "compatibility_report.json").resolve())
            compat = json.loads(compat_path.read_text(encoding="utf-8"))
            self.assertEqual(compat["mode"], "multicam")
            self.assertEqual(compat["layout"], "stacked")
            self.assertTrue(compat["include_sync_map"])
            self.assertEqual(set(compat["formats"].keys()), {"otio", "fcpxml", "xmeml", "edl", "jianying_draft"})
            for fmt_name, fmt_info in compat["formats"].items():
                caps = fmt_info["capabilities"]
                self.assertEqual(set(caps.keys()), REQUIRED_COMPAT_CAPABILITIES, f"{fmt_name} 缺少能力项")
                for cap_name, cap_val in caps.items():
                    self.assertIn(
                        cap_val["status"],
                        VALID_COMPAT_STATUSES,
                        f"{fmt_name}.{cap_name} 状态非法: {cap_val['status']}",
                    )

            # 校验格式别名 premiere_xml / fcp7_xml 归一化为 xmeml
            alias_out = root / "alias_out"
            alias_res = nle_worker.run_nle_export(
                {
                    "multicam_sync": mc_sync,
                    "multicam_plan": mc_plan,
                    "out_dir": str(alias_out),
                    "formats": ["premiere_xml", "fcp7_xml"],
                }
            )
            self.assertEqual([e["format"] for e in alias_res["exports"]], ["xmeml"])
            self.assertTrue((alias_out / "project.xml").is_file())

    def test_fcpxml_official_apple_format_preset_names(self) -> None:
        """P2 回归测试：标准 HD/UHD 分辨率与帧率必须映射为 Apple FCPXML 官方格式预设名。"""

        cases = [
            (1920, 1080, 60000, 1001, "FFVideoFormat1080p5994"),
            (1920, 1080, 30000, 1001, "FFVideoFormat1080p2997"),
            (1920, 1080, 24000, 1001, "FFVideoFormat1080p2398"),
            (1920, 1080, 24, 1, "FFVideoFormat1080p24"),
            (1920, 1080, 25, 1, "FFVideoFormat1080p25"),
            (1920, 1080, 30, 1, "FFVideoFormat1080p30"),
            (1920, 1080, 50, 1, "FFVideoFormat1080p50"),
            (1920, 1080, 60, 1, "FFVideoFormat1080p60"),
            (1280, 720, 60000, 1001, "FFVideoFormat720p5994"),
            (1280, 720, 30000, 1001, "FFVideoFormat720p2997"),
            (3840, 2160, 60000, 1001, "FFVideoFormat3840x2160p5994"),
            (3840, 2160, 30000, 1001, "FFVideoFormat3840x2160p2997"),
            (1080, 1920, 30, 1, "FFVideoFormatRateUndefined"),
        ]
        for w, h, fnum, fden, expected in cases:
            self.assertEqual(otio_exporter.resolve_fcpxml_format_name(w, h, fnum, fden), expected)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for fps_num, fps_den, expected_name in (
                (60000, 1001, "FFVideoFormat1080p5994"),
                (30000, 1001, "FFVideoFormat1080p2997"),
            ):
                mc_sync, mc_plan, handoff = _build_multicam_fixtures(root)
                mc_sync["master_clock"]["fps_num"] = fps_num
                mc_sync["master_clock"]["fps_den"] = fps_den
                mc_plan["fps_num"] = fps_num
                mc_plan["fps_den"] = fps_den
                mc_plan["target_size"] = [1920, 1080]
                tl, _ = canonical_timeline.build_multicam_canonical_timeline(
                    mc_sync,
                    mc_plan,
                    handoff=handoff,
                    layout="stacked",
                    project_dir=root,
                )
                fcp_root = ET.fromstring(otio_exporter.build_fcpxml_string(tl))
                fmt_el = fcp_root.find("./resources/format")
                self.assertIsNotNone(fmt_el)
                self.assertEqual(fmt_el.attrib.get("name"), expected_name)
                self.assertEqual(fmt_el.attrib.get("frameDuration"), f"{fps_den}/{fps_num}s")

    def test_stacked_edl_flattens_active_cuts_across_all_cameras_without_black_holes(self) -> None:
        """P2 回归测试：--layout stacked 的 project.edl 必须展平 V1/V2/V3 全部激活切点（零黑场空洞）并写入兼容性说明。"""

        import re

        event_re = re.compile(
            r"^(\d{3})\s+\S+\s+AA/V\s+C\s+"
            r"(\d{2}:\d{2}:\d{2}:\d{2})\s+(\d{2}:\d{2}:\d{2}:\d{2})\s+"
            r"(\d{2}:\d{2}:\d{2}:\d{2})\s+(\d{2}:\d{2}:\d{2}:\d{2})$"
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mc_sync, mc_plan, handoff = _build_multicam_fixtures(root)
            out_dir = root / "stacked_edl_out"
            res = nle_worker.run_nle_export(
                {
                    "multicam_sync": mc_sync,
                    "multicam_plan": mc_plan,
                    "handoff": handoff,
                    "layout": "stacked",
                    "package_mode": "trusted-edit",
                    "project_dir": str(root),
                    "out_dir": str(out_dir),
                    "formats": ["edl"],
                }
            )
            edl_path = out_dir / "project.edl"
            edl_text = edl_path.read_text(encoding="utf-8")

            events: list[tuple[str, str, str, str, str]] = []
            clip_names: list[str] = []
            for line in edl_text.splitlines():
                m = event_re.match(line.strip())
                if m:
                    events.append(m.groups())
                elif line.startswith("* FROM CLIP NAME:"):
                    clip_names.append(line.split(":", 1)[1].strip())

            # 必须包含 V1(cam_c) + V2(cam_a part1/part2) + V3(cam_b) 全部 4 个连续激活镜头，零黑场空洞
            self.assertEqual(len(events), 4, f"stacked EDL 应包含跨机位全部 4 个事件，实际：\n{edl_text}")
            self.assertEqual(
                clip_names,
                ["机位C_全景.mov", "cam_a_part1.mov", "cam_a_part2.mov", "cam_b_guest.mov"],
            )
            self.assertEqual(events[0][3], "00:00:00:00")
            for prev_ev, next_ev in zip(events, events[1:]):
                self.assertEqual(prev_ev[4], next_ev[3], f"EDL 事件间出现黑场缝隙：{prev_ev} -> {next_ev}")
            self.assertEqual(events[-1][4], "00:00:20:00")

            # compatibility_report.json 明确记录 stacked 模式下 EDL 已展平激活切点
            compat = json.loads(Path(res["compatibility_report_path"]).read_text(encoding="utf-8"))
            edl_stacked_cap = compat["formats"]["edl"]["capabilities"]["stacked_tracks"]
            self.assertEqual(edl_stacked_cap["status"], "baked")
            self.assertIn("展平", edl_stacked_cap["note"])

            # 叠加重叠场景：V1 全程垫底 + V2 启用特写覆盖中段 + V3 禁用片段被忽略 -> 最高启用轨胜出且零黑场
            overlap_tl = canonical_timeline.CanonicalTimeline(
                name="overlap_stacked",
                project_id="ov",
                cut_name="main",
                fps=25.0,
                source_width=1920,
                source_height=1080,
                target_width=1920,
                target_height=1080,
                duration_ms=10000,
                v1_aroll=[
                    canonical_timeline.MediaClipItem(
                        clip_id="v1_base",
                        name="Wide Base",
                        media_path=str(root / "机位C_全景.mov"),
                        timeline_start_ms=0,
                        timeline_end_ms=10000,
                        source_start_ms=0,
                        source_end_ms=10000,
                        available_duration_ms=10000,
                        enabled=True,
                    )
                ],
                extra_video_tracks=[
                    (
                        "V2 Cam A",
                        [
                            canonical_timeline.MediaClipItem(
                                clip_id="v2_cut",
                                name="Host Cutaway",
                                media_path=str(root / "cam_a_part1.mov"),
                                timeline_start_ms=3000,
                                timeline_end_ms=7000,
                                source_start_ms=1000,
                                source_end_ms=5000,
                                available_duration_ms=10000,
                                enabled=True,
                            )
                        ],
                    ),
                    (
                        "V3 Cam B",
                        [
                            canonical_timeline.MediaClipItem(
                                clip_id="v3_disabled",
                                name="Guest Disabled",
                                media_path=str(root / "cam_b_guest.mov"),
                                timeline_start_ms=4000,
                                timeline_end_ms=6000,
                                source_start_ms=0,
                                source_end_ms=2000,
                                available_duration_ms=10000,
                                enabled=False,
                            )
                        ],
                    ),
                ],
            )
            ov_edl = otio_exporter.build_cmx3600_edl_string(overlap_tl)
            ov_events = [event_re.match(ln.strip()).groups() for ln in ov_edl.splitlines() if event_re.match(ln.strip())]
            ov_clips = [ln.split(":", 1)[1].strip() for ln in ov_edl.splitlines() if ln.startswith("* FROM CLIP NAME:")]
            self.assertEqual(ov_clips, ["机位C_全景.mov", "cam_a_part1.mov", "机位C_全景.mov"])
            self.assertEqual([(e[3], e[4]) for e in ov_events], [
                ("00:00:00:00", "00:00:03:00"),
                ("00:00:03:00", "00:00:07:00"),
                ("00:00:07:00", "00:00:10:00"),
            ])


if __name__ == "__main__":
    unittest.main()
