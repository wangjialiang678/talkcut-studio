"""Sprint 5 ROI #5 回归测试：共享 Cut 解析器 + 跨进程目录写锁 + 过期 B-roll 强拦截 + Studio 四闸门总览 + 手术刀拆块兼容。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request
from typing import Any

from cutpoint_lab.contracts import (
    SCHEMA_BROLL_PLAN,
    SCHEMA_HANDOFF,
    SCHEMA_POLISH_MANIFEST,
    SCHEMA_REVIEW_DECISIONS,
    atomic_write_json,
    canonical_sha256,
    file_sha256,
    read_json,
    validate_contract,
)
from cutpoint_lab.cut_resolver import (
    CUT_LOCK_FILENAME,
    CutLockTimeoutError,
    check_broll_plan_freshness,
    compute_handoff_fingerprints,
    cut_write_lock,
    resolve_cut,
    summarize_cut_gates,
)
from cutpoint_lab import cut_resolver as cut_resolver_mod
from cutpoint_lab.polish import run_machine_qc as pkg_run_machine_qc
from cutpoint_lab.polish.copy_sheet import (
    COPY_STATUS_CONFIRMED,
    COPY_STATUS_PENDING,
    apply_copy_sheet,
    export_copy_sheet,
)
from cutpoint_lab.polish.machine_qc import (
    evaluate_machine_qc_metrics,
    parse_ebur128_summary,
    run_machine_qc as direct_run_machine_qc,
)
from cutpoint_lab.polish.orchestrator import (
    PolishError,
    PolishOrchestrator,
    _resolve_orchestrator_lock_dir,
    discover_sidecars,
    load_polish_input_context,
    run_machine_qc as orch_run_machine_qc,
)
from cutpoint_lab.polish.review_dashboard import build_review_dashboard, import_review_decisions
from cutpoint_lab.studio.config import EnvStore
from cutpoint_lab.studio.polish_runner import validate_polish_handoff_request
from cutpoint_lab.studio.server import ConflictError, StudioApplication, bind_server
from cutpoint_lab.studio.workspace import Workspace
from cutpoint_lab.style_pack import compute_bgm_confirm_sha256


REPO_ROOT = Path(__file__).resolve().parents[1]


def _ffmpeg_bin() -> str:
    return shutil.which("ffmpeg") or "ffmpeg"


def _make_tiny_mp4(path: Path, *, duration_s: float = 2.0, width: int = 320, height: int = 568, color: str = "#182838") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        _ffmpeg_bin(),
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c={color}:s={width}x{height}:r=24:d={duration_s:.2f}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=320:sample_rate=48000:duration={duration_s:.2f}",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "28",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "96k",
        str(path),
    ]
    proc = subprocess.run(cmd, check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60)
    if proc.returncode != 0 or not path.is_file():
        raise RuntimeError(f"生成测试视频失败: {proc.stderr}")
    return path


def _make_handoff_doc(
    cut_dir: Path,
    *,
    project_id: str,
    cut_name: str,
    video_path: Path,
    duration_ms: int = 2000,
    seg_text: str = "这是一句原始精剪口播。",
    is_multicam: bool = False,
) -> tuple[Path, dict[str, Any]]:
    cut_dir.mkdir(parents=True, exist_ok=True)
    rel_video = os.path.relpath(video_path.resolve(), cut_dir.resolve()).replace("\\", "/")
    vid_sha = file_sha256(video_path)
    doc: dict[str, Any] = {
        "schema_version": SCHEMA_HANDOFF,
        "mode": "from_talkcut",
        "created_at": "2026-12-01T10:00:00+08:00",
        "project_id": project_id,
        "cut_name": cut_name,
        "source": {
            "path": str(video_path),
            "original_path": str(video_path),
            "duration_ms": duration_ms,
            "width": 320,
            "height": 568,
            "fps": 24.0,
        },
        "edited": {
            "video_rel_path": rel_video,
            "sha256": vid_sha,
            "duration_ms": duration_ms,
            "width": 320,
            "height": 568,
            "fps": 24.0,
        },
        "fingerprints": {
            "edited_video_sha256": vid_sha,
        },
        "audio": {"has_audio": True, "sample_rate": 48000, "channels": 2},
        "pacing": {"speed": 1.0},
        "cuts": [],
        "cuts_ms": [],
        "source_spans": [
            {
                "span_index": 0,
                "source_start_ms": 0,
                "source_end_ms": duration_ms,
                "out_start_ms": 0,
                "out_end_ms": duration_ms,
                "speed": 1.0,
            }
        ],
        "segments": [
            {
                "id": "seg_0001",
                "start_ms": 0,
                "end_ms": duration_ms,
                "text": seg_text,
                "tokens": [
                    {"text": seg_text[:3], "start_ms": 0, "end_ms": duration_ms // 2},
                    {"text": seg_text[3:], "start_ms": duration_ms // 2, "end_ms": duration_ms},
                ],
            }
        ],
        "chapters": [
            {
                "chapter_id": "ch_01",
                "index": 1,
                "title": "开场主题",
                "short_title": "开场",
                "start_ms": 0,
                "end_ms": duration_ms,
            }
        ],
        "quotes": [],
        "speakers": [{"speaker_id": "0", "total_ms": duration_ms, "ratio": 1.0}],
        "theme": {"title": "测试标题", "subtitle": "测试副标题", "summary": "摘要"},
        "qc": {
            "machine_qc": {"status": "pass"},
            "semantic_review": {"status": "skipped"},
            "copy_confirmation": {"status": "pending"},
            "human_review": {"status": "pending"},
        },
    }
    if is_multicam:
        doc["picture_locked"] = True
        doc["x_multicam"] = {"enabled": True, "picture_locked": True}
    errs = validate_contract(doc, SCHEMA_HANDOFF)
    if errs:
        raise AssertionError(f"测试 handoff 不合法: {errs}")
    hpath = atomic_write_json(cut_dir / "handoff.json", doc)
    return hpath, doc


def _make_locked_broll_plan(
    plan_path: Path,
    *,
    project_id: str,
    cut_name: str,
    broll_asset: Path,
    handoff_sha256: str | None,
) -> Path:
    doc: dict[str, Any] = {
        "schema_version": SCHEMA_BROLL_PLAN,
        "project_id": project_id,
        "cut_name": cut_name,
        "status": "locked",
        "assets_ready": True,
        "slots": [
            {
                "slot_id": "br_01",
                "enabled": True,
                "start_ms": 400,
                "end_ms": 1400,
                "mode": "overlay",
                "local_path": str(broll_asset),
                "fade_ms": 100,
                "mute_audio": True,
            }
        ],
    }
    if handoff_sha256 is not None:
        doc["handoff_sha256"] = handoff_sha256
    errs = validate_contract(doc, SCHEMA_BROLL_PLAN)
    if errs:
        raise AssertionError(f"测试 broll_plan 不合法: {errs}")
    return atomic_write_json(plan_path, doc)


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def _http_error(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    try:
        _http_json(url, method=method, payload=payload)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            body = {"raw": raw}
        return exc.code, body
    raise AssertionError(f"Expected HTTP error for {method} {url}")


def _spawn_cross_process_lock_holder(cut_dir: Path, *, hold_seconds: float = 3.0) -> tuple[subprocess.Popen[str], Path]:
    """启动真实子进程持有 `cut_write_lock(cut_dir)`，并通过就绪标记文件同步握手。"""

    ready_flag = cut_dir / ".holder_ready"
    script = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from cutpoint_lab.cut_resolver import cut_write_lock\n"
        "d = Path(sys.argv[1])\n"
        "flag = Path(sys.argv[2])\n"
        "hold = float(sys.argv[3])\n"
        "with cut_write_lock(d, timeout_s=5.0):\n"
        "    flag.write_text('locked', encoding='utf-8')\n"
        "    time.sleep(hold)\n"
    )
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}
    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(cut_dir), str(ready_flag), str(hold_seconds)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if ready_flag.is_file():
            return proc, ready_flag
        if proc.poll() is not None:
            out, err = proc.communicate()
            raise RuntimeError(f"锁持有子进程提前退出 ({proc.returncode}): {out} {err}")
        time.sleep(0.02)
    proc.kill()
    proc.communicate()
    raise TimeoutError("等待子进程获取 cut_write_lock 超时")


def _cleanup_proc(proc: subprocess.Popen[str]) -> None:
    try:
        proc.terminate()
        proc.communicate(timeout=5.0)
    except Exception:  # noqa: BLE001
        proc.kill()
        proc.communicate(timeout=5.0)


class CutResolverAndLockTests(unittest.TestCase):
    """验证统一单机/多机位 Cut 解析器、跨进程目录锁与安全边界。"""

    def test_01_resolve_single_cam_multicam_and_root_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = Workspace(root / "workspace")
            dummy_vid = root / "dummy.mp4"
            dummy_vid.write_bytes(b"fake-mp4-bytes-v1")

            # 1) 单机位标准项目（有 state.json + cuts/default/handoff.json）
            sc_proj = ws.create_project("single-cam", source_path=dummy_vid, imported_via="path")
            sc_hpath, sc_doc = _make_handoff_doc(
                sc_proj.cut_dir("default"),
                project_id=sc_proj.id,
                cut_name="default",
                video_path=dummy_vid,
            )
            res_sc = resolve_cut(sc_proj.dir, trusted_root=ws.root)
            self.assertEqual(res_sc.project_kind, "single_cam")
            self.assertTrue(res_sc.has_state_json)
            self.assertFalse(res_sc.is_multicam)
            self.assertEqual(res_sc.cut_name, "default")
            self.assertEqual(res_sc.coordinate_domain, "output_timeline")
            self.assertEqual(res_sc.handoff_path, sc_hpath.resolve())
            self.assertEqual(res_sc.handoff_sha256, file_sha256(sc_hpath))
            self.assertEqual(res_sc.handoff_canonical_sha256, canonical_sha256(sc_doc, strip_volatile=True))

            # 2) 物理多机位项目（无 state.json，仅 cuts/multicam/handoff.json + multicam_plan.json + multicam_sync.json）
            mc_dir = ws.root / "mc_interview_proj"
            mc_cut = mc_dir / "cuts" / "multicam"
            mc_hpath, _ = _make_handoff_doc(
                mc_cut,
                project_id="mc_interview_proj",
                cut_name="multicam",
                video_path=dummy_vid,
                is_multicam=True,
            )
            atomic_write_json(mc_dir / "multicam_sync.json", {"project_id": "mc_interview_proj", "angles": []})
            atomic_write_json(
                mc_cut / "multicam_plan.json",
                {"picture_locked": True, "shots": [{"output_start_ms": 0, "output_end_ms": 2000, "camera_id": "A"}]},
            )
            res_mc = resolve_cut(mc_dir, trusted_root=ws.root)
            self.assertEqual(res_mc.project_kind, "multicam")
            self.assertFalse(res_mc.has_state_json)
            self.assertTrue(res_mc.is_multicam)
            self.assertTrue(res_mc.picture_locked)
            self.assertEqual(res_mc.cut_name, "multicam")
            self.assertEqual(res_mc.handoff_path, mc_hpath.resolve())
            self.assertEqual(res_mc.multicam_plan_path, (mc_cut / "multicam_plan.json").resolve())

            # load_polish_input_context 传入无 cuts/default 的多机位项目根目录也能通过共享解析器命中 cuts/multicam/handoff.json
            ctx_mc, _ = load_polish_input_context(mc_dir)
            self.assertEqual(ctx_mc.cut_name, "multicam")
            self.assertEqual(ctx_mc.handoff_path, mc_hpath.resolve())

            # 3) 根级独立 handoff.json（无 state.json，无 cuts/ 子目录）
            flat_dir = ws.root / "flat_handoff_proj"
            flat_hpath, _ = _make_handoff_doc(
                flat_dir,
                project_id="flat_handoff_proj",
                cut_name="default",
                video_path=dummy_vid,
            )
            res_flat = resolve_cut(flat_dir, trusted_root=ws.root)
            self.assertEqual(res_flat.cut_name, "default")
            self.assertEqual(res_flat.cut_dir, flat_dir.resolve())
            self.assertEqual(res_flat.handoff_path, flat_hpath.resolve())

            # 4) 符号链接越界拦截：越界项目目录抛 PermissionError
            outside = root / "outside_secret"
            outside.mkdir()
            (outside / "handoff.json").write_text("{}", encoding="utf-8")
            os.symlink(outside, ws.root / "symlink_escape")
            with self.assertRaises(PermissionError):
                resolve_cut(ws.root / "symlink_escape", trusted_root=ws.root)

    def test_02_cut_write_lock_cross_process_reentrant_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cut_dir = Path(tmp) / "cuts" / "default"
            cut_dir.mkdir(parents=True)

            # 1) 同线程重入不死锁
            with cut_write_lock(cut_dir, timeout_s=1.0) as lp1:
                self.assertEqual(lp1.name, CUT_LOCK_FILENAME)
                with cut_write_lock(cut_dir, timeout_s=0.1) as lp2:
                    self.assertEqual(lp1, lp2)

            # 2) 同进程跨线程互斥
            entered = threading.Event()
            release = threading.Event()

            def _holder_thread() -> None:
                with cut_write_lock(cut_dir, timeout_s=2.0):
                    entered.set()
                    release.wait(timeout=3.0)

            t = threading.Thread(target=_holder_thread, daemon=True)
            t.start()
            self.assertTrue(entered.wait(timeout=2.0))
            try:
                with self.assertRaises(CutLockTimeoutError):
                    with cut_write_lock(cut_dir, timeout_s=0.1):
                        pass
            finally:
                release.set()
                t.join(timeout=3.0)

            # 3) 真实跨进程 fcntl.flock 互斥（子进程持锁 -> 主进程超时抛 CutLockTimeoutError）
            proc, _flag = _spawn_cross_process_lock_holder(cut_dir, hold_seconds=2.5)
            try:
                with self.assertRaises(CutLockTimeoutError) as ctx_err:
                    with cut_write_lock(cut_dir, timeout_s=0.15):
                        pass
                self.assertIn(CUT_LOCK_FILENAME, str(ctx_err.exception))
                self.assertIn(f"pid={proc.pid}", str(ctx_err.exception))
            finally:
                _cleanup_proc(proc)

            # 子进程释放后可立即重新获锁
            with cut_write_lock(cut_dir, timeout_s=1.0) as lp_after:
                self.assertTrue(lp_after.is_file())

            # 4) 无 fcntl/msvcrt 平台安全降级
            with mock.patch.object(cut_resolver_mod, "fcntl", None), mock.patch.object(
                cut_resolver_mod, "msvcrt", None
            ):
                with cut_write_lock(cut_dir, timeout_s=0.5) as lp_win:
                    self.assertEqual(lp_win.name, CUT_LOCK_FILENAME)


class StaleBrollRejectionTests(unittest.TestCase):
    """验证过期 B-roll 强校验拦截（自动探测拒用标注 stale + 显式传入抛 PolishError）。"""

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要本机 ffmpeg/ffprobe")
    def test_03_stale_locked_broll_blocked_in_discover_and_render(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cut_dir = root / "cuts" / "default"
            polish_dir = cut_dir / "polish"
            vid_v1 = _make_tiny_mp4(cut_dir / "edited_v1.mp4", duration_s=2.0, color="#182838")
            vid_v2 = _make_tiny_mp4(cut_dir / "edited_v2.mp4", duration_s=1.8, color="#283848")
            broll_clip = _make_tiny_mp4(root / "broll_asset.mp4", duration_s=1.0, width=320, height=180, color="#228833")

            hpath_v1, doc_v1 = _make_handoff_doc(
                cut_dir,
                project_id="proj-broll-stale",
                cut_name="default",
                video_path=vid_v1,
                duration_ms=2000,
                seg_text="微切前的原始口播内容。",
            )
            file_sha_v1, canon_sha_v1 = compute_handoff_fingerprints(hpath_v1, doc_v1)
            assert file_sha_v1 and canon_sha_v1

            # 1) 基于 v1 锁定的 broll_plan（使用 file_sha256）：v1 下正常命中
            broll_path = _make_locked_broll_plan(
                cut_dir / "broll" / "broll_plan.json",
                project_id="proj-broll-stale",
                cut_name="default",
                broll_asset=broll_clip,
                handoff_sha256=file_sha_v1,
            )
            sc_fresh = discover_sidecars(
                cut_dir,
                polish_dir,
                handoff=doc_v1,
                handoff_sha256=file_sha_v1,
                expected_duration_ms=2000,
            )
            self.assertIsNotNone(sc_fresh["broll_plan"])
            self.assertNotIn("broll_plan", sc_fresh["skipped_reasons"])

            # 1b) 规范内容哈希 canonical_sha256 同样被认可为新鲜
            fresh_canon = check_broll_plan_freshness(
                {"handoff_sha256": canon_sha_v1},
                handoff_path=hpath_v1,
                handoff=doc_v1,
            )
            self.assertFalse(fresh_canon["is_stale"])

            # 2) 模拟微切/重剪更新 handoff.json -> v2（原 broll_plan 依然 status=="locked" 且 assets_ready==True）
            hpath_v2, doc_v2 = _make_handoff_doc(
                cut_dir,
                project_id="proj-broll-stale",
                cut_name="default",
                video_path=vid_v2,
                duration_ms=1800,
                seg_text="微切后删掉口癖的新时间轴。",
            )
            file_sha_v2 = file_sha256(hpath_v2)
            self.assertNotEqual(file_sha_v1, file_sha_v2)

            # 2a) 自动发现路径：绝不合入过期空镜，且 skipped_reasons["broll_plan"] 显式标注 stale
            sc_stale = discover_sidecars(
                cut_dir,
                polish_dir,
                handoff=doc_v2,
                handoff_sha256=file_sha_v2,
                expected_duration_ms=1800,
            )
            self.assertIsNone(sc_stale["broll_plan"])
            self.assertIsNone(sc_stale["broll_plan_path"])
            self.assertIn("broll_plan", sc_stale["skipped_reasons"])
            self.assertIn("stale", sc_stale["skipped_reasons"]["broll_plan"].lower())

            # 2b) 完整 orchestrator.render(dry_run=True) 自动探测路径：broll_slots_applied=0 且 manifest 不引用旧空镜
            orch = PolishOrchestrator(repo_root=REPO_ROOT)
            render_res = orch.render(
                hpath_v2,
                aspect="9:16",
                framing="center",
                allow_unconfirmed_copy=True,
                skip_cover=True,
                skip_review_board=True,
                dry_run=True,
            )
            self.assertTrue(render_res["ok"])
            self.assertEqual(render_res["filter_summary"]["broll_slots_applied"], 0)
            self.assertIsNone(render_res["manifest"]["inputs"]["broll_plan_rel_path"])
            self.assertIn("broll_plan", render_res["skipped_sidecars"])
            self.assertIn("stale", render_res["skipped_sidecars"]["broll_plan"].lower())
            self.assertTrue(any("stale" in w.lower() for w in render_res["warnings"]))

            # 2c) 显式传入 --broll-plan（broll_plan_path=...）：必须抛 PolishError 明确阻断
            with self.assertRaises(PolishError) as err_ctx:
                orch.render(
                    hpath_v2,
                    aspect="9:16",
                    framing="center",
                    broll_plan_path=broll_path,
                    allow_unconfirmed_copy=True,
                    skip_cover=True,
                    skip_review_board=True,
                    dry_run=True,
                )
            self.assertIn("stale", str(err_ctx.exception).lower())
            self.assertIn("handoff_sha256", str(err_ctx.exception))

            # 2d) 跨进程写锁阻断：外部进程持锁时，orchestrator.render 必须抛 PolishError（由 CutLockTimeoutError 触发）
            proc, _flag = _spawn_cross_process_lock_holder(cut_dir, hold_seconds=2.5)
            try:
                orch_fast = PolishOrchestrator(repo_root=REPO_ROOT, lock_timeout_s=0.15)
                with self.assertRaises(PolishError) as lock_err:
                    orch_fast.render(
                        hpath_v2,
                        aspect="9:16",
                        framing="center",
                        allow_unconfirmed_copy=True,
                        dry_run=True,
                    )
                self.assertIsInstance(lock_err.exception.__cause__, CutLockTimeoutError)
                self.assertIn("写锁", str(lock_err.exception))
            finally:
                _cleanup_proc(proc)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要本机 ffmpeg/ffprobe")
    def test_03b_unversioned_broll_plan_without_handoff_sha_blocked_except_standalone_mp4(self) -> None:
        """Codex R1 反例 B：缺/空 handoff_sha256 的无版本空镜在存在 handoff 时必判 stale 并拦截，仅裸 MP4 豁免。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cut_dir = root / "cuts" / "default"
            polish_dir = cut_dir / "polish"
            vid = _make_tiny_mp4(cut_dir / "edited.mp4", duration_s=2.0)
            broll_clip = _make_tiny_mp4(root / "broll_clip.mp4", duration_s=1.0, width=320, height=180)
            hpath, hdoc = _make_handoff_doc(
                cut_dir,
                project_id="proj-broll-unversioned",
                cut_name="default",
                video_path=vid,
                duration_ms=2000,
            )
            hsha = file_sha256(hpath)

            # 1) 省略 handoff_sha256（schema 合法、locked、assets_ready=True）
            unver_path = _make_locked_broll_plan(
                cut_dir / "broll" / "broll_plan.json",
                project_id="proj-broll-unversioned",
                cut_name="default",
                broll_asset=broll_clip,
                handoff_sha256=None,
            )
            unver_doc = read_json(unver_path)
            self.assertNotIn("handoff_sha256", unver_doc)

            fr_missing = check_broll_plan_freshness(unver_doc, handoff_path=hpath, handoff=hdoc, handoff_sha256=hsha)
            self.assertTrue(fr_missing["is_stale"])
            self.assertFalse(fr_missing["handoff_bound"])
            self.assertIn("unversioned", str(fr_missing["reason"]).lower())
            self.assertIn("missing_handoff_sha256", str(fr_missing["reason"]).lower())

            # 留空字符串 handoff_sha256 同样判 stale
            blank_doc = {**unver_doc, "handoff_sha256": "   "}
            fr_blank = check_broll_plan_freshness(blank_doc, handoff_path=hpath, handoff=hdoc, handoff_sha256=hsha)
            self.assertTrue(fr_blank["is_stale"])
            self.assertFalse(fr_blank["handoff_bound"])

            # 2) 自动发现跳过并记入 skipped_reasons["broll_plan"]（标注 stale）
            sc_auto = discover_sidecars(cut_dir, polish_dir, handoff=hdoc, handoff_sha256=hsha, expected_duration_ms=2000)
            self.assertIsNone(sc_auto["broll_plan"])
            self.assertIn("broll_plan", sc_auto["skipped_reasons"])
            self.assertIn("stale", sc_auto["skipped_reasons"]["broll_plan"].lower())
            self.assertIn("missing_handoff_sha256", sc_auto["skipped_reasons"]["broll_plan"].lower())

            orch = PolishOrchestrator(repo_root=REPO_ROOT)
            auto_render = orch.render(
                hpath,
                aspect="9:16",
                framing="center",
                allow_unconfirmed_copy=True,
                skip_cover=True,
                skip_review_board=True,
                dry_run=True,
            )
            self.assertTrue(auto_render["ok"])
            self.assertEqual(auto_render["filter_summary"]["broll_slots_applied"], 0)
            self.assertIn("stale", auto_render["skipped_sidecars"]["broll_plan"].lower())

            # 3) 显式传入 --broll-plan 必须抛 PolishError(exit_code=3) 阻断
            with self.assertRaises(PolishError) as ctx_explicit:
                orch.render(
                    hpath,
                    aspect="9:16",
                    framing="center",
                    broll_plan_path=unver_path,
                    allow_unconfirmed_copy=True,
                    skip_cover=True,
                    skip_review_board=True,
                    dry_run=True,
                )
            self.assertEqual(ctx_explicit.exception.exit_code, 3)
            self.assertIn("missing_handoff_sha256", str(ctx_explicit.exception))

            # 4) summarize_cut_gates 同样标记 Gate B stale 且提示 replan_broll
            summary = summarize_cut_gates(root, cut="default")
            self.assertEqual(summary["gates"]["gate_b"]["status"], "stale")
            self.assertTrue(summary["gates"]["gate_b"]["stale"])
            self.assertFalse(summary["gates"]["gate_b"]["handoff_bound"])
            self.assertEqual(summary["recommended_next_step"]["action"], "replan_broll")

            # 5) 无 handoff.json 的外部裸 MP4 模式豁免 handoff 绑定
            fr_standalone = check_broll_plan_freshness(unver_doc, handoff_path=None, handoff=None, handoff_sha256=None)
            self.assertFalse(fr_standalone["is_stale"])
            bare_mp4 = _make_tiny_mp4(root / "bare_input.mp4", duration_s=2.0)
            ctx_bare, sc_bare = load_polish_input_context(bare_mp4, visual_only=True, broll_plan_arg=unver_path)
            self.assertEqual(ctx_bare.mode, "standalone_video")
            self.assertIsNotNone(sc_bare["broll_plan"])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要本机 ffmpeg/ffprobe")
    def test_03c_polish_lock_dir_and_input_context_unified_on_state_default_cut(self) -> None:
        """Codex R1 反例 Cut/并发：state.default_cut=main 且 main/default 均有 handoff 时，锁目标与实际读写目标 100% 统一为 main。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = Workspace(root / "workspace")
            vid_default = _make_tiny_mp4(root / "default_clip.mp4", duration_s=2.0, color="#112233")
            vid_main = _make_tiny_mp4(root / "main_clip.mp4", duration_s=2.0, color="#332211")
            proj = ws.create_project("dual-cut-lock", source_path=vid_default, imported_via="path")

            # 设置 state.default_cut = "main"
            state_path = proj.dir / "state.json"
            state_doc = read_json(state_path)
            state_doc["default_cut"] = "main"
            atomic_write_json(state_path, state_doc)

            default_dir = proj.cut_dir("default")
            main_dir = proj.cut_dir("main")
            _make_handoff_doc(default_dir, project_id=proj.id, cut_name="default", video_path=vid_default, seg_text="这是 default 分支。")
            main_hpath, _ = _make_handoff_doc(main_dir, project_id=proj.id, cut_name="main", video_path=vid_main, seg_text="这是 main 分支。")

            # 1) 锁目标与 load_polish_input_context 必须 100% 一致指向 cuts/main
            lock_dir = _resolve_orchestrator_lock_dir(proj.dir)
            self.assertEqual(lock_dir, main_dir.resolve())
            ctx, _ = load_polish_input_context(proj.dir)
            self.assertEqual(ctx.cut_name, "main")
            self.assertEqual(ctx.project_dir, main_dir.resolve())
            self.assertEqual(ctx.handoff_path, main_hpath.resolve())

            # 2) 锁住 cuts/main -> orch.render(proj.dir) 必须被写锁阻断
            proc_main, _ = _spawn_cross_process_lock_holder(main_dir, hold_seconds=2.5)
            try:
                orch_fast = PolishOrchestrator(repo_root=REPO_ROOT, lock_timeout_s=0.15)
                with self.assertRaises(PolishError) as err_main:
                    orch_fast.render(proj.dir, aspect="9:16", framing="center", allow_unconfirmed_copy=True, dry_run=True)
                self.assertIsInstance(err_main.exception.__cause__, CutLockTimeoutError)
            finally:
                _cleanup_proc(proc_main)

            # 3) 仅锁住 cuts/default -> orch.render(proj.dir) 正常执行并仅写 cuts/main/polish/
            proc_def, _ = _spawn_cross_process_lock_holder(default_dir, hold_seconds=2.5)
            try:
                orch = PolishOrchestrator(repo_root=REPO_ROOT, lock_timeout_s=0.5)
                res_main = orch.render(
                    proj.dir,
                    aspect="9:16",
                    framing="center",
                    allow_unconfirmed_copy=True,
                    skip_cover=True,
                    skip_review_board=True,
                    dry_run=True,
                )
                self.assertTrue(res_main["ok"])
                self.assertEqual(res_main["manifest"]["cut_name"], "main")
                self.assertTrue((main_dir / "polish" / "polish_manifest.json").is_file())
                self.assertFalse((default_dir / "polish" / "polish_manifest.json").exists())
            finally:
                _cleanup_proc(proc_def)


class StudioGatesAndRunnerTests(unittest.TestCase):
    """验证 Studio 四闸门总览 API（单机位 + 无 state.json 多机位）、polish_runner 锁冲突与拆块兼容。"""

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

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5.0)
        self._tmp.cleanup()

    def test_04_studio_gates_api_full_lifecycle_single_cam_and_multicam_no_state(self) -> None:
        dummy_vid = self.root / "clip.mp4"
        dummy_vid.write_bytes(b"video-content-v1")
        dummy_broll = self.root / "broll.mp4"
        dummy_broll.write_bytes(b"broll-content-v1")

        # ==================== A. 单机位完整五阶段/四闸门演进 ====================
        sc_proj = self.workspace.create_project("single-gates", source_path=dummy_vid, imported_via="path")
        gates_url = f"{self.base_url}/api/projects/{sc_proj.id}/gates"

        # 阶段 0：尚未导出 handoff -> Gate 1 pending
        code, g0 = _http_json(gates_url)
        self.assertEqual(code, 200)
        self.assertEqual(g0["cut"], "default")
        self.assertEqual(g0["gates"]["gate1"]["status"], "pending")
        self.assertEqual(g0["recommended_next_step"]["action"], "export_handoff")
        self.assertEqual(len(g0["stages"]), 5)

        # 阶段 1：写入 handoff.json -> Gate 1 ready，推荐确认 Gate 2 文案
        cut_dir = sc_proj.cut_dir("default")
        hpath, _ = _make_handoff_doc(cut_dir, project_id=sc_proj.id, cut_name="default", video_path=dummy_vid)
        hsha_v1 = file_sha256(hpath)
        _, g1 = _http_json(gates_url)
        self.assertEqual(g1["gates"]["gate1"]["status"], "ready")
        self.assertEqual(g1["gates"]["gate1"]["handoff_sha256"], hsha_v1)
        self.assertEqual(g1["gates"]["gate_b"]["status"], "not_started")
        self.assertEqual(g1["gates"]["gate2"]["status"], "pending")
        self.assertEqual(g1["recommended_next_step"]["action"], "confirm_copy_sheet")

        # 阶段 2：写入过期 broll_plan.json（携带旧 SHA）-> Gate B stale 阻断提示 replan_broll
        broll_file = _make_locked_broll_plan(
            cut_dir / "broll" / "broll_plan.json",
            project_id=sc_proj.id,
            cut_name="default",
            broll_asset=dummy_broll,
            handoff_sha256="0" * 64,
        )
        _, g_stale_b = _http_json(gates_url)
        self.assertEqual(g_stale_b["gates"]["gate_b"]["status"], "stale")
        self.assertTrue(g_stale_b["gates"]["gate_b"]["stale"])
        self.assertEqual(g_stale_b["recommended_next_step"]["action"], "replan_broll")

        # 更新为与当前 handoff 匹配的 broll_plan -> Gate B locked
        _make_locked_broll_plan(
            broll_file,
            project_id=sc_proj.id,
            cut_name="default",
            broll_asset=dummy_broll,
            handoff_sha256=hsha_v1,
        )
        _, g_fresh_b = _http_json(gates_url)
        self.assertEqual(g_fresh_b["gates"]["gate_b"]["status"], "locked")
        self.assertFalse(g_fresh_b["gates"]["gate_b"]["stale"])

        # 阶段 3：锁版 Gate 2 文案，同时存在未锁定的 polish_style_state.json -> 提示 confirm_bgm
        polish_dir = cut_dir / "polish"
        polish_dir.mkdir(parents=True, exist_ok=True)
        spec_path = atomic_write_json(
            polish_dir / "polish_spec.json",
            {
                "clip_id": "default",
                "project_id": sc_proj.id,
                "cut_name": "default",
                "title": "标题A",
                "subtitle": "副标题A",
                "cover": {"headline": "封面A", "subhead": "", "badge": ""},
                "chapters": [{"index": 1, "title": "第一章", "short_title": "第一章", "start_ms": 0, "end_ms": 2000}],
                "palette": {"accent_color": "#E5A84B", "reason": "默认"},
                "font_sizes": {"title": 62, "subtitle": 54, "caption": 54},
            },
        )
        sheet_path = polish_dir / "画面文字编订.md"
        export_copy_sheet(read_json(spec_path), sheet_path)
        sheet_text = sheet_path.read_text(encoding="utf-8").replace(
            f"copy-status: {COPY_STATUS_PENDING}",
            f"copy-status: {COPY_STATUS_CONFIRMED}",
        )
        sheet_path.write_text(sheet_text, encoding="utf-8")
        apply_res = apply_copy_sheet(spec_path, sheet_path, approval="单元审阅通过")

        no_bgm_cfg = {"bgm_mode": "none", "no_bgm": True, "gain_mode": "static", "bgm_volume_db": -18.0, "bgm_path": None, "bgm_segments": [], "dry_windows": []}
        atomic_write_json(
            cut_dir / "polish_style_state.json",
            {
                "scene": "solo-talking-head",
                "pack_id": "dense-knowledge-v2",
                "brand_id": "default",
                "bgm_config": no_bgm_cfg,
                "bgm_confirm_sha256": None,
            },
        )
        _, g2_need_bgm = _http_json(gates_url)
        self.assertTrue(g2_need_bgm["gates"]["gate2"]["copy_confirmed"])
        self.assertFalse(g2_need_bgm["gates"]["gate2"]["bgm_confirmed"])
        self.assertEqual(g2_need_bgm["gates"]["gate2"]["status"], "pending")
        self.assertEqual(g2_need_bgm["recommended_next_step"]["action"], "confirm_bgm")

        # 锁定 BGM -> Gate 2 confirmed，下一步 render_polish
        bgm_sha, _ = compute_bgm_confirm_sha256(no_bgm_cfg, cut_dir)
        atomic_write_json(
            cut_dir / "polish_style_state.json",
            {
                "scene": "solo-talking-head",
                "pack_id": "dense-knowledge-v2",
                "brand_id": "default",
                "bgm_config": no_bgm_cfg,
                "bgm_confirm_sha256": bgm_sha,
                "bgm_confirmed_at": "2026-12-01T10:10:00+08:00",
            },
        )
        _, g2_ok = _http_json(gates_url)
        self.assertEqual(g2_ok["gates"]["gate2"]["status"], "confirmed")
        self.assertEqual(g2_ok["gates"]["gate2"]["copy_sheet_sha256"], apply_res["copy_sheet_sha256"])
        self.assertEqual(g2_ok["gates"]["gate2"]["bgm_confirm_sha256"], bgm_sha)
        self.assertEqual(g2_ok["recommended_next_step"]["action"], "render_polish")

        # 阶段 4：写出 polish_manifest.json + 离线 Gate 3 看板 -> Render passed，Gate 3 pending 且绑定成片 SHA
        final_mp4 = polish_dir / "final.mp4"
        final_mp4.write_bytes(b"rendered-final-mp4-version-A")
        final_sha_a = file_sha256(final_mp4)
        board_res = build_review_dashboard(
            [
                {
                    "clip_id": "default",
                    "project_id": sc_proj.id,
                    "cut_name": "default",
                    "title": "标题A",
                    "duration_ms": 2000,
                    "final_video_sha256": final_sha_a,
                    "qc": {
                        "machine_qc": {"status": "pass"},
                        "semantic_review": {"status": "skipped"},
                        "copy_confirmation": {"status": "confirmed"},
                        "human_review": {"status": "pending"},
                    },
                }
            ],
            polish_dir / "review",
            extract_frames=False,
            generate_previews=False,
        )
        manifest_doc = {
            "schema_version": SCHEMA_POLISH_MANIFEST,
            "created_at": "2026-12-01T10:12:00+08:00",
            "updated_at": "2026-12-01T10:12:00+08:00",
            "project_id": sc_proj.id,
            "cut_name": "default",
            "mode": "from_handoff",
            "inputs": {
                "handoff_rel_path": "../handoff.json",
                "handoff_sha256": hsha_v1,
                "edited_video_sha256": file_sha256(dummy_vid),
                "copy_sheet_sha256": apply_res["copy_sheet_sha256"],
            },
            "pipeline_config": {
                "aspect_ratio": "9x16",
                "framing_tier": "center",
                "single_pass_encode": True,
            },
            "outputs": {
                "final_video": {
                    "rel_path": "final.mp4",
                    "sha256": final_sha_a,
                    "width": 320,
                    "height": 568,
                    "duration_ms": 2000,
                },
                "review_board": {
                    "html_rel_path": "review/index.html",
                    "sha256": board_res["index_sha256"],
                },
            },
            "qc": {
                "machine_qc": {"status": "pass", "warnings": []},
                "semantic_review": {"status": "skipped"},
                "copy_confirmation": {"status": "confirmed"},
                "human_review": {"status": "pending"},
            },
        }
        self.assertEqual(validate_contract(manifest_doc, SCHEMA_POLISH_MANIFEST), [])
        manifest_path = atomic_write_json(polish_dir / "polish_manifest.json", manifest_doc)

        _, g4 = _http_json(gates_url)
        self.assertEqual(g4["gates"]["render"]["status"], "passed")
        self.assertEqual(g4["gates"]["render"]["final_video_sha256"], final_sha_a)
        self.assertEqual(g4["gates"]["gate3"]["status"], "pending")
        self.assertEqual(g4["gates"]["gate3"]["target_final_video_sha256"], final_sha_a)
        self.assertEqual(g4["gates"]["gate3"]["disk_final_video_sha256"], final_sha_a)
        self.assertTrue(g4["gates"]["gate3"]["review_board_exists"])
        self.assertEqual(g4["recommended_next_step"]["action"], "review_dashboard")
        # P2：Gate 3 命令提示必须为真实可执行 CLI 语法 `pe polish review <manifest> --import-decisions <decisions>`
        g4_cmd = str(g4["recommended_next_step"]["command_hint"] or "")
        self.assertIn("pe polish review ", g4_cmd)
        self.assertIn("--import-decisions", g4_cmd)
        self.assertNotIn("review import", g4_cmd)

        # 阶段 5：离线看板导入带成片 SHA 的审批回执 -> Gate 3 approved + sha_bound=True，下一步 done
        decisions_path = atomic_write_json(
            polish_dir / "review_decisions.json",
            {
                "schema_version": SCHEMA_REVIEW_DECISIONS,
                "manifest_sha256": board_res["manifest_sha256"],
                "reviewer": "qa-lead",
                "decisions": [
                    {
                        "clip_id": "default",
                        "project_id": sc_proj.id,
                        "cut_name": "default",
                        "final_video_sha256": final_sha_a,
                        "human_review": "approved",
                        "notes": "成片 A 验收通过",
                    }
                ],
            },
        )
        import_review_decisions(decisions_path, manifest_path)
        _, g5 = _http_json(gates_url)
        self.assertEqual(g5["gates"]["gate3"]["status"], "approved")
        self.assertTrue(g5["gates"]["gate3"]["sha_bound"])
        self.assertEqual(g5["gates"]["gate3"]["reviewed_final_video_sha256"], final_sha_a)
        self.assertEqual(g5["recommended_next_step"]["action"], "done")

        # 旧接口 GET /api/projects/<id> 向后兼容且附带 gates_overview
        _, detail = _http_json(f"{self.base_url}/api/projects/{sc_proj.id}")
        self.assertEqual(detail["id"], sc_proj.id)
        self.assertEqual(detail["active_cut"], "default")
        self.assertEqual(detail["gates_overview"]["gates"]["gate3"]["status"], "approved")

        # 阶段 6：若最新成片 SHA 变更但 human_review 仍绑定旧 SHA -> Gate 3 立即标记 stale 与 sha_mismatch
        tampered_manifest = read_json(manifest_path)
        tampered_manifest["outputs"]["final_video"]["sha256"] = "f" * 64
        atomic_write_json(manifest_path, tampered_manifest)
        _, g6 = _http_json(gates_url)
        self.assertEqual(g6["gates"]["gate3"]["status"], "stale")
        self.assertTrue(g6["gates"]["gate3"]["sha_mismatch"])
        self.assertEqual(g6["gates"]["gate3"]["target_final_video_sha256"], "f" * 64)
        self.assertEqual(g6["gates"]["gate3"]["reviewed_final_video_sha256"], final_sha_a)
        self.assertEqual(g6["recommended_next_step"]["action"], "review_dashboard")

        # 阶段 6b（Codex R1 反例）：无绑定 SHA 的 approved 绝不可放行交付，必标 stale
        unbound_approved = read_json(manifest_path)
        unbound_approved["outputs"]["final_video"]["sha256"] = final_sha_a
        unbound_approved["qc"]["human_review"] = {"status": "approved", "reviewer": "legacy"}
        atomic_write_json(manifest_path, unbound_approved)
        _, g6_unbound = _http_json(gates_url)
        self.assertEqual(g6_unbound["gates"]["gate3"]["status"], "stale")
        self.assertFalse(g6_unbound["gates"]["gate3"]["sha_bound"])
        self.assertEqual(g6_unbound["recommended_next_step"]["action"], "review_dashboard")

        # 阶段 6c（Codex R1 反例）：清单与 human_review 都绑定 A，但磁盘 final.mp4 被替换为 B -> 必算磁盘真文件 SHA 并标 stale
        bound_a_manifest = read_json(manifest_path)
        bound_a_manifest["outputs"]["final_video"]["sha256"] = final_sha_a
        bound_a_manifest["qc"]["human_review"] = {
            "status": "approved",
            "final_video_sha256": final_sha_a,
            "reviewer": "qa-lead",
        }
        atomic_write_json(manifest_path, bound_a_manifest)
        final_mp4.write_bytes(b"rendered-final-mp4-REPLACED-BY-B")
        _, g6_disk = _http_json(gates_url)
        self.assertEqual(g6_disk["gates"]["gate3"]["status"], "stale")
        self.assertTrue(g6_disk["gates"]["gate3"]["disk_sha_mismatch"])
        self.assertFalse(g6_disk["gates"]["gate3"]["sha_bound"])
        self.assertNotEqual(g6_disk["gates"]["gate3"]["disk_final_video_sha256"], final_sha_a)
        self.assertEqual(g6_disk["recommended_next_step"]["action"], "review_dashboard")

        # 阶段 6d：磁盘 final.mp4 缺失 -> 同样标 stale
        final_mp4.unlink()
        _, g6_missing = _http_json(gates_url)
        self.assertEqual(g6_missing["gates"]["gate3"]["status"], "stale")
        self.assertTrue(g6_missing["gates"]["gate3"]["disk_sha_mismatch"])
        self.assertIsNone(g6_missing["gates"]["gate3"]["disk_final_video_sha256"])

        # ==================== B. 无 state.json 物理多机位项目直接查 /gates 与项目详情 ====================
        mc_dir = self.workspace.root / "mc_no_state"
        mc_cut = mc_dir / "cuts" / "multicam"
        mc_hpath, _ = _make_handoff_doc(
            mc_cut,
            project_id="mc_no_state",
            cut_name="multicam",
            video_path=dummy_vid,
            is_multicam=True,
        )
        atomic_write_json(mc_dir / "multicam_sync.json", {"project_id": "mc_no_state", "angles": []})
        # 不传 ?cut= 也必须自动解析到 multicam
        code_mc, g_mc = _http_json(f"{self.base_url}/api/projects/mc_no_state/gates")
        self.assertEqual(code_mc, 200)
        self.assertEqual(g_mc["cut"], "multicam")
        self.assertTrue(g_mc["is_multicam"])
        self.assertFalse(g_mc["has_state_json"])
        self.assertEqual(g_mc["handoff_sha256"], file_sha256(mc_hpath))
        self.assertEqual(g_mc["gates"]["gate1"]["status"], "ready")
        self.assertEqual(g_mc["recommended_next_step"]["action"], "confirm_copy_sheet")

        code_mc_det, det_mc = _http_json(f"{self.base_url}/api/projects/mc_no_state")
        self.assertEqual(code_mc_det, 200)
        self.assertEqual(det_mc["active_cut"], "multicam")
        self.assertEqual(det_mc["gates_overview"]["cut"], "multicam")

    def test_05_polish_runner_cross_process_lock_conflict_http_409(self) -> None:
        dummy_vid = self.root / "clip_lock.mp4"
        dummy_vid.write_bytes(b"video-lock-test")
        proj = self.workspace.create_project("lock-conflict", source_path=dummy_vid, imported_via="path")
        cut_dir = proj.cut_dir("default")
        _make_handoff_doc(cut_dir, project_id=proj.id, cut_name="default", video_path=dummy_vid)

        # 预先写入一条已有状态，确保冲突时不会被覆盖
        status_path = cut_dir / "polish" / "studio_polish_status.json"
        atomic_write_json(status_path, {"status": "waiting_copy_gate", "marker": "PRESERVE_ME"})

        proc, _flag = _spawn_cross_process_lock_holder(cut_dir, hold_seconds=3.0)
        try:
            url = f"{self.base_url}/api/projects/{proj.id}/polish/handoff?cut=default"
            # 1) sync 模式冲突 -> HTTP 409
            code_sync, body_sync = _http_error(
                url,
                method="POST",
                payload={"stop_at": "copy_gate", "sync": True, "lock_timeout_s": 0.1},
            )
            self.assertEqual(code_sync, 409)
            self.assertIn("写锁", body_sync.get("error", ""))
            self.assertEqual(read_json(status_path).get("marker"), "PRESERVE_ME")

            # 2) async 模式冲突 -> HTTP 409 且同样不覆写已有状态
            code_async, body_async = _http_error(
                url,
                method="POST",
                payload={"stop_at": "copy_gate", "sync": False, "lock_timeout_s": 0.1},
            )
            self.assertEqual(code_async, 409)
            self.assertIn("其他进程", body_async.get("error", ""))
            self.assertEqual(read_json(status_path).get("marker"), "PRESERVE_ME")
        finally:
            _cleanup_proc(proc)

    def test_06_machine_qc_and_polish_runner_surgical_split_compatibility(self) -> None:
        # 1) machine_qc 纯函数单元验证：parse_ebur128_summary & evaluate_machine_qc_metrics
        eb_ok = "Summary:\n  Integrated loudness:\n    I:         -15.8 LUFS\n  True peak:\n    Peak:       -1.4 dBFS\n"
        self.assertEqual(parse_ebur128_summary(eb_ok), ("-15.8", "-1.4"))
        base_info = {
            "width": 1080,
            "height": 1920,
            "fps": 30.0,
            "duration_ms": 5000,
            "has_audio": True,
            "color_primaries": "bt709",
            "color_space": "bt709",
        }
        res_pass = evaluate_machine_qc_metrics(
            info=base_info,
            decode_ok=True,
            expected_size=(1080, 1920),
            ebur128_returncode=0,
            ebur128_stderr=eb_ok,
        )
        self.assertEqual(res_pass["status"], "pass")
        self.assertEqual(res_pass["measured_lufs"], -15.8)
        self.assertEqual(res_pass["measured_true_peak_dbtp"], -1.4)

        res_sil = evaluate_machine_qc_metrics(
            info=base_info,
            decode_ok=True,
            expected_size=(1080, 1920),
            ebur128_returncode=0,
            ebur128_stderr="Summary:\n  I: -inf LUFS\n  True peak:\n    Peak: -inf dBFS\n",
        )
        self.assertEqual(res_sil["status"], "pass")
        self.assertTrue(res_sil["is_silence"])
        self.assertEqual(res_sil["audio_qc_status"], "verified_silence")

        res_fail = evaluate_machine_qc_metrics(
            info=base_info,
            decode_ok=True,
            expected_size=(1080, 1920),
            ebur128_returncode=1,
            ebur128_stderr="crash",
        )
        self.assertEqual(res_fail["status"], "fail")
        self.assertTrue(res_fail["audio_measurement_failed"])

        # 2) orchestrator / polish 包重导出符号完整保留
        self.assertIs(pkg_run_machine_qc, orch_run_machine_qc)
        self.assertTrue(callable(direct_run_machine_qc))

        # 3) polish_runner 参数校验独立可用
        req = validate_polish_handoff_request(
            {"aspect": "16:9", "framing": "center", "stop_at": "copy_gate", "lock_timeout_s": 1.25},
            validate_brand_id_fn=lambda x: x,
        )
        self.assertEqual(req["aspect"], "16:9")
        self.assertEqual(req["lock_timeout_s"], 1.25)
        with self.assertRaises(ValueError):
            validate_polish_handoff_request(
                {"framing": "invalid-tier"},
                validate_brand_id_fn=lambda x: x,
            )


if __name__ == "__main__":
    unittest.main()
