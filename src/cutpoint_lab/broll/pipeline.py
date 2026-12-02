from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
import copy
from datetime import datetime, timezone
import os
from pathlib import Path
import shutil
import tempfile
from typing import Any
import urllib.request
import webbrowser

from ..contracts import (
    SCHEMA_BROLL_PLAN,
    atomic_write_json,
    canonical_sha256,
    file_sha256,
    read_json,
    validate_contract,
)
from ..plugin_runner import PluginRunner
from .contact_sheet import BrollContactSheetServer, lock_broll_plan, render_contact_sheet_html
from .library import BrollLibrary, probe_media_file
from .placement import merge_broll_sfx_plan
from .planner import (
    BrollPlanError,
    SEGMENT_CANDIDATE_FIELDS,
    build_graphic_overlays_spec,
    can_place_source,
    candidate_source_key,
    load_external_video_srt_input,
    load_handoff_input,
    merge_graphic_overlays_into_spec,
    plan_broll_slots,
)


STOCK_SECRET_KEYS: tuple[str, ...] = (
    "PEXELS_API_KEY",
    "PIXABAY_API_KEY",
    "COVERR_API_KEY",
    "UNSPLASH_ACCESS_KEY",
)
VLM_SECRET_KEYS: tuple[str, ...] = ("DASHSCOPE_API_KEY",)
ALL_BROLL_SECRET_KEYS: tuple[str, ...] = STOCK_SECRET_KEYS + VLM_SECRET_KEYS


class BrollGateError(RuntimeError):
    """未通过 Contact Sheet 人工锁定即调用 fetch_broll 时抛出的硬闸门错误（exit_code=2）。"""

    def __init__(self, message: str, *, exit_code: int = 2) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _has_any_secret_key(keys: Sequence[str], *, repo_root: Path | None = None) -> bool:
    for key in keys:
        if os.environ.get(key):
            return True
    candidate_files = [Path.home() / ".claude" / "api-vault.env"]
    if repo_root is not None:
        candidate_files.insert(0, repo_root / ".env")
    for fpath in candidate_files:
        if not fpath.is_file():
            continue
        try:
            text = fpath.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.startswith("export "):
                stripped = stripped[len("export ") :].strip()
            if "=" not in stripped:
                continue
            k, v = stripped.split("=", 1)
            if k.strip() in keys and v.strip().strip("'\""):
                return True
    return False


def _run_broll_plugin_action(
    runner: PluginRunner,
    action: str,
    input_payload: Mapping[str, Any],
    *,
    secret_keys: Sequence[str] = (),
    timeout_sec: float = 60,
) -> Any:
    """带临时 `--out` 通道调用 `broll_engine` 插件，确保 `output_data` 完整回传。"""

    env_extra = {}
    if action in {"vlm-tag", "vlm-score"}:
        env_extra = {key: os.environ[key] for key in (
            "DASHSCOPE_BASE_URL", "DASHSCOPE_VLM_MODEL", "OLLAMA_VLM_URL", "OLLAMA_VLM_MODEL",
        ) if os.environ.get(key)}
    with tempfile.TemporaryDirectory(prefix=f"talkcut_broll_{action}_") as tmp_dir:
        out_json = Path(tmp_dir) / "response.json"
        return runner.run(
            "broll_engine",
            ["--action", action],
            input_payload=dict(input_payload),
            output_path=out_json,
            secret_keys=secret_keys,
            env_extra=env_extra,
            timeout_sec=timeout_sec,
        )


def _default_download_file(url: str, dest: Path, *, timeout_sec: float = 30.0) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": "TalkCut-Broll/1.0"})
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        with tempfile.NamedTemporaryFile(dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp", delete=False) as tmp:
            tmp_path = Path(tmp.name)
            try:
                shutil.copyfileobj(resp, tmp)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise
    os.replace(tmp_path, dest)
    return dest


# ============ 1. scan_library / search_library ============


def scan_library(
    scan_dir: str | Path,
    *,
    library_dir: str | Path | None = None,
    mount_id: str | None = None,
    vlm_mode: str = "none",
    vlm_model: str | None = None,
    concurrency: int = 4,
    rescan: bool = False,
    tagger: Callable[[Path, Any, Path], Mapping[str, Any]] | None = None,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """扫描本地目录增量入库；vlm_mode='none' 纯离线秒扫，cloud/mlx/ollama 经插件隔离打标。"""

    lib = BrollLibrary(library_dir)
    effective_tagger = tagger
    segment_tagger = None

    if effective_tagger is None and vlm_mode in {"cloud", "mlx", "ollama"}:
        runner = PluginRunner(repo_root=repo_root)

        def _plugin_tagger(strip_path: Path, meta: Any, _src_path: Path) -> Mapping[str, Any]:
            res = _run_broll_plugin_action(
                runner,
                "vlm-tag",
                {
                    "image_path": str(strip_path),
                    "mode": vlm_mode,
                    "model": vlm_model,
                    "orientation": getattr(meta, "orientation", "portrait"),
                },
                secret_keys=VLM_SECRET_KEYS if vlm_mode == "cloud" else (),
                timeout_sec=120,
            )
            if res.ok and isinstance(res.output_data, dict) and isinstance(res.output_data.get("tags"), dict):
                return res.output_data["tags"]
            raise RuntimeError((res.error or {}).get("message") or "VLM 插件打标失败")

        effective_tagger = _plugin_tagger

        def segment_tagger(strips: Sequence[Path], _meta: Any, _src_path: Path) -> list[dict[str, Any]]:
            res = _run_broll_plugin_action(
                runner,
                "vlm-tag",
                {"segment_image_paths": [str(path) for path in strips], "mode": vlm_mode, "model": vlm_model},
                secret_keys=VLM_SECRET_KEYS if vlm_mode == "cloud" else (),
                timeout_sec=120 + 135 * len(strips),
            )
            if res.ok and isinstance(res.output_data, dict) and isinstance(res.output_data.get("segments"), list):
                return res.output_data["segments"]
            raise RuntimeError("VLM 插件分段打标失败")

    summary = lib.scan(
        scan_dir,
        mount_id=mount_id,
        tagger=effective_tagger,
        segment_tagger=segment_tagger,
        concurrency=concurrency,
        rescan=rescan,
    )
    return {
        "ok": True,
        "library_dir": str(lib.root),
        "vlm_mode": vlm_mode,
        "summary": summary.to_dict(),
    }


def search_library(
    query: str,
    *,
    library_dir: str | Path | None = None,
    orientation: str | None = None,
    mode: str = "cover",
    min_duration_ms: int = 0,
    allow_frontal_face: bool = False,
    allow_text: bool = False,
    project_id: str | None = None,
    limit: int = 10,
    context_summary: str | None = None,
) -> list[dict[str, Any]]:
    """使用 SQLite FTS5 + 复合过滤检索本地私房空镜库。"""

    lib = BrollLibrary(library_dir)
    lib.sync()
    return lib.search(
        query,
        orientation=orientation,
        mode=mode,
        min_duration_ms=min_duration_ms,
        allow_frontal_face=allow_frontal_face,
        allow_text=allow_text,
        project_id=project_id,
        limit=limit,
        context_summary=context_summary,
    )


# ============ 2. plan_broll ============


def plan_broll(
    *,
    handoff_path: str | Path | None = None,
    video_path: str | Path | None = None,
    srt_path: str | Path | None = None,
    project_id: str | None = None,
    project_dir: str | Path | None = None,
    library_dir: str | Path | None = None,
    brand_profile: Mapping[str, Any] | None = None,
    density: str = "balanced",
    style: str = "talking_head",
    sources: Sequence[str] | None = None,
    offline: bool = False,
    brief_slots: Sequence[Mapping[str, Any]] | None = None,
    stock_fetcher: Callable[[list[str], str, int], list[dict[str, Any]]] | None = None,
    vlm_scorer: Callable[[list[dict[str, Any]], dict[str, Any]], list[dict[str, Any]]] | None = None,
    output_plan_path: str | Path | None = None,
    output_graphic_path: str | Path | None = None,
    enable_sfx: bool = True,
    repo_root: str | Path | None = None,
    context_summary: str | None = None,
) -> dict[str, Any]:
    """统一规划入口：自动兼容 handoff.json / 外部 MP4+SRT，以及无外网 Key 离线闭环降级。"""

    resolved_handoff: Path | None = None
    if handoff_path is not None:
        cand_h = Path(handoff_path).expanduser().resolve()
        if cand_h.is_dir():
            for sub in (cand_h / "handoff.json", cand_h / "cuts" / "default" / "handoff.json"):
                if sub.is_file():
                    cand_h = sub
                    break
        resolved_handoff = cand_h
    elif video_path is None and project_dir is not None:
        pdir = Path(project_dir).expanduser().resolve()
        for sub in (pdir / "handoff.json", pdir / "cuts" / "default" / "handoff.json"):
            if sub.is_file():
                resolved_handoff = sub
                break

    if resolved_handoff is not None:
        timeline = load_handoff_input(resolved_handoff, brand_profile=brand_profile)
    elif video_path is not None:
        timeline = load_external_video_srt_input(
            video_path,
            srt_path,
            project_id=project_id,
            project_dir=project_dir,
            brand_profile=brand_profile,
        )
    else:
        raise BrollPlanError("必须提供 handoff_path 或 video_path + srt_path。", exit_code=2)

    lib = BrollLibrary(library_dir)
    lib.sync()

    resolved_repo = Path(repo_root).expanduser().resolve() if repo_root else Path(__file__).resolve().parents[3]
    effective_offline = bool(offline)
    effective_stock_fetcher = stock_fetcher
    effective_vlm_scorer = vlm_scorer
    plugin_warnings: list[str] = []

    def _format_plugin_failure(action: str, res: Any) -> str:
        err_msg = (
            str((res.error or {}).get("message") or "").strip()
            if isinstance(getattr(res, "error", None), Mapping)
            else ""
        )
        if not err_msg:
            stderr_lines = [line.strip() for line in str(getattr(res, "stderr", "") or "").splitlines() if line.strip()]
            err_msg = " | ".join(stderr_lines[-4:])[:360] if stderr_lines else f"exit_code={getattr(res, 'exit_code', '?')}"
        return f"broll_engine ({action}) 插件调用失败 (exit={getattr(res, 'exit_code', '?')}): {err_msg}"

    # 无外网 Stock Key 且未注入 mock 时，自动平滑降级为离线「本地库 + Playwright + 图解」闭环
    if not effective_offline and effective_stock_fetcher is None:
        if _has_any_secret_key(STOCK_SECRET_KEYS, repo_root=resolved_repo):
            runner = PluginRunner(repo_root=resolved_repo)

            def _plugin_stock_fetcher(queries: list[str], orientation: str, min_dur_ms: int) -> list[dict[str, Any]]:
                res = _run_broll_plugin_action(
                    runner,
                    "stock-search",
                    {
                        "queries": queries,
                        "orientation": orientation,
                        "min_duration_ms": min_dur_ms,
                        "library_dir": str(lib.root),
                        "limit": 6,
                    },
                    secret_keys=STOCK_SECRET_KEYS,
                    timeout_sec=45,
                )
                if res.ok and isinstance(res.output_data, dict):
                    for w in res.output_data.get("warnings") or []:
                        ws = str(w).strip()
                        if ws and ws not in plugin_warnings:
                            plugin_warnings.append(ws)
                    return list(res.output_data.get("candidates") or [])
                raise RuntimeError(_format_plugin_failure("stock-search", res))

            effective_stock_fetcher = _plugin_stock_fetcher
        else:
            effective_offline = True

    if not effective_offline and effective_vlm_scorer is None and _has_any_secret_key(VLM_SECRET_KEYS, repo_root=resolved_repo):
        runner = PluginRunner(repo_root=resolved_repo)

        def _plugin_vlm_scorer(cands: list[dict[str, Any]], ctx: dict[str, Any]) -> list[dict[str, Any]]:
            res = _run_broll_plugin_action(
                runner,
                "vlm-score",
                {"candidates": cands, "context": ctx, "mode": "cloud"},
                secret_keys=VLM_SECRET_KEYS,
                timeout_sec=60,
            )
            if res.ok and isinstance(res.output_data, dict):
                return list(res.output_data.get("candidates") or cands)
            raise RuntimeError(_format_plugin_failure("vlm-score", res))

        effective_vlm_scorer = _plugin_vlm_scorer

    plan, graphic_spec = plan_broll_slots(
        timeline,
        library=lib,
        density=density,
        style=style,
        allowed_sources=sources,
        offline=effective_offline,
        brief_slots=brief_slots,
        stock_fetcher=effective_stock_fetcher,
        vlm_scorer=effective_vlm_scorer,
        enable_sfx=enable_sfx,
        context_summary=context_summary,
    )

    merged_warnings: list[str] = []
    for w in [*plugin_warnings, *(plan.get("warnings") or [])]:
        ws = str(w).strip()
        if ws and ws not in merged_warnings:
            merged_warnings.append(ws)
    plan["warnings"] = merged_warnings
    final_offline_degraded = bool(effective_offline or plan.get("offline_degraded"))
    plan["offline_degraded"] = final_offline_degraded

    out_dir = Path(project_dir).expanduser().resolve() if project_dir else (timeline.project_dir or Path.cwd())
    out_dir.mkdir(parents=True, exist_ok=True)
    plan_file = Path(output_plan_path).expanduser().resolve() if output_plan_path else (out_dir / "broll_plan.json")
    graphic_file = (
        Path(output_graphic_path).expanduser().resolve()
        if output_graphic_path
        else (out_dir / "broll_graphic_overlays.json")
    )

    atomic_write_json(plan_file, plan)
    atomic_write_json(graphic_file, graphic_spec)

    return {
        "ok": True,
        "offline_degraded": final_offline_degraded,
        "warnings": merged_warnings,
        "plan_path": str(plan_file),
        "graphic_overlays_path": str(graphic_file),
        "slot_count": len(plan["slots"]),
        "plan": plan,
        "graphic_overlays": graphic_spec,
    }


# ============ 3. review_broll / lock_broll ============


def review_broll(
    plan_path: str | Path,
    *,
    output_html_path: str | Path | None = None,
    serve: bool = False,
    open_browser: bool = False,
    timeout_sec: float = 1800.0,
    research_handler: Callable[[str, str, list[str] | None], list[dict[str, Any]]] | None = None,
    media_source_path: str | Path | None = None,
    library_dir: str | Path | None = None,
) -> dict[str, Any]:
    """生成离线 Contact Sheet HTML 或拉起本地交互式确认服务器直至锁定。"""

    pfile = Path(plan_path).expanduser().resolve()
    if not pfile.is_file():
        raise BrollPlanError(f"broll_plan.json 不存在: {pfile}", exit_code=2)
    plan = read_json(pfile)
    lib_thumbs = BrollLibrary(library_dir).thumbs_dir if library_dir else None

    html_file = (
        Path(output_html_path).expanduser().resolve()
        if output_html_path
        else (pfile.parent / "broll_contact_sheet.html")
    )
    static_html = render_contact_sheet_html(
        plan,
        serve_mode=False,
        base_dir=pfile.parent,
        library_thumbs_dir=lib_thumbs,
    )
    html_file.parent.mkdir(parents=True, exist_ok=True)
    html_file.write_text(static_html, encoding="utf-8")

    if not serve:
        return {
            "ok": True,
            "mode": "static_offline",
            "html_path": str(html_file),
            "plan_path": str(pfile),
        }

    server = BrollContactSheetServer(
        plan,
        pfile,
        base_dir=pfile.parent,
        library_thumbs_dir=lib_thumbs,
        media_source_path=media_source_path,
        research_handler=research_handler,
    )
    server.start()
    try:
        if open_browser:
            webbrowser.open(server.url)
        confirmed = server.wait_for_confirmation(timeout_sec=timeout_sec)
    finally:
        server.close()

    return {
        "ok": confirmed,
        "mode": "serve",
        "confirmed": confirmed,
        "exit_code": 0 if confirmed else 4,
        "html_path": str(html_file),
        "plan_path": str(pfile),
        "plan": server.locked_plan,
    }


def lock_broll(
    plan_path: str | Path,
    *,
    from_plan_path: str | Path | None = None,
    accept_top1_unsafe: bool = False,
) -> dict[str, Any]:
    """从离线导出的 JSON 回写锁定或显式 --accept-top1-unsafe 锁定 broll_plan.json。"""

    pfile = Path(plan_path).expanduser().resolve()
    base_plan = read_json(pfile)
    overrides = None
    if from_plan_path is not None:
        overrides = read_json(Path(from_plan_path).expanduser().resolve())
    elif not accept_top1_unsafe:
        raise BrollGateError("锁定方案必须提供 --from <locked.json> 或显式指定 --accept-top1-unsafe。", exit_code=2)

    locked = lock_broll_plan(base_plan, overrides=overrides)
    _check_media_selections(locked)
    locked["plan_hash"] = canonical_sha256(locked["slots"], strip_volatile=True)
    atomic_write_json(pfile, locked)
    return {
        "ok": True,
        "status": "locked",
        "plan_path": str(pfile),
        "plan_hash": locked["plan_hash"],
        "plan": locked,
    }


# ============ 4. fetch_broll（锁定后下载 + Proof 抓取 + 飞轮沉淀 + SFX/Graphic 合并） ============


def _check_media_selections(plan: dict[str, Any], *, resolved_sha: bool = False) -> None:
    """同步换片后的裁切点，检查人工修改及下载后才确认的同源关系。"""

    uses: dict[tuple[str, ...], list[tuple[int, int, Mapping[str, Any]]]] = {}
    for slot in plan.get("slots") or []:
        if not slot.get("enabled", True) or slot.get("source_kind") not in {"local", "stock"}:
            continue
        selected = slot.get("selected") or {}
        candidate = next((c for c in slot.get("candidates") or []
                          if c.get("candidate_id") == slot.get("selected_candidate_id")), None)
        start, end = slot["start_ms"], slot["end_ms"]
        if not resolved_sha and selected:
            had_segment = bool(selected.get("segment_id"))
            if candidate is not None:
                for field in (*SEGMENT_CANDIDATE_FIELDS, "shot_type"):
                    if field in candidate:
                        selected[field] = candidate[field]
                    else:
                        selected.pop(field, None)
            offset = selected.get("segment_start_ms") if selected.get("segment_id") else (
                0 if had_segment else slot.get("trim_start_ms", selected.get("trim_start_ms")) or 0
            )
            bound = selected.get("segment_end_ms")
            if selected.get("segment_id") and (type(offset) is not int or type(bound) is not int or offset < 0):
                raise BrollGateError(f"槽位 {slot['slot_id']} 缺少有效的空镜片段边界。", exit_code=2)
            trim_end = offset + end - start
            if selected.get("segment_id") and trim_end > bound:
                raise BrollGateError(f"槽位 {slot['slot_id']} 的裁切超出所选空镜片段。", exit_code=2)
            selected.update(trim_start_ms=offset, trim_end_ms=trim_end)
            if slot.get("source_kind") == "local" or "trim_start_ms" in slot:
                slot.update(trim_start_ms=offset, trim_end_ms=trim_end)
        clip = {**(candidate if candidate is not None else slot), **selected}
        if key := candidate_source_key(clip):
            if not can_place_source(clip, start, end, uses.get(key, ())):
                raise BrollGateError(f"槽位 {slot['slot_id']} 违反同源空镜单次使用或冷却限制。", exit_code=2)
            uses.setdefault(key, []).append((start, end, clip))


def _resolve_local_asset_path(
    raw_path: Any,
    *,
    plan_dir: Path,
    work_dir: Path,
) -> Path | None:
    """统一基于 plan_path.parent（必要时回退 work_dir）解析相对本地素材路径。"""

    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    cand = Path(raw_path).expanduser()
    if cand.is_absolute():
        return cand.resolve() if cand.is_file() else None
    for base in (plan_dir, work_dir):
        resolved = (base / cand).resolve()
        if resolved.is_file():
            return resolved
    return None


def _plan_relative_or_abs(path: Path, plan_dir: Path) -> str:
    resolved = path.resolve()
    if resolved.is_relative_to(plan_dir):
        return resolved.relative_to(plan_dir).as_posix()
    return str(resolved)


def _validate_slots_have_ids(plan: dict[str, Any]) -> None:
    slots = plan.get("slots")
    if slots is None:
        return
    if not isinstance(slots, list):
        raise BrollPlanError("broll_plan.json 契约非法：slots 必须为数组", exit_code=2)
    for idx, slot in enumerate(slots):
        if not isinstance(slot, dict):
            raise BrollPlanError(f"broll_plan.json 契约非法：slots[{idx}] 必须为对象", exit_code=2)
        sid = slot.get("slot_id")
        if not isinstance(sid, str) or not sid.strip():
            raise BrollPlanError(f"broll_plan.json 契约非法：slots[{idx}] 缺少非空字符串 slot_id", exit_code=2)


def fetch_broll(
    plan_path: str | Path,
    *,
    output_dir: str | Path | None = None,
    library_dir: str | Path | None = None,
    accept_top1_unsafe: bool = False,
    copy_assets: bool = True,
    flywheel: bool = True,
    write_sfx: bool = True,
    sfx_plan_path: str | Path | None = None,
    overlay_spec_path: str | Path | None = None,
    download_fn: Callable[[str, Path], Path] | None = None,
    proof_runner: Callable[[dict[str, Any], Path], dict[str, Any]] | None = None,
    unsplash_trigger_fn: Callable[[str], None] | None = None,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """仅对 status=='locked' 方案执行高清下载、Playwright 终稿取证、飞轮沉淀与契约回填。"""

    pfile = Path(plan_path).expanduser().resolve()
    if not pfile.is_file():
        raise BrollPlanError(f"broll_plan.json 不存在: {pfile}", exit_code=2)
    plan = read_json(pfile)
    if not isinstance(plan, dict):
        raise BrollPlanError("broll_plan.json 格式非法", exit_code=2)

    if plan.get("status") != "locked":
        if not accept_top1_unsafe:
            raise BrollGateError(
                "禁止跳过 Contact Sheet 人工锁版闸门：当前 broll_plan.json status != 'locked'。"
                "请先运行 review/lock 锁定后再 fetch（无人值守测试需显式传 accept_top1_unsafe=True）。",
                exit_code=2,
            )
        _validate_slots_have_ids(plan)
        plan = lock_broll_plan(plan)
    else:
        _validate_slots_have_ids(plan)
    _check_media_selections(plan)

    plan_dir = pfile.parent
    work_dir = Path(output_dir).expanduser().resolve() if output_dir else plan_dir
    assets_dir = work_dir / "broll_assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    lib = BrollLibrary(library_dir)
    downloader = download_fn or _default_download_file
    project_id = str(plan.get("project_id") or work_dir.name)
    cut_name = str(plan.get("cut_name") or "default")

    resolved_repo = Path(repo_root).expanduser().resolve() if repo_root else Path(__file__).resolve().parents[3]
    effective_proof_runner = proof_runner
    if effective_proof_runner is None:
        runner = PluginRunner(repo_root=resolved_repo)

        def _plugin_proof_runner(slot_obj: dict[str, Any], dest_dir: Path) -> dict[str, Any]:
            pt = (slot_obj.get("search_query") or {}).get("proof_target") or {}
            mode = str(pt.get("mode") or ("url-scroll" if pt.get("scroll_record") else "url-shot"))
            ext = ".mp4" if mode == "url-scroll" else ".png"
            out_media = dest_dir / f"{slot_obj['slot_id']}_proof{ext}"
            res = _run_broll_plugin_action(
                runner,
                "proof-capture",
                {
                    "mode": mode,
                    "url": pt.get("url"),
                    "source_file": pt.get("source_file"),
                    "out_path": str(out_media),
                    "selector": pt.get("selector"),
                    "highlight_text": pt.get("highlight_text") or (pt.get("highlight_box") or {}).get("text_match"),
                    "duration_s": float(pt.get("scroll_duration_ms") or 4000) / 1000.0,
                    "color_scheme": pt.get("theme") or "dark",
                },
                timeout_sec=120,
            )
            if res.ok and isinstance(res.output_data, dict):
                return res.output_data
            return {
                "ok": False,
                "status": "blocked_by_gate" if res.exit_code == 13 else "playwright_unavailable",
                "blocked_reason": (res.error or {}).get("message") or "Playwright 取证失败",
            }

        effective_proof_runner = _plugin_proof_runner

    updated_plan = copy.deepcopy(plan)
    credits: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    flywheel_ingested: list[dict[str, Any]] = []

    def _process_stock_slot(slot: dict[str, Any]) -> dict[str, Any]:
        slot_id = str(slot["slot_id"])
        sel = slot.get("selected") or {}
        cand = next(
            (c for c in (slot.get("candidates") or []) if c.get("candidate_id") == slot.get("selected_candidate_id")),
            (slot.get("candidates") or [None])[0],
        )
        dl_url = sel.get("download_url") or (cand or {}).get("download_url") or sel.get("remote_url") or (cand or {}).get("remote_url")
        provider = str(sel.get("provider") or (cand or {}).get("provider") or "stock")
        mtype = str(sel.get("media_type") or (cand or {}).get("media_type") or "video")
        ext = ".jpg" if mtype == "image" else ".mp4"
        if not dl_url:
            raise RuntimeError(f"槽位 {slot_id} 缺少可下载链接")

        tmp_file = assets_dir / f".dl_{slot_id}{ext}"
        last_exc: Exception | None = None
        for _attempt in range(3):
            try:
                downloader(str(dl_url), tmp_file)
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
        if last_exc is not None:
            raise last_exc

        sha = file_sha256(tmp_file)
        final_file = assets_dir / f"{slot_id}_{sha[:12]}{ext}"
        os.replace(tmp_file, final_file)

        # Unsplash 合规：仅在锁定正式下载时回调 download_location
        dl_loc = sel.get("download_location") or (cand or {}).get("download_location")
        if provider == "unsplash" and dl_loc:
            if unsplash_trigger_fn is not None:
                unsplash_trigger_fn(str(dl_loc))
            else:
                try:
                    req = urllib.request.Request(str(dl_loc), headers={"User-Agent": "TalkCut-Broll/1.0"})
                    with urllib.request.urlopen(req, timeout=8):
                        pass
                except Exception:
                    pass

        # 尝试 ffprobe 验流完整性
        try:
            meta = probe_media_file(final_file)
            w, h, dur = meta.width, meta.height, meta.duration_ms
        except Exception:
            w = int(sel.get("width") or (cand or {}).get("width") or 1080)
            h = int(sel.get("height") or (cand or {}).get("height") or 1920)
            dur = int(sel.get("source_duration_ms") or slot.get("duration_ms") or 0)

        archived_info = None
        if flywheel:
            vlm = (cand or {}).get("vlm_scores") or {}
            sq = slot.get("search_query") or {}
            en_q = " ".join(sq.get("en_visual_queries") or [])
            zh_c = str(sq.get("zh_concept") or (slot.get("anchor") or {}).get("trigger_word") or "")
            tags_payload = {
                "desc_zh": str(vlm.get("brief_reason_zh") or zh_c),
                "desc_en": en_q,
                "tags_zh": [zh_c] if zh_c else [],
                "tags_en": [w for w in en_q.split() if len(w) >= 2][:8],
                "quality_score": float(vlm.get("total") or 4.2),
                "tag_status": "vlm_cloud" if (cand or {}).get("vlm_verified") else "heuristic",
            }
            try:
                archived_info = lib.ingest_flywheel_asset(
                    final_file,
                    slug=f"{provider}_{slot_id}",
                    source_type=f"stock_{provider}",
                    tags=tags_payload,
                    attribution=sel.get("attribution") or (cand or {}).get("license"),
                    project_id=project_id,
                    slot_id=slot_id,
                )
            except Exception:
                archived_info = None

        return {
            "slot_id": slot_id,
            "local_path": _plan_relative_or_abs(final_file, plan_dir),
            "sha256": sha,
            "width": w,
            "height": h,
            "duration_ms": dur,
            "archived_info": archived_info,
            "attribution": sel.get("attribution") or (cand or {}).get("license"),
        }

    stock_slots: list[dict[str, Any]] = []
    for slot in updated_plan.get("slots") or []:
        if not isinstance(slot, dict) or not slot.get("enabled", True):
            continue
        slot["mute_audio"] = True
        slot["audio"] = {"mute_audio": True}
        skind = str(slot.get("source_kind") or "local")
        slot_id = str(slot["slot_id"])

        if skind == "local":
            sel = dict(slot.get("selected") or {})
            raw_path = sel.get("local_path") or slot.get("local_path")
            src_p = _resolve_local_asset_path(raw_path, plan_dir=plan_dir, work_dir=work_dir)
            if src_p is not None:
                sha = file_sha256(src_p)
                if sel.get("segment_id") and sel.get("sha256") != sha:
                    failed.append({"slot_id": slot_id, "source_kind": "local", "error": "素材内容已变化，请重扫并重新排片"})
                    continue
                if copy_assets:
                    dest_p = assets_dir / f"{slot_id}_{sha[:12]}{src_p.suffix.lower() or '.mp4'}"
                    if src_p.resolve() != dest_p.resolve() and not dest_p.is_file():
                        shutil.copy2(src_p, dest_p)
                    rel_out = _plan_relative_or_abs(dest_p, plan_dir)
                else:
                    rel_out = _plan_relative_or_abs(src_p, plan_dir)
                slot["local_path"] = rel_out
                slot["sha256"] = sha
                sel["local_path"] = rel_out
                sel["sha256"] = sha
                slot["selected"] = sel
            else:
                failed.append({"slot_id": slot_id, "source_kind": "local", "error": f"本地素材不可达: {raw_path}"})
        elif skind == "stock":
            stock_slots.append(slot)
        elif skind == "proof":
            res = effective_proof_runner(slot, assets_dir)
            if res.get("ok") and res.get("out_path") and Path(res["out_path"]).is_file():
                p_out = Path(res["out_path"]).resolve()
                sha = file_sha256(p_out)
                rel_out = _plan_relative_or_abs(p_out, plan_dir)
                slot["local_path"] = rel_out
                slot["sha256"] = sha
                slot["status"] = "ready"
                sel = dict(slot.get("selected") or {})
                sel["local_path"] = rel_out
                sel["sha256"] = sha
                if res.get("boxes"):
                    sel["boxes"] = res["boxes"]
                if res.get("focus"):
                    sel["focus"] = res["focus"]
                slot["selected"] = sel
                url = ((slot.get("search_query") or {}).get("proof_target") or {}).get("url")
                if url:
                    credits.append({"slot_id": slot_id, "text": f"Source: {url}"})
            else:
                slot["status"] = str(res.get("status") or "blocked_by_gate")
                slot["blocked_reason"] = str(res.get("blocked_reason") or "Playwright 取证未完成")
                failed.append({"slot_id": slot_id, "source_kind": "proof", "status": slot["status"], "error": slot["blocked_reason"]})
        elif skind == "graphic":
            sel = dict(slot.get("selected") or {})
            sel["overlay_spec_event_id"] = f"broll_graphic_{slot_id}"
            sel["overlay_spec_path"] = "broll_graphic_overlays.json"
            slot["selected"] = sel

    # 并发下载 Stock 槽位（max_workers=3，异常隔离）
    if stock_slots:
        slot_by_id = {str(s["slot_id"]): s for s in stock_slots}
        with ThreadPoolExecutor(max_workers=min(3, len(stock_slots))) as pool:
            futs = {pool.submit(_process_stock_slot, s): str(s["slot_id"]) for s in stock_slots}
            for fut in as_completed(futs):
                sid = futs[fut]
                slot = slot_by_id[sid]
                try:
                    info = fut.result()
                    slot["local_path"] = info["local_path"]
                    slot["sha256"] = info["sha256"]
                    sel = dict(slot.get("selected") or {})
                    sel["local_path"] = info["local_path"]
                    sel["sha256"] = info["sha256"]
                    sel["width"] = info["width"]
                    sel["height"] = info["height"]
                    if info["archived_info"]:
                        sel["archived_to_local_lib"] = True
                        sel["local_lib_asset_id"] = info["archived_info"]["local_lib_asset_id"]
                        flywheel_ingested.append(info["archived_info"])
                    slot["selected"] = sel
                    attr = info.get("attribution")
                    if isinstance(attr, Mapping) and (attr.get("author") or attr.get("source_url")):
                        credits.append(
                            {
                                "slot_id": sid,
                                "text": f"{attr.get('name', 'Stock')} / {attr.get('author') or ''} {attr.get('source_url') or ''}".strip(),
                            }
                        )
                except Exception as exc:
                    failed.append({"slot_id": sid, "source_kind": "stock", "error": str(exc)})

    _check_media_selections(updated_plan, resolved_sha=True)
    failed_ids = {item["slot_id"] for item in failed}
    for slot in updated_plan.get("slots") or []:
        if (slot.get("enabled", True) and slot.get("source_kind") == "local" and slot["slot_id"] not in failed_ids
                and (sha := slot.get("sha256")) and lib.get_asset(sha) is not None):
            lib.record_usage(sha, project_id=project_id, slot_id=slot["slot_id"])

    # 生成并幂等合并 graphic overlays
    graphic_file = work_dir / "broll_graphic_overlays.json"
    graphic_spec = build_graphic_overlays_spec(
        updated_plan.get("slots") or [],
        project_id=project_id,
        cut_name=cut_name,
        handoff_sha256=str(updated_plan.get("handoff_sha256") or ""),
        canvas=updated_plan.get("canvas") or {"width": 1080, "height": 1920, "fps": 30.0, "duration_ms": 10000},
    )
    atomic_write_json(graphic_file, graphic_spec)
    if overlay_spec_path is not None:
        merge_graphic_overlays_into_spec(overlay_spec_path, graphic_spec)

    # 幂等合并 sfx_plan.json
    sfx_result = None
    if write_sfx:
        sfx_target = Path(sfx_plan_path).expanduser().resolve() if sfx_plan_path else (work_dir / "sfx_plan.json")
        sfx_result = merge_broll_sfx_plan(
            sfx_target,
            updated_plan,
            handoff_sha256=str(updated_plan.get("handoff_sha256") or ""),
        )

    now = _utc_now_iso()
    updated_plan["status"] = "locked"  # 严格保持 locked 与 video-polish 门禁对齐
    updated_plan["assets_ready"] = len(failed) == 0
    updated_plan["fetched_at"] = now
    updated_plan["updated_at"] = now
    updated_plan["attribution_credits"] = credits
    updated_plan["plan_hash"] = canonical_sha256(updated_plan.get("slots") or [], strip_volatile=True)

    errs = validate_contract(updated_plan, SCHEMA_BROLL_PLAN)
    if errs:
        raise BrollPlanError("fetch 写回 broll_plan.json 未通过契约校验: " + "; ".join(errs), exit_code=2)

    atomic_write_json(pfile, updated_plan)

    return {
        "ok": len(failed) == 0,
        "status": "locked",
        "assets_ready": updated_plan["assets_ready"],
        "plan_path": str(pfile),
        "assets_dir": str(assets_dir),
        "plan_hash": updated_plan["plan_hash"],
        "graphic_overlays_path": str(graphic_file),
        "sfx_plan_path": str(sfx_plan_path or (work_dir / "sfx_plan.json")) if write_sfx else None,
        "sfx_events_count": len(sfx_result["events"]) if sfx_result else 0,
        "flywheel_ingested": flywheel_ingested,
        "failed": failed,
        "plan": updated_plan,
    }


__all__ = [
    "ALL_BROLL_SECRET_KEYS",
    "BrollGateError",
    "STOCK_SECRET_KEYS",
    "VLM_SECRET_KEYS",
    "fetch_broll",
    "lock_broll",
    "plan_broll",
    "review_broll",
    "scan_library",
    "search_library",
]
