from __future__ import annotations

import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from cutpoint_lab import cli  # noqa: E402


class CliStudioSubcommandTests(unittest.TestCase):
    def test_parse_studio_defaults_hide_feedback_url(self) -> None:
        parser = cli._build_parser()
        args = parser.parse_args(["studio"])
        self.assertEqual(args.command, "studio")
        self.assertIsNone(args.project_id)
        self.assertEqual(args.workspace, "workspace")
        self.assertEqual(args.host, "127.0.0.1")
        self.assertEqual(args.port, 0)
        self.assertFalse(args.open)
        self.assertEqual(args.feedback_url, "")

    def test_parse_studio_with_project_and_flags(self) -> None:
        parser = cli._build_parser()
        args = parser.parse_args(
            [
                "studio",
                "proj-2026",
                "--workspace",
                "/tmp/my-ws",
                "--host",
                "0.0.0.0",
                "--port",
                "8899",
                "--open",
                "--feedback-url",
                "https://example.com/report",
            ]
        )
        self.assertEqual(args.project_id, "proj-2026")
        self.assertEqual(args.workspace, "/tmp/my-ws")
        self.assertEqual(args.host, "0.0.0.0")
        self.assertEqual(args.port, 8899)
        self.assertTrue(args.open)
        self.assertEqual(args.feedback_url, "https://example.com/report")

    def test_build_studio_url_encodes_project_id(self) -> None:
        self.assertEqual(
            cli._build_studio_url("127.0.0.1", 54321, None),
            "http://127.0.0.1:54321/",
        )
        self.assertEqual(
            cli._build_studio_url("127.0.0.1", 54321, "20261129-测试-9b62"),
            "http://127.0.0.1:54321/?project=20261129-%E6%B5%8B%E8%AF%95-9b62",
        )

    def test_handle_studio_passes_empty_feedback_url_and_opens_project_url(self) -> None:
        fake_server = mock.MagicMock()
        fake_server.serve_forever.side_effect = KeyboardInterrupt
        captured: dict[str, object] = {}

        def fake_app_factory(workspace, *, prompts_dir, asr_runner, auto_ai, feedback_url):
            captured["workspace"] = workspace
            captured["prompts_dir"] = prompts_dir
            captured["auto_ai"] = auto_ai
            captured["feedback_url"] = feedback_url
            return mock.sentinel.app

        with tempfile.TemporaryDirectory() as tmpdir:
            buf = io.StringIO()
            with (
                mock.patch("cutpoint_lab.studio.server.StudioApplication", side_effect=fake_app_factory),
                mock.patch("cutpoint_lab.studio.server.default_asr_runner", return_value=mock.sentinel.asr),
                mock.patch("cutpoint_lab.studio.server.bind_server", return_value=(fake_server, 56789)),
                mock.patch.object(cli.webbrowser, "open") as open_mock,
                redirect_stdout(buf),
            ):
                rc = cli.main(["studio", "demo-01", "--workspace", tmpdir, "--open"])

        self.assertEqual(rc, 0)
        self.assertEqual(captured["feedback_url"], "")
        self.assertTrue(captured["auto_ai"])
        expected_url = "http://127.0.0.1:56789/?project=demo-01"
        self.assertEqual(buf.getvalue().strip(), expected_url)
        open_mock.assert_called_once_with(expected_url)
        fake_server.server_close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
