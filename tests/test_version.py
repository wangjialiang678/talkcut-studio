from __future__ import annotations

import io
import json
import subprocess
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, patch


class VersionInfoTests(unittest.TestCase):
    def test_returns_complete_version_information(self) -> None:
        from cutpoint_lab import version as version_module

        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            (repo_root / ".git").mkdir()
            git_result = subprocess.CompletedProcess(
                args=["git"],
                returncode=0,
                stdout="a1b2c3d4e5f6789012345678901234567890abcd\x002026-07-26\n",
                stderr="",
            )
            with (
                patch.object(version_module.metadata, "version", return_value="0.2.0"),
                patch.object(version_module.subprocess, "run", return_value=git_result) as run_git,
                patch.dict(version_module.os.environ, {}, clear=True),
            ):
                result = version_module.get_version_info(repo_root=repo_root)

        self.assertEqual(
            result,
            {
                "version": "0.2.0",
                "commit": "a1b2c3d",
                "build_date": "2026-07-26",
                "display": "v0.2.0 (a1b2c3d)",
                "latest_url": (
                    "https://github.com/wangjialiang678/"
                    "paper-edit-studio/commits/main"
                ),
            },
        )
        self.assertGreater(run_git.call_args.kwargs["timeout"], 0)

    def test_without_git_falls_back_to_pyproject_and_degrades_cleanly(self) -> None:
        from cutpoint_lab import version as version_module

        with tempfile.TemporaryDirectory() as tmp:
            source_root = Path(tmp)
            (source_root / "pyproject.toml").write_text(
                '[project]\nname = "cutpoint-lab"\nversion = "0.2.0"\n',
                encoding="utf-8",
            )
            with (
                patch.object(
                    version_module.metadata,
                    "version",
                    side_effect=version_module.metadata.PackageNotFoundError,
                ),
                patch.object(version_module.subprocess, "run") as run_git,
                patch.dict(version_module.os.environ, {}, clear=True),
            ):
                result = version_module.get_version_info(repo_root=source_root)

        self.assertEqual(result["version"], "0.2.0")
        self.assertIsNone(result["commit"])
        self.assertIsNone(result["build_date"])
        self.assertEqual(result["display"], "v0.2.0")
        run_git.assert_not_called()

    def test_missing_pyproject_degrades_instead_of_crashing(self) -> None:
        """源码目录被裁剪分发时（skill 包只带 src/）不能因缺 pyproject 就起不来。

        `pe --version` 的 argparse 参数是急切求值的，_package_version 一旦抛
        FileNotFoundError，所有子命令都会启动失败。
        """
        from cutpoint_lab import version as version_module

        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch.object(
                    version_module.metadata,
                    "version",
                    side_effect=version_module.metadata.PackageNotFoundError,
                ),
                patch.object(version_module.subprocess, "run") as run_git,
                patch.dict(version_module.os.environ, {}, clear=True),
            ):
                result = version_module.get_version_info(repo_root=Path(tmp))

        self.assertEqual(result["version"], version_module.FALLBACK_VERSION)
        self.assertEqual(result["display"], f"v{version_module.FALLBACK_VERSION}")
        self.assertIsNone(result["commit"])
        run_git.assert_not_called()

    def test_environment_overrides_version_and_latest_url(self) -> None:
        from cutpoint_lab import version as version_module

        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch.object(
                    version_module.metadata,
                    "version",
                    side_effect=AssertionError("metadata should not be read"),
                ),
                patch.dict(
                    version_module.os.environ,
                    {
                        "STUDIO_BUILD_VERSION": " 0.2.7-rc.1 ",
                        "STUDIO_LATEST_URL": " https://updates.example.test/latest ",
                    },
                    clear=True,
                ),
            ):
                result = version_module.get_version_info(repo_root=Path(tmp))

        self.assertEqual(result["version"], "0.2.7-rc.1")
        self.assertEqual(result["display"], "v0.2.7-rc.1")
        self.assertEqual(
            result["latest_url"],
            "https://updates.example.test/latest",
        )

    def test_git_timeout_or_failure_does_not_raise(self) -> None:
        from cutpoint_lab import version as version_module

        failures = (
            subprocess.TimeoutExpired(cmd=["git"], timeout=1),
            subprocess.CalledProcessError(returncode=128, cmd=["git"]),
        )
        for failure in failures:
            with self.subTest(failure=type(failure).__name__):
                with tempfile.TemporaryDirectory() as tmp:
                    repo_root = Path(tmp)
                    (repo_root / ".git").mkdir()
                    with (
                        patch.object(
                            version_module.metadata,
                            "version",
                            return_value="0.2.0",
                        ),
                        patch.object(
                            version_module.subprocess,
                            "run",
                            side_effect=failure,
                        ),
                        patch.dict(version_module.os.environ, {}, clear=True),
                    ):
                        result = version_module.get_version_info(
                            repo_root=repo_root
                        )

                self.assertIsNone(result["commit"])
                self.assertIsNone(result["build_date"])
                self.assertEqual(result["display"], "v0.2.0")


class VersionEndpointTests(unittest.TestCase):
    def test_api_version_returns_all_fields(self) -> None:
        from cutpoint_lab.studio import server as server_module

        expected = {
            "version": "0.2.0",
            "commit": "a1b2c3d",
            "build_date": "2026-07-26",
            "display": "v0.2.0 (a1b2c3d)",
            "latest_url": "https://updates.example.test/latest",
        }
        with patch.object(
            server_module,
            "get_version_info",
            return_value=expected,
            create=True,
        ):
            server, port = server_module.bind_server(
                MagicMock(),
                host="127.0.0.1",
                port=0,
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/version",
                    timeout=5,
                ) as response:
                    status = response.status
                    payload = json.loads(response.read().decode("utf-8"))
            finally:
                server.shutdown()
                server.server_close()

        self.assertEqual(status, 200)
        self.assertEqual(payload, expected)
        self.assertEqual(
            set(payload),
            {"version", "commit", "build_date", "display", "latest_url"},
        )


class VersionCliTests(unittest.TestCase):
    def test_top_level_version_flag_prints_display(self) -> None:
        from cutpoint_lab import cli

        stdout = io.StringIO()
        with (
            patch.object(
                cli,
                "get_version_info",
                return_value={"display": "v0.2.0 (a1b2c3d)"},
                create=True,
            ),
            patch("sys.stdout", stdout),
            self.assertRaises(SystemExit) as raised,
        ):
            cli.main(["--version"])

        self.assertEqual(raised.exception.code, 0)
        self.assertEqual(stdout.getvalue(), "v0.2.0 (a1b2c3d)\n")


if __name__ == "__main__":
    unittest.main()
