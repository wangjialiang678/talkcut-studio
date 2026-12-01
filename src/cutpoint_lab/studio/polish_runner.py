"""Studio `video-polish` 后台任务执行、状态发布与共享 Cut 目录锁协调器（Layer 1 纯标准库）。

从 `studio/server.py` 手术刀式抽离：
1. `validate_polish_handoff_request`：校验 `POST /api/projects/{id}/polish/handoff` 参数；
2. `write_polish_status` / `read_polish_status`：原子发布与读取 Cut 级 polish 状态快照；
3. `start_polish_handoff_job`：在跨进程共享 `cut_write_lock(cut_dir)` 保护下执行
   `init_project` / 可选 `plan_broll` / `render`，防止两个 Studio 实例或 CLI 并发破坏同一 Cut。
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import threading
from typing import Any

from ..broll import plan_broll as _default_plan_broll
from ..contracts import atomic_write_json, read_json
from ..cut_resolver import (
    CutLockTimeoutError,
    ResolvedCut,
    cut_write_lock,
    find_broll_plan_path,
    resolve_cut,
)
from ..polish import PolishError, PolishOrchestrator as _DefaultPolishOrchestrator


logger = logging.getLogger("cutpoint_lab.studio.polish_runner")

_VALID_FRAMING_MODES: frozenset[str] = frozenset({"auto", "center", "light-director", "heavy-director"})
_VALID_STOP_AT: frozenset[str] = frozenset({"copy_gate", "render_board"})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def write_polish_status(status_path: Path, doc: dict[str, Any]) -> dict[str, Any]:
    """原子写出 Cut 级 Studio polish 状态快照。"""

    full = {**doc, "updated_at": _utc_now_iso()}
    atomic_write_json(status_path, full)
    return full


def validate_polish_handoff_request(
    payload: dict[str, Any],
    *,
    validate_brand_id_fn: Callable[[str], str],
) -> dict[str, Any]:
    """校验并归一化 Studio `start_polish_handoff` 请求载荷。"""

    if not isinstance(payload, dict):
        raise ValueError("请求体必须为 JSON 对象")

    aspect = str(payload.get("aspect") or "9:16")
    brand_id = validate_brand_id_fn(str(payload["brand_id"])) if payload.get("brand_id") else None
    framing = str(payload.get("framing") or "auto")
    if framing not in _VALID_FRAMING_MODES:
        raise ValueError(f"未知 framing 模式：{framing!r}")
    with_broll = bool(payload.get("with_broll", False))
    export_nle = payload.get("export_nle") or []
    if not isinstance(export_nle, list):
        raise ValueError("export_nle 必须是数组")
    stop_at = str(payload.get("stop_at") or "copy_gate").strip().lower()
    if stop_at not in _VALID_STOP_AT:
        raise ValueError("stop_at 只能是 copy_gate 或 render_board")
    allow_unconfirmed = bool(payload.get("allow_unconfirmed_copy", False))
    allow_unconfirmed_bgm = bool(payload.get("allow_unconfirmed_bgm", False))
    force_init = bool(payload.get("force_init", False))
    sync_mode = bool(payload.get("sync", stop_at == "copy_gate"))

    raw_timeout = payload.get("lock_timeout_s")
    lock_timeout_s: float | None = None
    if raw_timeout is not None:
        if isinstance(raw_timeout, bool):
            raise ValueError("lock_timeout_s 必须为非负数值")
        try:
            lock_timeout_s = max(0.0, float(raw_timeout))
        except (TypeError, ValueError) as exc:
            raise ValueError("lock_timeout_s 必须为非负数值") from exc

    return {
        "aspect": aspect,
        "brand_id": brand_id,
        "framing": framing,
        "with_broll": with_broll,
        "export_nle": [str(f) for f in export_nle],
        "stop_at": stop_at,
        "allow_unconfirmed_copy": allow_unconfirmed,
        "allow_unconfirmed_bgm": allow_unconfirmed_bgm,
        "force_init": force_init,
        "sync_mode": sync_mode,
        "lock_timeout_s": lock_timeout_s,
    }


def read_polish_status(
    project: Any,
    *,
    cut: str = "default",
    status_path: Path,
    style_state: dict[str, Any],
    resolved_cut: ResolvedCut | None = None,
) -> dict[str, Any]:
    """读取 Cut 级 Studio polish 运行态与产物快照（兼容单机位与无 state.json 多机位项目）。"""

    resolved = resolved_cut
    if resolved is None:
        trusted_root = project._trusted_root() if hasattr(project, "_trusted_root") else None
        resolved = resolve_cut(project.dir, cut=cut, trusted_root=trusted_root)

    handoff_ready = resolved.handoff_path is not None and resolved.handoff_path.is_file()
    style_extras: dict[str, Any] = {
        "selected_style_pack": style_state["pack_id"],
        "selected_scene": style_state["scene"],
        "bgm_confirmed": style_state["bgm_confirmed"],
        "bgm_confirm_sha256": style_state["bgm_confirm_sha256"],
        "copy_confirmed": style_state["copy_confirmed"],
        "copy_confirm_sha256": style_state["copy_confirm_sha256"],
        "broll_stale": resolved.broll_stale,
        "broll_stale_reason": resolved.broll_stale_reason,
    }
    if status_path.is_file():
        try:
            data = read_json(status_path)
            if isinstance(data, dict):
                return {"ok": True, "handoff_ready": handoff_ready, **data, **style_extras}
        except (OSError, ValueError, json.JSONDecodeError):
            pass

    polish_dir = resolved.polish_dir
    manifest_path = polish_dir / "polish_manifest.json"
    sheet_path = polish_dir / "画面文字编订.md"
    board_path = polish_dir / "review" / "index.html"
    if manifest_path.is_file():
        return {
            "ok": True,
            "status": "done",
            "stage": "board" if board_path.is_file() else "render",
            "handoff_ready": handoff_ready,
            "manifest_path": str(manifest_path),
            "copy_sheet_path": str(sheet_path) if sheet_path.is_file() else None,
            "review_board_path": str(board_path) if board_path.is_file() else None,
            "review_board_url": f"/media/{project.id}/polish/{resolved.cut_name}/review/index.html" if board_path.is_file() else None,
            "interview_camera_prompt": None,
            **style_extras,
        }
    if sheet_path.is_file():
        return {
            "ok": True,
            "status": "waiting_copy_gate",
            "stage": "copy_gate",
            "handoff_ready": handoff_ready,
            "copy_sheet_path": str(sheet_path),
            "review_board_path": None,
            "review_board_url": None,
            "interview_camera_prompt": None,
            **style_extras,
        }
    return {
        "ok": True,
        "status": "idle",
        "stage": None,
        "handoff_ready": handoff_ready,
        "copy_sheet_path": None,
        "review_board_path": None,
        "review_board_url": None,
        "interview_camera_prompt": None,
        **style_extras,
    }


def start_polish_handoff_job(
    project: Any,
    payload: dict[str, Any],
    *,
    cut: str = "default",
    repo_root: Path,
    state_lock: threading.Lock,
    polish_threads: dict[str, threading.Thread],
    polish_active: set[str],
    get_style_state_fn: Callable[[Any, str], dict[str, Any]],
    get_polish_status_fn: Callable[[Any, str], dict[str, Any]],
    validate_brand_id_fn: Callable[[str], str],
    redact_error_fn: Callable[[str], str],
    conflict_error_cls: type[Exception],
    orchestrator_cls: type[Any] = _DefaultPolishOrchestrator,
    plan_broll_fn: Callable[..., dict[str, Any]] = _default_plan_broll,
    default_lock_timeout_s: float = 0.5,
) -> dict[str, Any]:
    """在共享跨进程 `cut_write_lock` 保护下启动或同步执行 `video-polish` 交接任务。"""

    trusted_root = project._trusted_root() if hasattr(project, "_trusted_root") else None
    resolved = resolve_cut(project.dir, cut=cut, trusted_root=trusted_root)
    handoff_path = resolved.handoff_path
    if handoff_path is None or not handoff_path.is_file():
        raise ValueError(f"Cut {cut} 尚未产出 handoff.json，请先执行导出")

    req = validate_polish_handoff_request(payload, validate_brand_id_fn=validate_brand_id_fn)
    aspect = req["aspect"]
    brand_id = req["brand_id"]
    framing = req["framing"]
    with_broll = req["with_broll"]
    export_nle = req["export_nle"]
    stop_at = req["stop_at"]
    allow_unconfirmed = req["allow_unconfirmed_copy"]
    allow_unconfirmed_bgm = req["allow_unconfirmed_bgm"]
    force_init = req["force_init"]
    sync_mode = req["sync_mode"]
    lock_timeout_s = default_lock_timeout_s if req["lock_timeout_s"] is None else req["lock_timeout_s"]

    cut_dir = resolved.cut_dir
    polish_dir = resolved.polish_dir
    status_path = polish_dir / "studio_polish_status.json"
    polish_key = f"{project.id}:{resolved.cut_name}"

    with state_lock:
        existing = polish_threads.get(polish_key)
        if polish_key in polish_active or (existing and existing.is_alive()):
            raise conflict_error_cls("该 Cut 的 video-polish 任务已在运行")
        polish_active.add(polish_key)

    def _run_under_lock() -> dict[str, Any]:
        orch = orchestrator_cls(repo_root=repo_root)
        existing_sheet = polish_dir / "画面文字编订.md"
        existing_spec = polish_dir / "polish_spec.json"
        existing_cam = polish_dir / "camera_plan.json"
        need_init = force_init or not existing_sheet.is_file() or not existing_spec.is_file()

        if need_init:
            write_polish_status(
                status_path,
                {
                    "status": "running",
                    "stage": "init",
                    "copy_sheet_path": None,
                    "review_board_path": None,
                    "review_board_url": None,
                    "interview_camera_prompt": None,
                },
            )
            style_state_init = get_style_state_fn(project, resolved.cut_name)
            init_res = orch.init_project(
                handoff_path,
                aspect=aspect,
                framing=framing,
                brand=brand_id,
                style=style_state_init.get("pack_id"),
                scene=style_state_init.get("scene"),
                tweaks=style_state_init.get("tweaks") or None,
            )
            rec = init_res.get("framing_recommendation") or {}
            interview_prompt = rec if rec.get("needs_user_prompt") else None
            copy_sheet_path = init_res.get("copy_sheet_path")
            camera_plan_path = init_res.get("camera_plan_path")
        else:
            copy_sheet_path = str(existing_sheet)
            camera_plan_path = str(existing_cam) if existing_cam.is_file() else None
            prev_status = get_polish_status_fn(project, resolved.cut_name)
            interview_prompt = prev_status.get("interview_camera_prompt")

        broll_plan_path: str | None = None
        existing_broll = find_broll_plan_path(cut_dir, polish_dir, trusted_root=trusted_root)
        if with_broll:
            if not force_init and existing_broll is not None:
                broll_plan_path = str(existing_broll)
            else:
                broll_res = plan_broll_fn(
                    handoff_path=handoff_path,
                    project_dir=cut_dir,
                    offline=True,
                    repo_root=repo_root,
                )
                broll_plan_path = broll_res.get("plan_path")
        elif existing_broll is not None:
            broll_plan_path = str(existing_broll)

        if stop_at == "copy_gate":
            return write_polish_status(
                status_path,
                {
                    "status": "waiting_copy_gate",
                    "stage": "copy_gate",
                    "resumed": not need_init,
                    "copy_sheet_path": copy_sheet_path,
                    "camera_plan_path": camera_plan_path,
                    "broll_plan_path": broll_plan_path,
                    "review_board_path": None,
                    "review_board_url": None,
                    "interview_camera_prompt": interview_prompt,
                },
            )

        # Gate 2 音乐确认硬门禁（若存在 Studio 风格状态且未锁定或素材已变化，拒绝正式渲染）
        style_state_now = get_style_state_fn(project, resolved.cut_name)
        if not allow_unconfirmed_bgm and not style_state_now.get("bgm_confirmed"):
            return write_polish_status(
                status_path,
                {
                    "status": "waiting_bgm_gate",
                    "stage": "bgm_gate",
                    "resumed": not need_init,
                    "copy_sheet_path": copy_sheet_path,
                    "camera_plan_path": camera_plan_path,
                    "broll_plan_path": broll_plan_path,
                    "review_board_path": None,
                    "review_board_url": None,
                    "interview_camera_prompt": interview_prompt,
                    "bgm_confirmed": False,
                    "copy_confirmed": bool(style_state_now.get("copy_confirmed", False)),
                    "message": "Gate 2 音乐配置尚未锁定或素材内容已变化，请先确认音乐后再正式渲染",
                },
            )

        write_polish_status(
            status_path,
            {
                "status": "running",
                "stage": "render",
                "resumed": not need_init,
                "copy_sheet_path": copy_sheet_path,
                "camera_plan_path": camera_plan_path,
                "broll_plan_path": broll_plan_path,
                "review_board_path": None,
                "review_board_url": None,
                "interview_camera_prompt": interview_prompt,
            },
        )
        try:
            render_res = orch.render(
                handoff_path,
                aspect=aspect,
                framing=framing,
                brand=brand_id,
                export_nle_formats=export_nle,
                allow_unconfirmed_copy=allow_unconfirmed,
                allow_unconfirmed_bgm=allow_unconfirmed_bgm,
            )
        except PolishError as exc:
            err_text = str(exc)
            if "Gate 2 音乐" in err_text:
                return write_polish_status(
                    status_path,
                    {
                        "status": "waiting_bgm_gate",
                        "stage": "bgm_gate",
                        "resumed": not need_init,
                        "copy_sheet_path": copy_sheet_path,
                        "camera_plan_path": camera_plan_path,
                        "broll_plan_path": broll_plan_path,
                        "review_board_path": None,
                        "review_board_url": None,
                        "interview_camera_prompt": interview_prompt,
                        "message": err_text,
                    },
                )
            if "Gate 2" in err_text:
                return write_polish_status(
                    status_path,
                    {
                        "status": "waiting_copy_gate",
                        "stage": "copy_gate",
                        "resumed": not need_init,
                        "copy_sheet_path": copy_sheet_path,
                        "camera_plan_path": camera_plan_path,
                        "broll_plan_path": broll_plan_path,
                        "review_board_path": None,
                        "review_board_url": None,
                        "interview_camera_prompt": interview_prompt,
                        "message": err_text,
                    },
                )
            raise

        rb = ((render_res.get("manifest") or {}).get("outputs") or {}).get("review_board") or {}
        rb_rel = rb.get("html_rel_path")
        rb_abs = str((polish_dir / rb_rel).resolve()) if rb_rel else None
        rb_url = f"/media/{project.id}/polish/{resolved.cut_name}/{rb_rel}" if rb_rel else None
        return write_polish_status(
            status_path,
            {
                "status": "done",
                "stage": "board" if rb_rel else "render",
                "resumed": not need_init,
                "manifest_path": render_res.get("manifest_path"),
                "copy_sheet_path": copy_sheet_path,
                "camera_plan_path": camera_plan_path,
                "broll_plan_path": broll_plan_path,
                "review_board_path": rb_abs,
                "review_board_url": rb_url,
                "interview_camera_prompt": interview_prompt,
                "skipped_sidecars": render_res.get("skipped_sidecars") or {},
            },
        )

    def _cleanup() -> None:
        with state_lock:
            polish_active.discard(polish_key)
            polish_threads.pop(polish_key, None)

    if sync_mode:
        try:
            with cut_write_lock(cut_dir, timeout_s=lock_timeout_s):
                try:
                    done_state = _run_under_lock()
                except Exception as exc:  # noqa: BLE001
                    logger.exception("polish handoff failed: project=%s cut=%s", project.id, resolved.cut_name)
                    done_state = write_polish_status(
                        status_path,
                        {
                            "status": "error",
                            "stage": "error",
                            "error": redact_error_fn(str(exc)),
                            "copy_sheet_path": None,
                            "review_board_path": None,
                            "review_board_url": None,
                            "interview_camera_prompt": None,
                        },
                    )
        except CutLockTimeoutError as exc:
            raise conflict_error_cls(f"该 Cut 正被其他进程或 Studio 实例写入/渲染，请稍后重试：{exc}") from exc
        finally:
            _cleanup()
        return {"ok": done_state.get("status") != "error", **done_state}

    # 异步模式：后台线程先获取跨进程 cut_write_lock 并发布 running 状态，主线程握手确认锁结果再返回
    lock_ready = threading.Event()
    handshake: dict[str, Any] = {"running_state": None, "lock_error": None}

    def _bg_worker() -> None:
        try:
            with cut_write_lock(cut_dir, timeout_s=lock_timeout_s):
                running_state = write_polish_status(
                    status_path,
                    {
                        "status": "running",
                        "stage": "init",
                        "copy_sheet_path": None,
                        "review_board_path": None,
                        "review_board_url": None,
                        "interview_camera_prompt": None,
                    },
                )
                handshake["running_state"] = running_state
                lock_ready.set()
                try:
                    _run_under_lock()
                except Exception as exc:  # noqa: BLE001
                    logger.exception("polish handoff failed: project=%s cut=%s", project.id, resolved.cut_name)
                    write_polish_status(
                        status_path,
                        {
                            "status": "error",
                            "stage": "error",
                            "error": redact_error_fn(str(exc)),
                            "copy_sheet_path": None,
                            "review_board_path": None,
                            "review_board_url": None,
                            "interview_camera_prompt": None,
                        },
                    )
        except CutLockTimeoutError as exc:
            handshake["lock_error"] = exc
            lock_ready.set()
        except Exception as exc:  # noqa: BLE001
            handshake["lock_error"] = exc
            lock_ready.set()
        finally:
            _cleanup()

    try:
        thread = threading.Thread(target=_bg_worker, daemon=True, name=f"polish-{project.id}-{resolved.cut_name}")
        with state_lock:
            polish_threads[polish_key] = thread
        thread.start()
        lock_ready.wait(timeout=max(1.0, lock_timeout_s + 1.0))
        if handshake["lock_error"] is not None:
            err = handshake["lock_error"]
            if isinstance(err, CutLockTimeoutError):
                raise conflict_error_cls(f"该 Cut 正被其他进程或 Studio 实例写入/渲染，请稍后重试：{err}") from err
            raise err
        running_state = handshake["running_state"]
        if not isinstance(running_state, dict):
            raise conflict_error_cls("无法确认 Cut 目录写锁状态，请稍后重试")
        return {"ok": True, **running_state}
    except Exception:
        if not lock_ready.is_set():
            _cleanup()
        raise


__all__ = [
    "read_polish_status",
    "start_polish_handoff_job",
    "validate_polish_handoff_request",
    "write_polish_status",
]
