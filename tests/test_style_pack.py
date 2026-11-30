from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from cutpoint_lab.brand_profile import default_brand_profile
from cutpoint_lab.style_pack import (
    SCENE_FORMATS,
    STYLE_PACK_SCHEMA,
    StylePackNotFoundError,
    StylePackValidationError,
    discover_style_packs,
    last_discovery_diagnostics,
    load_style_pack,
    resolve_effective_plan,
    validate_style_pack,
)
from cutpoint_lab.style_packs_builtin import BUILTIN_STYLE_PACK_IDS


def _write_pack(root: Path, pack_id: str, payload: dict[str, Any]) -> Path:
    dest = root / pack_id / "style_pack.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return dest


def _minimal_valid_pack(pack_id: str = "custom-clean-v1") -> dict[str, Any]:
    return {
        "schema": STYLE_PACK_SCHEMA,
        "pack_id": pack_id,
        "name": "自定义极简口播",
        "version": "1.0.0",
        "compatible_scenes": ["solo-talking-head"],
        "defaults": {
            "visual": {
                "scrim_enabled": False,
                "progress_bar_enabled": False,
                "title_appear_section": "body",
            },
            "camera": {
                "jump_cut_zoom": False,
                "zoom_scale": 1.0,
            },
            "audio": {
                "gain_mode": "static",
                "bgm_mode": "single",
                "dry_windows_enabled": False,
                "overlay_sfx_enabled": False,
                "transition_whoosh_scope": "none",
                "target_lufs": -15.0,
                "true_peak_dbtp": -1.0,
                "outro_fade_sec": 1.2,
            },
        },
    }


class TestBuiltinStylePacks(unittest.TestCase):
    """校验 3 套内置种子风格包的完整性、参数准确性与零隐私红线。"""

    def test_builtin_three_seed_packs_load_and_validate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            packs = discover_style_packs(user_packs_dir=Path(tmp))
            self.assertEqual(set(packs.keys()), set(BUILTIN_STYLE_PACK_IDS))
            self.assertEqual(last_discovery_diagnostics(), [])

            for pid in BUILTIN_STYLE_PACK_IDS:
                pack = load_style_pack(pid, user_packs_dir=Path(tmp))
                self.assertEqual(validate_style_pack(pack), [])
                self.assertEqual(pack["schema"], STYLE_PACK_SCHEMA)
                self.assertEqual(pack["pack_id"], pid)
                # 严禁任何个人路径或敏感字样混入内置种子包
                raw_text = json.dumps(pack, ensure_ascii=False)
                self.assertNotIn("/Users/", raw_text)
                self.assertNotIn("sk-", raw_text)
                self.assertNotIn("extends", raw_text)

    def test_dense_knowledge_v2_parameters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pack = load_style_pack("dense-knowledge-v2", user_packs_dir=Path(tmp))
            d = pack["defaults"]
            self.assertTrue(d["visual"]["scrim_enabled"])
            self.assertTrue(d["visual"]["progress_bar_enabled"])
            self.assertEqual(d["visual"]["title_appear_section"], "opening")
            self.assertEqual(
                d["visual"]["safe_area_9_16"],
                {"x_min": 0.05, "x_max": 0.85, "y_min": 0.08, "y_max": 0.78},
            )
            self.assertTrue(d["camera"]["jump_cut_zoom"])
            self.assertAlmostEqual(d["camera"]["zoom_scale"], 1.12)
            self.assertEqual(d["audio"]["gain_mode"], "sidechain")
            self.assertEqual(d["audio"]["bgm_mode"], "single")
            self.assertFalse(d["audio"]["dry_windows_enabled"])
            self.assertTrue(d["audio"]["overlay_sfx_enabled"])
            self.assertEqual(d["audio"]["transition_whoosh_scope"], "all")
            self.assertAlmostEqual(d["audio"]["target_lufs"], -16.0)
            self.assertAlmostEqual(d["audio"]["true_peak_dbtp"], -1.0)
            self.assertAlmostEqual(d["audio"]["outro_fade_sec"], 1.2)

    def test_ceibs_cinema_restraint_parameters_and_sections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pack = load_style_pack("ceibs-cinema-restraint", user_packs_dir=Path(tmp))
            d = pack["defaults"]
            self.assertFalse(d["visual"]["scrim_enabled"])
            self.assertFalse(d["visual"]["progress_bar_enabled"])
            self.assertEqual(d["visual"]["title_appear_section"], "body")
            self.assertFalse(d["camera"]["jump_cut_zoom"])
            self.assertAlmostEqual(d["camera"]["zoom_scale"], 1.0)
            self.assertTrue(d["camera"]["respect_picture_locked"])
            self.assertEqual(d["audio"]["gain_mode"], "macro_swell")
            self.assertEqual(d["audio"]["bgm_mode"], "segmented")
            self.assertTrue(d["audio"]["dry_windows_enabled"])
            self.assertFalse(d["audio"]["overlay_sfx_enabled"])
            self.assertEqual(d["audio"]["transition_whoosh_scope"], "opening_only")
            self.assertAlmostEqual(d["audio"]["target_lufs"], -14.0)
            self.assertAlmostEqual(d["audio"]["true_peak_dbtp"], -1.0)
            self.assertAlmostEqual(d["audio"]["outro_fade_sec"], 1.2)
            self.assertAlmostEqual(d["broll"]["broll_letterbox_y_bottom"], 0.600)

            overrides = pack["section_overrides"]
            self.assertEqual(set(overrides.keys()), {"opening", "body"})
            self.assertFalse(overrides["opening"]["visual"]["title_visible"])
            self.assertTrue(overrides["opening"]["visual"]["short_blur_transition"])
            self.assertTrue(overrides["opening"]["audio"]["transition_whoosh_enabled"])
            self.assertEqual(overrides["body"]["pacing"]["transition"], "hard_cut")
            self.assertFalse(overrides["body"]["audio"]["overlay_sfx_enabled"])
            self.assertFalse(overrides["body"]["audio"]["transition_whoosh_enabled"])

    def test_supplier_talking_head_v1_parameters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pack = load_style_pack("supplier-talking-head-v1", user_packs_dir=Path(tmp))
            d = pack["defaults"]
            self.assertFalse(d["visual"]["scrim_enabled"])
            self.assertFalse(d["visual"]["progress_bar_enabled"])
            self.assertEqual(d["visual"]["title_appear_section"], "opening")
            self.assertEqual(d["visual"]["subtitle_backdrop"], "soft_plate")
            self.assertEqual(
                d["visual"]["safe_area_9_16"],
                {"x_min": 0.05, "x_max": 0.85, "y_min": 0.08, "y_max": 0.78},
            )
            self.assertTrue(d["camera"]["jump_cut_zoom"])
            self.assertAlmostEqual(d["camera"]["zoom_scale"], 1.08)
            self.assertEqual(d["audio"]["gain_mode"], "static")
            self.assertEqual(d["audio"]["bgm_mode"], "segmented")
            self.assertTrue(d["audio"]["dry_windows_enabled"])
            self.assertFalse(d["audio"]["overlay_sfx_enabled"])
            self.assertEqual(d["audio"]["transition_whoosh_scope"], "opening_only")
            self.assertAlmostEqual(d["audio"]["target_lufs"], -14.5)
            self.assertAlmostEqual(d["audio"]["true_peak_dbtp"], -1.0)
            self.assertAlmostEqual(d["audio"]["outro_fade_sec"], 1.2)


class TestDiscoveryAndValidation(unittest.TestCase):
    """校验热插拔用户目录覆盖、非法包隔离诊断与红线拦截。"""

    def test_user_dir_adds_new_pack_and_overrides_builtin_by_same_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            user_dir = Path(tmp)
            # 1. 新增用户自定义包
            custom = _minimal_valid_pack("custom-minimal-v1")
            _write_pack(user_dir, "custom-minimal-v1", custom)

            # 2. 同 ID 覆盖内置 dense-knowledge-v2
            override = _minimal_valid_pack("dense-knowledge-v2")
            override["name"] = "用户覆写版高密口播"
            override["defaults"]["audio"]["target_lufs"] = -14.0
            _write_pack(user_dir, "dense-knowledge-v2", override)

            packs = discover_style_packs(user_packs_dir=user_dir)
            self.assertIn("custom-minimal-v1", packs)
            self.assertEqual(packs["dense-knowledge-v2"]["name"], "用户覆写版高密口播")
            self.assertAlmostEqual(packs["dense-knowledge-v2"]["defaults"]["audio"]["target_lufs"], -14.0)

            loaded = load_style_pack("dense-knowledge-v2", user_packs_dir=user_dir)
            self.assertEqual(loaded["name"], "用户覆写版高密口播")

    def test_discover_skips_invalid_packs_and_records_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            user_dir = Path(tmp)
            # 损坏 JSON
            broken_path = user_dir / "broken-json" / "style_pack.json"
            broken_path.parent.mkdir(parents=True, exist_ok=True)
            broken_path.write_text("{not-valid-json", encoding="utf-8")

            # 含 extends 继承链
            bad_inherit = _minimal_valid_pack("bad-inherit")
            bad_inherit["extends"] = "dense-knowledge-v2"
            _write_pack(user_dir, "bad-inherit", bad_inherit)

            # 含密钥
            bad_secret = _minimal_valid_pack("bad-secret")
            bad_secret["api_key"] = "sk-live-1234567890"
            _write_pack(user_dir, "bad-secret", bad_secret)

            diags: list[dict[str, Any]] = []
            packs = discover_style_packs(user_packs_dir=user_dir, diagnostics=diags)

            # 内置 3 包仍完好，非法包全部被安全跳过
            for pid in BUILTIN_STYLE_PACK_IDS:
                self.assertIn(pid, packs)
            self.assertNotIn("broken-json", packs)
            self.assertNotIn("bad-inherit", packs)
            self.assertNotIn("bad-secret", packs)
            self.assertEqual(len(diags), 3)

    def test_load_rejects_extends_secrets_and_approval_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            user_dir = Path(tmp)

            # 拒绝 extends
            p_ext = _minimal_valid_pack("reject-extends")
            p_ext["extends"] = "dense-knowledge-v2"
            _write_pack(user_dir, "reject-extends", p_ext)
            with self.assertRaises(StylePackValidationError) as ctx:
                load_style_pack("reject-extends", user_packs_dir=user_dir)
            self.assertTrue(any("extends" in e for e in ctx.exception.errors))

            # 拒绝密钥值（即使键名无害）
            p_sec = _minimal_valid_pack("reject-secret-val")
            p_sec["description"] = "leaked token sk-abcdef1234567890"
            _write_pack(user_dir, "reject-secret-val", p_sec)
            with self.assertRaises(StylePackValidationError):
                load_style_pack("reject-secret-val", user_packs_dir=user_dir)

            # 拒绝审批态字段
            p_app = _minimal_valid_pack("reject-approval")
            p_app["approved_bgm"] = "track.mp3"
            _write_pack(user_dir, "reject-approval", p_app)
            with self.assertRaises(StylePackValidationError):
                load_style_pack("reject-approval", user_packs_dir=user_dir)

            # 拒绝非法 section_overrides 层级
            p_sec_bad = _minimal_valid_pack("reject-bad-section")
            p_sec_bad["section_overrides"] = {"outro": {"visual": {"title_visible": False}}}
            _write_pack(user_dir, "reject-bad-section", p_sec_bad)
            with self.assertRaises(StylePackValidationError):
                load_style_pack("reject-bad-section", user_packs_dir=user_dir)

            # 不存在的 pack_id
            with self.assertRaises(StylePackNotFoundError):
                load_style_pack("non-existent-pack", user_packs_dir=user_dir)

    def test_p1_01_blocks_path_traversal_pack_id_and_symlink_escape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            user_dir = root / "user_packs"
            user_dir.mkdir(parents=True, exist_ok=True)
            outside_dir = root / "outside"
            outside_dir.mkdir(parents=True, exist_ok=True)

            # 外部合法风格包（不得被符号链接逃逸加载）
            external_pack = _minimal_valid_pack("escaped-pack")
            external_file = outside_dir / "style_pack.json"
            external_file.write_text(json.dumps(external_pack, ensure_ascii=False), encoding="utf-8")

            # 1. 目录符号链接逃逸
            (user_dir / "escaped-pack").symlink_to(outside_dir)
            # 2. 扁平文件符号链接逃逸
            (user_dir / "flat-escape.json").symlink_to(external_file)

            diags: list[dict[str, Any]] = []
            packs = discover_style_packs(user_packs_dir=user_dir, diagnostics=diags)
            self.assertNotIn("escaped-pack", packs)
            self.assertGreaterEqual(len(diags), 2)
            self.assertTrue(any("越出" in d.get("reason", "") for d in diags))

            with self.assertRaises(StylePackValidationError):
                load_style_pack("escaped-pack", user_packs_dir=user_dir)

            # 3. 含路径分隔符或 .. 的 pack_id 必须在触碰文件系统前直接拒绝
            for bad_id in ("../outside", "a/b", "..", "upper_Case"):
                with self.assertRaises(StylePackValidationError):
                    load_style_pack(bad_id, user_packs_dir=user_dir)

    def test_p1_07_rejects_non_finite_numbers_in_style_pack(self) -> None:
        for bad_val in (float("nan"), float("inf"), float("-inf")):
            pack = _minimal_valid_pack("nan-test-v1")
            pack["defaults"]["audio"]["true_peak_dbtp"] = bad_val
            pack["defaults"]["audio"]["outro_fade_sec"] = bad_val
            pack["defaults"]["camera"]["zoom_scale"] = bad_val
            errs = validate_style_pack(pack)
            self.assertTrue(any("true_peak_dbtp" in e for e in errs))
            self.assertTrue(any("outro_fade_sec" in e for e in errs))
            self.assertTrue(any("zoom_scale" in e for e in errs))

    def test_p1_17_pyproject_declares_builtin_style_pack_package_data(self) -> None:
        import tomllib

        pyproject_path = Path(__file__).resolve().parents[1] / "pyproject.toml"
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
        pkg_data = (data.get("tool") or {}).get("setuptools", {}).get("package-data") or {}
        self.assertIn("cutpoint_lab.style_packs_builtin", pkg_data)
        self.assertIn("*.json", pkg_data["cutpoint_lab.style_packs_builtin"])


class TestResolveEffectivePlan(unittest.TestCase):
    """校验单一确定性配置解析器、三维正交解耦、硬护栏与 SHA-256 指纹。"""

    def test_all_five_scene_formats_registered(self) -> None:
        self.assertEqual(
            set(SCENE_FORMATS.keys()),
            {
                "solo-talking-head",
                "multi-person-interview",
                "keynote-clip",
                "product-demo",
                "story-vlog",
            },
        )

    def test_same_scene_three_styles_produce_distinct_effective_plans(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p_dense = resolve_effective_plan(
                scene="solo-talking-head",
                pack_id="dense-knowledge-v2",
                user_packs_dir=Path(tmp),
            )
            p_cinema = resolve_effective_plan(
                scene="solo-talking-head",
                pack_id="ceibs-cinema-restraint",
                user_packs_dir=Path(tmp),
            )
            p_supplier = resolve_effective_plan(
                scene="solo-talking-head",
                pack_id="supplier-talking-head-v1",
                user_packs_dir=Path(tmp),
            )

            # 三套风格核心视觉/镜头/音频清晰分化
            self.assertTrue(p_dense["visual"]["scrim_enabled"])
            self.assertFalse(p_cinema["visual"]["scrim_enabled"])
            self.assertFalse(p_supplier["visual"]["scrim_enabled"])
            self.assertEqual(p_supplier["visual"]["subtitle_backdrop"], "soft_plate")

            self.assertAlmostEqual(p_dense["camera"]["zoom_scale"], 1.12)
            self.assertAlmostEqual(p_cinema["camera"]["zoom_scale"], 1.0)
            self.assertAlmostEqual(p_supplier["camera"]["zoom_scale"], 1.08)

            self.assertEqual(p_dense["audio"]["gain_mode"], "sidechain")
            self.assertEqual(p_cinema["audio"]["gain_mode"], "macro_swell")
            self.assertEqual(p_supplier["audio"]["gain_mode"], "static")

            # cinema 段落覆盖生效：opening 无顶标且短模糊，body 有顶标且硬切
            self.assertFalse(p_cinema["sections"]["opening"]["visual"]["title_visible"])
            self.assertTrue(p_cinema["sections"]["body"]["visual"]["title_visible"])
            self.assertEqual(p_cinema["sections"]["opening"]["pacing"]["transition"], "short_blur")
            self.assertEqual(p_cinema["sections"]["body"]["pacing"]["transition"], "hard_cut")

            # 三个 plan_sha256 互不相同
            hashes = {p_dense["plan_sha256"], p_cinema["plan_sha256"], p_supplier["plan_sha256"]}
            self.assertEqual(len(hashes), 3)

    def test_picture_locked_forces_zero_zoom_even_with_dense_pack_and_tweaks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plan = resolve_effective_plan(
                scene="multi-person-interview",
                pack_id="dense-knowledge-v2",
                tweaks={"camera": {"jump_cut_zoom": True, "zoom_scale": 1.15}},
                picture_locked=True,
                user_packs_dir=Path(tmp),
            )
            self.assertTrue(plan["picture_locked"])
            self.assertIn("picture_locked_zero_zoom", plan["guardrails_applied"])
            self.assertFalse(plan["camera"]["jump_cut_zoom"])
            self.assertAlmostEqual(plan["camera"]["zoom_scale"], 1.0)
            self.assertFalse(plan["camera"]["face_crop_enabled"])
            for sec_name in ("opening", "body"):
                self.assertFalse(plan["sections"][sec_name]["camera"]["jump_cut_zoom"])
                self.assertAlmostEqual(plan["sections"][sec_name]["camera"]["zoom_scale"], 1.0)

    def test_product_demo_hard_guardrails_block_face_crop_and_center_mask(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plan = resolve_effective_plan(
                scene="product-demo",
                pack_id="dense-knowledge-v2",
                tweaks={
                    "camera": {"face_crop_enabled": True, "face_tracking_enabled": True},
                    "text": {"scrim_enabled": True, "center_mask_enabled": True},
                },
                user_packs_dir=Path(tmp),
            )
            self.assertIn("product_demo_disable_face_crop", plan["guardrails_applied"])
            self.assertIn("product_demo_disable_center_mask", plan["guardrails_applied"])
            self.assertFalse(plan["camera"]["face_crop_enabled"])
            self.assertFalse(plan["camera"]["face_tracking_enabled"])
            self.assertFalse(plan["visual"]["center_mask_enabled"])
            self.assertFalse(plan["visual"]["scrim_enabled"])
            for sec_name in ("opening", "body"):
                self.assertFalse(plan["sections"][sec_name]["camera"]["face_crop_enabled"])
                self.assertFalse(plan["sections"][sec_name]["visual"]["center_mask_enabled"])
                self.assertFalse(plan["sections"][sec_name]["visual"]["scrim_enabled"])

    def test_five_group_human_tweaks_override_style_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plan = resolve_effective_plan(
                scene="solo-talking-head",
                pack_id="dense-knowledge-v2",
                tweaks={
                    "camera": {"motion": "static"},
                    "text": {"density": "minimal"},
                    "audio": {"style": "restraint"},
                    "broll": {"density": "sparse", "placement": "letterbox_blur"},
                    "pacing": {"pause_retention": "reflective"},
                },
                user_packs_dir=Path(tmp),
            )
            self.assertFalse(plan["camera"]["jump_cut_zoom"])
            self.assertAlmostEqual(plan["camera"]["zoom_scale"], 1.0)
            self.assertFalse(plan["visual"]["scrim_enabled"])
            self.assertEqual(plan["visual"]["title_appear_section"], "never")
            self.assertFalse(plan["sections"]["opening"]["visual"]["title_visible"])
            self.assertFalse(plan["sections"]["body"]["visual"]["title_visible"])
            self.assertEqual(plan["audio"]["gain_mode"], "macro_swell")
            self.assertEqual(plan["broll"]["density"], "sparse")
            self.assertEqual(plan["pacing"]["pause_retention"], "reflective")

    def test_legacy_brand_profile_compatibility_preserves_three_axis_separation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            legacy_brand = default_brand_profile("sample-brand")
            legacy_brand["display_name"] = "示例频道"
            legacy_brand["identity"]["channel_name"] = "示例频道"
            legacy_brand["palette"]["primary"] = "#123456"
            # 旧版 brand_profile 混装了 camera / audio_defaults / subtitle_style
            legacy_brand["camera"]["jump_cut_zoom"] = True
            legacy_brand["camera"]["jump_cut_scale"] = 1.25
            legacy_brand["audio_defaults"]["target_lufs"] = -18.0
            snapshot = copy.deepcopy(legacy_brand)

            plan = resolve_effective_plan(
                scene="multi-person-interview",
                pack_id="ceibs-cinema-restraint",
                brand_profile=legacy_brand,
                user_packs_dir=Path(tmp),
            )
            # 纯函数不修改调用方传入的 brand_profile
            self.assertEqual(legacy_brand, snapshot)
            # 品牌身份轴完整映射
            self.assertEqual(plan["brand"]["brand_id"], "sample-brand")
            self.assertEqual(plan["brand"]["palette"]["primary"], "#123456")
            self.assertIn("camera", plan["brand"]["legacy_compat_fields_ignored"])
            self.assertIn("audio_defaults", plan["brand"]["legacy_compat_fields_ignored"])
            # 旧版混装的风格字段不会覆盖所选 Style Pack
            self.assertFalse(plan["camera"]["jump_cut_zoom"])
            self.assertAlmostEqual(plan["camera"]["zoom_scale"], 1.0)
            self.assertAlmostEqual(plan["audio"]["target_lufs"], -14.0)

    def test_plan_sha256_determinism(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            b1 = default_brand_profile("demo")
            b1["updated_at"] = "2026-11-30T10:00:00+08:00"
            b2 = copy.deepcopy(b1)
            b2["updated_at"] = "2026-11-30T12:34:56+08:00"

            plan1 = resolve_effective_plan(
                scene="solo-talking-head",
                pack_id="supplier-talking-head-v1",
                brand_profile=b1,
                user_packs_dir=Path(tmp),
            )
            plan2 = resolve_effective_plan(
                scene="solo-talking-head",
                pack_id="supplier-talking-head-v1",
                brand_profile=b2,
                user_packs_dir=Path(tmp),
            )
            self.assertEqual(plan1["plan_sha256"], plan2["plan_sha256"])
            self.assertEqual(len(plan1["plan_sha256"]), 64)

            plan3 = resolve_effective_plan(
                scene="solo-talking-head",
                pack_id="supplier-talking-head-v1",
                brand_profile=b1,
                tweaks={"audio": {"target_lufs": -15.0}},
                user_packs_dir=Path(tmp),
            )
            self.assertNotEqual(plan1["plan_sha256"], plan3["plan_sha256"])


if __name__ == "__main__":
    unittest.main()
