"""Gate 2 锁版快照校验、Track B 窗口内容指纹与多机位计划解析辅助（Layer 1 纯标准库）。

职责：
1. 计算与校验 Track B `render_windows` 透明片的强内容指纹 `render_fingerprint`
   （覆盖当前 `overlay_copy_sha256`、对应事件文本/高亮/引导句/时间窗/S4 名牌全字段、画幅、后端与风格包，
   严禁混入音频字段以 100% 保障仅换 BGM 命中 `-c:v copy` 快路径）；
2. 强校验 Gate 2 精校字幕 diff 文件内容哈希 `subtitle_polish_diff_sha256`，阻断外部替换/篡改 `polished_segments`；
3. 解析并加载当前有效的 `multicam_plan` 字典供 `orchestrator.py` 主动透传给 `overlay_bridge`；
4. 识别 `overlay_bridge` 的 Visual QC 硬拦截退出，避免正式渲染静默降级 Track A 吞掉已确认动效卡片。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import copy
from pathlib import Path
from typing import Any

from ..contracts import canonical_sha256, file_sha256, read_json
from ..plugin_runner import PluginExitCode, PluginResult


WINDOW_FINGERPRINT_ALGO = "gate2-win-fp/v2"

_FFMPEG_NATIVE_KINDS: frozenset[str] = frozenset({"jumpCutZoom", "kenBurns", "transition"})
_EVENT_AUDIO_OR_VOLATILE_KEYS: frozenset[str] = frozenset(
    {
        "audio",
        "bgm",
        "sfx",
        "sfx_id",
        "sfx_cue",
        "sfx_cues",
        "created_at",
        "updated_at",
        "checked_at",
        "confirmed_at",
        "reviewed_at",
        "cached",
        "abs_path",
    }
)
_VISUAL_QC_ERROR_CODES: frozenset[str] = frozenset(
    {
        "VISUAL_QC_BLOCKED",
        "QC_GATE_BLOCKED",
        "GATE_BLOCKED",
        "SAFE_AREA_VIOLATION",
        "TITLE_EXCEEDS_SAFE_WIDTH",
        "CHAPTER_LABEL_OVERFLOW",
        "LAYOUT_OVERFLOW",
    }
)


def is_alpha_overlay_event(event: Mapping[str, Any]) -> bool:
    """判断动效事件是否属于需要 Track B 透明渲染的视觉卡片事件。"""

    render_mode = str(event.get("render_mode") or "").strip().lower()
    if render_mode == "ffmpeg_native":
        return False
    kind = str(event.get("kind") or "").strip()
    if kind in _FFMPEG_NATIVE_KINDS:
        return False
    return bool(kind)


def overlay_spec_has_visual_events(overlay_spec: Mapping[str, Any] | None) -> bool:
    """判断 `overlay_spec` 是否包含至少一条 Track B 视觉卡片事件。"""

    if not isinstance(overlay_spec, Mapping):
        return False
    for ev in overlay_spec.get("events") or []:
        if isinstance(ev, Mapping) and is_alpha_overlay_event(ev):
            return True
    return False


def _extract_window_event_ids(
    window: Mapping[str, Any],
    overlay_spec: Mapping[str, Any],
) -> list[str]:
    """解析窗口覆盖的事件 ID 列表（优先 `event_ids`，其次 `local_events`，最后按时间窗重叠推断）。"""

    raw_ids = window.get("event_ids")
    if isinstance(raw_ids, Sequence) and not isinstance(raw_ids, (str, bytes)):
        ids = [str(eid).strip() for eid in raw_ids if str(eid or "").strip()]
        if ids:
            return sorted(dict.fromkeys(ids))

    local_evs = window.get("local_events")
    if isinstance(local_evs, Sequence) and not isinstance(local_evs, (str, bytes)):
        ids = [
            str(ev.get("event_id") or "").strip()
            for ev in local_evs
            if isinstance(ev, Mapping) and str(ev.get("event_id") or "").strip()
        ]
        if ids:
            return sorted(dict.fromkeys(ids))

    w_start = int(window.get("start_ms", 0) or 0)
    w_end = int(window.get("end_ms", 0) or 0)
    inferred: list[str] = []
    for ev in overlay_spec.get("events") or []:
        if not isinstance(ev, Mapping) or not is_alpha_overlay_event(ev):
            continue
        eid = str(ev.get("event_id") or "").strip()
        if not eid:
            continue
        if w_end > w_start:
            ev_s = int(ev.get("start_ms", 0) or 0)
            ev_e = int(ev.get("end_ms", 0) or 0)
            if ev_e > w_start and ev_s < w_end:
                inferred.append(eid)
        else:
            inferred.append(eid)
    return sorted(dict.fromkeys(inferred))


def _canonical_event_snapshot(event: Mapping[str, Any]) -> dict[str, Any]:
    """抽取单条动效事件的完整视觉内容与渲染几何快照（覆盖坐标/尺寸/框/样式/文案/高亮/名牌锁定开关）。"""

    raw_payload = event.get("payload") if isinstance(event.get("payload"), Mapping) else {}
    payload_copy = copy.deepcopy(dict(raw_payload))
    kind = str(event.get("kind") or "").strip()
    if kind == "lowerThird":
        locked = bool(payload_copy.get("title_lines_locked") or payload_copy.get("lock_title_lines"))
        payload_copy["title_lines_locked"] = locked
        payload_copy.pop("lock_title_lines", None)

    def _clone_opt(val: Any) -> Any:
        if isinstance(val, Mapping):
            return copy.deepcopy(dict(val))
        if isinstance(val, list):
            return copy.deepcopy(val)
        return copy.deepcopy(val)

    snapshot: dict[str, Any] = {
        "event_id": str(event.get("event_id") or "").strip(),
        "kind": kind,
        "start_ms": int(event.get("start_ms", 0) or 0),
        "end_ms": int(event.get("end_ms", 0) or 0),
        "render_mode": str(event.get("render_mode") or "").strip().lower(),
        "position": _clone_opt(event.get("position")),
        "size": _clone_opt(event.get("size")),
        "box": _clone_opt(event.get("box")),
        "rect": _clone_opt(event.get("rect")),
        "layout": _clone_opt(event.get("layout")),
        "style": _clone_opt(event.get("style")),
        "craft_style": _clone_opt(event.get("craft_style")),
        "motion": _clone_opt(event.get("motion")),
        "z_index": event.get("z_index"),
        "frosted_region": _clone_opt(event.get("frosted_region")),
        "suppress_ass": event.get("suppress_ass"),
        "renderer_track": event.get("renderer_track"),
        "payload": payload_copy,
    }
    known_keys = set(snapshot.keys())
    extras: dict[str, Any] = {}
    for k, v in event.items():
        ks = str(k)
        if ks in known_keys or ks in _EVENT_AUDIO_OR_VOLATILE_KEYS:
            continue
        extras[ks] = _clone_opt(v)
    if extras:
        snapshot["extra_visual_fields"] = extras
    return snapshot


def compute_overlay_window_fingerprint(
    window: Mapping[str, Any],
    overlay_spec: Mapping[str, Any],
    *,
    backend: str,
    style_id: str,
    target_size: tuple[int, int],
    fps: float,
    overlay_copy_sha256: str | None,
) -> str:
    """计算单条 Track B 透明渲染窗的内容指纹 `render_fingerprint`（不含任何音频字段）。"""

    events_by_id: dict[str, Mapping[str, Any]] = {}
    for ev in overlay_spec.get("events") or []:
        if isinstance(ev, Mapping):
            eid = str(ev.get("event_id") or "").strip()
            if eid:
                events_by_id[eid] = ev

    win_eids = _extract_window_event_ids(window, overlay_spec)
    matched_events: list[dict[str, Any]] = []
    missing_eids: list[str] = []
    for eid in win_eids:
        ev = events_by_id.get(eid)
        if ev is None:
            missing_eids.append(eid)
        else:
            matched_events.append(_canonical_event_snapshot(ev))

    win_frosted: list[dict[str, Any]] = []
    eid_set = set(win_eids)
    for fr in overlay_spec.get("frosted_regions") or []:
        if not isinstance(fr, Mapping):
            continue
        fr_eid = str(fr.get("event_id") or "").strip()
        if not fr_eid or fr_eid in eid_set:
            win_frosted.append(copy.deepcopy(dict(fr)))

    theme_tokens = (
        copy.deepcopy(dict(overlay_spec["theme_tokens"]))
        if isinstance(overlay_spec.get("theme_tokens"), Mapping)
        else None
    )
    safe_zone_val = (
        copy.deepcopy(dict(overlay_spec["safe_zone"]))
        if isinstance(overlay_spec.get("safe_zone"), Mapping)
        else None
    )

    body = {
        "algo": WINDOW_FINGERPRINT_ALGO,
        "overlay_copy_sha256": str(overlay_copy_sha256 or "").strip(),
        "style_id": str(style_id or "").strip(),
        "backend": str(backend or "").strip().lower(),
        "canvas": {
            "width": int(target_size[0]),
            "height": int(target_size[1]),
            "fps": round(float(fps or 30.0), 3),
        },
        "safe_zone_preset": overlay_spec.get("safe_zone_preset"),
        "safe_zone": safe_zone_val,
        "window_id": str(window.get("window_id") or "").strip(),
        "start_ms": int(window.get("start_ms", 0) or 0),
        "end_ms": int(window.get("end_ms", 0) or 0),
        "event_ids": win_eids,
        "missing_event_ids": missing_eids,
        "events": matched_events,
        "frosted_regions": win_frosted,
        "theme_tokens": theme_tokens,
    }
    return canonical_sha256(body, strip_volatile=True)


def verify_overlay_render_windows_cache(
    overlay_spec: Mapping[str, Any],
    existing_windows: Sequence[Mapping[str, Any]],
    *,
    polish_dir: Path,
    project_dir: Path,
    backend: str,
    style_id: str,
    target_size: tuple[int, int],
    fps: float,
    overlay_copy_sha256: str | None,
) -> tuple[bool, str, list[dict[str, Any]]]:
    """强校验 `overlay_spec.render_windows` 缓存是否与当前锁版内容完全一致。

    任一窗口缺少 `render_fingerprint`、指纹不匹配、未覆盖当前全部视觉事件或文件被替换，
    一律返回 `(False, reason, [])` 强制重渲。
    """

    norm_backend = str(backend or "").strip().lower()
    if not existing_windows:
        return False, "render_windows 为空", []
    if norm_backend not in {"rk", "hyperframes"}:
        return False, f"缓存缺少已解析后端 (backend={norm_backend!r})", []

    expected_alpha_ids: set[str] = set()
    for ev in overlay_spec.get("events") or []:
        if isinstance(ev, Mapping) and is_alpha_overlay_event(ev):
            eid = str(ev.get("event_id") or "").strip()
            if eid:
                expected_alpha_ids.add(eid)

    covered_ids: set[str] = set()
    resolved_windows: list[dict[str, Any]] = []

    for win in existing_windows:
        if not isinstance(win, Mapping):
            return False, "render_windows 包含非法条目", []

        rel_path = str(win.get("output_rel_path") or "").strip()
        if not rel_path:
            return False, f"窗口 {win.get('window_id')!r} 缺少 output_rel_path", []

        p1 = polish_dir / rel_path
        p2 = project_dir / rel_path
        resolved_path = p1 if (p1.is_file() and p1.stat().st_size > 0) else (
            p2 if (p2.is_file() and p2.stat().st_size > 0) else None
        )
        if resolved_path is None:
            return False, f"窗口 {win.get('window_id')!r} 缓存透明片缺失或为空 ({rel_path})", []

        stored_fp = str(win.get("render_fingerprint") or "").strip().lower()
        if not stored_fp:
            return False, f"窗口 {win.get('window_id')!r} 缺少内容指纹 render_fingerprint", []

        win_eids = _extract_window_event_ids(win, overlay_spec)
        if expected_alpha_ids and not win_eids:
            return False, f"窗口 {win.get('window_id')!r} 未绑定有效事件 ID", []
        unknown_eids = [eid for eid in win_eids if eid not in expected_alpha_ids]
        if unknown_eids:
            return False, f"窗口 {win.get('window_id')!r} 引用了已不存在或失效的事件 {unknown_eids}", []

        expected_fp = compute_overlay_window_fingerprint(
            win,
            overlay_spec,
            backend=norm_backend,
            style_id=style_id,
            target_size=target_size,
            fps=fps,
            overlay_copy_sha256=overlay_copy_sha256,
        )
        if stored_fp != expected_fp:
            return (
                False,
                f"窗口 {win.get('window_id')!r} 内容指纹不匹配 (stored={stored_fp[:12]} != live={expected_fp[:12]})",
                [],
            )

        stored_file_sha = str(win.get("output_file_sha256") or "").strip().lower()
        if stored_file_sha and file_sha256(resolved_path) != stored_file_sha:
            return False, f"窗口 {win.get('window_id')!r} 透明片文件哈希已变化 ({rel_path})", []

        covered_ids.update(win_eids)
        resolved_windows.append({**dict(win), "path": str(resolved_path)})

    uncovered = sorted(expected_alpha_ids - covered_ids)
    if uncovered:
        return False, f"缓存 render_windows 未覆盖全部视觉事件: {uncovered}", []

    return True, "ok", resolved_windows


def verify_locked_subtitle_diff_integrity(
    polish_dir: Path,
    gate2_snapshot: Mapping[str, Any],
    *,
    live_diff_path: Path | None = None,
) -> tuple[bool, str, Path | None, str | None]:
    """强校验 Gate 2 锁版快照记录的 `subtitle_polish_diff_sha256`。

    返回 `(ok, reason, verified_diff_path, locked_diff_sha)`：
    - 若快照记录了 diff 路径，则必须同时存在 `subtitle_polish_diff_sha256` 且锁定文件、同目录规范 diff 文件
      以及实时探针 diff（若提供）均与锁定 SHA 一致；
    - 任一文件缺失或被外部替换/篡改，一律返回 `ok=False` 拒绝消费 `polished_segments`。
    """

    locked_diff_rel = gate2_snapshot.get("subtitle_polish_diff_rel_path")
    locked_diff_sha = str(gate2_snapshot.get("subtitle_polish_diff_sha256") or "").strip().lower()
    canonical_diff = polish_dir / "subtitle_polish_diff.json"

    has_locked_diff_rel = isinstance(locked_diff_rel, str) and bool(locked_diff_rel.strip())
    if not has_locked_diff_rel and not locked_diff_sha:
        return True, "no_diff_locked", None, None

    if has_locked_diff_rel and not locked_diff_sha:
        return (
            False,
            "Gate 2 精校字幕 diff 缺少内容哈希 subtitle_polish_diff_sha256，拒绝消费未校验的 polished_segments；请重新执行 pe polish copy apply",
            None,
            None,
        )

    rel_name = str(locked_diff_rel).strip() if has_locked_diff_rel else "subtitle_polish_diff.locked.json"
    locked_diff_file = polish_dir / rel_name
    if not locked_diff_file.is_file():
        return (
            False,
            f"Gate 2 锁定精校字幕 diff 快照缺失 ({rel_name})，拒绝渲染；请重新执行 pe polish copy apply",
            None,
            locked_diff_sha,
        )

    actual_locked_sha = file_sha256(locked_diff_file)
    if actual_locked_sha != locked_diff_sha:
        return (
            False,
            f"Gate 2 精校字幕 diff 篡改拦截：{rel_name} 内容哈希已变化"
            f"（期望 {locked_diff_sha[:12]}，实际 {actual_locked_sha[:12]}），请重新导出并锁版 画面文字编订.md",
            None,
            locked_diff_sha,
        )

    if canonical_diff.is_file():
        actual_canonical_sha = file_sha256(canonical_diff)
        if actual_canonical_sha != locked_diff_sha:
            return (
                False,
                "Gate 2 精校字幕 diff 篡改拦截：polish/subtitle_polish_diff.json 在锁版后被外部替换或修改"
                f"（期望 {locked_diff_sha[:12]}，实际 {actual_canonical_sha[:12]}），拒绝渲染；请重新导出并锁版 画面文字编订.md",
                None,
                locked_diff_sha,
            )

    if live_diff_path is not None and live_diff_path.is_file():
        live_sha = file_sha256(live_diff_path)
        if live_sha != locked_diff_sha:
            return (
                False,
                "Gate 2 精校字幕 diff 漂移拦截：当前渲染参数产出的精校 diff 与锁版快照不一致"
                f"（期望 {locked_diff_sha[:12]}，实际 {live_sha[:12]}），请重新导出并锁版 画面文字编订.md",
                None,
                locked_diff_sha,
            )

    return True, "ok", locked_diff_file, locked_diff_sha


def _extract_expected_multicam_plan_hashes(handoff: Mapping[str, Any] | None) -> tuple[str, ...]:
    """从 `handoff.x_multicam` 提取已记录的多机位导播计划 SHA/指纹。"""

    if not isinstance(handoff, Mapping):
        return ()
    x_mc = handoff.get("x_multicam") if isinstance(handoff.get("x_multicam"), Mapping) else {}
    hashes: list[str] = []
    for key in ("multicam_plan_sha256", "plan_sha256", "plan_fingerprint"):
        raw = x_mc.get(key)
        if isinstance(raw, str) and raw.strip():
            norm = raw.strip().lower()
            if norm not in hashes:
                hashes.append(norm)
    return tuple(hashes)


def _compute_multicam_plan_core_sha256(plan: Mapping[str, Any]) -> str:
    """与 `multicam.director.compute_plan_sha256` 同构的计划语义 SHA-256（Layer 1 纯标准库）。"""

    raw_rev = plan.get("plan_revision", plan.get("revision", 1))
    try:
        plan_rev = int(raw_rev) if not isinstance(raw_rev, bool) else 1
    except (TypeError, ValueError):
        plan_rev = 1
    core = {
        "project_id": plan.get("project_id"),
        "cut_name": plan.get("cut_name"),
        "sync_manifest_sha256": plan.get("sync_manifest_sha256"),
        "edit_sha256": plan.get("edit_sha256"),
        "plan_revision": plan_rev,
        "package_mode": plan.get("package_mode"),
        "source_spans": plan.get("source_spans") or [],
        "shots": plan.get("shots") or [],
        "redaction_zones": plan.get("redaction_zones") or [],
    }
    return canonical_sha256(core, strip_volatile=True)


def _collect_candidate_multicam_plan_hashes(
    plan: Mapping[str, Any],
    plan_path: Path | None = None,
) -> set[str]:
    """计算并汇总候选 `multicam_plan` 的有效 SHA/指纹集合。"""

    hashes: set[str] = set()
    live_canonical = canonical_sha256(dict(plan), strip_volatile=True).lower()
    live_core = _compute_multicam_plan_core_sha256(plan).lower()
    hashes.add(live_canonical)
    hashes.add(live_core)
    if plan_path is not None and plan_path.is_file():
        try:
            hashes.add(file_sha256(plan_path).lower())
        except OSError:
            pass

    # 若计划为完整导播/微切产物，自声明指纹必须与实算一致，防止篡改 shots 后残留旧 plan_sha256 绕过
    is_full_director_plan = bool(plan.get("edit_sha256") or plan.get("sync_manifest_sha256"))
    for key in ("plan_sha256", "plan_fingerprint"):
        raw = plan.get(key)
        if isinstance(raw, str) and raw.strip():
            norm = raw.strip().lower()
            if not is_full_director_plan or norm in {live_core, live_canonical}:
                hashes.add(norm)
    return hashes


def _is_usable_multicam_plan(
    plan: Any,
    *,
    expected_duration_ms: int | None = None,
    expected_hashes: Sequence[str] = (),
    plan_path: Path | None = None,
) -> tuple[bool, str]:
    """检查候选 `multicam_plan` 是否含有效镜头表、匹配 handoff 计划 SHA 且未脱离当前成片时钟。"""

    if not isinstance(plan, Mapping):
        return False, "multicam_plan 根节点不是对象"
    shots = plan.get("shots")
    if not isinstance(shots, list) or not shots:
        return False, "multicam_plan 缺少非空 shots 镜头列表"
    valid_shot = False
    max_shot_end_ms = 0
    for sh in shots:
        if not isinstance(sh, Mapping):
            continue
        s_raw = sh.get("output_start_ms") if sh.get("output_start_ms") is not None else sh.get("start_ms")
        e_raw = sh.get("output_end_ms") if sh.get("output_end_ms") is not None else sh.get("end_ms")
        if (
            isinstance(s_raw, int)
            and not isinstance(s_raw, bool)
            and isinstance(e_raw, int)
            and not isinstance(e_raw, bool)
            and e_raw > s_raw
        ):
            valid_shot = True
            if e_raw > max_shot_end_ms:
                max_shot_end_ms = e_raw
    if not valid_shot:
        return False, "multicam_plan 不含合法起止时间的镜头"

    norm_expected = [str(h).strip().lower() for h in expected_hashes if str(h or "").strip()]
    sha_matched = False
    if norm_expected:
        cand_hashes = _collect_candidate_multicam_plan_hashes(plan, plan_path=plan_path)
        if not any(h in cand_hashes for h in norm_expected):
            exp_preview = norm_expected[0][:12]
            return (
                False,
                f"multicam_plan SHA/指纹与 handoff.x_multicam 声明 ({exp_preview}) 不匹配，已拒绝旧版计划",
            )
        sha_matched = True

    raw_dur = plan.get("output_duration_ms")
    effective_plan_dur: int | None = None
    if isinstance(raw_dur, int) and not isinstance(raw_dur, bool) and raw_dur > 0:
        effective_plan_dur = raw_dur
    elif max_shot_end_ms > 0:
        effective_plan_dur = max_shot_end_ms

    if (
        expected_duration_ms is not None
        and expected_duration_ms > 0
        and effective_plan_dur is not None
        and effective_plan_dur > 0
    ):
        # 未记录计划 SHA 时严格收紧时钟容差至 <= 1000ms 且 <= 1.5%，绝不接纳 96s vs 100s 等旧时钟计划
        if sha_matched:
            tol_ms = min(1000, max(100, int(round(expected_duration_ms * 0.015))))
        else:
            tol_ms = min(1000, int(round(expected_duration_ms * 0.015)))
        if abs(effective_plan_dur - expected_duration_ms) > tol_ms:
            return (
                False,
                f"multicam_plan 时长 ({effective_plan_dur}ms) 与当前底片 ({expected_duration_ms}ms) 偏差超出阈值 ({tol_ms}ms)",
            )
    return True, "ok"


def discover_effective_multicam_plan(
    project_dir: Path,
    polish_dir: Path,
    *,
    handoff: Mapping[str, Any] | None = None,
    explicit_path: str | Path | None = None,
    expected_duration_ms: int | None = None,
) -> tuple[dict[str, Any] | None, Path | None, str | None]:
    """按优先级加载当前有效的 `multicam_plan` 字典，返回 `(plan_dict, plan_path, warning)`。

    校验规则：
    - 若 `handoff.x_multicam` 已记录 `multicam_plan_sha256` / `plan_sha256` / `plan_fingerprint`，
      必须优先按 SHA/指纹精确匹配，任何 SHA 不符的候选计划（即使就在同目录且时长相近）一律拒绝；
    - 若 `handoff` 未记录计划 SHA，严格按 `<= 1000ms` 且 `<= 1.5%` 的时钟容差筛选。

    优先级：
    1. 显式传入的 `explicit_path`；
    2. 与 `handoff.json` 同目录的 `project_dir/multicam_plan.json`（微切与迁移后的本地真理源）；
    3. `polish_dir/multicam_plan.json`；
    4. `handoff.x_multicam.multicam_plan_path`（兼容绝对/相对路径）；
    5. 内嵌在 `handoff.multicam_plan` 的字典。
    """

    candidates: list[tuple[str, Path | None, Mapping[str, Any] | None]] = []
    seen_paths: set[Path] = set()

    def _add_path_candidate(tag: str, path_obj: Path) -> None:
        if not path_obj.is_file():
            return
        resolved_p = path_obj.resolve(strict=False)
        if resolved_p in seen_paths:
            return
        seen_paths.add(resolved_p)
        candidates.append((tag, path_obj, None))

    if explicit_path is not None:
        ep = Path(explicit_path).expanduser()
        if not ep.is_file():
            raise ValueError(f"显式指定的 multicam_plan 文件不存在: {ep}")
        _add_path_candidate("explicit", ep)
    else:
        _add_path_candidate("project_dir", project_dir / "multicam_plan.json")
        _add_path_candidate("polish_dir", polish_dir / "multicam_plan.json")
        if isinstance(handoff, Mapping):
            x_mc = handoff.get("x_multicam") if isinstance(handoff.get("x_multicam"), Mapping) else {}
            mc_path_raw = x_mc.get("multicam_plan_path")
            if isinstance(mc_path_raw, str) and mc_path_raw.strip():
                cand_p = Path(mc_path_raw).expanduser()
                if not cand_p.is_absolute():
                    cand_p = (project_dir / cand_p).resolve()
                _add_path_candidate("x_multicam", cand_p)
            if isinstance(handoff.get("multicam_plan"), Mapping):
                candidates.append(("handoff_embedded", None, handoff["multicam_plan"]))

    expected_hashes = _extract_expected_multicam_plan_hashes(handoff)
    last_warn: str | None = None
    for source_tag, fpath, embedded in candidates:
        raw_obj: Any = embedded
        if fpath is not None:
            try:
                raw_obj = read_json(fpath)
            except (OSError, ValueError) as exc:
                last_warn = f"multicam_plan ({source_tag}: {fpath.name}) 解析失败，已跳过: {exc}"
                continue
        ok, reason = _is_usable_multicam_plan(
            raw_obj,
            expected_duration_ms=expected_duration_ms,
            expected_hashes=expected_hashes,
            plan_path=fpath,
        )
        if ok:
            return copy.deepcopy(dict(raw_obj)), fpath, None
        last_warn = f"multicam_plan ({source_tag}) 已跳过: {reason}"

    return None, None, last_warn


def retime_multicam_plan_for_preview(
    multicam_plan: Mapping[str, Any] | None,
    *,
    win_start_ms: int,
    win_dur_ms: int,
) -> dict[str, Any] | None:
    """将 `multicam_plan` 镜头窗口裁剪并平移到 `--preview-window` 短窗坐标系。"""

    if not isinstance(multicam_plan, Mapping):
        return None
    cloned = copy.deepcopy(dict(multicam_plan))
    win_end_ms = win_start_ms + win_dur_ms
    retimed_shots: list[dict[str, Any]] = []
    for raw in multicam_plan.get("shots") or []:
        if not isinstance(raw, Mapping):
            continue
        use_out = raw.get("output_start_ms") is not None and raw.get("output_end_ms") is not None
        s_key = "output_start_ms" if use_out else "start_ms"
        e_key = "output_end_ms" if use_out else "end_ms"
        s_val = raw.get(s_key)
        e_val = raw.get(e_key)
        if not isinstance(s_val, int) or not isinstance(e_val, int):
            continue
        cs = max(win_start_ms, s_val) - win_start_ms
        ce = min(win_end_ms, e_val) - win_start_ms
        if ce <= cs:
            continue
        item = copy.deepcopy(dict(raw))
        item[s_key] = cs
        item[e_key] = ce
        if use_out and "start_ms" in item:
            item["start_ms"] = cs
        if use_out and "end_ms" in item:
            item["end_ms"] = ce
        retimed_shots.append(item)
    cloned["shots"] = retimed_shots
    if "output_duration_ms" in cloned:
        cloned["output_duration_ms"] = win_dur_ms
    return cloned


def summarize_multicam_plan_for_fingerprint(multicam_plan: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """提取 `multicam_plan` 影响动效排程的核心摘要，供 `auto_plan` 规划指纹使用。"""

    if not isinstance(multicam_plan, Mapping):
        return None
    sp_map = (
        {str(k): str(v) for k, v in multicam_plan["speaker_camera_map"].items()}
        if isinstance(multicam_plan.get("speaker_camera_map"), Mapping)
        else {}
    )
    shots_digest: list[dict[str, Any]] = []
    for sh in multicam_plan.get("shots") or []:
        if not isinstance(sh, Mapping):
            continue
        shots_digest.append(
            {
                "s": sh.get("output_start_ms") if sh.get("output_start_ms") is not None else sh.get("start_ms"),
                "e": sh.get("output_end_ms") if sh.get("output_end_ms") is not None else sh.get("end_ms"),
                "cam": str(sh.get("camera_id") or sh.get("angle") or sh.get("camera") or ""),
                "sp": str(sh.get("active_speaker_id") or sh.get("speaker_id") or sh.get("speaker") or ""),
                "ct": str(sh.get("cut_type") or ""),
            }
        )
    return {"speaker_camera_map": sp_map, "shots": shots_digest}


def is_overlay_visual_qc_rejection(ov_res: PluginResult | None) -> bool:
    """判断 `overlay_bridge` 失败是否源于 Visual QC 闸门拒绝（退出码 13 或 QC 拦截码）。"""

    if ov_res is None or ov_res.ok:
        return False
    if ov_res.exit_code == int(PluginExitCode.GATE_BLOCKED):
        return True
    if ov_res.exit_category == PluginExitCode.GATE_BLOCKED:
        return True
    err = ov_res.error if isinstance(ov_res.error, Mapping) else {}
    code = str(err.get("code") or "").strip().upper()
    if code in _VISUAL_QC_ERROR_CODES:
        return True
    msg = str(err.get("message") or "")
    if "visual qc" in msg.lower():
        return True
    return False


__all__ = [
    "WINDOW_FINGERPRINT_ALGO",
    "compute_overlay_window_fingerprint",
    "discover_effective_multicam_plan",
    "is_alpha_overlay_event",
    "is_overlay_visual_qc_rejection",
    "overlay_spec_has_visual_events",
    "retime_multicam_plan_for_preview",
    "summarize_multicam_plan_for_fingerprint",
    "verify_locked_subtitle_diff_integrity",
    "verify_overlay_render_windows_cache",
]
