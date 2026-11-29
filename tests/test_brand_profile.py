from __future__ import annotations

import os
from pathlib import Path
import stat
import tempfile
import unittest

from cutpoint_lab.brand_profile import (
    ConfirmationRequiredError,
    SecretFirewallError,
    assert_no_secrets,
    brand_slice_hash,
    default_brand_profile,
    list_brands,
    load_brand_profile,
    save_brand_profile,
)
from cutpoint_lab.contracts import SCHEMA_BRAND_PROFILE, atomic_write_json, validate_contract


class BrandProfileTests(unittest.TestCase):
    def test_default_brand_profile_has_all_required_sections(self) -> None:
        profile = default_brand_profile()
        self.assertEqual(profile["schema_version"], SCHEMA_BRAND_PROFILE)
        self.assertEqual(validate_contract(profile, SCHEMA_BRAND_PROFILE), [])
        # 校验核心要求字段齐全
        self.assertIsInstance(profile["camera"]["interview_auto_camera"], bool)
        self.assertEqual(profile["camera"]["interview_default_tier"], "light-director")
        self.assertAlmostEqual(profile["camera"]["face_y_ratio"], 0.32)
        self.assertIn("primary", profile["palette"])
        self.assertIn("9x16", profile["safe_zones"])
        self.assertIn("16x9", profile["safe_zones"])
        self.assertIn("highlight_keywords", profile["subtitle_style"])
        self.assertEqual(profile["engines"]["overlay_backend"], "auto")
        self.assertIn("enabled", profile["watermark"])
        # 默认配置（含 highlight_keywords）必须通过密钥防火墙
        assert_no_secrets(profile)

    def test_multilayer_deep_merge_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            brands_dir = root / "brands"
            project_dir = root / "project"
            brands_dir.mkdir()
            project_dir.mkdir()

            # 全局品牌覆盖
            save_brand_profile(
                {
                    "display_name": "超脑官方",
                    "palette": {"accent": "#F5C542", "mode": "fixed"},
                    "camera": {"interview_auto_camera": True, "face_y_ratio": 0.35},
                    "engines": {"overlay_backend": "rk"},
                },
                brand_name="superbrain-org",
                confirm=True,
                brands_dir=brands_dir,
            )

            # 项目级 brand_profile.json 覆盖部分字段
            atomic_write_json(
                project_dir / "brand_profile.json",
                {
                    "camera": {"interview_default_tier": "heavy-director"},
                    "watermark": {"enabled": True, "corner": "bl", "opacity": 0.6},
                },
            )

            # CLI 覆盖最高优先级
            loaded = load_brand_profile(
                "superbrain-org",
                project_dir=project_dir,
                cli_overrides={"engines": {"overlay_backend": "hyperframes"}},
                brands_dir=brands_dir,
            )

            # 深度合并：各层生效且未覆盖的嵌套字段完整保留
            self.assertEqual(loaded["display_name"], "超脑官方")
            self.assertEqual(loaded["palette"]["accent"], "#F5C542")
            self.assertEqual(loaded["palette"]["bg_dark"], "#0E0D0C")  # 来自内置默认
            self.assertTrue(loaded["camera"]["interview_auto_camera"])  # 来自全局品牌
            self.assertEqual(loaded["camera"]["interview_default_tier"], "heavy-director")  # 来自项目
            self.assertAlmostEqual(loaded["camera"]["face_y_ratio"], 0.35)  # 来自全局品牌未被项目抹掉
            self.assertEqual(loaded["watermark"]["corner"], "bl")
            self.assertEqual(loaded["engines"]["overlay_backend"], "hyperframes")  # 来自 CLI
            self.assertEqual(validate_contract(loaded, SCHEMA_BRAND_PROFILE), [])

    def test_secret_firewall_blocks_sensitive_keys_and_values(self) -> None:
        sensitive_key_cases = [
            {"records": {"api_key": "harmless"}},
            {"records": {"accessToken": "harmless"}},
            {"records": {"client_secret": "harmless"}},
            {"records": {"db_password": "harmless"}},
            {"records": {"session_cookie": "harmless"}},
            {"records": {"auth_header": "harmless"}},
        ]
        for bad in sensitive_key_cases:
            with self.subTest(bad=bad):
                with self.assertRaises(SecretFirewallError):
                    assert_no_secrets(bad)

        fake_sk = "sk-" + "live1234567890abcd"
        fake_gho = "gho_" + "abc123456789"
        fake_ghp = "ghp_" + "xyz987654321"
        fake_aws = "AKIA" + "IOSFODNN7EXAMPLE"
        fake_bearer = "Bearer " + "eyJhbGciOiJIUzI1NiJ9.test"
        sensitive_value_cases = [
            {"identity": {"tagline": f"use {fake_sk}"}},
            {"identity": {"tagline": f"token {fake_gho}"}},
            {"identity": {"tagline": f"pat {fake_ghp}"}},
            {"identity": {"tagline": f"aws {fake_aws}"}},
            {"identity": {"tagline": fake_bearer}},
        ]
        for bad in sensitive_value_cases:
            with self.subTest(bad=bad):
                with self.assertRaises(SecretFirewallError) as ctx:
                    assert_no_secrets(bad)
                # 绝不能在报错中回显凭证明文
                self.assertNotIn(fake_sk, str(ctx.exception))
                self.assertNotIn(fake_aws, str(ctx.exception))

    def test_save_requires_confirm_increments_revision_and_sets_0600(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            brands_dir = Path(tmp) / "brands"
            # 未传 confirm=True 拒写
            with self.assertRaises(ConfirmationRequiredError):
                save_brand_profile({"display_name": "Demo"}, "demo-brand", brands_dir=brands_dir)
            self.assertFalse((brands_dir / "demo-brand.json").exists())

            # 含密钥硬拒写
            with self.assertRaises(SecretFirewallError):
                save_brand_profile(
                    {"display_name": "Demo", "records": {"dashscope_key": "sk-12345678"}},
                    "demo-brand",
                    confirm=True,
                    brands_dir=brands_dir,
                )
            self.assertFalse((brands_dir / "demo-brand.json").exists())

            # 正常写回并校验权限与 revision 自增
            path1 = save_brand_profile(
                {"display_name": "Demo v1"},
                "demo-brand",
                confirm=True,
                brands_dir=brands_dir,
            )
            self.assertTrue(path1.is_file())
            if os.name == "posix":
                file_mode = stat.S_IMODE(path1.stat().st_mode)
                self.assertEqual(file_mode, 0o600)

            loaded1 = load_brand_profile("demo-brand", brands_dir=brands_dir)
            self.assertEqual(loaded1["revision"], 1)

            save_brand_profile(
                {"display_name": "Demo v2"},
                "demo-brand",
                confirm=True,
                brands_dir=brands_dir,
            )
            loaded2 = load_brand_profile("demo-brand", brands_dir=brands_dir)
            self.assertEqual(loaded2["revision"], 2)

            brands = list_brands(brands_dir=brands_dir)
            ids = [b["brand_id"] for b in brands]
            self.assertIn("default", ids)
            self.assertIn("demo-brand", ids)

    def test_brand_slice_hash_isolates_unrelated_sections(self) -> None:
        p1 = default_brand_profile("team")
        p2 = default_brand_profile("team")
        # 仅修改音频 BGM 音量，视觉切片与导播切片哈希必须保持不变
        p2["audio_defaults"]["bgm_volume_db"] = -14.0

        self.assertEqual(brand_slice_hash(p1, "visual"), brand_slice_hash(p2, "visual"))
        self.assertEqual(brand_slice_hash(p1, "camera"), brand_slice_hash(p2, "camera"))
        self.assertNotEqual(brand_slice_hash(p1, "audio_defaults"), brand_slice_hash(p2, "audio_defaults"))
        self.assertNotEqual(brand_slice_hash(p1, "audio"), brand_slice_hash(p2, "audio"))

        # 修改配色时 visual 与 palette 必变，camera 仍不变
        p2["palette"]["accent"] = "#FFAA00"
        self.assertNotEqual(brand_slice_hash(p1, "visual"), brand_slice_hash(p2, "visual"))
        self.assertEqual(brand_slice_hash(p1, "camera"), brand_slice_hash(p2, "camera"))


if __name__ == "__main__":
    unittest.main()
