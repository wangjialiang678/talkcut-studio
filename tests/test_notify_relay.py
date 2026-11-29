"""vibeloop 通知中继（scripts/vibeloop_notify_relay.py）离线测试：格式化与 HTTP 管道，不触网。"""

from __future__ import annotations

import importlib.util
import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "vibeloop_notify_relay.py"
_spec = importlib.util.spec_from_file_location("vibeloop_notify_relay", SCRIPT_PATH)
relay = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(relay)


class FormatNotificationTests(unittest.TestCase):
    def test_full_payload(self):
        text = relay.format_notification(
            {
                "ticketId": "t-20260714-abc123",
                "title": "导出进度条卡在 99%",
                "fixSummary": "修复导出完成事件丢失",
                "confirmUrl": "https://example.test/confirm/t-20260714-abc123?token=x",
                "contact": "colleague@example.com",
                "version": "v1.2.3",
            }
        )
        self.assertIn("修复已合并", text)
        self.assertIn("导出进度条卡在 99%（t-20260714-abc123）", text)
        self.assertIn("修复导出完成事件丢失", text)
        self.assertIn("https://example.test/confirm/t-20260714-abc123?token=x", text)
        self.assertIn("colleague@example.com", text)
        self.assertIn("v1.2.3", text)

    def test_minimal_payload_has_no_crash_and_marks_missing_contact(self):
        text = relay.format_notification({})
        self.assertIn("（无标题）", text)
        self.assertIn("未留", text)


class FeishuBodyTests(unittest.TestCase):
    def test_webhook_body_shape(self):
        body = json.loads(relay.build_feishu_webhook_body("你好").decode("utf-8"))
        self.assertEqual(body, {"msg_type": "text", "content": {"text": "你好"}})

    def test_message_body_content_is_json_string(self):
        body = json.loads(relay.build_feishu_message_body("你好", "oc_123").decode("utf-8"))
        self.assertEqual(body["receive_id"], "oc_123")
        self.assertEqual(json.loads(body["content"]), {"text": "你好"})

    def test_send_without_outlet_raises(self):
        with self.assertRaises(RuntimeError):
            relay.send_to_feishu("x", env={})

    def test_command_outlet_replaces_placeholder_and_checks_rc(self):
        import sys
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "sent.txt"
            argv = json.dumps([sys.executable, "-c", "import sys,pathlib; pathlib.Path(sys.argv[2]).write_text(sys.argv[1])", "{text}", str(out)])
            relay.send_to_feishu("你好 世界", env={"NOTIFY_SEND_ARGV": argv})
            self.assertEqual(out.read_text(encoding="utf-8"), "你好 世界")
        failing = json.dumps(
            [sys.executable, "-c", "import sys; sys.stderr.buffer.write(bytes([0x96])); sys.exit(3)"]
        )
        with self.assertRaisesRegex(RuntimeError, "rc=3"):
            relay.send_to_feishu("x", env={"NOTIFY_SEND_ARGV": failing})

    def test_command_outlet_forces_python_child_utf8_io(self):
        import sys

        probe = (
            "import os,sys; "
            "assert os.environ.get('PYTHONUTF8') == '1'; "
            "assert os.environ.get('PYTHONIOENCODING') == 'utf-8'; "
            "assert sys.flags.utf8_mode == 1; "
            "assert sys.stdout.encoding.lower() == 'utf-8'; "
            "assert sys.stderr.encoding.lower() == 'utf-8'; "
            "print(sys.argv[1])"
        )
        argv = json.dumps([sys.executable, "-c", probe, "{text}"])
        relay.send_to_feishu("你好 世界", env={"NOTIFY_SEND_ARGV": argv})


class RelayHttpTests(unittest.TestCase):
    def _run_server(self, sender):
        server = ThreadingHTTPServer(("127.0.0.1", 0), relay.make_handler(sender=sender))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server, server.server_address[1]

    def test_post_forwards_formatted_text(self):
        sent = []
        server, port = self._run_server(sent.append)
        try:
            payload = json.dumps({"ticketId": "t-1", "title": "标题"}).encode("utf-8")
            request = urllib.request.Request(
                f"http://127.0.0.1:{port}/", data=payload, headers={"Content-Type": "application/json"}
            )
            with urllib.request.urlopen(request, timeout=5) as response:
                self.assertEqual(response.status, 200)
            self.assertEqual(len(sent), 1)
            self.assertIn("标题（t-1）", sent[0])
        finally:
            server.shutdown()
            server.server_close()

    def test_oversized_payload_rejected_413(self):
        sent = []
        server, port = self._run_server(sent.append)
        try:
            big = b'{"title": "' + b"x" * (relay.MAX_BODY_BYTES + 1) + b'"}'
            request = urllib.request.Request(f"http://127.0.0.1:{port}/", data=big)
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(request, timeout=5)
            self.assertEqual(ctx.exception.code, 413)
            self.assertEqual(sent, [])
        finally:
            server.shutdown()
            server.server_close()

    def test_sender_failure_returns_502(self):
        def broken(_text):
            raise RuntimeError("boom")

        server, port = self._run_server(broken)
        try:
            request = urllib.request.Request(f"http://127.0.0.1:{port}/", data=b"{}")
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(request, timeout=5)
            self.assertEqual(ctx.exception.code, 502)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
