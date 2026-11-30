from __future__ import annotations

import array
import http.client
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from unittest.mock import patch

from cutpoint_lab.contracts import SCHEMA_HANDOFF, atomic_write_json, file_sha256
from cutpoint_lab.polish.copy_sheet import (
    apply_copy_sheet,
    export_copy_sheet,
    verify_copy_confirmation,
)
from cutpoint_lab.polish.orchestrator import PolishOrchestrator, compute_bgm_confirm_sha256 as orch_bgm_sha
from cutpoint_lab.studio import server as server_module
from cutpoint_lab.studio.config import EnvStore
from cutpoint_lab.studio.server import StudioApplication, bind_server
from cutpoint_lab.studio.workspace import Workspace
from cutpoint_lab.style_pack import compute_bgm_confirm_sha256 as shared_bgm_sha


def _ffmpeg_bin() -> str:
    return shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"


def _make_wav(path: Path, *, freq_hz: float = 220.0, duration_s: float = 7.0) -> Path:
    cmd = [
        _ffmpeg_bin(),
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency={freq_hz}:sample_rate=48000:duration={duration_s}",
        "-c:a",
        "pcm_s16le",
        "-ar",
        "48000",
        "-ac",
        "2",
        str(path),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return path


def _make_tiny_mp4(path: Path, *, duration_s: float = 3.0, freq_hz: float = 240.0) -> Path:
    cmd = [
        _ffmpeg_bin(),
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c=#223344:s=360x640:r=24:d={duration_s}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency={freq_hz}:sample_rate=48000:duration={duration_s}",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "96k",
        "-shortest",
        str(path),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return path


def _measure_tone_db(audio_path: Path, *, start_s: float, end_s: float, center_hz: float) -> float:
    """解码音频窗并以 Hann 窗单频 DFT 实测目标频点能量（dBFS）。"""
    proc = subprocess.run(
        [
            _ffmpeg_bin(),
            "-v",
            "error",
            "-i",
            str(audio_path),
            "-af",
            f"atrim=start={start_s:.4f}:end={end_s:.4f},asetpts=PTS-STARTPTS,aformat=channel_layouts=mono",
            "-ar",
            "48000",
            "-ac",
            "1",
            "-f",
            "s16le",
            "-",
        ],
        check=True,
        capture_output=True,
    )
    samples = array.array("h")
    samples.frombytes(proc.stdout)
    n = len(samples)
    if n < 64:
        return -120.0
    omega = 2.0 * math.pi * center_hz / 48000.0
    two_pi_over_n = 2.0 * math.pi / (n - 1)
    re_sum = 0.0
    im_sum = 0.0
    win_sum = 0.0
    for idx, s in enumerate(samples):
        w = 0.5 * (1.0 - math.cos(two_pi_over_n * idx))
        val = (s / 32768.0) * w
        angle = omega * idx
        re_sum += val * math.cos(angle)
        im_sum -= val * math.sin(angle)
        win_sum += w
    rms = (2.0 * math.hypot(re_sum, im_sum) / max(1e-9, win_sum)) / math.sqrt(2.0)
    return 20.0 * math.log10(max(1e-6, rms))


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"} if data is not None else {}
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def _http_bytes(url: str, *, extra_headers: dict[str, str] | None = None) -> tuple[int, bytes, str]:
    req = urllib.request.Request(url, headers=extra_headers or {}, method="GET")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.status, resp.read(), str(resp.headers.get("Content-Type") or "")


def _http_error(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    try:
        _http_json(url, method=method, payload=payload, extra_headers=extra_headers)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            body = {"raw": raw}
        return exc.code, body
    raise AssertionError(f"Expected HTTP error for {method} {url}")


class StudioGate2BgmApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.workspace = Workspace(self.root / "workspace")
        self.env_store = EnvStore(self.root / ".env")
        self.app = StudioApplication(
            self.workspace,
            auto_ai=False,
            env_store=self.env_store,
            api_vault_path=self.root / "missing-vault.env",
        )
        self.server, self.port = bind_server(self.app, host="127.0.0.1", port=0)
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

        # 创建一个带本地人声源的最小项目
        self.speech_wav = _make_wav(self.root / "speech.wav", freq_hz=240.0, duration_s=7.0)
        self.outside_wav = _make_wav(self.root / "outside_secret.wav", freq_hz=880.0, duration_s=3.0)
        self.project = self.workspace.create_project(
            name="gate2-demo",
            source_path=self.speech_wav,
            imported_via="path",
        )
        # 授权项目内 BGM 素材（落在 project.dir/assets/ 内）
        assets_dir = self.project.dir / "assets"
        assets_dir.mkdir(parents=True, exist_ok=True)
        self.bgm_wav = _make_wav(assets_dir / "bgm.wav", freq_hz=520.0, duration_s=5.0)
        self.bgm_act2_wav = _make_wav(assets_dir / "bgm_act2.wav", freq_hz=660.0, duration_s=5.0)

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self._tmp.cleanup()

    def _confirm_gate2_copy_sheet(self, cut: str = "default") -> tuple[Path, Path, str]:
        polish_dir = self.project.cut_dir(cut) / "polish"
        polish_dir.mkdir(parents=True, exist_ok=True)
        draft_spec_path = polish_dir / "polish_spec.json"
        compiled_spec_path = polish_dir / "polish_spec.compiled.json"
        sheet_path = polish_dir / "画面文字编订.md"

        draft_spec = {
            "schema": "talkcut.polish_spec/v1",
            "project_id": self.project.id,
            "aspect": "9:16",
            "title": "三步拆解高效剪辑工作流",
            "chapters": [{"id": "ch_1", "title": "核心方法", "start_ms": 0, "end_ms": 6000}],
            "cards": [],
            "subtitles": [{"id": "s1", "start_ms": 0, "end_ms": 3000, "text": "今天分享三个实用技巧"}],
            "cover": {
                "headline": "三步拆解高效剪辑",
                "subheadline": "实测可用的工作流",
                "tag": "方法论",
            },
        }
        atomic_write_json(draft_spec_path, draft_spec)
        export_copy_sheet(draft_spec, sheet_path)
        res = apply_copy_sheet(
            draft_spec_path,
            sheet_path,
            approval="test-gate2-approved",
            accept_default=True,
            compiled_out_path=compiled_spec_path,
        )
        return compiled_spec_path, sheet_path, str(res["copy_sheet_sha256"])

    def test_01_get_style_packs_returns_builtin_packs_scenes_and_tweaks(self) -> None:
        status, data = _http_json(f"{self.base_url}/api/style-packs")
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])

        packs = data["style_packs"]
        self.assertGreaterEqual(len(packs), 3)
        pack_ids = {p["pack_id"] for p in packs}
        self.assertTrue(
            {"dense-knowledge-v2", "ceibs-cinema-restraint", "supplier-talking-head-v1"}.issubset(pack_ids)
        )

        scenes = data["scene_formats"]
        self.assertGreaterEqual(len(scenes), 5)
        scene_ids = {s["scene_id"] for s in scenes}
        self.assertIn("solo-talking-head", scene_ids)
        self.assertIn("multi-person-interview", scene_ids)

        tweaks = data["tweak_groups"]
        self.assertEqual(len(tweaks), 5)
        self.assertEqual([g["group"] for g in tweaks], ["camera", "text", "audio", "broll", "pacing"])

    def test_02_style_state_persistence_and_optimistic_lock_409(self) -> None:
        url = f"{self.base_url}/api/projects/{self.project.id}/polish/style-state?cut=default"
        status, initial = _http_json(url)
        self.assertEqual(status, 200)
        self.assertTrue(initial["ok"])
        self.assertTrue(initial["state_sha256"])
        self.assertIn("effective_plan", initial)
        self.assertIn("bgm_config", initial)

        # 第一次保存携带有效 base_sha256
        status, updated = _http_json(
            url,
            method="POST",
            payload={
                "base_sha256": initial["state_sha256"],
                "scene": "multi-person-interview",
                "pack_id": "ceibs-cinema-restraint",
                "tweaks": {
                    "camera": {"motion": "static"},
                    "pacing": {"pause_retention": "reflective"},
                },
                "bgm_config": {
                    "gain_mode": "macro_swell",
                    "bgm_volume_db": -20.0,
                    "bgm_path": str(self.bgm_wav),
                    "no_bgm": False,
                },
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(updated["pack_id"], "ceibs-cinema-restraint")
        self.assertEqual(updated["scene"], "multi-person-interview")
        self.assertEqual(updated["bgm_config"]["gain_mode"], "macro_swell")
        self.assertEqual(updated["bgm_config"]["bgm_volume_db"], -20.0)
        self.assertNotEqual(updated["state_sha256"], initial["state_sha256"])

        # 持久化落盘校验
        disk_path = self.project.cut_dir("default") / "polish_style_state.json"
        self.assertTrue(disk_path.is_file())

        # 用过期的 base_sha256 再次提交必须返回 409 Conflict 并附 latest_state 与 current_sha256
        err_status, err_body = _http_error(
            url,
            method="POST",
            payload={
                "base_sha256": initial["state_sha256"],
                "pack_id": "dense-knowledge-v2",
            },
        )
        self.assertEqual(err_status, 409)
        self.assertFalse(err_body.get("ok", True))
        self.assertEqual(err_body.get("current_sha256"), updated["state_sha256"])
        self.assertIsInstance(err_body.get("latest_state"), dict)
        self.assertEqual(err_body["latest_state"]["pack_id"], "ceibs-cinema-restraint")

    def test_03_bgm_changes_and_confirm_never_invalidate_copy_confirmation(self) -> None:
        compiled_spec_path, sheet_path, copy_sha = self._confirm_gate2_copy_sheet("default")
        self.assertEqual(
            verify_copy_confirmation(compiled_spec_path, sheet_path)["status"],
            "confirmed",
        )

        style_url = f"{self.base_url}/api/projects/{self.project.id}/polish/style-state?cut=default"
        confirm_url = f"{self.base_url}/api/projects/{self.project.id}/polish/bgm-confirm?cut=default"
        status_url = f"{self.base_url}/api/projects/{self.project.id}/polish/status?cut=default"

        _, st0 = _http_json(style_url)
        self.assertTrue(st0["copy_confirmed"])
        self.assertEqual(st0["copy_confirm_sha256"], copy_sha)
        self.assertFalse(st0["bgm_confirmed"])

        # 修改 BGM 配置并保存
        _, st1 = _http_json(
            style_url,
            method="POST",
            payload={
                "base_sha256": st0["state_sha256"],
                "pack_id": "supplier-talking-head-v1",
                "bgm_config": {
                    "bgm_path": str(self.bgm_wav),
                    "gain_mode": "sidechain",
                    "bgm_volume_db": -16.0,
                    "no_bgm": False,
                },
            },
        )
        self.assertTrue(st1["copy_confirmed"])
        self.assertEqual(st1["copy_confirm_sha256"], copy_sha)

        # 独立锁定有曲目的 BGM
        _, st2 = _http_json(
            confirm_url,
            method="POST",
            payload={"base_sha256": st1["state_sha256"]},
        )
        self.assertTrue(st2["bgm_confirmed"])
        self.assertTrue(st2["bgm_confirm_sha256"])
        self.assertTrue(st2["copy_confirmed"])
        self.assertEqual(st2["copy_confirm_sha256"], copy_sha)

        # 再改为 no_bgm=True（本片不用背景音乐）并独立锁定
        _, st3 = _http_json(
            confirm_url,
            method="POST",
            payload={
                "base_sha256": st2["state_sha256"],
                "no_bgm": True,
            },
        )
        self.assertTrue(st3["bgm_confirmed"])
        self.assertTrue(st3["bgm_config"]["no_bgm"])
        self.assertEqual(st3["bgm_config"]["bgm_mode"], "none")
        self.assertTrue(st3["copy_confirmed"])
        self.assertEqual(st3["copy_confirm_sha256"], copy_sha)

        # 验证底层 Gate 2 文案核验仍为 confirmed 且未失效
        copy_check = verify_copy_confirmation(compiled_spec_path, sheet_path)
        self.assertEqual(copy_check["status"], "confirmed")
        self.assertTrue(copy_check["ok"])
        self.assertEqual(copy_check["copy_sheet_sha256"], copy_sha)

        # 验证 get_polish_status 附带 bgm_confirmed 与 selected_style_pack
        _, polish_status = _http_json(status_url)
        self.assertTrue(polish_status["bgm_confirmed"])
        self.assertEqual(polish_status["selected_style_pack"], "supplier-talking-head-v1")
        self.assertTrue(polish_status["copy_confirmed"])
        self.assertEqual(polish_status["copy_confirm_sha256"], copy_sha)

        # 验证 bgm-confirm 同样受乐观并发锁保护
        err_status, _ = _http_error(
            confirm_url,
            method="POST",
            payload={"base_sha256": st1["state_sha256"], "no_bgm": True},
        )
        self.assertEqual(err_status, 409)

    def test_04_bgm_preview_5s_e2e_and_path_traversal_guard(self) -> None:
        preview_url = f"{self.base_url}/api/projects/{self.project.id}/polish/bgm-preview-5s?cut=default"
        env = dict(os.environ)
        env["CUTPOINT_PLUGIN_PYTHON_SFX_ENGINE"] = sys.executable

        with patch.dict(os.environ, env, clear=True):
            status, res = _http_json(
                preview_url,
                method="POST",
                payload={
                    "bgm_path": str(self.bgm_wav),
                    "start_ms": 500,
                    "duration_ms": 5000,
                    "gain_mode": "static",
                    "bgm_volume_db": -18.0,
                },
            )
        self.assertEqual(status, 200)
        self.assertTrue(res["ok"])
        self.assertTrue(res["filename"].endswith(".m4a"))
        self.assertIn("/polish/bgm-preview/", res["audio_url"])
        self.assertIsNotNone(res.get("measured_lufs"))
        self.assertLessEqual(float(res["measured_tp_dbtp"]), -1.0)

        # 通过 GET 端点拉回真实音频字节流
        get_status, raw_bytes, content_type = _http_bytes(f"{self.base_url}{res['audio_url']}")
        self.assertEqual(get_status, 200)
        self.assertGreater(len(raw_bytes), 4096)
        self.assertTrue(
            "audio" in content_type or "mp4" in content_type or "octet-stream" in content_type,
            f"Unexpected content_type={content_type}",
        )

        # 防路径穿越测试（../ 与 URL 编码 %2e%2e%2f）
        for bad_name in (
            "../polish_style_state.json",
            "%2e%2e%2fpolish_style_state.json",
            "..%5cpolish_style_state.json",
            "sub/escape.m4a",
            "receipt.json",
        ):
            code, err = _http_error(
                f"{self.base_url}/api/projects/{self.project.id}/polish/bgm-preview/{bad_name}?cut=default"
            )
            self.assertEqual(code, 403, f"路径穿越或非音频后缀未被 403 拦截: {bad_name} -> {code} {err}")

        # P2-01：响应不泄露本机绝对路径，且内部回执不在可下载 bgm_previews 目录中
        self.assertNotIn("output_path", res)
        self.assertNotIn("bgm_path", res)
        preview_dir = self.project.cut_dir("default") / "polish" / "bgm_previews"
        self.assertEqual(list(preview_dir.glob("*.json")), [])

    def test_05_p0_01_blocks_unauthorized_bgm_paths_symlinks_and_bad_extensions_with_403(self) -> None:
        preview_url = f"{self.base_url}/api/projects/{self.project.id}/polish/bgm-preview-5s?cut=default"
        style_url = f"{self.base_url}/api/projects/{self.project.id}/polish/style-state?cut=default"
        confirm_url = f"{self.base_url}/api/projects/{self.project.id}/polish/bgm-confirm?cut=default"
        _, st0 = _http_json(style_url)

        # 在项目内放一个指向项目外未授权音频的符号链接
        symlink_escape = self.project.dir / "assets" / "escaped_symlink.wav"
        symlink_escape.symlink_to(self.outside_wav)
        bad_ext_file = self.project.dir / "assets" / "not_audio.txt"
        bad_ext_file.write_text("secret", encoding="utf-8")

        with patch("cutpoint_lab.studio.server.run_plugin") as mock_run_plugin:
            for bad_path in (str(self.outside_wav), str(symlink_escape), str(bad_ext_file)):
                code, _ = _http_error(
                    preview_url,
                    method="POST",
                    payload={"bgm_path": bad_path, "start_ms": 0, "duration_ms": 3000},
                )
                self.assertEqual(code, 403, f"preview-5s 未以 403 拦截越界路径: {bad_path}")

                code_seg, _ = _http_error(
                    preview_url,
                    method="POST",
                    payload={
                        "bgm_segments": [
                            {"start_ms": 0, "end_ms": 4000, "track_path": bad_path},
                        ],
                        "start_ms": 0,
                        "duration_ms": 3000,
                    },
                )
                self.assertEqual(code_seg, 403, f"bgm_segments 未以 403 拦截越界路径: {bad_path}")

                code_save, _ = _http_error(
                    style_url,
                    method="POST",
                    payload={
                        "base_sha256": st0["state_sha256"],
                        "bgm_config": {"bgm_path": bad_path, "no_bgm": False},
                    },
                )
                self.assertEqual(code_save, 403, f"style-state 未以 403 拦截越界路径: {bad_path}")

                code_confirm, _ = _http_error(
                    confirm_url,
                    method="POST",
                    payload={
                        "base_sha256": st0["state_sha256"],
                        "bgm_path": bad_path,
                        "no_bgm": False,
                    },
                )
                self.assertEqual(code_confirm, 403, f"bgm-confirm 未以 403 拦截越界路径: {bad_path}")

            mock_run_plugin.assert_not_called()

    def test_06_p1_01_blocks_project_id_and_brand_id_traversal_with_403(self) -> None:
        # 创建外部兄弟目录模拟另一工作区项目
        sibling_proj = self.root / "sibling_project"
        sibling_proj.mkdir(parents=True, exist_ok=True)
        atomic_write_json(sibling_proj / "state.json", {"id": "sibling_project", "name": "sibling"})

        for bad_pid in ("%2e%2e%2fsibling_project", "..%5csibling_project"):
            code, _ = _http_error(f"{self.base_url}/api/projects/{bad_pid}/polish/style-state")
            self.assertEqual(code, 403, f"越界 project_id 未被 403 拦截: {bad_pid}")

        style_url = f"{self.base_url}/api/projects/{self.project.id}/polish/style-state?cut=default"
        _, st0 = _http_json(style_url)
        code, _ = _http_error(
            style_url,
            method="POST",
            payload={"base_sha256": st0["state_sha256"], "brand_id": "../escape-brand"},
        )
        self.assertEqual(code, 403)

    def test_07_p1_02_preview_uses_handoff_edited_media_never_raw_source_and_picks_active_segment(self) -> None:
        cut_dir = self.project.cut_dir("default")
        cut_dir.mkdir(parents=True, exist_ok=True)
        edited_wav = _make_wav(cut_dir / "edited_redacted.wav", freq_hz=410.0, duration_s=10.0)
        handoff_path = cut_dir / "handoff.json"
        atomic_write_json(
            handoff_path,
            {
                "schema": "talkcut.handoff/v1",
                "mode": "from_talkcut",
                "project_id": self.project.id,
                "cut_name": "default",
                "edited": {"video_rel_path": "edited_redacted.wav"},
            },
        )

        preview_url = f"{self.base_url}/api/projects/{self.project.id}/polish/bgm-preview-5s?cut=default"
        captured_payloads: list[dict[str, Any]] = []

        def _fake_run_plugin(name, args, *, input_payload, output_path, repo_root):
            captured_payloads.append(dict(input_payload))
            out_p = Path(input_payload["output_path"])
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_bytes(b"fake-m4a-bytes" * 400)
            from types import SimpleNamespace
            return SimpleNamespace(
                ok=True,
                error=None,
                output_data={"measured_lufs": -16.0, "measured_tp_dbtp": -1.5},
            )

        with patch("cutpoint_lab.studio.server.run_plugin", side_effect=_fake_run_plugin):
            status, res = _http_json(
                preview_url,
                method="POST",
                payload={
                    "start_ms": 6000,
                    "duration_ms": 5000,
                    "bgm_mode": "segmented",
                    "bgm_segments": [
                        {"segment_id": "act1", "start_ms": 0, "end_ms": 5000, "track_path": str(self.bgm_wav)},
                        {"segment_id": "act2", "start_ms": 5000, "end_ms": 12000, "track_path": str(self.bgm_act2_wav)},
                    ],
                },
            )
        self.assertEqual(status, 200)
        self.assertEqual(len(captured_payloads), 1)
        self.assertEqual(Path(captured_payloads[0]["speech_audio"]).resolve(), edited_wav.resolve())
        self.assertEqual(Path(captured_payloads[0]["bgm_path"]).resolve(), self.bgm_act2_wav.resolve())
        self.assertEqual(len(captured_payloads[0]["bgm_segments"]), 2)
        self.assertEqual(res["bgm_filename"], "bgm_act2.wav")

        # 若精剪/脱敏文件缺失，严禁绕回未脱敏原始底片 self.speech_wav
        edited_wav.unlink()
        code, err = _http_error(
            preview_url,
            method="POST",
            payload={"bgm_path": str(self.bgm_wav), "start_ms": 0, "duration_ms": 3000},
        )
        self.assertEqual(code, 400)
        self.assertIn("拒绝回退", str(err.get("error") or ""))

    def test_08_p1_03_bgm_lock_invalidates_on_file_content_change_and_blocks_render_board(self) -> None:
        style_url = f"{self.base_url}/api/projects/{self.project.id}/polish/style-state?cut=default"
        confirm_url = f"{self.base_url}/api/projects/{self.project.id}/polish/bgm-confirm?cut=default"
        handoff_url = f"{self.base_url}/api/projects/{self.project.id}/polish/handoff?cut=default"

        _, st0 = _http_json(style_url)
        _, st1 = _http_json(
            confirm_url,
            method="POST",
            payload={
                "base_sha256": st0["state_sha256"],
                "bgm_path": str(self.bgm_wav),
                "no_bgm": False,
            },
        )
        self.assertTrue(st1["bgm_confirmed"])

        # 同路径原地替换音频内容 -> bgm_confirmed 必须立即失效
        _make_wav(self.bgm_wav, freq_hz=777.0, duration_s=4.0)
        _, st2 = _http_json(style_url)
        self.assertFalse(st2["bgm_confirmed"])

        # 准备最小 handoff.json 与已锁文案，提交 render_board 必须被音乐锁拦截（waiting_bgm_gate）
        cut_dir = self.project.cut_dir("default")
        cut_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_json(
            cut_dir / "handoff.json",
            {
                "schema": "talkcut.handoff/v1",
                "mode": "from_talkcut",
                "project_id": self.project.id,
                "cut_name": "default",
                "edited": {"video_rel_path": "edited.wav"},
            },
        )
        self._confirm_gate2_copy_sheet("default")

        with patch("cutpoint_lab.studio.server.PolishOrchestrator.render") as mock_render:
            status, handoff_res = _http_json(
                handoff_url,
                method="POST",
                payload={"stop_at": "render_board", "sync": True},
            )
        self.assertEqual(status, 200)
        self.assertEqual(handoff_res["status"], "waiting_bgm_gate")
        self.assertEqual(handoff_res["stage"], "bgm_gate")
        mock_render.assert_not_called()

    def test_09_p1_04_missing_base_sha256_returns_428_and_cross_instance_cas_conflicts(self) -> None:
        style_url = f"{self.base_url}/api/projects/{self.project.id}/polish/style-state?cut=default"
        confirm_url = f"{self.base_url}/api/projects/{self.project.id}/polish/bgm-confirm?cut=default"

        # 缺失或空白 base_sha256 必须返回 428
        for payload in ({"pack_id": "ceibs-cinema-restraint"}, {"base_sha256": "   ", "pack_id": "ceibs-cinema-restraint"}):
            code, _ = _http_error(style_url, method="POST", payload=payload)
            self.assertEqual(code, 428)
        code_c, _ = _http_error(confirm_url, method="POST", payload={"no_bgm": True})
        self.assertEqual(code_c, 428)

        # 两个独立 StudioApplication 实例共享同一 workspace，同时基于同一旧版本写入
        app2 = StudioApplication(
            Workspace(self.root / "workspace"),
            auto_ai=False,
            env_store=self.env_store,
            api_vault_path=self.root / "missing-vault.env",
        )
        proj2 = app2.workspace.get(self.project.id)
        self.assertIsNotNone(proj2)
        st_a = self.app.get_polish_style_state(self.project, cut="default")
        st_b = app2.get_polish_style_state(proj2, cut="default")
        self.assertEqual(st_a["state_sha256"], st_b["state_sha256"])

        self.app.update_polish_style_state(
            self.project,
            {"base_sha256": st_a["state_sha256"], "pack_id": "ceibs-cinema-restraint"},
            cut="default",
        )
        from cutpoint_lab.studio.server import ConflictError
        with self.assertRaises(ConflictError):
            app2.update_polish_style_state(
                proj2,
                {"base_sha256": st_b["state_sha256"], "pack_id": "supplier-talking-head-v1"},
                cut="default",
            )

    def test_10_p1_05_audio_dry_tweak_clears_previous_bgm_instead_of_clobbering(self) -> None:
        style_url = f"{self.base_url}/api/projects/{self.project.id}/polish/style-state?cut=default"
        _, st0 = _http_json(style_url)
        _, st1 = _http_json(
            style_url,
            method="POST",
            payload={
                "base_sha256": st0["state_sha256"],
                "bgm_config": {"bgm_path": str(self.bgm_wav), "no_bgm": False, "gain_mode": "sidechain"},
            },
        )
        self.assertEqual(Path(st1["bgm_config"]["bgm_path"]).resolve(), self.bgm_wav.resolve())

        # 切换微调为「纯人声干声」：面板与落盘 bgm_config 必须同步归零曲目
        _, st2 = _http_json(
            style_url,
            method="POST",
            payload={
                "base_sha256": st1["state_sha256"],
                "tweaks": {"audio": {"style": "dry"}},
            },
        )
        self.assertTrue(st2["bgm_config"]["no_bgm"])
        self.assertEqual(st2["bgm_config"]["bgm_mode"], "none")
        self.assertIsNone(st2["bgm_config"]["bgm_path"])
        self.assertEqual(st2["bgm_config"]["bgm_segments"], [])

    def test_11_single_track_preview_5s_with_empty_segments_mixes_real_bgm_energy(self) -> None:
        """回归修复 #3：单曲试听同时传 bgm_segments=[] 时，5 秒试听必须真正混入单曲配乐而非退化为纯人声。"""
        preview_url = f"{self.base_url}/api/projects/{self.project.id}/polish/bgm-preview-5s?cut=default"
        bgm_hi = _make_wav(self.project.dir / "assets" / "bgm_2800hz.wav", freq_hz=2800.0, duration_s=5.0)
        env = dict(os.environ)
        env["CUTPOINT_PLUGIN_PYTHON_SFX_ENGINE"] = sys.executable

        with patch.dict(os.environ, env, clear=True):
            status_on, res_on = _http_json(
                preview_url,
                method="POST",
                payload={
                    "bgm_path": str(bgm_hi),
                    "bgm_segments": [],
                    "no_bgm": False,
                    "bgm_mode": "single",
                    "start_ms": 500,
                    "duration_ms": 3000,
                    "gain_mode": "static",
                    "bgm_volume_db": -12.0,
                },
            )
            status_off, res_off = _http_json(
                preview_url,
                method="POST",
                payload={
                    "bgm_path": str(bgm_hi),
                    "bgm_segments": [],
                    "no_bgm": True,
                    "start_ms": 500,
                    "duration_ms": 3000,
                    "gain_mode": "static",
                },
            )
        self.assertEqual(status_on, 200)
        self.assertEqual(status_off, 200)

        _, bytes_on, _ = _http_bytes(f"{self.base_url}{res_on['audio_url']}")
        _, bytes_off, _ = _http_bytes(f"{self.base_url}{res_off['audio_url']}")
        on_path = self.root / "single_preview_on.m4a"
        off_path = self.root / "single_preview_off.m4a"
        on_path.write_bytes(bytes_on)
        off_path.write_bytes(bytes_off)

        bgm_db_on = _measure_tone_db(on_path, start_s=0.6, end_s=2.0, center_hz=2800.0)
        bgm_db_off = _measure_tone_db(off_path, start_s=0.6, end_s=2.0, center_hz=2800.0)
        self.assertGreater(bgm_db_on, -42.0, f"单曲 5 秒试听未测到 2800Hz BGM 能量: {bgm_db_on:.2f} dBFS")
        self.assertGreater(
            bgm_db_on - bgm_db_off,
            25.0,
            f"单曲试听与无音乐对照在 2800Hz 能量差不足: on={bgm_db_on:.2f}, off={bgm_db_off:.2f}",
        )

    def test_12_cross_branch_bgm_confirm_sha256_single_plus_segments_and_orchestrator_render_e2e(self) -> None:
        """回归修复 #4：Studio 与 Orchestrator 共享 compute_bgm_confirm_sha256，单曲+曲段并存及关乐后重开均 100% 放行。"""
        self.assertIs(orch_bgm_sha, shared_bgm_sha)
        style_url = f"{self.base_url}/api/projects/{self.project.id}/polish/style-state?cut=default"
        confirm_url = f"{self.base_url}/api/projects/{self.project.id}/polish/bgm-confirm?cut=default"

        cut_dir = self.project.cut_dir("default")
        cut_dir.mkdir(parents=True, exist_ok=True)
        edited_mp4 = _make_tiny_mp4(cut_dir / "edited.mp4", duration_s=3.0, freq_hz=240.0)
        edited_srt = cut_dir / "edited.srt"
        edited_srt.write_text("1\n00:00:00,000 --> 00:00:02,800\n测试口播内容\n", encoding="utf-8")
        handoff_path = cut_dir / "handoff.json"
        atomic_write_json(
            handoff_path,
            {
                "schema_version": SCHEMA_HANDOFF,
                "mode": "from_talkcut",
                "project_id": self.project.id,
                "cut_name": "default",
                "source": {
                    "path": str(edited_mp4),
                    "duration_ms": 3000,
                    "width": 360,
                    "height": 640,
                    "fps": 24.0,
                },
                "edited": {
                    "video_rel_path": edited_mp4.name,
                    "srt_rel_path": edited_srt.name,
                    "sha256": file_sha256(edited_mp4),
                    "duration_ms": 3000,
                    "width": 360,
                    "height": 640,
                    "fps": 24.0,
                },
                "audio": {"sample_rate": 48000, "channels": 2, "measured_lufs": -16.0},
                "pacing": {"speed": 1.0},
                "theme": {"title": "跨分支集成验证", "subtitle": "Studio→Orchestrator"},
                "speakers": [{"speaker_id": "spk_0", "label": "主讲", "total_ms": 3000, "ratio": 1.0}],
                "chapters": [{"chapter_id": "ch_01", "index": 1, "short_title": "开场", "start_ms": 0, "end_ms": 3000}],
                "quotes": [],
                "segments": [{"id": "seg_0001", "start_ms": 0, "end_ms": 2800, "text": "测试口播内容"}],
                "source_spans": [
                    {"span_index": 0, "source_start_ms": 0, "source_end_ms": 3000, "out_start_ms": 0, "out_end_ms": 3000, "speed": 1.0}
                ],
                "cuts_ms": [],
                "cuts": [],
                "qc": {
                    "machine_qc": {"status": "pass"},
                    "semantic_review": {"status": "pass", "issues_found": 0},
                    "copy_confirmation": {"status": "pending"},
                    "human_review": {"status": "pending"},
                },
            },
        )
        self._confirm_gate2_copy_sheet("default")

        # 1) 先保存单曲 bgm_path，再锁定带 bgm_segments 的配置，构造单曲+曲段并存状态
        _, st0 = _http_json(style_url)
        _, st1 = _http_json(
            style_url,
            method="POST",
            payload={
                "base_sha256": st0["state_sha256"],
                "bgm_config": {"bgm_path": str(self.bgm_wav), "no_bgm": False, "bgm_mode": "single"},
            },
        )
        _, st2 = _http_json(
            confirm_url,
            method="POST",
            payload={
                "base_sha256": st1["state_sha256"],
                "no_bgm": False,
                "bgm_mode": "segmented",
                "bgm_segments": [
                    {
                        "segment_id": "act1",
                        "start_ms": 0,
                        "end_ms": 3000,
                        "track_path": str(self.bgm_act2_wav),
                        "fade_in_ms": 200,
                        "fade_out_ms": 200,
                        "volume_db": -16.0,
                    }
                ],
            },
        )
        self.assertTrue(st2["bgm_confirmed"])
        # 确认磁盘状态同时含单曲 bgm_path 与非空 bgm_segments
        self.assertTrue(st2["bgm_config"]["bgm_path"])
        self.assertEqual(len(st2["bgm_config"]["bgm_segments"]), 1)

        repo_root = Path(__file__).resolve().parents[1]
        orch = PolishOrchestrator(repo_root=repo_root)
        render_res = orch.render(
            handoff_path,
            aspect="9:16",
            framing="center",
            allow_unconfirmed_copy=False,
            allow_unconfirmed_bgm=False,
            force=False,
            dry_run=True,
        )
        self.assertTrue(render_res["ok"])
        self.assertEqual(render_res["audio_mix"]["bgm_segment_count"], 1)

        # 2) 先关乐锁定，再仅传 no_bgm=False + bgm_path 重新启用音乐并锁定，正式渲染必须放行且带出单曲（非静音）
        _, st3 = _http_json(
            confirm_url,
            method="POST",
            payload={"base_sha256": st2["state_sha256"], "no_bgm": True},
        )
        self.assertTrue(st3["bgm_confirmed"])
        self.assertEqual(st3["bgm_overrides"].get("bgm_mode"), "none")

        _, st4 = _http_json(
            confirm_url,
            method="POST",
            payload={"base_sha256": st3["state_sha256"], "no_bgm": False, "bgm_path": str(self.bgm_wav)},
        )
        self.assertTrue(st4["bgm_confirmed"])
        self.assertNotEqual(st4["bgm_overrides"].get("bgm_mode"), "none")
        render_res2 = orch.render(
            handoff_path,
            aspect="9:16",
            framing="center",
            allow_unconfirmed_copy=False,
            allow_unconfirmed_bgm=False,
            force=False,
            dry_run=True,
        )
        self.assertTrue(render_res2["ok"])
        self.assertEqual(render_res2["audio_mix"]["bgm_segment_count"], 1)

    def test_13_p0_studio_boundary_auth_proxy_import_path_and_media_source(self) -> None:
        """回归修复 #1（Codex R2 条件性 P0）：非回环鉴权、反代理/重绑定、import-path 与 /media/source 路径边界。"""
        # 1) 非回环监听未配 auth_token 必须直接拒绝启动
        with self.assertRaises(ValueError):
            bind_server(self.app, host="0.0.0.0", port=0)

        # 2) 无令牌回环模式：拦截反向代理头、非回环 Host（DNS 重绑定）与跨站 Origin
        ver_url = f"{self.base_url}/api/version"
        for hdrs in (
            {"X-Forwarded-For": "203.0.113.9"},
            {"Forwarded": "for=203.0.113.9"},
            {"X-Real-IP": "203.0.113.9"},
            {"Origin": "https://evil.example.com"},
        ):
            code, _ = _http_error(ver_url, extra_headers=hdrs)
            self.assertEqual(code, 403, f"未拦截危险请求头 {hdrs}")

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.putrequest("GET", "/api/version", skip_host=True)
            conn.putheader("Host", "evil.example.com:8080")
            conn.endheaders()
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 403, "未拦截非回环 Host 头（DNS 重绑定）")
        finally:
            conn.close()

        # 3) 配置 auth_token 时：无令牌/错令牌 401，正确 Bearer/X-TalkCut-Token 200
        tok_app = StudioApplication(
            self.workspace,
            auto_ai=False,
            env_store=self.env_store,
            api_vault_path=self.root / "missing-vault.env",
            auth_token="studio-secret-token-2026",
        )
        tok_srv, tok_port = bind_server(tok_app, host="127.0.0.1", port=0)
        tok_thread = threading.Thread(target=tok_srv.serve_forever, daemon=True)
        tok_thread.start()
        try:
            tok_url = f"http://127.0.0.1:{tok_port}/api/version"
            code_no_tok, _ = _http_error(tok_url)
            self.assertEqual(code_no_tok, 401)
            code_bad_tok, _ = _http_error(tok_url, extra_headers={"Authorization": "Bearer wrong"})
            self.assertEqual(code_bad_tok, 401)
            st_ok, _ = _http_json(tok_url, extra_headers={"Authorization": "Bearer studio-secret-token-2026"})
            self.assertEqual(st_ok, 200)
            st_hdr, _ = _http_json(tok_url, extra_headers={"X-TalkCut-Token": "studio-secret-token-2026"})
            self.assertEqual(st_hdr, 200)
        finally:
            tok_srv.shutdown()
            tok_srv.server_close()
            tok_thread.join(timeout=5)

        # 4) HTTP POST /api/projects/import-path：拦截非媒体文件、工作区外音频与符号链接逃逸，放行工作区内合法媒体
        import_url = f"{self.base_url}/api/projects/import-path"
        secret_txt = self.workspace.root / "secret.txt"
        secret_txt.write_text("TOP_SECRET", encoding="utf-8")
        symlink_outside = self.workspace.root / "escape_link.wav"
        symlink_outside.symlink_to(self.outside_wav)
        in_ws_wav = _make_wav(self.workspace.root / "allowed_clip.wav", freq_hz=330.0, duration_s=1.0)

        for bad_target in (str(secret_txt), str(self.outside_wav), str(symlink_outside)):
            code, _ = _http_error(import_url, method="POST", payload={"path": bad_target})
            self.assertEqual(code, 403, f"import-path 未以 403 拦截: {bad_target}")

        with patch.object(self.app.pipeline, "start"):
            ok_code, imported_state = _http_json(import_url, method="POST", payload={"path": str(in_ws_wav)})
        self.assertEqual(ok_code, 200)
        authorized_pid = imported_state["id"]

        # 5) HTTP GET /media/{id}/source：拦截越出授权目录的源路径与被篡改的非媒体源路径，放行授权源媒体
        code_unauth_src, _ = _http_error(f"{self.base_url}/media/{self.project.id}/source")
        self.assertEqual(code_unauth_src, 403, "越出授权目录的 source_path 必须被 403 拦截")

        tampered = self.workspace.create_project("tampered", source_path=secret_txt, imported_via="path")
        code_tampered, _ = _http_error(f"{self.base_url}/media/{tampered.id}/source")
        self.assertEqual(code_tampered, 403, "非音视频后缀 source_path 必须被 403 拦截")

        src_code, src_bytes, _ = _http_bytes(f"{self.base_url}/media/{authorized_pid}/source")
        self.assertEqual(src_code, 200)
        self.assertEqual(src_bytes, in_ws_wav.read_bytes())

    def test_14_windows_without_fcntl_import_and_cut_state_lock(self) -> None:
        """回归修复 #5：无 fcntl 平台（Windows）下 server.py 可正常导入且 _cut_state_lock 安全降级。"""
        repo_src = str(Path(__file__).resolve().parents[1] / "src")
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sys; sys.modules['fcntl'] = None; "
                    "import cutpoint_lab.studio.server as srv; "
                    "assert srv.fcntl is None"
                ),
            ],
            env={**os.environ, "PYTHONPATH": repo_src},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"无 fcntl 环境导入 server.py 失败: {proc.stderr}")

        style_url = f"{self.base_url}/api/projects/{self.project.id}/polish/style-state?cut=default"
        _, st0 = _http_json(style_url)
        with patch.object(server_module, "fcntl", None), patch.object(server_module, "msvcrt", None):
            status, st1 = _http_json(
                style_url,
                method="POST",
                payload={"base_sha256": st0["state_sha256"], "pack_id": "ceibs-cinema-restraint"},
            )
        self.assertEqual(status, 200)
        self.assertEqual(st1["pack_id"], "ceibs-cinema-restraint")


if __name__ == "__main__":
    unittest.main()
