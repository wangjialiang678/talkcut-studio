from __future__ import annotations

import copy
import unittest

from cutpoint_lab.contracts import (
    ALL_SCHEMAS,
    EXTENDED_SCHEMAS,
    MULTICAM_SCHEMAS,
    SCHEMA_ALIASES,
    SCHEMA_ANALYSIS_REPORT,
    SCHEMA_SFX_PLAN,
    SCHEMA_SFX_PLAN_V2,
    SCHEMA_STYLE_PACK,
    V3_SCHEMAS,
    normalize_schema_version,
    upgrade_sfx_plan_v1_to_v2,
    validate_contract,
)


def _sample_style_pack() -> dict:
    return {
        "schema": SCHEMA_STYLE_PACK,
        "pack_id": "dense-knowledge-v2",
        "name": "硬核口播默认 v2",
        "version": "2.0.0",
        "compatible_scenes": ["solo-talking-head", "keynote-clip"],
        "defaults": {
            "visual": {
                "scrim_enabled": True,
                "progress_bar_enabled": True,
                "title_appear_section": "body",
                "highlight_keywords": True,
            },
            "camera": {
                "jump_cut_zoom": 1.08,
            },
            "audio": {
                "gain_mode": "sidechain",
                "bgm_mode": "single",
                "transition_whoosh_scope": "opening_only",
            },
            "pacing": {
                "pause_retention": "tight",
            },
            "broll": {
                "density": "balanced",
                "placement": "letterbox_blur",
            },
        },
        "section_overrides": {
            "opening": {
                "visual": {"title_appear_section": "opening"},
                "audio": {"transition_whoosh_scope": "all"},
            },
            "body": {
                "audio": {"gain_mode": "static", "transition_whoosh_scope": "none"},
                "broll": {"density": "sparse", "placement": "overlay"},
            },
        },
    }


def _sample_analysis_report() -> dict:
    return {
        "schema": SCHEMA_ANALYSIS_REPORT,
        "source_info": {
            "title": "标杆口播拆片样本",
            "duration_ms": 180000,
            "resolution": [1080, 1920],
        },
        "observations": [
            {"time_ms": 0, "fact": "开场 3 秒无顶黑压暗，直接出人物近景"},
        ],
        "interpretations": [
            {"topic": "pacing", "inference": "前 15 秒高密度切镜以建立信息钩子"},
        ],
        "transfer_rules": [
            {"target": "defaults.visual.scrim_enabled", "value": False},
        ],
        "coverage": {
            "analyzed_segments": 12,
            "confidence": 0.92,
        },
    }


def _sample_sfx_plan_v2() -> dict:
    return {
        "schema": SCHEMA_SFX_PLAN_V2,
        "project_id": "proj-v3",
        "cut_name": "default",
        "gain_mode": "macro_swell",
        "bgm_segments": [
            {
                "segment_id": "bgm_01",
                "start_ms": 0,
                "end_ms": 30000,
                "track_path": "assets/bgm_intro.mp3",
                "fade_in_ms": 600,
                "fade_out_ms": 1000,
            },
            {
                "segment_id": "bgm_02",
                "start_ms": 30000,
                "end_ms": None,
                "track_path": "assets/bgm_body.mp3",
                "fade_in_ms": 800,
                "fade_out_ms": 1200,
            },
        ],
        "dry_windows": [
            {"start_ms": 12000, "end_ms": 18500, "fade_ms": 300},
        ],
        "events": [
            {"sfx_id": "sfx_01", "play_at_ms": 2400, "trigger_source": "overlay_event"},
        ],
        "target_lufs": -16.0,
        "true_peak_dbtp": -1.0,
        "outro_fade_sec": 1.2,
    }


def _sample_sfx_plan_v1(*, sidechain: bool = True, track_path: str | None = "assets/bgm.mp3") -> dict:
    return {
        "schema_version": SCHEMA_SFX_PLAN,
        "project_id": "proj-v1",
        "cut_name": "default",
        "enabled": True,
        "master_limits": {"target_lufs": -16.0, "max_true_peak_dbtp": -3.0},
        "bgm": {
            "enabled": track_path is not None,
            "track_path": track_path,
            "offset_ms": 500,
            "loop": True,
            "target_lufs": -30.0,
            "base_volume_db": -18.5,
            "fade_in_ms": 500,
            "fade_out_ms": 1400,
            "sidechain": sidechain,
        },
        "events": [
            {"sfx_id": "sfx_01", "play_at_ms": 4760, "trigger_source": "overlay_event"},
            {"sfx_id": "sfx_02", "play_at_ms": 12000, "trigger_source": "chapter_start"},
        ],
    }


class ContractsV3SchemaRegistryTests(unittest.TestCase):
    def test_backward_compatibility_and_registry_sets(self) -> None:
        # 既有 8 项核心契约与 2 项多机位契约保持不变
        self.assertEqual(len(ALL_SCHEMAS), 8)
        self.assertEqual(len(MULTICAM_SCHEMAS), 2)
        self.assertEqual(
            V3_SCHEMAS,
            frozenset({SCHEMA_STYLE_PACK, SCHEMA_ANALYSIS_REPORT, SCHEMA_SFX_PLAN_V2}),
        )
        self.assertEqual(EXTENDED_SCHEMAS, ALL_SCHEMAS | MULTICAM_SCHEMAS | V3_SCHEMAS)
        self.assertIn(SCHEMA_SFX_PLAN, ALL_SCHEMAS)
        self.assertIn(SCHEMA_SFX_PLAN_V2, EXTENDED_SCHEMAS)
        self.assertNotIn(SCHEMA_SFX_PLAN_V2, ALL_SCHEMAS)

    def test_v3_aliases_normalization(self) -> None:
        expected_aliases = {
            "style_pack/v1": SCHEMA_STYLE_PACK,
            "talkcut-style-pack/v1": SCHEMA_STYLE_PACK,
            "style_preset/v1": SCHEMA_STYLE_PACK,
            "analysis_report/v1": SCHEMA_ANALYSIS_REPORT,
            "talkcut-analysis-report/v1": SCHEMA_ANALYSIS_REPORT,
            "sfx_plan/v2": SCHEMA_SFX_PLAN_V2,
            "talkcut-sfx-plan/v2": SCHEMA_SFX_PLAN_V2,
        }
        for alias, canonical in expected_aliases.items():
            with self.subTest(alias=alias):
                self.assertIn(alias, SCHEMA_ALIASES)
                self.assertEqual(normalize_schema_version(alias), canonical)

        # 通过别名键传入 validate_contract 也能自动归一化校验
        pack = _sample_style_pack()
        pack["schema"] = "style_preset/v1"
        self.assertEqual(validate_contract(pack, SCHEMA_STYLE_PACK), [])

        report = _sample_analysis_report()
        report["schema"] = "talkcut-analysis-report/v1"
        self.assertEqual(validate_contract(report, SCHEMA_ANALYSIS_REPORT), [])

        sfx_v2 = _sample_sfx_plan_v2()
        sfx_v2["schema"] = "sfx_plan/v2"
        self.assertEqual(validate_contract(sfx_v2, SCHEMA_SFX_PLAN_V2), [])


class StylePackContractTests(unittest.TestCase):
    def test_valid_style_pack_passes(self) -> None:
        self.assertEqual(validate_contract(_sample_style_pack(), SCHEMA_STYLE_PACK), [])

        # 仅提供单一有效段且无 section_overrides 也应通过
        minimal = {
            "schema_version": SCHEMA_STYLE_PACK,
            "pack_id": "ceibs-cinema-restraint",
            "name": "克制电影感访谈",
            "version": "1.0.0",
            "compatible_scenes": ["multi-person-interview"],
            "defaults": {"audio": {"gain_mode": "static", "bgm_mode": "none"}},
        }
        self.assertEqual(validate_contract(minimal, SCHEMA_STYLE_PACK), [])

    def test_rejects_invalid_pack_id_and_missing_sections(self) -> None:
        bad = _sample_style_pack()
        bad["pack_id"] = "Bad Pack/ID"
        bad["compatible_scenes"] = []
        bad["defaults"] = {}
        errs = validate_contract(bad, SCHEMA_STYLE_PACK)
        self.assertTrue(any("pack_id" in e for e in errs))
        self.assertTrue(any("compatible_scenes" in e for e in errs))
        self.assertTrue(any("defaults" in e for e in errs))

    def test_rejects_invalid_enums_in_defaults_and_overrides(self) -> None:
        bad = _sample_style_pack()
        bad["defaults"]["visual"]["title_appear_section"] = "outro"
        bad["defaults"]["audio"]["gain_mode"] = "auto_magic"
        bad["defaults"]["audio"]["bgm_mode"] = "looping"
        bad["defaults"]["audio"]["transition_whoosh_scope"] = "every_cut"
        bad["defaults"]["pacing"]["pause_retention"] = "ultra"
        bad["defaults"]["broll"]["density"] = "extreme"
        bad["defaults"]["broll"]["placement"] = "floating_card"
        bad["section_overrides"]["opening"]["audio"]["gain_mode"] = "bad_mode"

        errs = validate_contract(bad, SCHEMA_STYLE_PACK)
        for field in (
            "defaults.visual.title_appear_section",
            "defaults.audio.gain_mode",
            "defaults.audio.bgm_mode",
            "defaults.audio.transition_whoosh_scope",
            "defaults.pacing.pause_retention",
            "defaults.broll.density",
            "defaults.broll.placement",
            "section_overrides.opening.audio.gain_mode",
        ):
            self.assertTrue(any(field in e for e in errs), msg=f"未捕获非法枚举 {field}: {errs}")

    def test_rejects_extends_and_illegal_override_keys(self) -> None:
        # 顶层 extends
        p1 = _sample_style_pack()
        p1["extends"] = "dense-knowledge-v1"
        errs1 = validate_contract(p1, SCHEMA_STYLE_PACK)
        self.assertTrue(any("extends" in e for e in errs1))

        # section_overrides 非法键（含 closing 与 extends）
        p2 = _sample_style_pack()
        p2["section_overrides"]["closing"] = {"audio": {"gain_mode": "static"}}
        p2["section_overrides"]["extends"] = "other-pack"
        errs2 = validate_contract(p2, SCHEMA_STYLE_PACK)
        self.assertTrue(any("section_overrides.closing" in e for e in errs2))
        self.assertTrue(any("section_overrides.extends" in e for e in errs2))

    def test_rejects_approval_state_keys(self) -> None:
        for forbidden_key, val in (
            ("approved_bgm", "bgm_01.mp3"),
            ("confirmed_sha256", "deadbeef"),
            ("copy_confirmed", True),
        ):
            with self.subTest(key=forbidden_key):
                pack = _sample_style_pack()
                pack["defaults"]["audio"][forbidden_key] = val
                errs = validate_contract(pack, SCHEMA_STYLE_PACK)
                self.assertTrue(
                    any("审批态" in e and forbidden_key in e for e in errs),
                    msg=f"未拦截审批态键 {forbidden_key}: {errs}",
                )

    def test_rejects_secret_keys_and_values_without_echoing_secret(self) -> None:
        # 敏感键名
        for key in ("api_key", "secret", "access_token", "token"):
            with self.subTest(key=key):
                pack = _sample_style_pack()
                pack["defaults"]["audio"][key] = "placeholder"
                errs = validate_contract(pack, SCHEMA_STYLE_PACK)
                self.assertTrue(any("密钥" in e or "凭据" in e for e in errs), msg=f"未拦截敏感键 {key}: {errs}")

        # 敏感值特征（不得回显明文）
        secret_val = "sk" + "-test9876543210abcdef"
        pack = _sample_style_pack()
        pack["name"] = f"风格 {secret_val}"
        errs = validate_contract(pack, SCHEMA_STYLE_PACK)
        self.assertTrue(any("sk_prefix" in e for e in errs))
        self.assertFalse(any(secret_val in e for e in errs), msg="错误信息不得回显密钥明文")


class AnalysisReportContractTests(unittest.TestCase):
    def test_valid_analysis_report_passes(self) -> None:
        self.assertEqual(validate_contract(_sample_analysis_report(), SCHEMA_ANALYSIS_REPORT), [])

    def test_rejects_empty_dicts_or_missing_lists(self) -> None:
        bad = {
            "schema": SCHEMA_ANALYSIS_REPORT,
            "source_info": {},
            "observations": "not-a-list",
            "interpretations": [],
            "coverage": {},
        }
        errs = validate_contract(bad, SCHEMA_ANALYSIS_REPORT)
        self.assertTrue(any("source_info" in e for e in errs))
        self.assertTrue(any("observations" in e for e in errs))
        self.assertTrue(any("transfer_rules" in e for e in errs))
        self.assertTrue(any("coverage" in e for e in errs))


class SfxPlanV2ContractAndUpgradeTests(unittest.TestCase):
    def test_valid_sfx_plan_v2_passes(self) -> None:
        self.assertEqual(validate_contract(_sample_sfx_plan_v2(), SCHEMA_SFX_PLAN_V2), [])

        # 边界值：true_peak_dbtp == -0.5, target_lufs == -24.0, outro_fade_sec == 0.0
        edge = _sample_sfx_plan_v2()
        edge["true_peak_dbtp"] = -0.5
        edge["target_lufs"] = -24.0
        edge["outro_fade_sec"] = 0.0
        self.assertEqual(validate_contract(edge, SCHEMA_SFX_PLAN_V2), [])

    def test_rejects_true_peak_above_limit_and_out_of_range_optionals(self) -> None:
        bad = _sample_sfx_plan_v2()
        bad["true_peak_dbtp"] = -0.4
        bad["target_lufs"] = -8.5
        bad["outro_fade_sec"] = -0.1
        errs = validate_contract(bad, SCHEMA_SFX_PLAN_V2)
        self.assertTrue(any("true_peak_dbtp" in e for e in errs))
        self.assertTrue(any("target_lufs" in e for e in errs))
        self.assertTrue(any("outro_fade_sec" in e for e in errs))

    def test_rejects_inverted_dry_windows_and_bad_bgm_segments(self) -> None:
        bad = _sample_sfx_plan_v2()
        bad["dry_windows"] = [
            {"start_ms": 5000, "end_ms": 5000, "fade_ms": 200},
            {"start_ms": 8000, "end_ms": 6000, "fade_ms": -10},
        ]
        bad["bgm_segments"] = [
            {
                "start_ms": 4000,
                "end_ms": 2000,
                "track_path": 123,
                "fade_in_ms": -1,
                "fade_out_ms": -5,
            }
        ]
        errs = validate_contract(bad, SCHEMA_SFX_PLAN_V2)
        self.assertTrue(any("dry_windows[0]" in e and "end_ms" in e for e in errs))
        self.assertTrue(any("dry_windows[1]" in e and "end_ms" in e for e in errs))
        self.assertTrue(any("dry_windows[1].fade_ms" in e for e in errs))
        self.assertTrue(any("bgm_segments[0]" in e and "end_ms" in e for e in errs))
        self.assertTrue(any("bgm_segments[0].track_path" in e for e in errs))
        self.assertTrue(any("bgm_segments[0].fade_in_ms" in e for e in errs))
        self.assertTrue(any("bgm_segments[0].fade_out_ms" in e for e in errs))

    def test_upgrade_v1_to_v2_lossless_pure_and_idempotent(self) -> None:
        v1_sidechain = _sample_sfx_plan_v1(sidechain=True, track_path="assets/bgm.mp3")
        snapshot = copy.deepcopy(v1_sidechain)

        v2 = upgrade_sfx_plan_v1_to_v2(v1_sidechain)
        # 纯函数：不修改入参
        self.assertEqual(v1_sidechain, snapshot)

        # 通过 v2 强校验
        self.assertEqual(validate_contract(v2, SCHEMA_SFX_PLAN_V2), [])
        self.assertEqual(v2["schema"], SCHEMA_SFX_PLAN_V2)
        self.assertEqual(v2["schema_version"], SCHEMA_SFX_PLAN_V2)
        self.assertEqual(v2["gain_mode"], "sidechain")
        self.assertEqual(len(v2["bgm_segments"]), 1)
        seg = v2["bgm_segments"][0]
        self.assertEqual(seg["track_path"], "assets/bgm.mp3")
        self.assertEqual(seg["start_ms"], 0)
        self.assertIsNone(seg["end_ms"])
        self.assertEqual(seg["fade_in_ms"], 500)
        self.assertEqual(seg["fade_out_ms"], 1400)
        self.assertEqual(seg["base_volume_db"], -18.5)
        self.assertEqual(seg["target_lufs"], -30.0)
        self.assertEqual(v2["events"], v1_sidechain["events"])
        self.assertEqual(v2["target_lufs"], -16.0)
        self.assertEqual(v2["true_peak_dbtp"], -3.0)
        self.assertEqual(v2["outro_fade_sec"], 1.2)

        # 幂等性：对已是 v2 的输入返回等值规范副本且不修改入参
        v2_snapshot = copy.deepcopy(v2)
        v2_again = upgrade_sfx_plan_v1_to_v2(v2)
        self.assertEqual(v2, v2_snapshot)
        self.assertEqual(v2_again, v2)
        self.assertIsNot(v2_again, v2)

    def test_upgrade_v1_sidechain_false_and_nested_ducking_and_no_bgm(self) -> None:
        # sidechain=False -> gain_mode="static"
        v1_static = _sample_sfx_plan_v1(sidechain=False, track_path="assets/bgm.mp3")
        v2_static = upgrade_sfx_plan_v1_to_v2(v1_static)
        self.assertEqual(validate_contract(v2_static, SCHEMA_SFX_PLAN_V2), [])
        self.assertEqual(v2_static["gain_mode"], "static")

        # 兼容 planner.py 的 sidechain_ducking.enabled 结构
        v1_ducking = _sample_sfx_plan_v1(sidechain=False, track_path="assets/bgm.mp3")
        del v1_ducking["bgm"]["sidechain"]
        v1_ducking["bgm"]["sidechain_ducking"] = {"enabled": False}
        v2_ducking = upgrade_sfx_plan_v1_to_v2(v1_ducking)
        self.assertEqual(v2_ducking["gain_mode"], "static")
        self.assertEqual(validate_contract(v2_ducking, SCHEMA_SFX_PLAN_V2), [])

        # 无 BGM 轨时 bgm_segments 为空数组且通过校验
        v1_no_bgm = _sample_sfx_plan_v1(sidechain=False, track_path=None)
        v2_no_bgm = upgrade_sfx_plan_v1_to_v2(v1_no_bgm)
        self.assertEqual(v2_no_bgm["bgm_segments"], [])
        self.assertEqual(validate_contract(v2_no_bgm, SCHEMA_SFX_PLAN_V2), [])

    def test_p1_07_rejects_explicit_null_nan_inf_bad_segment_fields_and_unknown_version(self) -> None:
        # 1. 显式 null 不得通过 v2 校验或 v2 上转
        null_plan = _sample_sfx_plan_v2()
        null_plan["target_lufs"] = None
        null_plan["true_peak_dbtp"] = None
        null_plan["outro_fade_sec"] = None
        errs = validate_contract(null_plan, SCHEMA_SFX_PLAN_V2)
        self.assertTrue(any("target_lufs" in e for e in errs))
        self.assertTrue(any("true_peak_dbtp" in e for e in errs))
        self.assertTrue(any("outro_fade_sec" in e for e in errs))
        with self.assertRaises(ValueError):
            upgrade_sfx_plan_v1_to_v2(null_plan)

        # 2. NaN / Inf 必须被拦截
        for bad_num in (float("nan"), float("inf"), float("-inf")):
            nan_plan = _sample_sfx_plan_v2()
            nan_plan["true_peak_dbtp"] = bad_num
            nan_plan["outro_fade_sec"] = bad_num
            errs_nan = validate_contract(nan_plan, SCHEMA_SFX_PLAN_V2)
            self.assertTrue(any("true_peak_dbtp" in e for e in errs_nan))
            self.assertTrue(any("outro_fade_sec" in e for e in errs_nan))

        # 3. 段内 offset_ms / loop / volume_db / sidechain_ducking 强校验
        bad_seg = _sample_sfx_plan_v2()
        bad_seg["bgm_segments"][0]["offset_ms"] = -10
        bad_seg["bgm_segments"][0]["loop"] = "yes"
        bad_seg["bgm_segments"][0]["volume_db"] = float("nan")
        bad_seg["sidechain_ducking"] = {"enabled": "true", "ratio": 99.0}
        errs_seg = validate_contract(bad_seg, SCHEMA_SFX_PLAN_V2)
        self.assertTrue(any("offset_ms" in e for e in errs_seg))
        self.assertTrue(any("loop" in e for e in errs_seg))
        self.assertTrue(any("volume_db" in e for e in errs_seg))
        self.assertTrue(any("sidechain_ducking.enabled" in e for e in errs_seg))
        self.assertTrue(any("sidechain_ducking.ratio" in e for e in errs_seg))

        # 4. 拒绝未知 schema 版本的迁移
        unknown_ver = _sample_sfx_plan_v1()
        unknown_ver["schema_version"] = "talkcut.sfx_plan/v99"
        with self.assertRaises(ValueError):
            upgrade_sfx_plan_v1_to_v2(unknown_ver)

        # 5. P2-04: analysis_report 列表成员必须为 dict
        bad_report = _sample_analysis_report()
        bad_report["observations"] = ["not-a-dict"]
        errs_rep = validate_contract(bad_report, SCHEMA_ANALYSIS_REPORT)
        self.assertTrue(any("observations[0]" in e for e in errs_rep))


if __name__ == "__main__":
    unittest.main()
