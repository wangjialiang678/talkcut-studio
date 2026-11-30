"""FFmpeg 7+/8+/9.1 `filter_complex_script_flag` 兼容层单元测试与实机验证。"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cutpoint_lab.hw_encoder import filter_complex_script_flag


class FilterComplexScriptFlagTests(unittest.TestCase):
    def setUp(self) -> None:
        filter_complex_script_flag.cache_clear()

    def tearDown(self) -> None:
        filter_complex_script_flag.cache_clear()

    def test_version_matrix_6_vs_7_8_9(self) -> None:
        cases = [
            ("ffmpeg version 5.1.4 Copyright (c) 2000-2023", "-filter_complex_script"),
            ("ffmpeg version 6.1.1 Copyright (c) 2000-2023", "-filter_complex_script"),
            ("ffmpeg version n6.1.2-4-g1234abcd", "-filter_complex_script"),
            ("ffmpeg version 7.0 Copyright (c) 2000-2024", "-/filter_complex"),
            ("ffmpeg version n7.1.1-12-gabcdef", "-/filter_complex"),
            ("ffmpeg version 8.0.1 Copyright (c) 2000-2025", "-/filter_complex"),
            ("ffmpeg version 9.1 Copyright (c) 2000-2026", "-/filter_complex"),
        ]
        for version_stdout, expected in cases:
            with self.subTest(version_stdout=version_stdout):
                filter_complex_script_flag.cache_clear()
                fake_proc = subprocess.CompletedProcess(
                    args=["ffmpeg", "-version"],
                    returncode=0,
                    stdout=version_stdout + "\n",
                    stderr="",
                )
                with mock.patch("cutpoint_lab.hw_encoder.subprocess.run", return_value=fake_proc) as mocked_run:
                    self.assertEqual(filter_complex_script_flag("ffmpeg"), expected)
                    # 第二次命中 lru_cache，不重复起子进程
                    self.assertEqual(filter_complex_script_flag("ffmpeg"), expected)
                    self.assertEqual(mocked_run.call_count, 1)

    def test_nightly_build_falls_back_to_help_probe(self) -> None:
        ver_proc = subprocess.CompletedProcess(
            args=["ffmpeg", "-version"],
            returncode=0,
            stdout="ffmpeg version N-120000-gdeadbeef Copyright\n",
            stderr="",
        )
        help_modern = subprocess.CompletedProcess(
            args=["ffmpeg", "-hide_banner", "-h", "long"],
            returncode=0,
            stdout="-filter_complex <graph_description>  create a complex filtergraph\n",
            stderr="",
        )
        with mock.patch("cutpoint_lab.hw_encoder.subprocess.run", side_effect=[ver_proc, help_modern]):
            self.assertEqual(filter_complex_script_flag("ffmpeg-nightly"), "-/filter_complex")

        filter_complex_script_flag.cache_clear()
        help_legacy = subprocess.CompletedProcess(
            args=["ffmpeg", "-hide_banner", "-h", "long"],
            returncode=0,
            stdout="-filter_complex <graph>\n-filter_complex_script <file>\n",
            stderr="",
        )
        with mock.patch("cutpoint_lab.hw_encoder.subprocess.run", side_effect=[ver_proc, help_legacy]):
            self.assertEqual(filter_complex_script_flag("ffmpeg-legacy-nightly"), "-filter_complex_script")

    def test_real_ffmpeg_filtergraph_script_execution(self) -> None:
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            self.skipTest("ffmpeg 未安装")

        flag = filter_complex_script_flag(ffmpeg_bin)
        self.assertIn(flag, ("-/filter_complex", "-filter_complex_script"))

        with tempfile.TemporaryDirectory() as tmp:
            script_path = Path(tmp) / "test.ffgraph"
            script_path.write_text("[0:v]null[vout]\n", encoding="utf-8")
            proc = subprocess.run(
                [
                    ffmpeg_bin,
                    "-hide_banner",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=black:s=64x64:d=0.1",
                    flag,
                    str(script_path),
                    "-map",
                    "[vout]",
                    "-f",
                    "null",
                    "-",
                ],
                check=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, msg=f"ffmpeg ({flag}) failed: {proc.stderr}")


if __name__ == "__main__":
    unittest.main()
