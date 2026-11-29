#!/usr/bin/env python3
"""vibeloop 通知中继：接收 vibeloop 的 notify webhook，转发为飞书消息。

vibeloop 的 notify.mode=webhook 会把工单合并回执 POST 到配置的 URL；
本脚本在 127.0.0.1 接住它，格式化为中文文本后发往飞书。出口三选一（按环境变量优先级自动选择）：

  1) NOTIFY_SEND_ARGV                        JSON argv 模板，{text} 会被替换为消息正文，
     例：["lark-cli","im","+messages-send","--as","bot","--user-id","ou_x","--text","{text}"]
     （凭证解密交给外部 CLI，本脚本不接触 secret）
  2) FEISHU_WEBHOOK_URL                      飞书群自定义机器人 webhook
  3) FEISHU_APP_ID + FEISHU_APP_SECRET
     + FEISHU_CHAT_ID                        企业自建应用 im/v1/messages API

用法：python3 scripts/vibeloop_notify_relay.py [--port 8124]
部署：与 vibeloop serve 同机，systemd 常驻；vibeloop.yaml 里
      notify: { mode: webhook, url: "http://127.0.0.1:8124/" }

注意：payload 里的 contact 是报告者联系方式（PII），只应发往创始人/内测群，
      本脚本不落盘、不打印 token。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

logger = logging.getLogger("vibeloop.relay")

FEISHU_TOKEN_URL = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
FEISHU_MESSAGE_URL = "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type={receive_id_type}"
MAX_BODY_BYTES = 64 * 1024  # vibeloop 回执很小；超限直接拒绝，防误配/滥用打爆内存


def format_notification(payload: dict) -> str:
    """把 vibeloop 合并回执格式化成给报告者/内测群看的中文消息（纯函数，可单测）。"""
    title = payload.get("title") or "（无标题）"
    ticket_id = payload.get("ticketId") or "?"
    lines = [f"【Paper Edit Studio 反馈闭环】修复已合并 ✅", f"工单：{title}（{ticket_id}）"]
    if payload.get("fixSummary"):
        lines.append(f"修复摘要：{payload['fixSummary']}")
    if payload.get("version"):
        lines.append(f"请更新到版本 {payload['version']} 后验证")
    if payload.get("confirmUrl"):
        lines.append(f"验证确认链接（请转发给报告者本人）：{payload['confirmUrl']}")
    lines.append(f"报告者联系方式：{payload.get('contact') or '未留'}")
    return "\n".join(lines)


def build_feishu_webhook_body(text: str) -> bytes:
    return json.dumps({"msg_type": "text", "content": {"text": text}}, ensure_ascii=False).encode("utf-8")


def build_feishu_message_body(text: str, chat_id: str) -> bytes:
    return json.dumps(
        {"receive_id": chat_id, "msg_type": "text", "content": json.dumps({"text": text}, ensure_ascii=False)},
        ensure_ascii=False,
    ).encode("utf-8")


def _post_json(url: str, body: bytes, headers: dict | None = None) -> dict:
    request = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json", **(headers or {})}, method="POST"
    )
    with urllib.request.urlopen(request, timeout=8) as response:
        return json.loads(response.read().decode("utf-8"))


def send_via_command(text: str, argv_template: str) -> None:
    argv = [str(part).replace("{text}", text) for part in json.loads(argv_template)]
    command_env = os.environ.copy()
    command_env.update({"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"})
    result = subprocess.run(
        argv, capture_output=True, text=True, encoding="utf-8", errors="replace", env=command_env, timeout=30
    )
    if result.returncode != 0 or '"ok": false' in result.stdout:
        raise RuntimeError(f"发送命令失败：rc={result.returncode} out={result.stdout[-300:]} err={result.stderr[-300:]}")


def send_to_feishu(text: str, env: dict | None = None) -> None:
    env = env if env is not None else os.environ
    if env.get("NOTIFY_SEND_ARGV"):
        return send_via_command(text, env["NOTIFY_SEND_ARGV"])
    webhook_url = env.get("FEISHU_WEBHOOK_URL")
    if webhook_url:
        result = _post_json(webhook_url, build_feishu_webhook_body(text))
        if result.get("code") not in (0, None):
            raise RuntimeError(f"飞书群机器人拒绝：{result}")
        return
    app_id, app_secret, chat_id = env.get("FEISHU_APP_ID"), env.get("FEISHU_APP_SECRET"), env.get("FEISHU_CHAT_ID")
    if not (app_id and app_secret and chat_id):
        raise RuntimeError("未配置飞书出口：需要 FEISHU_WEBHOOK_URL，或 FEISHU_APP_ID+FEISHU_APP_SECRET+FEISHU_CHAT_ID")
    receive_id_type = env.get("FEISHU_RECEIVE_ID_TYPE", "chat_id")  # 群=chat_id；私聊创始人=open_id
    token_result = _post_json(FEISHU_TOKEN_URL, json.dumps({"app_id": app_id, "app_secret": app_secret}).encode("utf-8"))
    token = token_result.get("tenant_access_token")
    if not token:
        raise RuntimeError(f"获取 tenant_access_token 失败：code={token_result.get('code')}")
    url = FEISHU_MESSAGE_URL.format(receive_id_type=receive_id_type)
    result = _post_json(url, build_feishu_message_body(text, chat_id), {"Authorization": f"Bearer {token}"})
    if result.get("code") != 0:
        raise RuntimeError(f"飞书发消息失败：code={result.get('code')} msg={result.get('msg')}")


def make_handler(sender=send_to_feishu):
    class RelayHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:  # noqa: N802 - http.server 约定。
            try:
                length = int(self.headers.get("Content-Length", "0") or 0)
                if length > MAX_BODY_BYTES:
                    return self._respond(413, {"ok": False, "error": "payload too large"})
                payload = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
                sender(format_notification(payload))
                logger.info("已转发通知：ticket=%s", payload.get("ticketId"))
                self._respond(200, {"ok": True})
            except Exception as exc:  # noqa: BLE001 - 转发失败要让 vibeloop 记 notifyFailed。
                logger.exception("转发失败")
                self._respond(502, {"ok": False, "error": str(exc)})

        def _respond(self, status: int, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args) -> None:  # noqa: A002 - 基类签名。
            return

    return RelayHandler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="vibeloop → 飞书通知中继")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=int(os.environ.get("VIBELOOP_RELAY_PORT", "8124")))
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    server = ThreadingHTTPServer((args.host, args.port), make_handler())
    logger.info("通知中继已启动 http://%s:%s/", args.host, args.port)
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
