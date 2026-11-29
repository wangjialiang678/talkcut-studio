from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from cutpoint_lab.contracts import (
    ALL_SCHEMAS,
    SCHEMA_BRAND_PROFILE,
    SCHEMA_BROLL_PLAN,
    SCHEMA_CAMERA_PLAN,
    SCHEMA_HANDOFF,
    SCHEMA_OVERLAY_SPEC,
    SCHEMA_POLISH_MANIFEST,
    SCHEMA_REVIEW_DECISIONS,
    SCHEMA_SFX_PLAN,
    atomic_write_json,
    canonical_json_bytes,
    canonical_sha256,
    compute_stage_fingerprint,
    file_sha256,
    normalize_schema_version,
    read_json,
    validate_contract,
)


def _sample_handoff() -> dict:
    return {
        "schema_version": SCHEMA_HANDOFF,
        "mode": "from_talkcut",
        "project_id": "20261129-demo",
        "cut_name": "default",
        "source": {"path": "raw.mov", "duration_ms": 120000, "width": 1920, "height": 1080},
        "edited": {"video_rel_path": "exports/edited.mp4", "duration_ms": 30000, "width": 1920, "height": 1080},
        "pacing": {"speed": 1.1},
        "segments": [
            {"id": "seg_0001", "start_ms": 0, "end_ms": 4200, "text": "hello"},
            {"id": "seg_0002", "start_ms": 4200, "end_ms": 9000, "text": "world"},
        ],
        "cuts_ms": [4200],
        "cuts": [{"cut_index": 0, "timeline_ms": 4200, "kind": "sentence_cut"}],
        "qc": {
            "machine_qc": {"status": "pass"},
            "semantic_review": {"status": "pass"},
            "copy_confirmation": {"status": "pending"},
            "human_review": {"status": "pending"},
        },
    }


def _sample_brand() -> dict:
    return {
        "schema_version": SCHEMA_BRAND_PROFILE,
        "brand_id": "superbrain-org",
        "display_name": "超脑 AI 孵化器",
        "revision": 2,
        "palette": {
            "mode": "auto_from_frame",
            "primary": "#D4AF37",
            "accent": "#F5C542",
            "text_primary": "#FFFFFF",
            "bg_dark": "#0B0F1A",
        },
        "safe_zones": {
            "9x16": {"width": 1080, "height": 1920},
            "16x9": {"width": 1920, "height": 1080},
        },
        "subtitle_style": {"max_lines": 2, "max_width_ratio": 0.84, "highlight_keywords": True},
        "watermark": {"enabled": True, "corner": "tr", "opacity": 0.78},
        "camera": {
            "interview_auto_camera": True,
            "interview_default_tier": "light-director",
            "face_y_ratio": 0.32,
        },
        "engines": {"overlay_backend": "auto"},
    }


def _sample_overlay() -> dict:
    return {
        "schema_version": SCHEMA_OVERLAY_SPEC,
        "project_id": "proj-1",
        "cut_name": "default",
        "canvas": {"width": 1080, "height": 1920, "fps": 30.0, "duration_ms": 30000},
        "backend": {"preferred": "auto"},
        "events": [
            {"event_id": "ov_1", "kind": "slam", "start_ms": 1000, "end_ms": 2500},
            {"event_id": "ov_2", "kind": "lowerThird", "start_ms": 4000, "end_ms": 8000},
        ],
    }


def _sample_broll() -> dict:
    return {
        "schema_version": SCHEMA_BROLL_PLAN,
        "project_id": "proj-1",
        "cut_name": "default",
        "status": "locked",
        "assets_ready": True,
        "slots": [
            {
                "slot_id": "br_01",
                "enabled": True,
                "start_ms": 14200,
                "end_ms": 17600,
                "mode": "overlay",
                "mute_audio": True,
                "anchor": {"trigger_word": "代码", "trigger_word_start_ms": 14200},
            }
        ],
    }


def _sample_sfx() -> dict:
    return {
        "schema_version": SCHEMA_SFX_PLAN,
        "project_id": "proj-1",
        "cut_name": "default",
        "enabled": True,
        "master_limits": {"target_lufs": -16.0, "max_true_peak_dbtp": -3.0},
        "bgm": {"enabled": True},
        "events": [
            {"sfx_id": "sfx_01", "play_at_ms": 4760, "trigger_source": "overlay_event"},
        ],
    }


def _sample_polish_manifest() -> dict:
    return {
        "schema_version": SCHEMA_POLISH_MANIFEST,
        "project_id": "proj-1",
        "cut_name": "default",
        "mode": "from_handoff",
        "inputs": {"handoff_sha256": "abc"},
        "pipeline_config": {"framing_tier": "light-director"},
        "outputs": {"final_video": {"rel_path": "final.mp4"}},
        "qc": {
            "machine_qc": {"status": "pass"},
            "semantic_review": {"status": "pass"},
            "copy_confirmation": {"status": "confirmed"},
            "human_review": {"status": "pending"},
        },
    }


def _sample_camera_plan() -> dict:
    return {
        "schema_version": SCHEMA_CAMERA_PLAN,
        "tier": "light-director",
        "source_size": [1920, 1080],
        "target_size": [1080, 1920],
        "duration_ms": 14600,
        "shots": [
            {"id": "shot_1", "start_ms": 0, "end_ms": 800, "mode": "wide", "crop_rect": [0, 0, 1920, 1080]},
            {"id": "shot_2", "start_ms": 800, "end_ms": 14600, "mode": "focus", "crop_rect": [120, 0, 608, 1080]},
        ],
    }


def _sample_review_decisions() -> dict:
    return {
        "schema_version": SCHEMA_REVIEW_DECISIONS,
        "manifest_sha256": "deadbeef",
        "decisions": [
            {
                "clip_id": "clip_01",
                "human_review": "approved",
                "checklist": {"visual_clean": True, "audio_clean": True},
            }
        ],
    }


class ContractsTests(unittest.TestCase):
    def test_all_eight_canonical_schemas_defined(self) -> None:
        self.assertEqual(len(ALL_SCHEMAS), 8)
        for schema in ALL_SCHEMAS:
            self.assertTrue(schema.startswith("talkcut."))
            self.assertTrue(schema.endswith("/v1"))

    def test_all_eight_valid_contracts_pass(self) -> None:
        cases = [
            (_sample_handoff(), SCHEMA_HANDOFF),
            (_sample_brand(), SCHEMA_BRAND_PROFILE),
            (_sample_overlay(), SCHEMA_OVERLAY_SPEC),
            (_sample_broll(), SCHEMA_BROLL_PLAN),
            (_sample_sfx(), SCHEMA_SFX_PLAN),
            (_sample_polish_manifest(), SCHEMA_POLISH_MANIFEST),
            (_sample_camera_plan(), SCHEMA_CAMERA_PLAN),
            (_sample_review_decisions(), SCHEMA_REVIEW_DECISIONS),
        ]
        for payload, schema in cases:
            with self.subTest(schema=schema):
                self.assertEqual(validate_contract(payload, schema), [])

    def test_backward_compatible_aliases_and_legacy_keys(self) -> None:
        handoff = _sample_handoff()
        handoff["schema_version"] = "talkcut-handoff/v1"
        self.assertEqual(validate_contract(handoff, SCHEMA_HANDOFF), [])

        broll = _sample_broll()
        del broll["schema_version"]
        broll["schema"] = "broll-plan/v1"
        self.assertEqual(validate_contract(broll, SCHEMA_BROLL_PLAN), [])

        cam = _sample_camera_plan()
        cam["schema_version"] = 1
        self.assertEqual(validate_contract(cam, SCHEMA_CAMERA_PLAN), [])

        self.assertEqual(normalize_schema_version("talkcut-handoff/v1"), SCHEMA_HANDOFF)
        self.assertEqual(normalize_schema_version("broll-plan/v1"), SCHEMA_BROLL_PLAN)

    def test_validation_catches_invariants_and_bad_types(self) -> None:
        # 1. broll 抢拍 + 未静音
        bad_broll = _sample_broll()
        bad_broll["slots"][0]["start_ms"] = 14000
        bad_broll["slots"][0]["mute_audio"] = False
        errs = validate_contract(bad_broll, SCHEMA_BROLL_PLAN)
        self.assertTrue(any("防抢拍" in e for e in errs))
        self.assertTrue(any("mute_audio" in e for e in errs))

        # 2. camera 奇数裁切 + 越界 + 时间空洞
        bad_cam = _sample_camera_plan()
        bad_cam["shots"][1]["start_ms"] = 1000
        bad_cam["shots"][1]["crop_rect"] = [121, 0, 1900, 1080]
        cam_errs = validate_contract(bad_cam, SCHEMA_CAMERA_PLAN)
        self.assertTrue(any("空洞" in e for e in cam_errs))
        self.assertTrue(any("偶数" in e for e in cam_errs))
        self.assertTrue(any("越出" in e for e in cam_errs))

        # 3. bool 不可冒充 int
        bad_brand = _sample_brand()
        bad_brand["revision"] = True
        brand_errs = validate_contract(bad_brand, SCHEMA_BRAND_PROFILE)
        self.assertTrue(any("revision" in e for e in brand_errs))

        # 4. handoff cuts_ms 与 cuts 不一致 + 未知扩展键被忽略
        handoff = _sample_handoff()
        handoff["x_custom_ext"] = {"note": "ok"}
        self.assertEqual(validate_contract(handoff, SCHEMA_HANDOFF), [])
        handoff["cuts_ms"] = [9999]
        self.assertTrue(any("cuts_ms" in e for e in validate_contract(handoff, SCHEMA_HANDOFF)))

    def test_atomic_write_and_read_json_and_file_sha256(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "sub" / "handoff.json"
            payload = _sample_handoff()
            atomic_write_json(target, payload)
            self.assertTrue(target.is_file())
            self.assertEqual(read_json(target), payload)
            # 确认无残留 .tmp 临时文件
            leftovers = list(target.parent.glob("*.tmp"))
            self.assertEqual(leftovers, [])
            digest1 = file_sha256(target)
            self.assertEqual(len(digest1), 64)
            # 原子覆盖同一文件
            payload["project_id"] = "20261129-demo-v2"
            atomic_write_json(target, payload)
            self.assertEqual(read_json(target)["project_id"], "20261129-demo-v2")
            self.assertNotEqual(file_sha256(target), digest1)

    def test_canonical_hashing_and_stage_fingerprint(self) -> None:
        a = {"b": 2, "a": 1, "nested": {"y": [1, 2], "x": "中"}}
        b = {"a": 1, "nested": {"x": "中", "y": [1, 2]}, "b": 2}
        self.assertEqual(canonical_json_bytes(a), canonical_json_bytes(b))
        self.assertEqual(canonical_sha256(a), canonical_sha256(b))

        # 易变时间戳变化不应触发 DAG 阶段指纹失效
        fp1 = compute_stage_fingerprint(
            {"video_sha": "aaa", "meta": {"created_at": "2026-01-01T00:00:00Z", "val": 10}},
            stage_name="visual_ass",
            algo_version="1.0.0",
        )
        fp2 = compute_stage_fingerprint(
            {"video_sha": "aaa", "meta": {"created_at": "2026-12-31T23:59:59Z", "updated_at": "now", "val": 10}},
            stage_name="visual_ass",
            algo_version="1.0.0",
        )
        self.assertEqual(fp1, fp2)

        # 算法版本或核心参数变动必导致指纹失效
        fp3 = compute_stage_fingerprint(
            {"video_sha": "aaa", "meta": {"val": 10}},
            stage_name="visual_ass",
            algo_version="1.0.1",
        )
        self.assertNotEqual(fp1, fp3)

    def test_design_doc_json_examples_pass_validate_contract(self) -> None:
        """从 docs/design/ 提取全部 8 类规范 JSON 示例，验证与 validate_contract 100% 同步。"""

        import json
        import re

        design_dir = Path(__file__).resolve().parents[1] / "docs" / "design"
        doc_files = [
            design_dir / "01-contracts-and-platform.md",
            design_dir / "04-polish-orchestrator-camera-qa-nle.md",
            design_dir / "06-ui-ux-overhaul.md",
        ]
        found_schemas: set[str] = set()
        block_re = re.compile(r"```json\s*\n(.*?)\n```", re.DOTALL)
        for doc in doc_files:
            text = doc.read_text(encoding="utf-8")
            for match in block_re.finditer(text):
                raw = match.group(1)
                try:
                    parsed = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(parsed, dict):
                    continue
                sv = parsed.get("schema_version")
                if sv in ALL_SCHEMAS:
                    found_schemas.add(sv)
                    errs = validate_contract(parsed, sv)
                    self.assertEqual(errs, [], msg=f"{doc.name} 中的 {sv} 示例校验失败: {errs}")

        self.assertEqual(found_schemas, ALL_SCHEMAS)


if __name__ == "__main__":
    unittest.main()
