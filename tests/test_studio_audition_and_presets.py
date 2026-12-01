from __future__ import annotations

import array
import concurrent.futures
import http.client
import io
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import wave
from pathlib import Path
from typing import Any

from cutpoint_lab.io import read_json, write_json
from cutpoint_lab.planning.pipeline import CUT_SCHEME_PRESETS, next_cut_label
from cutpoint_lab.studio.config import EnvStore
from cutpoint_lab.studio.server import (
    ROUTES,
    StudioApplication,
    _AUDITION_FFMPEG_MAX_CONCURRENCY,
    _AUDITION_FFMPEG_SEMAPHORE,
    _MAX_JSON_BODY_BYTES,
    _build_audition_filtergraph,
    bind_server,
)
from cutpoint_lab.studio.workspace import Workspace


def _ffmpeg_bin() -> str:
    return shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"


def _make_4s_mp4(path: Path, *, audio_offset_s: float = 0.0) -> Path:
    """用真实 ffmpeg 构造 4s 测试 MP4：
    - 0.0-0.4s: 静音
    - 0.4-0.9s: 440Hz (清晰谷底口癖「呃」)
    - 0.9-1.2s: 静音
    - 1.2-2.0s: 880Hz 连续高能段（连读无谷底「我们」「呢」「今天」）
    - 2.0-2.3s: 静音
    - 2.3-3.7s: 660Hz（正常讲解句）
    - 3.7-4.0s: 静音
    """
    expr = (
        r"if(between(t\,0.4\,0.9)\,0.5*sin(2*PI*440*t)\,"
        r"if(between(t\,1.2\,2.0)\,0.5*sin(2*PI*880*t)\,"
        r"if(between(t\,2.3\,3.7)\,0.5*sin(2*PI*660*t)\,0)))"
    )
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
        "color=c=#1e293b:s=320x240:r=25:d=4.0",
    ]
    if audio_offset_s > 0:
        audio_dur = max(0.5, 4.0 - audio_offset_s)
        cmd.extend(["-itsoffset", f"{audio_offset_s:.3f}"])
    else:
        audio_dur = 4.0
    cmd.extend(
        [
            "-f",
            "lavfi",
            "-i",
            f"aevalsrc={expr}:s=48000:d={audio_dur:.3f}",
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            str(path),
        ]
    )
    subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return path


def _extract_16k_wav(source_mp4: Path, out_wav: Path) -> Path:
    cmd = [
        _ffmpeg_bin(),
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(source_mp4),
        "-vn",
        "-af",
        "aresample=async=1:first_pts=0",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-c:a",
        "pcm_s16le",
        str(out_wav),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return out_wav


def _parse_wav_bytes(data: bytes) -> tuple[int, int, int, int, array.array]:
    with wave.open(io.BytesIO(data), "rb") as wf:
        rate = wf.getframerate()
        channels = wf.getnchannels()
        width = wf.getsampwidth()
        nframes = wf.getnframes()
        raw = wf.readframes(nframes)
    samples = array.array("h")
    samples.frombytes(raw)
    duration_ms = int(round(nframes * 1000.0 / rate))
    return rate, channels, width, duration_ms, samples


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"} if body is not None else {}
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def _http_audition(
    url: str,
    payload: dict[str, Any],
) -> tuple[int, bytes, dict[str, str]]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        headers = {k.lower(): v for k, v in resp.headers.items()}
        return resp.status, resp.read(), headers


def _http_error(
    url: str,
    *,
    method: str = "POST",
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    try:
        if method == "POST" and "/audition-slice" in url and payload is not None:
            _http_audition(url, payload)
        else:
            _http_json(url, method=method, payload=payload)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = {"raw": raw}
        return exc.code, data
    raise AssertionError(f"Expected HTTP error for {method} {url}")


class _MockClient:
    def __init__(self, *, available: bool = False, filler_response: dict[str, Any] | None = None):
        self._available = available
        self.filler_response = filler_response or {"cuts": []}
        self.calls: list[tuple[str, str]] = []

    def available(self) -> bool:
        return self._available

    def chat_json(self, system: str, user: str, **_kwargs: Any) -> dict[str, Any]:
        self.calls.append((system, user))
        if '"candidates"' in system:
            return {
                "candidates": [
                    {
                        "id": "q1",
                        "topic_id": "whole",
                        "segment_id": "s2",
                        "type": "hook",
                        "reason": "金句",
                    }
                ]
            }
        if '"drop"' in system:
            return {"drop": [], "summary": "精简完成"}
        return self.filler_response


class _MockSelector:
    def __init__(self, client: _MockClient):
        self.client = client

    def available(self) -> bool:
        return self.client.available()


def _wait_plan_ai(project, timeout: float = 5.0) -> dict[str, Any]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        state = project.read_state().get("plan_ai") or {}
        if state.get("status") in {"done", "error"}:
            return state
        time.sleep(0.01)
    raise AssertionError(project.read_state())


def _wait_filler_sweep(project, timeout: float = 5.0) -> dict[str, Any]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        entry = (project.read_state().get("ai") or {}).get("filler_sweep") or {}
        if entry.get("status") in {"done", "error"}:
            return entry
        time.sleep(0.01)
    raise AssertionError(project.read_state())


class StudioAuditionAndPresetsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.workspace = Workspace(self.root / "workspace")
        self.mock_client = _MockClient(available=False)
        self.app = StudioApplication(
            self.workspace,
            selector=_MockSelector(self.mock_client),
            auto_ai=False,
            env_store=EnvStore(self.root / ".env"),
            api_vault_path=self.root / "missing-vault.env",
        )
        self.server, self.port = bind_server(self.app, host="127.0.0.1", port=0)
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

        # 把测试 4s MP4 放在 workspace 内，满足严格源媒体路径安全边界
        self.source_mp4 = _make_4s_mp4(self.workspace.root / "demo_4s.mp4")
        self.project = self.workspace.create_project(
            "audition-demo",
            source_path=self.source_mp4,
            imported_via="path",
        )
        self.project.update_state(stage="ready", duration_ms=4000)
        _extract_16k_wav(self.source_mp4, self.project.analysis_wav_path)
        write_json(
            self.project.transcript_path,
            {
                "source_video": str(self.source_mp4),
                "duration_ms": 4000,
                "selected_segment_ids": ["s1", "s2"],
                "segments": [
                    {
                        "id": "s1",
                        "start_ms": 400,
                        "end_ms": 2000,
                        "text": "呃我们呢今天",
                        "tokens": [
                            {"text": "呃", "start_ms": 400, "end_ms": 900},
                            {"text": "我们", "start_ms": 1200, "end_ms": 1500},
                            {"text": "呢", "start_ms": 1500, "end_ms": 1750},
                            {"text": "今天", "start_ms": 1750, "end_ms": 2000},
                        ],
                    },
                    {
                        "id": "s2",
                        "start_ms": 2300,
                        "end_ms": 3700,
                        "text": "核心观点非常关键",
                        "tokens": [
                            {"text": "核心观点", "start_ms": 2300, "end_ms": 3000},
                            {"text": "非常关键", "start_ms": 3000, "end_ms": 3700},
                        ],
                    },
                ],
            },
        )
        self.project.write_edl(
            "default",
            {
                "rows": [
                    {"id": "s1", "checked": True, "text": "呃我们呢今天"},
                    {"id": "s2", "checked": True, "text": "核心观点非常关键"},
                ],
                "order": [],
            },
        )

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self._tmp.cleanup()

    def test_01_route_registrations(self) -> None:
        self.assertEqual(ROUTES[("POST", "/api/projects/{id}/audition-slice")], "_route_audition_slice")
        self.assertEqual(ROUTES[("GET", "/api/projects/{id}/intents")], "_route_project_plan_intents")
        self.assertEqual(ROUTES[("GET", "/api/projects/{id}/state")], "_route_editor")
        # 必须排在通配符路由之前，避免被 404 吞掉
        keys = list(ROUTES.keys())
        self.assertLess(
            keys.index(("POST", "/api/projects/{id}/audition-slice")),
            keys.index(("POST", "/api/projects/{id}/{action}")),
        )
        self.assertLess(
            keys.index(("GET", "/api/projects/{id}/intents")),
            keys.index(("GET", "/api/projects/{id}/{rest...}")),
        )

    def test_02_audition_slice_original_vs_edited_multirange_and_headers(self) -> None:
        pid = urllib.parse.quote(self.project.id)
        url = f"{self.base}/api/projects/{pid}/audition-slice?cut=default"

        # 1. original 模式：连续整段 [500, 2500]
        status, wav_orig, hdrs_orig = _http_audition(
            url,
            {"start_ms": 500, "end_ms": 2500, "mode": "original", "pad_ms": 0},
        )
        self.assertEqual(status, 200)
        self.assertEqual(hdrs_orig["content-type"], "audio/wav")
        self.assertEqual(hdrs_orig["x-audition-start-ms"], "500")
        rate, channels, width, dur_ms, _samples = _parse_wav_bytes(wav_orig)
        self.assertEqual((rate, channels, width), (48000, 2, 2))
        self.assertEqual(int(hdrs_orig["x-audition-duration-ms"]), dur_ms)
        self.assertAlmostEqual(dur_ms, 2000, delta=25)
        segs_orig = json.loads(hdrs_orig["x-audition-segments"])
        self.assertEqual(segs_orig, [[500, 2500, 0, 2000]])

        # 2. edited 模式：实时未保存 rows，把 s1 句首「呃」与句中「呢」(强制切音) 切开，形成多段裁剪拼接 + 10ms acrossfade
        live_rows = [
            {
                "id": "s1",
                "checked": True,
                "text": "呃我们呢今天",
                "cuts": [
                    {"start_token": 0, "end_token": 0},
                    {"start_token": 2, "end_token": 2, "mode": "force_audio_cut"},
                ],
            },
            {
                "id": "s2",
                "checked": True,
                "text": "核心观点非常关键",
            },
        ]
        status, wav_ed, hdrs_ed = _http_audition(
            url,
            {
                "start_ms": 400,
                "end_ms": 3800,
                "mode": "edited",
                "pad_ms": 0,
                "rows": live_rows,
                "strategy": "token_padding",
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(hdrs_ed["content-type"], "audio/wav")
        self.assertEqual(hdrs_ed["x-audition-start-ms"], "400")
        segs_ed = json.loads(hdrs_ed["x-audition-segments"])
        self.assertGreaterEqual(len(segs_ed), 2)
        # 第二段相对第一段存在 10ms qsin acrossfade 重叠
        self.assertEqual(segs_ed[0][2], 0)
        self.assertEqual(segs_ed[1][2], segs_ed[0][3] - 10)
        rate, channels, width, dur_ed_ms, _ = _parse_wav_bytes(wav_ed)
        self.assertEqual((rate, channels, width), (48000, 2, 2))
        self.assertEqual(int(hdrs_ed["x-audition-duration-ms"]), dur_ed_ms)
        self.assertAlmostEqual(dur_ed_ms, segs_ed[-1][3], delta=10)
        # 因为切掉了「呃」(400-900ms) 与「呢」(1500-1750ms)，edited 总时长显著短于 original(3400ms)
        self.assertLess(dur_ed_ms, 2800)

        # 3. 支持 pad_ms 扩展窗口，且支持已保存 plan.ranges（不传 rows）
        self.app.save_plan(self.project, {"rows": live_rows, "strategy": "token_padding"}, cut="default")
        status_p, wav_p, hdrs_p = _http_audition(
            url,
            {"start_ms": 1400, "end_ms": 3000, "mode": "edited", "pad_ms": 300},
        )
        self.assertEqual(status_p, 200)
        self.assertEqual(hdrs_p["x-audition-start-ms"], "1100")
        segs_p = json.loads(hdrs_p["x-audition-segments"])
        self.assertGreaterEqual(len(segs_p), 2)
        _, _, _, dur_p, _ = _parse_wav_bytes(wav_p)
        self.assertEqual(int(hdrs_p["x-audition-duration-ms"]), dur_p)

    def test_03_audition_slice_cache_hit_and_invalidation(self) -> None:
        pid = urllib.parse.quote(self.project.id)
        url = f"{self.base}/api/projects/{pid}/audition-slice?cut=default"
        req_body = {"start_ms": 400, "end_ms": 2200, "mode": "original", "pad_ms": 0}

        _, wav1, hdrs1 = _http_audition(url, req_body)
        self.assertEqual(hdrs1.get("x-audition-cache"), "miss")

        t0 = time.perf_counter()
        _, wav2, hdrs2 = _http_audition(url, req_body)
        hit_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(hdrs2.get("x-audition-cache"), "hit")
        self.assertEqual(wav1, wav2)
        self.assertLess(hit_ms, 80.0)

        # 修改源媒体 mtime 后必须自动失效重算
        stat = self.source_mp4.stat()
        os.utime(self.source_mp4, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
        _, wav3, hdrs3 = _http_audition(url, req_body)
        self.assertEqual(hdrs3.get("x-audition-cache"), "miss")
        self.assertEqual(wav1, wav3)

    def test_04_audition_slice_ultrashort_fallback_and_audio_offset_alignment(self) -> None:
        pid = urllib.parse.quote(self.project.id)
        # 构造含 20ms 超短段的已保存 clip_plan，验证降级 afade+concat 零报错且时长精确
        self.project.create_cut(
            "short-seg",
            "超短段测试",
            {
                "rows": [
                    {"id": "s1", "checked": True, "text": "呃我们呢今天"},
                    {"id": "s2", "checked": True, "text": "核心观点非常关键"},
                ],
                "order": [],
            },
        )
        write_json(
            self.project.cut_clip_plan_path("short-seg"),
            {
                "strategy": "token_padding",
                "ranges": [
                    {"start_ms": 400, "end_ms": 800, "source_segment_ids": ["s1"]},
                    {"start_ms": 1200, "end_ms": 1220, "source_segment_ids": ["s1#2"]},
                    {"start_ms": 2300, "end_ms": 2700, "source_segment_ids": ["s2"]},
                ],
            },
        )
        status, wav_short, hdrs = _http_audition(
            f"{self.base}/api/projects/{pid}/audition-slice?cut=short-seg",
            {"start_ms": 0, "end_ms": 4000, "mode": "edited"},
        )
        self.assertEqual(status, 200)
        _, _, _, dur_ms, _ = _parse_wav_bytes(wav_short)
        segs = json.loads(hdrs["x-audition-segments"])
        self.assertEqual(segs, [[400, 800, 0, 400], [1200, 1220, 400, 420], [2300, 2700, 420, 820]])
        self.assertAlmostEqual(dur_ms, 820, delta=15)

        # 验证带 +150ms 容器音频起点偏移的 MP4 预听切片精确对齐视频坐标系
        offset_mp4 = _make_4s_mp4(self.workspace.root / "offset_4s.mp4", audio_offset_s=0.15)
        offset_proj = self.workspace.create_project(
            "offset-demo",
            source_path=offset_mp4,
            imported_via="path",
        )
        offset_proj.update_state(stage="ready", duration_ms=4000)
        offset_pid = urllib.parse.quote(offset_proj.id)
        status_off, wav_off, _ = _http_audition(
            f"{self.base}/api/projects/{offset_pid}/audition-slice",
            {"start_ms": 300, "end_ms": 1000, "mode": "original"},
        )
        self.assertEqual(status_off, 200)
        _, _, _, dur_off, samples = _parse_wav_bytes(wav_off)
        self.assertAlmostEqual(dur_off, 700, delta=20)
        # 440Hz 音在音频流 400ms 起 + 150ms 容器偏移 = 容器时间 550ms -> 窗口 [300, 1000] 内应在 ~250ms 处响起
        first_loud_ms = next(
            (idx // 2 / 48.0 for idx in range(0, len(samples), 2) if abs(samples[idx]) > 2500),
            -1.0,
        )
        self.assertGreaterEqual(first_loud_ms, 210.0)
        self.assertLessEqual(first_loud_ms, 290.0)

    def test_05_audition_slice_errors_400_403_404(self) -> None:
        pid = urllib.parse.quote(self.project.id)
        url = f"{self.base}/api/projects/{pid}/audition-slice"

        # 400: 各类非法/越界参数
        for bad_payload in (
            {"start_ms": 1000, "end_ms": 1000, "mode": "original"},
            {"start_ms": -10, "end_ms": 500, "mode": "original"},
            {"start_ms": 0, "end_ms": 1000, "mode": "original", "pad_ms": 6000},
            {"start_ms": 0, "end_ms": 35000, "mode": "original"},
            {"start_ms": 5000, "end_ms": 6000, "mode": "original"},
            {"start_ms": 0, "end_ms": 1000, "mode": "invalid_mode"},
            {"start_ms": 0, "end_ms": 200, "mode": "edited"},  # 0..200ms 无保留片段
        ):
            with self.subTest(bad_payload=bad_payload):
                code, _ = _http_error(url, method="POST", payload=bad_payload)
                self.assertEqual(code, 400)

        # 404: 不存在的项目
        code_404, _ = _http_error(
            f"{self.base}/api/projects/no-such-project/audition-slice",
            method="POST",
            payload={"start_ms": 0, "end_ms": 1000, "mode": "original"},
        )
        self.assertEqual(code_404, 404)

        # 403: 源媒体越出授权目录边界
        outside_mp4 = _make_4s_mp4(self.root / "outside_secret.mp4")
        outside_proj = self.workspace.create_project(
            "outside-demo",
            source_path=outside_mp4,
            imported_via="path",
        )
        outside_proj.update_state(stage="ready", duration_ms=4000)
        code_403, _ = _http_error(
            f"{self.base}/api/projects/{urllib.parse.quote(outside_proj.id)}/audition-slice",
            method="POST",
            payload={"start_ms": 0, "end_ms": 1000, "mode": "original"},
        )
        self.assertEqual(code_403, 403)

    def test_06_cutability_wiring_persists_modes_and_respects_force_override(self) -> None:
        pid = urllib.parse.quote(self.project.id)
        rows_with_cuts = [
            {
                "id": "s1",
                "checked": True,
                "text": "呃我们呢今天",
                "cuts": [
                    {"start_token": 0, "end_token": 0},  # 呃: 清晰双侧深谷 -> audio_cut
                    {"start_token": 2, "end_token": 2},  # 呢: 880Hz 连续无谷底 -> subtitle_only
                ],
            },
            {"id": "s2", "checked": True, "text": "核心观点非常关键"},
        ]

        status, saved = _http_json(
            f"{self.base}/api/projects/{pid}/plan?cut=default",
            method="POST",
            payload={"rows": rows_with_cuts, "strategy": "token_padding"},
        )
        self.assertEqual(status, 200)
        s1_saved = next(r for r in saved["rows"] if r["id"] == "s1")
        self.assertEqual(s1_saved["cuts"][0]["mode"], "audio_cut")
        self.assertGreaterEqual(s1_saved["cuts"][0]["valley_contrast_db"], 12.0)
        self.assertTrue(s1_saved["cuts"][0].get("cutability_reason"))
        self.assertEqual(s1_saved["cuts"][1]["mode"], "subtitle_only")
        self.assertLess(s1_saved["cuts"][1]["valley_contrast_db"], 12.0)
        self.assertTrue(s1_saved["cuts"][1].get("cutability_reason"))

        # GET /state 与 GET /editor 均原样回传持久化后的可切性元数据
        for ep in ("state", "editor"):
            st_code, st_data = _http_json(f"{self.base}/api/projects/{pid}/{ep}?cut=default")
            self.assertEqual(st_code, 200)
            s1_row = next(r for r in st_data["rows"] if r["id"] == "s1")
            self.assertEqual(s1_row["cuts"][0]["mode"], "audio_cut")
            self.assertEqual(s1_row["cuts"][1]["mode"], "subtitle_only")
            self.assertIn("valley_contrast_db", s1_row["cuts"][1])
            self.assertIn("cutability_reason", s1_row["cuts"][1])

        # 人工 Shift+Alt 覆盖为 force_audio_cut：保存与重新加载后不被覆盖或清洗丢弃
        rows_forced = [
            {
                "id": "s1",
                "checked": True,
                "text": "呃我们呢今天",
                "cuts": [
                    {"start_token": 0, "end_token": 0},
                    {"start_token": 2, "end_token": 2, "mode": "force_audio_cut"},
                ],
            },
            {"id": "s2", "checked": True, "text": "核心观点非常关键"},
        ]
        _, saved_forced = _http_json(
            f"{self.base}/api/projects/{pid}/plan?cut=default",
            method="POST",
            payload={"rows": rows_forced, "strategy": "token_padding"},
        )
        s1_forced = next(r for r in saved_forced["rows"] if r["id"] == "s1")
        self.assertEqual(s1_forced["cuts"][1]["mode"], "force_audio_cut")
        persisted_edl = self.project.read_edl("default")
        self.assertEqual(persisted_edl["rows"][0]["cuts"][1]["mode"], "force_audio_cut")
        _, state_after = _http_json(f"{self.base}/api/projects/{pid}/state?cut=default")
        self.assertEqual(state_after["rows"][0]["cuts"][1]["mode"], "force_audio_cut")

    def test_07_filler_sweep_resolves_post_cut_duplicates_and_annotates_cutability(self) -> None:
        self.mock_client._available = True
        self.mock_client.filler_response = {
            "cuts": [{"segment_id": "s_dup", "span_text": "生这个"}]
        }
        dup_proj = self.workspace.create_project(
            "dup-sweep",
            source_path=self.source_mp4,
            imported_via="path",
        )
        dup_proj.update_state(stage="ready", duration_ms=4000)
        shutil.copyfile(self.project.analysis_wav_path, dup_proj.analysis_wav_path)
        write_json(
            dup_proj.transcript_path,
            {
                "source_video": str(self.source_mp4),
                "duration_ms": 4000,
                "selected_segment_ids": ["s_dup"],
                "segments": [
                    {
                        "id": "s_dup",
                        "start_ms": 400,
                        "end_ms": 2000,
                        "text": "去解决他们生这个他们的一些问题",
                        "tokens": [
                            {"text": "去", "start_ms": 400, "end_ms": 480},
                            {"text": "解决", "start_ms": 500, "end_ms": 620},
                            {"text": "他们", "start_ms": 640, "end_ms": 780},
                            {"text": "生", "start_ms": 1220, "end_ms": 1350},
                            {"text": "这个", "start_ms": 1360, "end_ms": 1520},
                            {"text": "他们", "start_ms": 1530, "end_ms": 1700},
                            {"text": "的", "start_ms": 1710, "end_ms": 1780},
                            {"text": "一些", "start_ms": 1790, "end_ms": 1880},
                            {"text": "问题", "start_ms": 1890, "end_ms": 2000},
                        ],
                    }
                ],
            },
        )
        dup_proj.write_edl(
            "default",
            {
                "rows": [
                    {"id": "s_dup", "checked": True, "text": "去解决他们生这个他们的一些问题"}
                ]
            },
        )

        started = self.app.start_filler_sweep(dup_proj)
        self.assertEqual(started["status"], "running")
        report = _wait_filler_sweep(dup_proj)
        self.assertEqual(report["status"], "done", report)
        self.assertEqual(len(report["suggestions"]), 1)
        sug = report["suggestions"][0]
        # 删中间 [生][这个] 会让左右「他们」「他们」相撞，自动向左吸收前一个「他们」
        self.assertEqual(sug["start_token"], 2)
        self.assertEqual(sug["end_token"], 4)
        self.assertEqual(sug["text"], "他们生这个")
        # 存在 analysis_wav_path 时附带可切性标注
        self.assertIn(sug["mode"], {"audio_cut", "subtitle_only"})
        self.assertIn("valley_contrast_db", sug)
        self.assertIn("cutability_reason", sug)

    def test_08_intents_returns_five_presets_and_instant_schemes_work_offline(self) -> None:
        pid = urllib.parse.quote(self.project.id)

        # GET /api/projects/{id}/intents 与旧版 /api/plan-intents 均返回 intents + 5 套 presets
        for url in (
            f"{self.base}/api/projects/{pid}/intents",
            f"{self.base}/api/plan-intents",
        ):
            code, data = _http_json(url)
            self.assertEqual(code, 200)
            self.assertEqual(len(data["intents"]), 6)
            presets = data["presets"]
            self.assertEqual(len(presets), 5)
            self.assertEqual(
                [p["key"] for p in presets],
                ["default_3_5m", "viral_1m", "full_clean", "raw_polish", "retake_best"],
            )
            required_keys = {
                "key",
                "label",
                "short_label",
                "badge",
                "desc",
                "mode",
                "duration_min_s",
                "duration_max_s",
                "split_topics",
                "intents",
                "default",
            }
            for preset in presets:
                self.assertTrue(required_keys.issubset(preset.keys()))
            defaults = [p["key"] for p in presets if p["default"]]
            self.assertEqual(defaults, ["default_3_5m"])

        # 无 LLM API key 时，raw_polish 与 full_clean 均支持秒出且不重名
        self.assertFalse(self.mock_client.available())

        code1, raw1 = _http_json(
            f"{self.base}/api/projects/{pid}/plans/generate",
            method="POST",
            payload={"preset_key": "raw_polish"},
        )
        self.assertEqual(code1, 200)
        self.assertEqual(raw1["status"], "done")
        self.assertIs(raw1["instant"], True)
        self.assertEqual(raw1["cut"], "raw-polish")
        self.assertEqual(raw1["cuts"], ["raw-polish"])
        raw1_edl = self.project.read_edl("raw-polish")
        self.assertEqual(raw1_edl["label"], "原片直包装")
        self.assertEqual(raw1_edl["order"], [])
        self.assertTrue(all(r["checked"] for r in raw1_edl["rows"]))
        self.assertTrue(all(not r.get("cuts") for r in raw1_edl["rows"]))

        # 第二次生成同一预设自动加 #2 防重名
        _, raw2 = _http_json(
            f"{self.base}/api/projects/{pid}/plans/generate",
            method="POST",
            payload={"preset_key": "raw_polish"},
        )
        self.assertEqual(raw2["cut"], "raw-polish-2")
        self.assertEqual(self.project.read_edl("raw-polish-2")["label"], "原片直包装 #2")

        # full_clean：保原序 + 自动规则口癖清理 + 声学可切性标注
        code_fc, fc1 = _http_json(
            f"{self.base}/api/projects/{pid}/plans/generate",
            method="POST",
            payload={"preset_key": "full_clean"},
        )
        self.assertEqual(code_fc, 200)
        self.assertEqual(fc1["status"], "done")
        self.assertIs(fc1["instant"], True)
        self.assertEqual(fc1["cut"], "full-clean")
        self.assertEqual(fc1["cuts"], ["full-clean"])
        fc1_edl = self.project.read_edl("full-clean")
        self.assertEqual(fc1_edl["label"], "完整去口癖")
        self.assertEqual(fc1_edl["order"], [])
        self.assertTrue(all(r["checked"] for r in fc1_edl["rows"]))
        s1_fc = next(r for r in fc1_edl["rows"] if r["id"] == "s1")
        self.assertTrue(s1_fc.get("cuts"))
        self.assertEqual(s1_fc["cuts"][0]["start_token"], 0)
        self.assertEqual(s1_fc["cuts"][0]["mode"], "audio_cut")
        self.assertIn("valley_contrast_db", s1_fc["cuts"][0])

        _, fc2 = _http_json(
            f"{self.base}/api/projects/{pid}/plans/generate",
            method="POST",
            payload={"preset_key": "full_clean"},
        )
        self.assertEqual(fc2["cut"], "full-clean-2")
        self.assertEqual(self.project.read_edl("full-clean-2")["label"], "完整去口癖 #2")

        # ai_plan 预设走异步 AI 流程 + 简洁 short_label 防截断防重名
        self.mock_client._available = True
        _, ai1 = _http_json(
            f"{self.base}/api/projects/{pid}/plans/generate",
            method="POST",
            payload={"preset_key": "viral_1m"},
        )
        self.assertEqual(ai1["status"], "running")
        done1 = _wait_plan_ai(self.project)
        self.assertEqual(done1["status"], "done", done1)
        self.assertEqual(done1["cuts"], ["viral-1m"])
        self.assertEqual(self.project.read_edl("viral-1m")["label"], "1m 爆款切片")

        _, ai2 = _http_json(
            f"{self.base}/api/projects/{pid}/plans/generate",
            method="POST",
            payload={"preset_key": "viral_1m"},
        )
        self.assertEqual(ai2["status"], "running")
        done2 = _wait_plan_ai(self.project)
        self.assertEqual(done2["cuts"], ["viral-1m-2"])
        self.assertEqual(self.project.read_edl("viral-1m-2")["label"], "1m 爆款切片 #2")

        # 未知 preset_key 返回 400
        code_bad, _ = _http_error(
            f"{self.base}/api/projects/{pid}/plans/generate",
            method="POST",
            payload={"preset_key": "does_not_exist"},
        )
        self.assertEqual(code_bad, 400)

        # next_cut_label 单测验证 #2 / #3 递增
        self.assertEqual(next_cut_label("默认精选 · 3-5m", []), "默认精选 · 3-5m")
        self.assertEqual(
            next_cut_label("默认精选 · 3-5m", ["默认精选 · 3-5m", "默认精选 · 3-5m #2"]),
            "默认精选 · 3-5m #3",
        )
        self.assertEqual(len(CUT_SCHEME_PRESETS), 5)

    def test_09_audition_slice_high_level_fltp_zero_wraparound_pop(self) -> None:
        # 验证滤镜图显式切到 fltp 浮点域并带防削顶限幅
        graph, _segs, _dur = _build_audition_filtergraph(
            [(100, 600), (1000, 1500)],
            use_first_pts_zero=True,
        )
        self.assertIn("aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo", graph)
        self.assertIn("alimiter=limit=0.98", graph)

        # 构造真实 +0.9 FS (+29491 int16) 立体声 48kHz WAV（旧 s16 域 acrossfade 会回绕出 812 个 -32711 反相爆音样点）
        high_wav = self.workspace.root / "high_level_0p9fs.wav"
        with wave.open(str(high_wav), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(48000)
            wf.writeframes(array.array("h", [29491] * (48000 * 2 * 2)).tobytes())

        proj = self.workspace.create_project(
            "high-level-demo",
            source_path=high_wav,
            imported_via="path",
        )
        proj.update_state(stage="ready", duration_ms=2000)
        proj.write_edl(
            "default",
            {"rows": [{"id": "s1", "checked": True, "text": "高电平测试"}], "order": []},
        )
        write_json(
            proj.cut_clip_plan_path("default"),
            {
                "strategy": "token_padding",
                "ranges": [
                    {"start_ms": 100, "end_ms": 600, "source_segment_ids": ["s1"]},
                    {"start_ms": 1000, "end_ms": 1500, "source_segment_ids": ["s1#2"]},
                ],
            },
        )
        pid = urllib.parse.quote(proj.id)
        status, wav_bytes, hdrs = _http_audition(
            f"{self.base}/api/projects/{pid}/audition-slice?cut=default",
            {"start_ms": 0, "end_ms": 2000, "mode": "edited", "pad_ms": 0},
        )
        self.assertEqual(status, 200)
        rate, channels, width, dur_ms, samples = _parse_wav_bytes(wav_bytes)
        self.assertEqual((rate, channels, width), (48000, 2, 2))
        self.assertAlmostEqual(dur_ms, 990, delta=10)
        self.assertEqual(int(hdrs["x-audition-duration-ms"]), dur_ms)
        # 核心断言：全程 0 个负值反相回绕样点，且峰值受限幅器保护不硬顶 32767
        inverted_pop_samples = sum(1 for s in samples if s < 0)
        self.assertEqual(inverted_pop_samples, 0)
        self.assertGreater(min(samples), 20000)
        self.assertLess(max(samples), 32767)

    def test_10_audition_slice_nonfinite_body_limit_segment_and_duration_caps(self) -> None:
        pid = urllib.parse.quote(self.project.id)
        path = f"/api/projects/{pid}/audition-slice"
        url = f"{self.base}{path}"

        # 1. NaN / Infinity / -Infinity 必须返回 400 而非 500 OverflowError
        for raw_json in (
            '{"start_ms": Infinity, "end_ms": 1000, "mode": "original"}',
            '{"start_ms": 0, "end_ms": Infinity, "mode": "original"}',
            '{"start_ms": -Infinity, "end_ms": 1000, "mode": "original"}',
            '{"start_ms": NaN, "end_ms": 1000, "mode": "original"}',
            '{"start_ms": 0, "end_ms": 1000, "pad_ms": Infinity, "mode": "original"}',
            '{"start_ms": 0, "end_ms": 1000, "pad_ms": NaN, "mode": "original"}',
        ):
            with self.subTest(raw_json=raw_json):
                req = urllib.request.Request(
                    url,
                    data=raw_json.encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=10)
                self.assertEqual(ctx.exception.code, 400)
                ctx.exception.read()

        # 2. 超大 JSON 请求体（> 4 MB）必须返回 413 且不等读完内存打爆
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.putrequest("POST", path)
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(_MAX_JSON_BODY_BYTES + 128))
            conn.endheaders()
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(resp.status, 413)
            self.assertFalse(body.get("ok"))
        finally:
            conn.close()

        # 3. 超过 64 段 clipped_ranges 返回 400
        self.project.create_cut(
            "too-many-segs",
            "超 64 段测试",
            {"rows": [{"id": "s1", "checked": True, "text": "呃我们呢今天"}], "order": []},
        )
        many_ranges = [
            {"start_ms": i * 40, "end_ms": i * 40 + 20, "source_segment_ids": [f"s1#{i + 1}"]}
            for i in range(65)
        ]
        write_json(
            self.project.cut_clip_plan_path("too-many-segs"),
            {"strategy": "token_padding", "ranges": many_ranges},
        )
        code_segs, err_segs = _http_error(
            f"{self.base}/api/projects/{pid}/audition-slice?cut=too-many-segs",
            method="POST",
            payload={"start_ms": 0, "end_ms": 4000, "mode": "edited"},
        )
        self.assertEqual(code_segs, 400)
        self.assertIn("64", err_segs.get("error", ""))

        # 4. 段数 <= 64 但重排重复致总合成时长 > 35000ms 返回 400
        self.project.create_cut(
            "too-long-synth",
            "总合成超 35s 测试",
            {"rows": [{"id": "s1", "checked": True, "text": "呃我们呢今天"}], "order": []},
        )
        repeated_ranges = []
        for idx in range(20):
            repeated_ranges.append({"start_ms": 400, "end_ms": 1400, "source_segment_ids": [f"s1#{idx * 2 + 1}"]})
            repeated_ranges.append({"start_ms": 2300, "end_ms": 3300, "source_segment_ids": [f"s2#{idx * 2 + 2}"]})
        # 40 段 <= 64，但总合成时长 = 40 * 1000ms = 40000ms > 35000ms
        write_json(
            self.project.cut_clip_plan_path("too-long-synth"),
            {"strategy": "token_padding", "ranges": repeated_ranges},
        )
        code_dur, err_dur = _http_error(
            f"{self.base}/api/projects/{pid}/audition-slice?cut=too-long-synth",
            method="POST",
            payload={"start_ms": 0, "end_ms": 4000, "mode": "edited"},
        )
        self.assertEqual(code_dur, 400)
        self.assertIn("35000", err_dur.get("error", ""))

    def test_11_audition_slice_ts_pts_zero_frame_reject_cache_hardening_and_concurrency(self) -> None:
        # 1. 非零起始 PTS 容器 (.ts) 快寻址必须相对零点对齐、不截断且不产出 0 帧
        ts_path = self.workspace.root / "nonzero_pts.ts"
        ts_expr = r"if(between(t\,2.1\,2.4)\,0.5*sin(2*PI*440*t)\,if(between(t\,2.5\,3.5)\,0.5*sin(2*PI*660*t)\,0))"
        subprocess.run(
            [
                _ffmpeg_bin(),
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=#1e293b:s=160x120:r=25:d=6.0",
                "-f",
                "lavfi",
                "-i",
                f"aevalsrc={ts_expr}:s=48000:d=6.0",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-f",
                "mpegts",
                str(ts_path),
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        ts_proj = self.workspace.create_project("ts-demo", source_path=ts_path, imported_via="path")
        ts_proj.update_state(stage="ready", duration_ms=6000)
        ts_pid = urllib.parse.quote(ts_proj.id)
        for s_ms, e_ms, exp_dur in ((2100, 2400, 300), (2500, 3500, 1000)):
            status_ts, wav_ts, hdrs_ts = _http_audition(
                f"{self.base}/api/projects/{ts_pid}/audition-slice",
                {"start_ms": s_ms, "end_ms": e_ms, "mode": "original"},
            )
            self.assertEqual(status_ts, 200)
            _, _, _, dur_ts, samples_ts = _parse_wav_bytes(wav_ts)
            self.assertAlmostEqual(dur_ts, exp_dur, delta=30)
            self.assertEqual(int(hdrs_ts["x-audition-duration-ms"]), dur_ts)
            self.assertGreater(max(abs(x) for x in samples_ts), 2000)

        # 2. 0 帧空 WAV 必须报错拒存缓存（视频 4s 但音轨仅 1.2s，请求 [2500, 3200]）
        short_audio_mp4 = self.workspace.root / "short_audio_4s.mp4"
        subprocess.run(
            [
                _ffmpeg_bin(),
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=#1e293b:s=160x120:r=25:d=4.0",
                "-f",
                "lavfi",
                "-i",
                "aevalsrc=0.4*sin(2*PI*440*t):s=48000:d=1.2",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                str(short_audio_mp4),
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        zero_proj = self.workspace.create_project("zero-frame-demo", source_path=short_audio_mp4, imported_via="path")
        zero_proj.update_state(stage="ready", duration_ms=4000)
        zero_pid = urllib.parse.quote(zero_proj.id)
        code_zero, err_zero = _http_error(
            f"{self.base}/api/projects/{zero_pid}/audition-slice",
            method="POST",
            payload={"start_ms": 2500, "end_ms": 3200, "mode": "original"},
        )
        self.assertEqual(code_zero, 500)
        self.assertIn("0 帧", err_zero.get("error", ""))
        zero_cache = zero_proj.dir / ".audition_cache"
        if zero_cache.exists():
            self.assertEqual(list(zero_cache.iterdir()), [])

        # 3. .audition_cache 为 symlink 时返回 403 拒绝读写
        sym_proj = self.workspace.create_project("sym-cache-demo", source_path=self.source_mp4, imported_via="path")
        sym_proj.update_state(stage="ready", duration_ms=4000)
        outside_dir = self.root / "outside_cache_target"
        outside_dir.mkdir(parents=True, exist_ok=True)
        (sym_proj.dir / ".audition_cache").symlink_to(outside_dir)
        code_sym, _ = _http_error(
            f"{self.base}/api/projects/{urllib.parse.quote(sym_proj.id)}/audition-slice",
            method="POST",
            payload={"start_ms": 400, "end_ms": 1000, "mode": "original"},
        )
        self.assertEqual(code_sym, 403)
        self.assertEqual(list(outside_dir.iterdir()), [])

        # 4. 先读内存再驱逐 + 清理超龄 .part.wav 与孤儿 .json（不误删活跃临时文件）
        prune_proj = self.workspace.create_project("prune-cache-demo", source_path=self.source_mp4, imported_via="path")
        prune_proj.update_state(stage="ready", duration_ms=4000)
        cache_dir = prune_proj.dir / ".audition_cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        base_ts = time.time() - 3600
        for idx in range(70):
            stem = f"stale_{idx:03d}"
            w = cache_dir / f"{stem}.wav"
            m = cache_dir / f"{stem}.json"
            w.write_bytes(b"RIFF" + b"\x00" * 64)
            m.write_text('{"duration_ms":100,"segments":[]}', encoding="utf-8")
            os.utime(w, (base_ts + idx, base_ts + idx))
        orphan_json = cache_dir / "orphan_only.json"
        orphan_json.write_text('{"duration_ms":100,"segments":[]}', encoding="utf-8")
        stale_part = cache_dir / ".dead.12345678.part.wav"
        stale_part.write_bytes(b"partial")
        os.utime(stale_part, (base_ts, base_ts))
        active_part = cache_dir / ".inflight.87654321.part.wav"
        active_part.write_bytes(b"in-progress")

        status_pr, wav_pr, hdrs_pr = _http_audition(
            f"{self.base}/api/projects/{urllib.parse.quote(prune_proj.id)}/audition-slice",
            {"start_ms": 400, "end_ms": 1200, "mode": "original"},
        )
        self.assertEqual(status_pr, 200)
        self.assertEqual(hdrs_pr.get("x-audition-cache"), "miss")
        _, _, _, dur_pr, _ = _parse_wav_bytes(wav_pr)
        self.assertAlmostEqual(dur_pr, 800, delta=25)
        self.assertFalse(orphan_json.exists())
        self.assertFalse(stale_part.exists())
        self.assertTrue(active_part.exists())
        remaining_wavs = [p for p in cache_dir.glob("*.wav") if not p.name.startswith(".")]
        self.assertLessEqual(len(remaining_wavs), 64)

        # 5. 并发信号量上限 = 4 + 同键并发请求去重无 500 竞态
        self.assertEqual(_AUDITION_FFMPEG_MAX_CONCURRENCY, 4)
        self.assertEqual(_AUDITION_FFMPEG_SEMAPHORE._initial_value, 4)
        conc_proj = self.workspace.create_project("conc-demo", source_path=self.source_mp4, imported_via="path")
        conc_proj.update_state(stage="ready", duration_ms=4000)
        conc_url = f"{self.base}/api/projects/{urllib.parse.quote(conc_proj.id)}/audition-slice"
        req_body = {"start_ms": 500, "end_ms": 1800, "mode": "original"}
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            futs = [pool.submit(_http_audition, conc_url, req_body) for _ in range(6)]
            results = [f.result() for f in futs]
        self.assertTrue(all(st == 200 for st, _, _ in results))
        first_wav = results[0][1]
        self.assertTrue(all(wb == first_wav for _, wb, _ in results))
        cache_statuses = [h.get("x-audition-cache") for _, _, h in results]
        self.assertEqual(cache_statuses.count("miss"), 1)
        self.assertEqual(cache_statuses.count("hit"), 5)

    def test_12_sync_row_tokens_with_text_multi_edit_and_struck_protection(self) -> None:
        # 1. 同句两处不等长修改：绝不把中间所有 token 置空 ""
        row_multi: dict[str, Any] = {
            "id": "s_multi",
            "tokens": [
                {"text": "我们", "start_ms": 0, "end_ms": 100},
                {"text": "用", "start_ms": 100, "end_ms": 200},
                {"text": "胶子", "start_ms": 200, "end_ms": 400},
                {"text": "做了", "start_ms": 400, "end_ms": 600},
                {"text": "一个", "start_ms": 600, "end_ms": 800},
                {"text": "很棒的", "start_ms": 800, "end_ms": 1000},
                {"text": "胶子", "start_ms": 1000, "end_ms": 1200},
                {"text": "项目", "start_ms": 1200, "end_ms": 1400},
            ],
        }
        StudioApplication._sync_row_tokens_with_text(
            row_multi,
            "我们用超级交子做了一个很棒的超级交子项目",
        )
        self.assertEqual(
            [t["text"] for t in row_multi["tokens"]],
            ["我们", "用", "超级交子", "做了", "一个", "很棒的", "超级交子", "项目"],
        )

        # 2. 含 trim + cuts 的行，保存 kept-only 文本后重载不误改已删词槽位，且两处改字保住中间词
        row_struck: dict[str, Any] = {
            "id": "s_struck",
            "trim": {"start_token": 1, "end_token": 7},
            "cuts": [{"start_token": 4, "end_token": 4}],
            "tokens": [
                {"text": "呃", "start_ms": 0, "end_ms": 100},
                {"text": "我们", "start_ms": 100, "end_ms": 200},
                {"text": "用", "start_ms": 200, "end_ms": 300},
                {"text": "胶子", "start_ms": 300, "end_ms": 500},
                {"text": "呢", "start_ms": 500, "end_ms": 600},
                {"text": "做了", "start_ms": 600, "end_ms": 800},
                {"text": "胶子", "start_ms": 800, "end_ms": 1000},
                {"text": "项目", "start_ms": 1000, "end_ms": 1200},
            ],
        }
        StudioApplication._sync_row_tokens_with_text(row_struck, "我们用胶子做了胶子项目")
        self.assertEqual(
            [t["text"] for t in row_struck["tokens"]],
            ["呃", "我们", "用", "胶子", "呢", "做了", "胶子", "项目"],
        )
        StudioApplication._sync_row_tokens_with_text(row_struck, "我们用超级交子做了超级交子项目")
        self.assertEqual(
            [t["text"] for t in row_struck["tokens"]],
            ["呃", "我们", "用", "超级交子", "呢", "做了", "超级交子", "项目"],
        )

        # 3. 含 cuts 的行，若 text 保留全句词并改了某个保留词（如词典纠错），仍不误伤已删词槽位
        row_full: dict[str, Any] = {
            "id": "s_full",
            "cuts": [{"start_token": 0, "end_token": 0}, {"start_token": 2, "end_token": 2}],
            "tokens": [
                {"text": "呃", "start_ms": 0, "end_ms": 100},
                {"text": "我们", "start_ms": 100, "end_ms": 200},
                {"text": "呢", "start_ms": 200, "end_ms": 300},
                {"text": "做胶子", "start_ms": 300, "end_ms": 600},
            ],
        }
        StudioApplication._sync_row_tokens_with_text(row_full, "呃我们呢做超级交子")
        self.assertEqual([t["text"] for t in row_full["tokens"]], ["呃", "我们", "呢", "做超级交子"])

        # 3b. 巧合把保留词改成与已删词同字时，仍投影到保留词槽位而非吞进已删词
        row_coincide: dict[str, Any] = {
            "id": "s_coin",
            "cuts": [{"start_token": 0, "end_token": 0}],
            "tokens": [
                {"text": "呃", "start_ms": 0, "end_ms": 100},
                {"text": "我们", "start_ms": 100, "end_ms": 200},
                {"text": "今天", "start_ms": 200, "end_ms": 400},
            ],
        }
        StudioApplication._sync_row_tokens_with_text(row_coincide, "呃今天")
        self.assertEqual([t["text"] for t in row_coincide["tokens"]], ["呃", "呃", "今天"])

        # 4. 端到端 GET /editor 重载验证：trim/cuts 先于 _sync_row_tokens_with_text 挂载
        self.project.write_edl(
            "default",
            {
                "rows": [
                    {
                        "id": "s1",
                        "checked": True,
                        "text": "大家们今天",
                        "trim": {"start_token": 1, "end_token": 3},
                        "cuts": [{"start_token": 2, "end_token": 2}],
                    },
                    {"id": "s2", "checked": True, "text": "核心观点非常关键"},
                ],
                "order": [],
            },
        )
        pid = urllib.parse.quote(self.project.id)
        code_ed, ed_data = _http_json(f"{self.base}/api/projects/{pid}/editor?cut=default")
        self.assertEqual(code_ed, 200)
        s1_reloaded = next(r for r in ed_data["rows"] if r["id"] == "s1")
        # token 0("呃") 与 token 2("呢") 为已删槽位必须原样保住；仅 token 1("我们"→"大家们") 被局部投影
        self.assertEqual(
            [t["text"] for t in s1_reloaded["tokens"]],
            ["呃", "大家们", "呢", "今天"],
        )

    def test_13_parse_filler_sweep_post_expansion_guards(self) -> None:
        # 1. 扩张后总覆盖率 > 50% 拦截：[1..2] (2/5=40%) 经叠词向左吸收扩成 [0..2] (3/5=60% > 50%)
        rows_over50 = [
            {
                "id": "s_50",
                "tokens": [
                    {"text": "他们", "start_ms": 0, "end_ms": 100},
                    {"text": "生", "start_ms": 100, "end_ms": 200},
                    {"text": "这个", "start_ms": 200, "end_ms": 300},
                    {"text": "他们", "start_ms": 300, "end_ms": 400},
                    {"text": "好", "start_ms": 400, "end_ms": 500},
                ],
            }
        ]
        sugs_50, dropped_50 = self.app._parse_filler_sweep(
            {"cuts": [{"segment_id": "s_50", "span_text": "生这个"}]},
            rows_over50,
        )
        self.assertEqual(sugs_50, [])
        self.assertGreaterEqual(dropped_50, 1)

        # 2. 扩张后侵入既有 trim 拦截：trim 已删 [0..1]，AI 删 [2..3] 扩成 [1..3] 侵入 token 1
        base_8_tokens = [
            {"text": "去", "start_ms": 0, "end_ms": 100},
            {"text": "他们", "start_ms": 100, "end_ms": 200},
            {"text": "生", "start_ms": 200, "end_ms": 300},
            {"text": "这个", "start_ms": 300, "end_ms": 400},
            {"text": "他们", "start_ms": 400, "end_ms": 500},
            {"text": "问题", "start_ms": 500, "end_ms": 600},
            {"text": "解决", "start_ms": 600, "end_ms": 700},
            {"text": "完了", "start_ms": 700, "end_ms": 800},
        ]
        sugs_trim, dropped_trim = self.app._parse_filler_sweep(
            {"cuts": [{"segment_id": "s_trim", "span_text": "生这个"}]},
            [{"id": "s_trim", "tokens": base_8_tokens, "trim": {"start_token": 2, "end_token": 7}}],
        )
        self.assertEqual(sugs_trim, [])
        self.assertGreaterEqual(dropped_trim, 1)

        # 3. 扩张后侵入既有 cuts 拦截：cuts 已占 token 1，AI 删 [2..3] 扩成 [1..3] 侵入 token 1
        sugs_cuts, dropped_cuts = self.app._parse_filler_sweep(
            {"cuts": [{"segment_id": "s_cuts", "span_text": "生这个"}]},
            [{"id": "s_cuts", "tokens": base_8_tokens, "cuts": [{"start_token": 1, "end_token": 1}]}],
        )
        self.assertEqual(sugs_cuts, [])
        self.assertGreaterEqual(dropped_cuts, 1)

        # 4. 扩张后叠加既有 cuts 突破 50% 上限拦截：6 词句已有 cut[0]，AI [3..4] 扩为 [2..4] 致 4/6 > 50%
        rows_combined = [
            {
                "id": "s_comb",
                "cuts": [{"start_token": 0, "end_token": 0}],
                "tokens": [
                    {"text": "呃", "start_ms": 0, "end_ms": 100},
                    {"text": "我", "start_ms": 100, "end_ms": 200},
                    {"text": "他们", "start_ms": 200, "end_ms": 300},
                    {"text": "生", "start_ms": 300, "end_ms": 400},
                    {"text": "这个", "start_ms": 400, "end_ms": 500},
                    {"text": "他们", "start_ms": 500, "end_ms": 600},
                ],
            }
        ]
        sugs_comb, dropped_comb = self.app._parse_filler_sweep(
            {"cuts": [{"segment_id": "s_comb", "span_text": "生这个"}]},
            rows_combined,
        )
        self.assertEqual(sugs_comb, [])
        self.assertGreaterEqual(dropped_comb, 1)


if __name__ == "__main__":
    unittest.main()
