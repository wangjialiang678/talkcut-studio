from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from cutpoint_lab.broll.library import (
    BrollLibrary,
    build_fts_match_query,
    parse_ffprobe_payload,
    probe_media_file,
    tokenize_en_for_fts,
    tokenize_zh_for_fts,
)


def _synth_video(
    dest: Path,
    *,
    width: int = 360,
    height: int = 640,
    duration_s: float = 2.4,
    color: str = "navy",
) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s={width}x{height}:d={duration_s}:r=25",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-an",
            str(dest),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    return dest


class BrollLibraryTests(unittest.TestCase):
    def test_rotation_correction_and_hdr_detection_in_ffprobe_parser(self) -> None:
        # iPhone 竖拍常见存储：编码 1920x1080 + rotation=-90 + HLG HDR
        payload = {
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "hevc",
                    "width": 1920,
                    "height": 1080,
                    "avg_frame_rate": "30/1",
                    "duration": "6.5",
                    "color_transfer": "arib-std-b67",
                    "color_primaries": "bt2020",
                    "side_data_list": [{"side_data_type": "Display Matrix", "rotation": -90}],
                },
                {"codec_type": "audio", "codec_name": "aac"},
            ],
            "format": {"duration": "6.5"},
        }
        meta = parse_ffprobe_payload(payload)
        self.assertEqual(meta.width, 1080)
        self.assertEqual(meta.height, 1920)
        self.assertEqual(meta.orientation, "portrait")
        self.assertAlmostEqual(meta.aspect_ratio, 1080 / 1920, places=4)
        self.assertTrue(meta.needs_tonemap)
        self.assertTrue(meta.has_audio)
        self.assertEqual(meta.duration_ms, 6500)

        # tags.rotate = 90 + PQ HDR
        payload2 = {
            "streams": [
                {
                    "codec_type": "video",
                    "width": 1920,
                    "height": 1080,
                    "duration": "4.0",
                    "color_transfer": "smpte2084",
                    "tags": {"rotate": "90"},
                }
            ]
        }
        meta2 = parse_ffprobe_payload(payload2)
        self.assertEqual((meta2.width, meta2.height), (1080, 1920))
        self.assertEqual(meta2.orientation, "portrait")
        self.assertTrue(meta2.needs_tonemap)

    def test_zh_bigram_and_en_fts_tokenization(self) -> None:
        zh = tokenize_zh_for_fts("暗调工作室敲代码", ["笔记本电脑"])
        self.assertIn("暗调", zh)
        self.assertIn("工作", zh)
        self.assertIn("作室", zh)
        self.assertIn("敲代", zh)
        self.assertIn("代码", zh)
        self.assertIn("笔记本电脑", zh)

        en = tokenize_en_for_fts("Hands typing fast on glowing Keyboards", ["Developer"])
        self.assertIn("typing", en)
        self.assertIn("keyboard", en)
        self.assertIn("developer", en)

        q = build_fts_match_query("工作室 typing")
        self.assertIn('"工作"', q)
        self.assertIn('"typing"', q)

    def test_scan_dedup_three_frame_strip_and_short_clip_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib = BrollLibrary(root / "lib")
            media_dir = root / "raw_broll"

            clip_a = _synth_video(media_dir / "dir_a" / "coding_night.mp4", width=360, height=640, duration_s=2.5, color="navy")
            # 拷贝同一视频到另一目录验证 SHA-256 去重
            clip_b = media_dir / "dir_b" / "coding_copy.mp4"
            clip_b.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(clip_a, clip_b)
            # 0.4s 坏片段应被 <800ms 硬过滤拒绝
            _synth_video(media_dir / "too_short.mp4", width=360, height=640, duration_s=0.4, color="red")

            tag_calls: list[Path] = []

            def fake_tagger(strip_path: Path, _meta: object, _src: Path) -> dict:
                tag_calls.append(strip_path)
                return {
                    "desc_zh": "暗调工作室敲代码特写镜头",
                    "desc_en": "dark moody studio hands typing code on laptop keyboard",
                    "tags_zh": ["敲代码", "笔记本电脑", "暗调工作室"],
                    "tags_en": ["coding", "laptop", "typing", "keyboard"],
                    "shot_type": "closeup",
                    "camera_motion": "static",
                    "has_frontal_face": False,
                    "has_text_or_watermark": False,
                    "color_tone": "cool_dark",
                    "mood": ["tech", "calm"],
                    "quality_score": 4.6,
                    "tag_status": "vlm_cloud",
                }

            summary = lib.scan(media_dir, mount_id="personal_raw", tagger=fake_tagger, concurrency=1)
            self.assertEqual(summary.scanned_files, 3)
            self.assertEqual(summary.newly_indexed, 1)
            self.assertEqual(summary.deduplicated_aliases, 1)
            self.assertEqual(summary.rejected_too_short, 1)
            self.assertEqual(summary.failed, [])
            # VLM 只被调用 1 次（严格去重）
            self.assertEqual(len(tag_calls), 1)
            self.assertTrue(tag_calls[0].is_file())

            # 校验生成的 3×1 精灵图真实宽 = 3 * 480 = 1440
            strip_meta = probe_media_file(tag_calls[0])
            self.assertEqual(strip_meta.width, 1440)
            self.assertGreater(strip_meta.height, 0)

            # 验证 asset_paths 有 2 条路径别名指向同 1 条 asset
            hits = lib.search("敲代码", orientation="portrait", mode="cover", min_duration_ms=2200)
            self.assertEqual(len(hits), 1)
            asset_detail = lib.get_asset(hits[0]["sha256"])
            assert asset_detail is not None
            self.assertEqual(len(asset_detail["paths"]), 2)

            # 二次扫描同一目录：文件未变 O(1) 全跳过，VLM 不再被调用
            summary2 = lib.scan(media_dir, mount_id="personal_raw", tagger=fake_tagger, concurrency=1)
            self.assertEqual(summary2.skipped_unchanged, 2)
            self.assertEqual(len(tag_calls), 1)

    def test_fts5_filters_zero_repeat_and_recency_decay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib = BrollLibrary(root / "lib")
            media_dir = root / "clips"

            v_portrait_1 = _synth_video(media_dir / "coding_a.mp4", width=360, height=640, duration_s=3.2, color="navy")
            v_portrait_2 = _synth_video(media_dir / "coding_b.mp4", width=360, height=640, duration_s=3.4, color="teal")
            v_face = _synth_video(media_dir / "coding_face.mp4", width=360, height=640, duration_s=3.0, color="purple")
            v_landscape = _synth_video(media_dir / "coding_wide.mp4", width=640, height=360, duration_s=3.2, color="green")

            tags_by_name = {
                v_portrait_1.name: {
                    "desc_zh": "程序员深夜敲代码写程序",
                    "desc_en": "programmer coding laptop night",
                    "tags_zh": ["敲代码", "程序员"],
                    "tags_en": ["coding", "laptop"],
                    "has_frontal_face": False,
                    "quality_score": 4.5,
                },
                v_portrait_2.name: {
                    "desc_zh": "程序员深夜敲代码写程序",
                    "desc_en": "programmer coding laptop night",
                    "tags_zh": ["敲代码", "程序员"],
                    "tags_en": ["coding", "laptop"],
                    "has_frontal_face": False,
                    "quality_score": 4.5,
                },
                v_face.name: {
                    "desc_zh": "程序员正脸看镜头敲代码",
                    "desc_en": "frontal face programmer coding",
                    "tags_zh": ["敲代码", "程序员"],
                    "tags_en": ["coding", "face"],
                    "has_frontal_face": True,
                    "quality_score": 5.0,
                },
                v_landscape.name: {
                    "desc_zh": "横屏程序员敲代码",
                    "desc_en": "landscape coding laptop",
                    "tags_zh": ["敲代码"],
                    "tags_en": ["coding"],
                    "has_frontal_face": False,
                    "quality_score": 5.0,
                },
            }

            lib.scan(
                media_dir,
                mount_id="myclips",
                tagger=lambda _strip, _m, src: tags_by_name[src.name],
                concurrency=1,
            )

            # 1. 竖屏 cover：自动排除正脸素材与横屏高裁切素材，中文+英文混合召回 2 条
            hits = lib.search("敲代码 laptop", orientation="portrait", mode="cover", min_duration_ms=2500)
            self.assertEqual(len(hits), 2)
            shas = [h["sha256"] for h in hits]

            # 2. 同项目零重复：登记 shas[0] 在 proj_A 使用后，proj_A 再搜不再返回 shas[0]
            lib.record_usage(shas[0], project_id="proj_A", slot_id="br_001")
            hits_proj_a = lib.search("敲代码", orientation="portrait", mode="cover", project_id="proj_A")
            self.assertEqual([h["sha256"] for h in hits_proj_a], [shas[1]])

            # 3. 跨项目近期频次衰减：proj_B 检索两者都在，但近期刚用过的 shas[0] 因衰减排在 shas[1] 后面
            hits_proj_b = lib.search("敲代码", orientation="portrait", mode="cover", project_id="proj_B")
            self.assertEqual(len(hits_proj_b), 2)
            self.assertEqual(hits_proj_b[0]["sha256"], shas[1])
            self.assertGreater(hits_proj_b[0]["score"], hits_proj_b[1]["score"])
            self.assertGreater(hits_proj_b[1]["recency_penalty"], 0.0)

            # 4. 显式允许正脸时，正脸素材出现
            hits_with_face = lib.search("敲代码", orientation="portrait", mode="cover", allow_frontal_face=True)
            self.assertEqual(len(hits_with_face), 3)

            # 5. 最短时长过滤（需要 10s 视频，3s 素材应被排除）
            hits_long = lib.search("敲代码", orientation="portrait", mode="cover", min_duration_ms=10000)
            self.assertEqual(hits_long, [])

    def test_team_nas_sidecar_manifest_sync_and_offline_tolerance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nas_dir = root / "team_nas"
            _synth_video(nas_dir / "航拍" / "city_night.mp4", width=360, height=640, duration_s=2.5, color="blue")

            # 管理员端扫描 + 导出 .broll-index/manifest.jsonl
            admin_lib = BrollLibrary(root / "admin_lib")
            admin_lib.mount(nas_dir, name="team-supermind", readonly=False)
            admin_lib.scan(
                nas_dir,
                mount_id="team-supermind",
                tagger=lambda _s, _m, _p: {
                    "desc_zh": "城市夜景航拍流光车河",
                    "desc_en": "aerial night city skyline glowing traffic",
                    "tags_zh": ["城市夜景", "航拍"],
                    "tags_en": ["aerial", "city", "night"],
                    "quality_score": 4.8,
                },
                concurrency=1,
            )
            exported = admin_lib.export_manifest("team-supermind")
            self.assertEqual(exported["exported_count"], 1)
            self.assertTrue((nas_dir / ".broll-index" / "manifest.jsonl").is_file())

            # 同事端挂载并增量同步（零 VLM 调用）
            peer_lib = BrollLibrary(root / "peer_lib")
            peer_lib.mount(nas_dir, name="team-supermind", readonly=True)
            sync_res = peer_lib.sync()
            self.assertEqual(sync_res["total_upserted"], 1)
            peer_hits = peer_lib.search("城市夜景", orientation="portrait")
            self.assertEqual(len(peer_hits), 1)
            self.assertEqual(peer_hits[0]["source_type"], "local_team")

            # 模拟 NAS 离线（目录重命名消失）：检索优雅跳过，绝不崩溃
            offline_dir = root / "team_nas_disconnected"
            nas_dir.rename(offline_dir)
            offline_hits = peer_lib.search("城市夜景", orientation="portrait")
            self.assertEqual(offline_hits, [])
            sync_offline = peer_lib.sync()
            self.assertIn("team-supermind", sync_offline["skipped_offline"])

    def test_flywheel_ingestion_reuses_tags_and_hits_locally(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib = BrollLibrary(root / "lib")
            downloaded = _synth_video(root / "dl" / "pexels_demo.mp4", width=360, height=640, duration_s=2.6, color="darkgreen")

            info = lib.ingest_flywheel_asset(
                downloaded,
                slug="pexels_coffee_desk",
                source_type="stock_pexels",
                tags={
                    "desc_zh": "咖啡馆木桌笔记本办公氛围",
                    "desc_en": "coffee cup laptop wooden desk morning light",
                    "tags_zh": ["咖啡", "木桌", "办公"],
                    "tags_en": ["coffee", "laptop", "desk"],
                    "quality_score": 4.7,
                    "tag_status": "vlm_cloud",
                },
                attribution={"name": "Pexels License", "author": "Demo Author"},
                project_id="proj_1",
                slot_id="br_001",
            )
            self.assertTrue(Path(info["flywheel_path"]).is_file())
            self.assertIn("flywheel", info["flywheel_path"])

            # 下一个新项目搜「咖啡」即可零外网秒命中
            hits = lib.search("咖啡 办公", orientation="portrait", project_id="proj_2")
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["sha256"], info["sha256"])


if __name__ == "__main__":
    unittest.main()
