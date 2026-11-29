from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
SYNC_SCRIPT = REPO_ROOT / "scripts" / "sync_skills.py"
SKILLS_ROOT = REPO_ROOT / "skills"


def _load_sync_module():
    spec = importlib.util.spec_from_file_location("sync_skills_mod", SYNC_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["sync_skills_mod"] = module
    spec.loader.exec_module(module)
    return module


class SkillsPackagingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.sync_mod = _load_sync_module()

    def test_cli_validate_passes_on_repo_skills(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(SYNC_SCRIPT), "--validate", "--json"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"stdout={proc.stdout}\nstderr={proc.stderr}")
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ok"])
        skills = {item["name"]: item for item in payload["validation"]["skills"]}
        self.assertEqual(set(skills.keys()), {"talkcut", "video-polish", "video-broll"})
        for name, item in skills.items():
            self.assertTrue(item["ok"], msg=f"{name} errors: {item['errors']}")
            self.assertLessEqual(item["skill_md_lines"], 180, msg=f"{name} SKILL.md 超出 180 行")
            self.assertGreaterEqual(item["references_count"], 4, msg=f"{name} references 数量不足")

    def test_validate_detects_dead_link(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_skills = Path(tmp) / "skills"
            shutil.copytree(SKILLS_ROOT, tmp_skills)
            skill_md = tmp_skills / "video-polish" / "SKILL.md"
            skill_md.write_text(
                skill_md.read_text(encoding="utf-8") + "\n- 坏链接：[broken](references/does-not-exist.md)\n",
                encoding="utf-8",
            )
            report = self.sync_mod.validate_skills(tmp_skills)
            self.assertFalse(report.ok)
            polish_res = next(r for r in report.results if r.name == "video-polish")
            self.assertTrue(any("死链" in err for err in polish_res.errors), msg=polish_res.errors)

    def test_validate_detects_line_limit_exceeded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_skills = Path(tmp) / "skills"
            shutil.copytree(SKILLS_ROOT, tmp_skills)
            skill_md = tmp_skills / "talkcut" / "SKILL.md"
            skill_md.write_text(
                skill_md.read_text(encoding="utf-8") + ("\n" * 190) + "extra\n",
                encoding="utf-8",
            )
            report = self.sync_mod.validate_skills(tmp_skills)
            self.assertFalse(report.ok)
            tc_res = next(r for r in report.results if r.name == "talkcut")
            self.assertTrue(any("超过上限 180 行" in err for err in tc_res.errors), msg=tc_res.errors)

    def test_validate_detects_absolute_path_and_external_skill_ref(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_skills = Path(tmp) / "skills"
            shutil.copytree(SKILLS_ROOT, tmp_skills)

            ref_a = tmp_skills / "talkcut" / "references" / "commands.md"
            ref_a.write_text(
                ref_a.read_text(encoding="utf-8") + "\n示例路径：/Users/alice/video.mp4\n",
                encoding="utf-8",
            )
            ref_b = tmp_skills / "video-broll" / "references" / "local-library.md"
            ref_b.write_text(
                ref_b.read_text(encoding="utf-8") + "\n旧依赖：lov-media-creator 与 oil-cover\n",
                encoding="utf-8",
            )

            report = self.sync_mod.validate_skills(tmp_skills)
            self.assertFalse(report.ok)
            tc_res = next(r for r in report.results if r.name == "talkcut")
            vb_res = next(r for r in report.results if r.name == "video-broll")
            self.assertTrue(any("本机绝对路径" in err for err in tc_res.errors), msg=tc_res.errors)
            self.assertTrue(any("外部 Skill 依赖" in err for err in vb_res.errors), msg=vb_res.errors)

    def test_pe_sh_syntax_and_no_dashscope_hard_block(self) -> None:
        pe_sh = SKILLS_ROOT / "talkcut" / "scripts" / "pe.sh"
        self.assertTrue(pe_sh.is_file())
        self.assertTrue(os.access(pe_sh, os.X_OK), "pe.sh 必须具备可执行权限")

        # bash 语法检查
        syntax = subprocess.run(["bash", "-n", str(pe_sh)], capture_output=True, text=True, check=False)
        self.assertEqual(syntax.returncode, 0, msg=syntax.stderr)

        # 在完全移除 DASHSCOPE_API_KEY 且隔离 HOME（无 api-vault.env）下调用 --help 必须返回 0
        with tempfile.TemporaryDirectory() as fake_home:
            clean_env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": fake_home,
                "TALKCUT_PYTHON": sys.executable,
            }
            proc = subprocess.run(
                ["bash", str(pe_sh), "--help"],
                cwd=str(REPO_ROOT),
                env=clean_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"stdout={proc.stdout}\nstderr={proc.stderr}")
            self.assertNotIn("缺少 DASHSCOPE_API_KEY", proc.stderr)

    def test_sync_mode_copy_and_link_to_temp_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            copy_target = Path(tmp) / "copied"
            proc_copy = subprocess.run(
                [sys.executable, str(SYNC_SCRIPT), "--mode", "copy", "--target", str(copy_target), "--json"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_copy.returncode, 0, msg=proc_copy.stderr)
            for name in ("talkcut", "video-polish", "video-broll"):
                self.assertTrue((copy_target / name / "SKILL.md").is_file())
                self.assertFalse((copy_target / name).is_symlink())
            self.assertTrue(os.access(copy_target / "talkcut" / "scripts" / "pe.sh", os.X_OK))

            # 拷贝结果本身也能通过 --validate
            copied_report = self.sync_mod.validate_skills(copy_target)
            self.assertTrue(copied_report.ok, msg=copied_report.to_dict())

            link_target = Path(tmp) / "linked"
            proc_link = subprocess.run(
                [sys.executable, str(SYNC_SCRIPT), "--mode", "link", "--target", str(link_target), "--json"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_link.returncode, 0, msg=proc_link.stderr)
            for name in ("talkcut", "video-polish", "video-broll"):
                self.assertTrue((link_target / name).is_symlink())
                self.assertEqual((link_target / name).resolve(), (SKILLS_ROOT / name).resolve())

    def test_package_skillhub_creates_clean_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "skillhub-out"
            proc = subprocess.run(
                [sys.executable, str(SYNC_SCRIPT), "--package-skillhub", str(out_dir), "--json"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"stdout={proc.stdout}\nstderr={proc.stderr}")
            manifest_path = out_dir / "skillhub-bundle.json"
            self.assertTrue(manifest_path.is_file())
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["schema_version"], "talkcut.skillhub_bundle/v1")
            self.assertEqual({s["name"] for s in manifest["skills"]}, {"talkcut", "video-polish", "video-broll"})
            for name in ("talkcut", "video-polish", "video-broll"):
                self.assertTrue((out_dir / name / "SKILL.md").is_file())


if __name__ == "__main__":
    unittest.main()
