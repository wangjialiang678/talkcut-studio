from __future__ import annotations

import hashlib
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from cutpoint_lab.studio.asr_runner import DEFAULT_ASR_MODEL

REPO_ROOT = Path(__file__).resolve().parents[1]
SKILLS_ROOT = REPO_ROOT / "skills"
SYNC_SCRIPT = REPO_ROOT / "scripts" / "sync_skills.py"
LAYER_TEST_PATH = REPO_ROOT / "tests" / "test_layer_isolation.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class Sprint5SkillsAndBoundariesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.sync_mod = _load_module("sprint5_sync_skills_mod", SYNC_SCRIPT)
        cls.layer_mod = _load_module("sprint5_layer_iso_mod", LAYER_TEST_PATH)

    def test_all_skills_and_references_have_zero_ghost_cli_commands(self) -> None:
        report = self.sync_mod.validate_skills(SKILLS_ROOT)
        self.assertTrue(report.ok, msg=report.to_dict())

        # 同时确保三套 Skill 的全部 references/*.md 也零幽灵命令/选项
        ref_errors: list[str] = []
        for md in sorted(SKILLS_ROOT.rglob("*.md")):
            rel = md.relative_to(REPO_ROOT).as_posix()
            ref_errors.extend(
                self.sync_mod.validate_cli_commands_in_markdown(
                    md.read_text(encoding="utf-8"),
                    rel_label=rel,
                )
            )
        self.assertEqual(ref_errors, [], msg="Skill 文档中仍存在无效 CLI 命令:\n" + "\n".join(ref_errors))

    def test_validate_rejects_ghost_cli_subcommands_and_options(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_skills = Path(tmp) / "skills"
            shutil.copytree(SKILLS_ROOT, tmp_skills)

            broll_md = tmp_skills / "video-broll" / "SKILL.md"
            broll_md.write_text(
                broll_md.read_text(encoding="utf-8")
                + "\n```bash\n$PE broll status --doctor --json\n$PE broll capture url https://example.com --out a.png\n```\n",
                encoding="utf-8",
            )
            tc_md = tmp_skills / "talkcut" / "SKILL.md"
            tc_md.write_text(
                tc_md.read_text(encoding="utf-8")
                + "\n```bash\n$PE retake-align demo --max-gap 280 --json\n```\n",
                encoding="utf-8",
            )

            report = self.sync_mod.validate_skills(tmp_skills)
            self.assertFalse(report.ok)
            by_name = {r.name: r for r in report.results}
            self.assertTrue(
                any("broll status" in err for err in by_name["video-broll"].errors),
                msg=by_name["video-broll"].errors,
            )
            self.assertTrue(
                any("broll capture" in err for err in by_name["video-broll"].errors),
                msg=by_name["video-broll"].errors,
            )
            self.assertTrue(
                any("--max-gap" in err for err in by_name["talkcut"].errors),
                msg=by_name["talkcut"].errors,
            )

    def test_validate_skills_covers_references_and_quoted_pe_invocations(self) -> None:
        """P2 收口：validate_skills 必须同时校验 references/*.md 且识别 \"$PE\" / $PE / pe 三种写法。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_skills = Path(tmp) / "skills"
            shutil.copytree(SKILLS_ROOT, tmp_skills)

            ref_doc = tmp_skills / "talkcut" / "references" / "asr-dual-mode.md"
            ref_doc.write_text(
                ref_doc.read_text(encoding="utf-8")
                + '\n```bash\n"$PE" ghost-subcmd demo --json\n```\n'
                + '行内示例：`"$PE" transcribe demo --not-a-real-flag`\n',
                encoding="utf-8",
            )

            report = self.sync_mod.validate_skills(tmp_skills)
            self.assertFalse(report.ok, msg="references/*.md 中的幽灵命令未被 validate_skills 拦截")
            tc_res = next(r for r in report.results if r.name == "talkcut")
            self.assertTrue(
                any("references/asr-dual-mode.md" in err and "ghost-subcmd" in err for err in tc_res.errors),
                msg=tc_res.errors,
            )
            self.assertTrue(
                any("references/asr-dual-mode.md" in err and "--not-a-real-flag" in err for err in tc_res.errors),
                msg=tc_res.errors,
            )

    def test_run_tests_fast_excludes_heavy_roi3_media_suite_but_full_collects_it(self) -> None:
        run_tests_mod = _load_module("sprint5_run_tests_mod", REPO_ROOT / "scripts" / "run_tests.py")
        tests_dir = REPO_ROOT / "tests"
        fast_selected, fast_skipped = run_tests_mod._discover_test_files(tests_dir, fast=True)
        full_selected, full_skipped = run_tests_mod._discover_test_files(tests_dir, fast=False)

        fast_selected_names = {p.name for p in fast_selected}
        fast_skipped_names = {p.name for p in fast_skipped}
        full_selected_names = {p.name for p in full_selected}

        self.assertIn("test_sprint5_roi3_clock_atomic_nle.py", fast_skipped_names)
        self.assertNotIn("test_sprint5_roi3_clock_atomic_nle.py", fast_selected_names)
        self.assertIn("test_sprint5_roi3_clock_atomic_nle.py", full_selected_names)
        self.assertEqual(full_skipped, [])

    def test_skill_descriptions_slimmed_and_enforced_by_max_limit(self) -> None:
        self.assertEqual(self.sync_mod.MAX_DESCRIPTION_CHARS, 260)
        for name in self.sync_mod.SKILL_NAMES:
            md_text = (SKILLS_ROOT / name / "SKILL.md").read_text(encoding="utf-8")
            fm, errs = self.sync_mod.parse_yaml_frontmatter(md_text)
            self.assertEqual(errs, [], msg=f"{name} frontmatter 错误: {errs}")
            desc = str(fm.get("description", ""))
            self.assertGreaterEqual(len(desc), 150, msg=f"{name} description 过短: {len(desc)}")
            self.assertLessEqual(len(desc), 230, msg=f"{name} description 超出 230 字目标: {len(desc)}")
            self.assertIn("NOT", desc, msg=f"{name} description 缺少 NOT 反触发边界")

        # 反向验证：超过 MAX_DESCRIPTION_CHARS 时必须拦截失败
        with tempfile.TemporaryDirectory() as tmp:
            tmp_skills = Path(tmp) / "skills"
            shutil.copytree(SKILLS_ROOT, tmp_skills)
            polish_md = tmp_skills / "video-polish" / "SKILL.md"
            raw = polish_md.read_text(encoding="utf-8")
            bloated_desc = "视觉包装测试说明" * 35 + "。NOT：不做口播剪辑。"
            self.assertGreater(len(bloated_desc), self.sync_mod.MAX_DESCRIPTION_CHARS)
            updated = raw.replace(
                raw.splitlines()[2],
                f'description: "{bloated_desc}"',
                1,
            )
            polish_md.write_text(updated, encoding="utf-8")
            report = self.sync_mod.validate_skills(tmp_skills)
            self.assertFalse(report.ok)
            polish_res = next(r for r in report.results if r.name == "video-polish")
            self.assertTrue(
                any("超过上限 260 字" in err for err in polish_res.errors),
                msg=polish_res.errors,
            )

    def test_all_three_skills_have_identical_executable_pe_sh_and_no_cross_coupling(self) -> None:
        hashes: dict[str, str] = {}
        for name in self.sync_mod.SKILL_NAMES:
            pe_sh = SKILLS_ROOT / name / "scripts" / "pe.sh"
            self.assertTrue(pe_sh.is_file(), msg=f"{name} 缺少 scripts/pe.sh")
            self.assertTrue(os.access(pe_sh, os.X_OK), msg=f"{name}/scripts/pe.sh 缺少 +x 权限")
            syntax = subprocess.run(["bash", "-n", str(pe_sh)], capture_output=True, text=True, check=False)
            self.assertEqual(syntax.returncode, 0, msg=f"{name}/scripts/pe.sh 语法错误: {syntax.stderr}")
            hashes[name] = hashlib.sha256(pe_sh.read_bytes()).hexdigest()

            md_text = (SKILLS_ROOT / name / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn("<本skill目录>/scripts/pe.sh", md_text, msg=f"{name} SKILL.md 应使用本 skill 目录 pe.sh")
            self.assertNotIn("<talkcut_skill目录>/scripts/pe.sh", md_text)
            self.assertIn("Gate", md_text, msg=f"{name} SKILL.md 应包含当前 Cut / Gate 交接指针")
            self.assertIn("studio", md_text, msg=f"{name} SKILL.md 应指向 pe studio 查看当前 Cut / Gate 状态")

        self.assertEqual(len(set(hashes.values())), 1, msg=f"三份 scripts/pe.sh 内容不一致: {hashes}")

        # 反向验证：修改其中一份 pe.sh 导致内容漂移时 --validate 必须失败
        with tempfile.TemporaryDirectory() as tmp:
            tmp_skills = Path(tmp) / "skills"
            shutil.copytree(SKILLS_ROOT, tmp_skills)
            broll_pe = tmp_skills / "video-broll" / "scripts" / "pe.sh"
            broll_pe.write_text(broll_pe.read_text(encoding="utf-8") + "\n# drift\n", encoding="utf-8")
            report = self.sync_mod.validate_skills(tmp_skills)
            self.assertFalse(report.ok)
            self.assertTrue(any("scripts/pe.sh 内容不一致" in err for err in report.errors), msg=report.errors)

        # 反向验证：重新写入跨 Skill pe.sh 引用时 --validate 必须失败
        with tempfile.TemporaryDirectory() as tmp:
            tmp_skills = Path(tmp) / "skills"
            shutil.copytree(SKILLS_ROOT, tmp_skills)
            polish_md = tmp_skills / "video-polish" / "SKILL.md"
            polish_md.write_text(
                polish_md.read_text(encoding="utf-8").replace(
                    "<本skill目录>/scripts/pe.sh",
                    "<talkcut_skill目录>/scripts/pe.sh",
                ),
                encoding="utf-8",
            )
            report = self.sync_mod.validate_skills(tmp_skills)
            self.assertFalse(report.ok)
            polish_res = next(r for r in report.results if r.name == "video-polish")
            self.assertTrue(
                any("硬耦合引用" in err for err in polish_res.errors),
                msg=polish_res.errors,
            )

    def test_talkcut_asr_reference_matches_runtime_default_model(self) -> None:
        asr_doc = (SKILLS_ROOT / "talkcut" / "references" / "asr-dual-mode.md").read_text(encoding="utf-8")
        self.assertIn(DEFAULT_ASR_MODEL, asr_doc)

    def test_layer_isolation_dynamic_import_and_cross_sys_path_detectors(self) -> None:
        # 1) 动态导入拦截检测
        bad_dyn = (
            "import importlib\n"
            "cv2 = importlib.import_module('cv2')\n"
            "torch = __import__('torch')\n"
            "ok = importlib.import_module('pathlib')\n"
        )
        found = self.layer_mod._collect_imported_roots_from_source(bad_dyn)
        dyn_roots = {mod for _ln, mod, kind in found if kind == "dynamic"}
        self.assertEqual(dyn_roots & self.layer_mod.FORBIDDEN_LAYER1_MODULES, {"cv2", "torch"})

        # 2) 插件跨边界 sys.path 检测：自身目录放行，跨插件/回插 src 必须检出
        self_only = (
            "import sys\n"
            "from pathlib import Path\n"
            "_PLUGIN_DIR = Path(__file__).resolve().parent\n"
            "sys.path.insert(0, str(_PLUGIN_DIR))\n"
        )
        self.assertEqual(self.layer_mod._collect_plugin_cross_sys_path_mutations(self_only), [])

        cross_plugin = (
            "import sys\n"
            "from pathlib import Path\n"
            "other = Path(__file__).resolve().parents[1] / 'other_plugin'\n"
            "sys.path.insert(0, str(other))\n"
            "sys.path.append('/tmp/extra')\n"
            "sys.path += ['/tmp/more']\n"
        )
        hits = self.layer_mod._collect_plugin_cross_sys_path_mutations(cross_plugin)
        self.assertEqual(len(hits), 3, msg=f"应检出 3 处跨边界 sys.path 修改，实际: {hits}")

        # 3) 关键已知例外均已显式登记
        self.assertIn("smartcut", self.layer_mod.ALLOWED_MAIN_PACKAGE_DEPS)
        self.assertIn("plugins/cover_engine/worker.py", self.layer_mod.ALLOWED_PLUGIN_CROSS_SYS_PATH)
        self.assertIn("plugins/sfx_engine/planner.py", self.layer_mod.ALLOWED_PLUGIN_CROSS_SYS_PATH)


if __name__ == "__main__":
    unittest.main()
