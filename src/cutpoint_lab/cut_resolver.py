"""共享 Cut 解析器、跨进程目录级写锁与四闸门总览汇总（Layer 1 纯标准库）。

职责：
1. 统一解析单机位（含 `state.json`）与物理多机位（无 `state.json`）项目的 Cut 目录、
   坐标域、当前有效 `handoff.json` 与规范时间轴指纹；
2. 提供跨进程 + 跨线程互斥、同线程可重入的目录级文件锁 `cut_write_lock(cut_dir)`
   （POSIX `fcntl.flock` + Windows `msvcrt.locking` 兼容回退 + 超时诊断）；
3. 统一判定 `broll_plan.json` 是否相对当前 `handoff.json` 过期 (`stale`)；
4. 汇总五阶段 / 四闸门（Gate 1 精剪定稿 / Gate B 空镜选片 / Gate 2 文案与选曲锁版 /
   渲染与机检 / Gate 3 人工验收及成片 SHA 绑定）与确定性下一步建议。
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import errno
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Literal

try:
    import fcntl
except ImportError:  # Windows 等非 POSIX 平台无 fcntl
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]

from .contracts import (
    SCHEMA_BROLL_PLAN,
    canonical_sha256,
    file_sha256,
    read_json,
    validate_contract,
)
from .style_pack import compute_bgm_confirm_sha256


DEFAULT_CUT = "default"
CUT_LOCK_FILENAME = ".cut.lock"
_CUT_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9_-]{1,48}$")
_HANDOFF_PREFIX_RE = re.compile(r"^handoff(?:-[^.]+)?\.json$")

# 同进程跨线程锁表 + 同线程可重入计数（防止 polish_runner -> orchestrator 嵌套死锁）
_PROCESS_LOCKS_GUARD = threading.Lock()
_PROCESS_LOCKS: dict[Path, threading.Lock] = {}
_THREAD_LOCK_STATE = threading.local()


class CutLockTimeoutError(TimeoutError):
    """获取 Cut 目录级跨进程写锁超时。"""

    def __init__(self, message: str, *, lock_path: Path | None = None, timeout_s: float = 0.0) -> None:
        super().__init__(message)
        self.lock_path = lock_path
        self.timeout_s = timeout_s


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def validate_cut_name(name: str) -> str:
    """校验 Cut 名称合法性，阻断路径穿越。"""

    if not isinstance(name, str) or _CUT_NAME_PATTERN.fullmatch(name) is None:
        raise ValueError("cut 名称必须匹配 ^[a-zA-Z0-9_-]{1,48}$")
    return name


def is_within_root(path: Path, trusted_root: Path) -> bool:
    """校验路径解析符号链接后是否仍严格位于可信根目录内。"""

    try:
        resolved_root = trusted_root.resolve(strict=False)
        resolved_path = path.resolve(strict=False)
        return resolved_path.is_relative_to(resolved_root)
    except (OSError, ValueError):
        return False


def _safe_within(path: Path, *roots: Path | None) -> bool:
    for root in roots:
        if root is not None and not is_within_root(path, root):
            return False
    return True


def _safe_read_json_dict(path: Path, *, trusted_root: Path | None = None) -> dict[str, Any] | None:
    if trusted_root is not None and not is_within_root(path, trusted_root):
        return None
    if not path.is_file():
        return None
    try:
        data = read_json(path)
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _read_lock_holder_hint(lock_path: Path) -> str:
    try:
        raw = lock_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if not raw:
        return ""
    first_line = raw.splitlines()[0].strip()[:120]
    return f"（当前持有者：{first_line}）" if first_line else ""


def _get_process_lock(lock_path: Path) -> threading.Lock:
    with _PROCESS_LOCKS_GUARD:
        lock = _PROCESS_LOCKS.get(lock_path)
        if lock is None:
            lock = threading.Lock()
            _PROCESS_LOCKS[lock_path] = lock
        return lock


def _thread_held_map() -> dict[Path, int]:
    held = getattr(_THREAD_LOCK_STATE, "held", None)
    if held is None:
        held = {}
        _THREAD_LOCK_STATE.held = held
    return held


@contextmanager
def cut_write_lock(
    cut_dir: str | Path,
    *,
    timeout_s: float = 15.0,
    poll_interval_s: float = 0.05,
    lock_filename: str = CUT_LOCK_FILENAME,
) -> Iterator[Path]:
    """跨进程 + 跨线程互斥、同线程可重入的 Cut 目录级写锁（基于 `fcntl.flock` + `.cut.lock`）。

    - 同一线程嵌套进入（如 `polish_runner` 调用 `orchestrator.render`）自动重入，不会自锁；
    - 同进程不同线程与其他进程（另一个 Studio 实例或 CLI）严格互斥；
    - 支持非阻塞（`timeout_s <= 0`）与有限超时等待，超时抛出 `CutLockTimeoutError`。
    """

    target_dir = Path(cut_dir).expanduser()
    target_dir.mkdir(parents=True, exist_ok=True)
    resolved_dir = target_dir.resolve(strict=False)
    lock_path = (resolved_dir / lock_filename).resolve(strict=False)

    held = _thread_held_map()
    current_depth = held.get(lock_path, 0)
    if current_depth > 0:
        held[lock_path] = current_depth + 1
        try:
            yield lock_path
        finally:
            held[lock_path] -= 1
            if held[lock_path] <= 0:
                held.pop(lock_path, None)
        return

    timeout_val = max(0.0, float(timeout_s))
    poll_val = max(0.005, float(poll_interval_s))
    deadline = time.monotonic() + timeout_val

    proc_lock = _get_process_lock(lock_path)
    if timeout_val <= 0.0:
        acquired_thread = proc_lock.acquire(blocking=False)
    else:
        acquired_thread = proc_lock.acquire(blocking=True, timeout=timeout_val)
    if not acquired_thread:
        hint = _read_lock_holder_hint(lock_path)
        raise CutLockTimeoutError(
            f"获取 Cut 目录写锁超时 ({timeout_val:.2f}s): {lock_path}；同进程存在并发写入/渲染任务{hint}",
            lock_path=lock_path,
            timeout_s=timeout_val,
        )

    fh = None
    locked_os = False
    try:
        if fcntl is not None:
            fh = open(lock_path, "a+", encoding="utf-8")
            while True:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked_os = True
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                        raise
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.0:
                        hint = _read_lock_holder_hint(lock_path)
                        raise CutLockTimeoutError(
                            f"获取 Cut 目录写锁超时 ({timeout_val:.2f}s): {lock_path}；"
                            f"另一个 Studio 实例或 CLI 进程正在写入/渲染该 Cut{hint}",
                            lock_path=lock_path,
                            timeout_s=timeout_val,
                        ) from exc
                    time.sleep(min(poll_val, remaining))
            try:
                fh.seek(0)
                fh.truncate(0)
                fh.write(f"pid={os.getpid()} tid={threading.get_ident()} acquired_at={_utc_now_iso()}\n")
                fh.flush()
            except OSError:
                pass
        elif msvcrt is not None:
            fh = open(lock_path, "a+b")
            while True:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    locked_os = True
                    break
                except OSError as exc:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.0:
                        hint = _read_lock_holder_hint(lock_path)
                        raise CutLockTimeoutError(
                            f"获取 Cut 目录写锁超时 ({timeout_val:.2f}s): {lock_path}；"
                            f"另一个 Studio 实例或 CLI 进程正在写入/渲染该 Cut{hint}",
                            lock_path=lock_path,
                            timeout_s=timeout_val,
                        ) from exc
                    time.sleep(min(poll_val, remaining))

        held[lock_path] = 1
        try:
            yield lock_path
        finally:
            held.pop(lock_path, None)
    finally:
        if fh is not None:
            try:
                if locked_os:
                    if fcntl is not None:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    elif msvcrt is not None:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            try:
                fh.close()
            except OSError:
                pass
        proc_lock.release()


def find_handoff_in_dir(directory: Path, *, trusted_root: Path | None = None) -> Path | None:
    """在单个 Cut 目录内查找 `handoff.json` 或最新版本化 `handoff-*.json`。"""

    if not directory.is_dir():
        return None
    proj_root = directory.resolve(strict=False)
    root_guard = trusted_root.resolve(strict=False) if trusted_root is not None else proj_root
    if not _safe_within(directory, root_guard):
        return None

    primary = directory / "handoff.json"
    if primary.is_file() and _safe_within(primary, proj_root, root_guard):
        return primary

    prefixed = sorted(
        (
            p
            for p in directory.glob("handoff-*.json")
            if p.is_file() and _HANDOFF_PREFIX_RE.fullmatch(p.name) and _safe_within(p, proj_root, root_guard)
        ),
        key=lambda p: p.name,
    )
    return prefixed[-1] if prefixed else None


def find_handoff_candidates(directory: Path, *, trusted_root: Path | None = None) -> list[tuple[str, Path]]:
    """按确定性优先级查找项目内的 handoff.json（支持单机位与无 state.json 多机位项目，严守越界校验）。"""

    root_guard = (trusted_root if trusted_root is not None else directory).resolve(strict=False)
    if not is_within_root(directory, root_guard):
        return []
    proj_root = directory.resolve(strict=False)

    found: list[tuple[str, Path]] = []
    seen_cuts: set[str] = set()
    cuts_dir = directory / "cuts"
    if cuts_dir.is_dir() and _safe_within(cuts_dir, proj_root, root_guard):
        cut_dirs = [
            p
            for p in cuts_dir.iterdir()
            if p.is_dir() and _CUT_NAME_PATTERN.fullmatch(p.name) and _safe_within(p, proj_root, root_guard)
        ]
        cut_dirs.sort(key=lambda p: (0 if p.name == DEFAULT_CUT else (1 if p.name == "multicam" else 2), p.name))
        for cdir in cut_dirs:
            primary = cdir / "handoff.json"
            if primary.is_file() and _safe_within(primary, proj_root, root_guard):
                found.append((cdir.name, primary))
                seen_cuts.add(cdir.name)
                continue
            prefixed = sorted(
                p
                for p in cdir.glob("handoff-*.json")
                if p.is_file() and _safe_within(p, proj_root, root_guard)
            )
            if prefixed:
                found.append((cdir.name, prefixed[0]))
                seen_cuts.add(cdir.name)

    root_handoff = directory / "handoff.json"
    if root_handoff.is_file() and DEFAULT_CUT not in seen_cuts and _safe_within(root_handoff, proj_root, root_guard):
        found.append((DEFAULT_CUT, root_handoff))
    else:
        root_prefixed = sorted(
            p
            for p in directory.glob("handoff-*.json")
            if p.is_file() and _safe_within(p, proj_root, root_guard)
        )
        if root_prefixed and DEFAULT_CUT not in seen_cuts:
            found.append((DEFAULT_CUT, root_prefixed[0]))
    return found


def find_multicam_sync_path(directory: Path, *, trusted_root: Path | None = None) -> Path | None:
    """查找项目根或任意 cut 目录下的 multicam_sync.json（严守符号链接越界校验）。"""

    root_guard = (trusted_root if trusted_root is not None else directory).resolve(strict=False)
    if not is_within_root(directory, root_guard):
        return None
    proj_root = directory.resolve(strict=False)

    direct = directory / "multicam_sync.json"
    if direct.is_file() and _safe_within(direct, proj_root, root_guard):
        return direct
    cuts_dir = directory / "cuts"
    if cuts_dir.is_dir() and _safe_within(cuts_dir, proj_root, root_guard):
        for cut_name in ("multicam", DEFAULT_CUT):
            cand = cuts_dir / cut_name / "multicam_sync.json"
            if cand.is_file() and _safe_within(cand, proj_root, root_guard):
                return cand
        for cdir in sorted(cuts_dir.iterdir(), key=lambda p: p.name):
            if cdir.is_dir() and _CUT_NAME_PATTERN.fullmatch(cdir.name) and _safe_within(cdir, proj_root, root_guard):
                cand = cdir / "multicam_sync.json"
                if cand.is_file() and _safe_within(cand, proj_root, root_guard):
                    return cand
    return None


def find_broll_plan_path(
    cut_dir: Path,
    polish_dir: Path | None = None,
    *,
    trusted_root: Path | None = None,
) -> Path | None:
    """按统一优先级查找 Cut 下的 `broll_plan.json`。"""

    pdir = polish_dir if polish_dir is not None else (cut_dir / "polish")
    for cand in (
        cut_dir / "broll" / "broll_plan.json",
        pdir / "broll_plan.json",
        cut_dir / "broll_plan.json",
    ):
        if cand.is_file() and (trusted_root is None or is_within_root(cand, trusted_root)):
            return cand
    return None


def compute_handoff_fingerprints(
    handoff_path: Path | None = None,
    handoff: Mapping[str, Any] | None = None,
) -> tuple[str | None, str | None]:
    """返回当前 handoff 的 `(file_sha256, canonical_sha256)` 双指纹。

    - `file_sha256` 与 `broll/planner.py` 及 `polish_manifest.inputs.handoff_sha256` 同源；
    - `canonical_sha256` 基于去易变字段后的规范 JSON 内容计算，抵抗空白/键序/时间戳重排。
    """

    f_sha: str | None = None
    doc: Mapping[str, Any] | None = handoff if isinstance(handoff, Mapping) else None

    if handoff_path is not None and handoff_path.is_file():
        try:
            f_sha = file_sha256(handoff_path)
        except OSError:
            f_sha = None
        if doc is None:
            loaded = _safe_read_json_dict(handoff_path)
            if isinstance(loaded, Mapping):
                doc = loaded

    c_sha: str | None = canonical_sha256(dict(doc), strip_volatile=True) if isinstance(doc, Mapping) else None
    return f_sha, c_sha


def check_broll_plan_freshness(
    broll_plan: Mapping[str, Any] | None,
    *,
    handoff_path: Path | None = None,
    handoff: Mapping[str, Any] | None = None,
    handoff_sha256: str | None = None,
) -> dict[str, Any]:
    """强校验 `broll_plan.handoff_sha256` 是否与当前有效 `handoff.json` 匹配。

    规则：
    - 若不存在 `broll_plan`（为 `None`），返回 `is_stale=False`；
    - 若不存在 `handoff.json`（外部裸 MP4 独立模式，`accepted` 为空），豁免 handoff 绑定；
    - 只要存在真实 `handoff.json`（`accepted` 非空）：
      1) 若 `broll_plan.json` 缺少或留空 `handoff_sha256`（无版本计划），一律判为过期/未绑定
         (`is_stale=True`, `handoff_bound=False`, reason 包含 `unversioned` / `missing_handoff_sha256`)；
      2) 若 `broll_plan.handoff_sha256` 与当前 `handoff` 的 `file_sha256` 及规范内容哈希
         `canonical_sha256` 均不匹配，哪怕 `status == "locked"` 且 `assets_ready == True`，一律判为 `is_stale=True`。
    """

    live_file_sha, live_canonical_sha = compute_handoff_fingerprints(handoff_path=handoff_path, handoff=handoff)
    if isinstance(handoff_sha256, str) and handoff_sha256.strip():
        live_file_sha = handoff_sha256.strip().lower()
    elif live_file_sha:
        live_file_sha = live_file_sha.lower()

    if live_canonical_sha:
        live_canonical_sha = live_canonical_sha.lower()

    accepted = {h for h in (live_file_sha, live_canonical_sha) if h}
    if not isinstance(broll_plan, Mapping):
        return {
            "is_stale": False,
            "reason": None,
            "recorded_handoff_sha256": None,
            "current_handoff_sha256": live_file_sha,
            "current_handoff_canonical_sha256": live_canonical_sha,
            "handoff_bound": False,
        }

    recorded_raw = broll_plan.get("handoff_sha256")
    recorded = str(recorded_raw).strip().lower() if isinstance(recorded_raw, str) and recorded_raw.strip() else None

    if not accepted:
        return {
            "is_stale": False,
            "reason": None,
            "recorded_handoff_sha256": recorded,
            "current_handoff_sha256": live_file_sha,
            "current_handoff_canonical_sha256": live_canonical_sha,
            "handoff_bound": bool(recorded),
        }

    if not recorded:
        current_ref = live_file_sha or live_canonical_sha or ""
        return {
            "is_stale": True,
            "reason": (
                "broll_plan 已过期/未绑定 (stale, unversioned / missing_handoff_sha256): "
                f"缺少或留空 handoff_sha256，无法确认是否匹配当前 handoff={current_ref[:12]}，"
                "请基于最新 handoff 重新规划并锁片"
            ),
            "recorded_handoff_sha256": None,
            "current_handoff_sha256": live_file_sha,
            "current_handoff_canonical_sha256": live_canonical_sha,
            "handoff_bound": False,
        }

    if recorded not in accepted:
        current_ref = live_file_sha or live_canonical_sha or ""
        return {
            "is_stale": True,
            "reason": (
                f"broll_plan 已过期 (stale): handoff_sha256 不匹配"
                f"（计划绑定 {recorded[:12]}，当前 handoff={current_ref[:12]}），"
                "请基于最新 handoff 重新规划并锁片"
            ),
            "recorded_handoff_sha256": recorded,
            "current_handoff_sha256": live_file_sha,
            "current_handoff_canonical_sha256": live_canonical_sha,
            "handoff_bound": True,
        }

    return {
        "is_stale": False,
        "reason": None,
        "recorded_handoff_sha256": recorded,
        "current_handoff_sha256": live_file_sha,
        "current_handoff_canonical_sha256": live_canonical_sha,
        "handoff_bound": True,
    }


@dataclass(frozen=True)
class ResolvedCut:
    """统一解析后的单机位 / 多机位 Cut 上下文。"""

    project_id: str
    project_dir: Path
    cut_name: str
    cut_dir: Path
    polish_dir: Path
    has_state_json: bool
    is_multicam: bool
    project_kind: Literal["single_cam", "multicam", "standalone_handoff"]
    coordinate_domain: Literal["output_timeline", "session_timeline", "source_timeline", "unknown"]
    available_cuts: tuple[str, ...]
    edl_path: Path | None
    handoff_path: Path | None
    handoff_sha256: str | None
    handoff_canonical_sha256: str | None
    handoff_video_sha256: str | None
    handoff_duration_ms: int | None
    multicam_sync_path: Path | None
    multicam_plan_path: Path | None
    picture_locked: bool
    broll_plan_path: Path | None
    broll_stale: bool
    broll_stale_reason: str | None
    style_state_path: Path | None
    copy_sheet_path: Path | None
    compiled_spec_path: Path | None
    polish_manifest_path: Path | None
    review_board_path: Path | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "project_dir": str(self.project_dir),
            "cut_name": self.cut_name,
            "cut_dir": str(self.cut_dir),
            "polish_dir": str(self.polish_dir),
            "has_state_json": self.has_state_json,
            "is_multicam": self.is_multicam,
            "project_kind": self.project_kind,
            "coordinate_domain": self.coordinate_domain,
            "available_cuts": list(self.available_cuts),
            "edl_path": str(self.edl_path) if self.edl_path else None,
            "handoff_path": str(self.handoff_path) if self.handoff_path else None,
            "handoff_sha256": self.handoff_sha256,
            "handoff_canonical_sha256": self.handoff_canonical_sha256,
            "handoff_video_sha256": self.handoff_video_sha256,
            "handoff_duration_ms": self.handoff_duration_ms,
            "multicam_sync_path": str(self.multicam_sync_path) if self.multicam_sync_path else None,
            "multicam_plan_path": str(self.multicam_plan_path) if self.multicam_plan_path else None,
            "picture_locked": self.picture_locked,
            "broll_plan_path": str(self.broll_plan_path) if self.broll_plan_path else None,
            "broll_stale": self.broll_stale,
            "broll_stale_reason": self.broll_stale_reason,
            "style_state_path": str(self.style_state_path) if self.style_state_path else None,
            "copy_sheet_path": str(self.copy_sheet_path) if self.copy_sheet_path else None,
            "compiled_spec_path": str(self.compiled_spec_path) if self.compiled_spec_path else None,
            "polish_manifest_path": str(self.polish_manifest_path) if self.polish_manifest_path else None,
            "review_board_path": str(self.review_board_path) if self.review_board_path else None,
        }


def _discover_available_cuts(project_dir: Path, *, trusted_root: Path) -> list[str]:
    names: set[str] = set()
    cuts_dir = project_dir / "cuts"
    if cuts_dir.is_dir() and is_within_root(cuts_dir, trusted_root):
        for entry in cuts_dir.iterdir():
            if entry.is_dir() and _CUT_NAME_PATTERN.fullmatch(entry.name) and is_within_root(entry, trusted_root):
                names.add(entry.name)
    if (project_dir / "state.json").is_file() or (project_dir / "handoff.json").is_file() or not names:
        names.add(DEFAULT_CUT)
    return sorted(names, key=lambda n: (0 if n == DEFAULT_CUT else (1 if n == "multicam" else 2), n))


def resolve_cut(
    project_or_cut_dir: str | Path,
    *,
    cut: str | None = None,
    trusted_root: Path | None = None,
) -> ResolvedCut:
    """统一解析单机位（有 `state.json`）与物理多机位（无 `state.json`）项目的目标 Cut 及关键产物。

    同时支持传入项目根目录（含 `state.json` / `cuts/<cut>/` / 根级 `handoff.json`）或直接传入 Cut 目录。
    """

    raw_dir = Path(project_or_cut_dir).expanduser()
    guard_root = (trusted_root if trusted_root is not None else raw_dir).resolve(strict=False)
    if not is_within_root(raw_dir, guard_root):
        raise PermissionError(f"目标项目/Cut 路径越出授权根目录: {raw_dir}")

    resolved_input = raw_dir.resolve(strict=False)
    if cut is not None:
        validate_cut_name(cut)

    # 判断传入路径是项目根还是已直指某个 Cut 目录（如 `<proj>/cuts/default` 或独立 handoff 目录）
    state_file = resolved_input / "state.json"
    has_state_json = state_file.is_file() and _safe_within(state_file, resolved_input, guard_root)
    state_doc = _safe_read_json_dict(state_file, trusted_root=guard_root) if has_state_json else None
    cuts_subdir = resolved_input / "cuts"
    has_cuts_subdir = cuts_subdir.is_dir() and _safe_within(cuts_subdir, resolved_input, guard_root)

    direct_handoff = find_handoff_in_dir(resolved_input, trusted_root=guard_root)
    is_direct_cut_dir = (
        cut is None
        and not has_state_json
        and not has_cuts_subdir
        and (
            direct_handoff is not None
            or (resolved_input / "polish").is_dir()
            or (resolved_input / "multicam_plan.json").is_file()
        )
    )

    if is_direct_cut_dir:
        project_dir = resolved_input.parent.parent if resolved_input.parent.name == "cuts" else resolved_input
        if not is_within_root(project_dir, guard_root):
            project_dir = resolved_input
        cut_dir = resolved_input
        direct_doc = _safe_read_json_dict(direct_handoff, trusted_root=guard_root) if direct_handoff else None
        inferred_cut = (
            str(direct_doc.get("cut_name") or "").strip()
            if isinstance(direct_doc, Mapping)
            else ""
        )
        if not inferred_cut or _CUT_NAME_PATTERN.fullmatch(inferred_cut) is None:
            inferred_cut = (
                resolved_input.name
                if resolved_input.parent.name == "cuts" and _CUT_NAME_PATTERN.fullmatch(resolved_input.name)
                else DEFAULT_CUT
            )
        cut_name = inferred_cut
        available_cuts = tuple(_discover_available_cuts(project_dir, trusted_root=guard_root))
    else:
        project_dir = resolved_input
        available_cuts = tuple(_discover_available_cuts(project_dir, trusted_root=guard_root))
        handoff_cands = find_handoff_candidates(project_dir, trusted_root=guard_root)
        sync_cand = find_multicam_sync_path(project_dir, trusted_root=guard_root)

        if cut is not None:
            cut_name = cut
        else:
            # 确定性解析默认 Cut：state.default_cut -> 有 handoff 的最高优先级 Cut -> multicam_sync 所在 Cut -> default
            preferred_from_state = (
                str(state_doc.get("default_cut") or "").strip()
                if isinstance(state_doc, Mapping)
                else ""
            )
            if (
                preferred_from_state
                and _CUT_NAME_PATTERN.fullmatch(preferred_from_state)
                and (
                    (project_dir / "cuts" / preferred_from_state).is_dir()
                    or any(c == preferred_from_state for c, _ in handoff_cands)
                )
            ):
                cut_name = preferred_from_state
            elif handoff_cands:
                cut_name = handoff_cands[0][0]
            elif sync_cand is not None and sync_cand.parent.parent == project_dir / "cuts":
                cut_name = sync_cand.parent.name
            elif "multicam" in available_cuts and not (project_dir / "cuts" / DEFAULT_CUT).is_dir():
                cut_name = "multicam"
            else:
                cut_name = DEFAULT_CUT

        candidate_cut_dir = project_dir / "cuts" / cut_name
        # 兼容根级独立 handoff.json（无 cuts/default/handoff.json 时指向项目根作为 Cut 目录）
        if (
            cut_name == DEFAULT_CUT
            and direct_handoff is not None
            and find_handoff_in_dir(candidate_cut_dir, trusted_root=guard_root) is None
            and not (candidate_cut_dir / "polish").is_dir()
            and not (candidate_cut_dir / "edl.json").is_file()
        ):
            cut_dir = project_dir
        else:
            cut_dir = candidate_cut_dir

    # 二次校验解析后的 cut_dir 与 polish_dir 均在信任根内
    if not _safe_within(cut_dir, project_dir, guard_root):
        raise PermissionError(f"Cut 目录越出项目可信边界: {cut_dir}")
    polish_dir = cut_dir / "polish"
    polish_dir_safe = _safe_within(polish_dir, project_dir, guard_root)

    handoff_path = find_handoff_in_dir(cut_dir, trusted_root=guard_root)
    handoff_doc = _safe_read_json_dict(handoff_path, trusted_root=guard_root) if handoff_path else None
    handoff_file_sha, handoff_canon_sha = compute_handoff_fingerprints(handoff_path=handoff_path, handoff=handoff_doc)

    edited_blk = handoff_doc.get("edited") if isinstance(handoff_doc, Mapping) and isinstance(handoff_doc.get("edited"), Mapping) else {}
    fp_blk = handoff_doc.get("fingerprints") if isinstance(handoff_doc, Mapping) and isinstance(handoff_doc.get("fingerprints"), Mapping) else {}
    raw_vid_sha = str(edited_blk.get("sha256") or fp_blk.get("edited_video_sha256") or "").strip() or None
    raw_dur = edited_blk.get("duration_ms")
    handoff_duration_ms = (
        int(raw_dur) if isinstance(raw_dur, (int, float)) and not isinstance(raw_dur, bool) and raw_dur > 0 else None
    )

    # 查找 EDL
    edl_path: Path | None = None
    edl_cand = cut_dir / "edl.json"
    if edl_cand.is_file() and _safe_within(edl_cand, project_dir, guard_root):
        edl_path = edl_cand
    elif cut_name == DEFAULT_CUT:
        legacy_sel = project_dir / "selection.json"
        if legacy_sel.is_file() and _safe_within(legacy_sel, project_dir, guard_root):
            edl_path = legacy_sel

    # 查找 multicam_sync 与 multicam_plan
    multicam_sync_path: Path | None = None
    for sc in (cut_dir / "multicam_sync.json", project_dir / "multicam_sync.json"):
        if sc.is_file() and _safe_within(sc, project_dir, guard_root):
            multicam_sync_path = sc
            break
    if multicam_sync_path is None:
        multicam_sync_path = find_multicam_sync_path(project_dir, trusted_root=guard_root)

    multicam_plan_path: Path | None = None
    mc_plan_candidates = [cut_dir / "multicam_plan.json"]
    if polish_dir_safe:
        mc_plan_candidates.append(polish_dir / "multicam_plan.json")
    if project_dir != cut_dir:
        mc_plan_candidates.append(project_dir / "multicam_plan.json")
    for mc_cand in mc_plan_candidates:
        if mc_cand.is_file() and _safe_within(mc_cand, project_dir, guard_root):
            multicam_plan_path = mc_cand
            break

    mc_plan_doc = _safe_read_json_dict(multicam_plan_path, trusted_root=guard_root) if multicam_plan_path else None
    x_mc = handoff_doc.get("x_multicam") if isinstance(handoff_doc, Mapping) and isinstance(handoff_doc.get("x_multicam"), Mapping) else {}
    is_multicam = bool(
        multicam_sync_path is not None
        or multicam_plan_path is not None
        or bool(x_mc)
        or (isinstance(state_doc, Mapping) and bool(state_doc.get("is_multicam")))
    )
    picture_locked = bool(
        (isinstance(handoff_doc, Mapping) and bool(handoff_doc.get("picture_locked", False)))
        or bool(x_mc.get("picture_locked", False))
        or (isinstance(mc_plan_doc, Mapping) and bool(mc_plan_doc.get("picture_locked", False)))
    )

    if is_multicam:
        project_kind: Literal["single_cam", "multicam", "standalone_handoff"] = "multicam"
    elif has_state_json:
        project_kind = "single_cam"
    else:
        project_kind = "standalone_handoff"

    if handoff_path is not None:
        coordinate_domain: Literal["output_timeline", "session_timeline", "source_timeline", "unknown"] = "output_timeline"
    elif multicam_plan_path is not None or multicam_sync_path is not None:
        coordinate_domain = "session_timeline"
    elif (project_dir / "transcript.json").is_file() or edl_path is not None:
        coordinate_domain = "source_timeline"
    else:
        coordinate_domain = "unknown"

    # 查找 broll_plan 并校验新鲜度
    broll_plan_path = find_broll_plan_path(
        cut_dir,
        polish_dir if polish_dir_safe else None,
        trusted_root=guard_root,
    )
    broll_doc = _safe_read_json_dict(broll_plan_path, trusted_root=guard_root) if broll_plan_path else None
    freshness = check_broll_plan_freshness(
        broll_doc,
        handoff_path=handoff_path,
        handoff=handoff_doc,
        handoff_sha256=handoff_file_sha,
    )

    # 查找 Gate 2 / Render / Gate 3 关键文件（严守 trusted_root）
    style_state_path: Path | None = None
    for ss_cand in (
        cut_dir / "polish_style_state.json",
        polish_dir / "polish_style_state.json",
    ):
        if ss_cand.is_file() and _safe_within(ss_cand, project_dir, guard_root):
            style_state_path = ss_cand
            break

    copy_sheet_path = (
        polish_dir / "画面文字编订.md"
        if polish_dir_safe and (polish_dir / "画面文字编订.md").is_file() and _safe_within(polish_dir / "画面文字编订.md", project_dir, guard_root)
        else None
    )
    compiled_spec_path = (
        polish_dir / "polish_spec.compiled.json"
        if polish_dir_safe and (polish_dir / "polish_spec.compiled.json").is_file() and _safe_within(polish_dir / "polish_spec.compiled.json", project_dir, guard_root)
        else None
    )
    polish_manifest_path = (
        polish_dir / "polish_manifest.json"
        if polish_dir_safe and (polish_dir / "polish_manifest.json").is_file() and _safe_within(polish_dir / "polish_manifest.json", project_dir, guard_root)
        else None
    )
    review_board_path = (
        polish_dir / "review" / "index.html"
        if polish_dir_safe and (polish_dir / "review" / "index.html").is_file() and _safe_within(polish_dir / "review" / "index.html", project_dir, guard_root)
        else None
    )

    project_id = str(
        (state_doc.get("id") if isinstance(state_doc, Mapping) else None)
        or (handoff_doc.get("project_id") if isinstance(handoff_doc, Mapping) else None)
        or project_dir.name
    )

    return ResolvedCut(
        project_id=project_id,
        project_dir=project_dir,
        cut_name=cut_name,
        cut_dir=cut_dir,
        polish_dir=polish_dir,
        has_state_json=has_state_json,
        is_multicam=is_multicam,
        project_kind=project_kind,
        coordinate_domain=coordinate_domain,
        available_cuts=available_cuts,
        edl_path=edl_path,
        handoff_path=handoff_path,
        handoff_sha256=handoff_file_sha,
        handoff_canonical_sha256=handoff_canon_sha,
        handoff_video_sha256=raw_vid_sha,
        handoff_duration_ms=handoff_duration_ms,
        multicam_sync_path=multicam_sync_path,
        multicam_plan_path=multicam_plan_path,
        picture_locked=picture_locked,
        broll_plan_path=broll_plan_path,
        broll_stale=bool(freshness["is_stale"]),
        broll_stale_reason=freshness["reason"],
        style_state_path=style_state_path,
        copy_sheet_path=copy_sheet_path,
        compiled_spec_path=compiled_spec_path,
        polish_manifest_path=polish_manifest_path,
        review_board_path=review_board_path,
    )


def summarize_cut_gates(
    project_or_cut_dir: str | Path,
    *,
    cut: str | None = None,
    trusted_root: Path | None = None,
    project_id: str | None = None,
) -> dict[str, Any]:
    """汇总目标 Cut 的五阶段 / 四闸门（Gate 1 / Gate B / Gate 2 / 渲染与机检 / Gate 3）版本状态与下一步建议。"""

    resolved = resolve_cut(project_or_cut_dir, cut=cut, trusted_root=trusted_root)
    eff_project_id = project_id or resolved.project_id
    guard_root = (trusted_root if trusted_root is not None else resolved.project_dir).resolve(strict=False)

    handoff_doc = (
        _safe_read_json_dict(resolved.handoff_path, trusted_root=guard_root)
        if resolved.handoff_path is not None
        else None
    )

    # ---------- Gate 1 · 精剪定稿 ----------
    upstream_qc = handoff_doc.get("qc") if isinstance(handoff_doc, Mapping) and isinstance(handoff_doc.get("qc"), Mapping) else {}
    up_mqc = upstream_qc.get("machine_qc") if isinstance(upstream_qc.get("machine_qc"), Mapping) else {}
    up_sem = upstream_qc.get("semantic_review") if isinstance(upstream_qc.get("semantic_review"), Mapping) else {}
    edl_sha = file_sha256(resolved.edl_path) if resolved.edl_path and resolved.edl_path.is_file() else None
    handoff_edl_sha = (
        str((handoff_doc.get("fingerprints") or {}).get("edl_sha256") or "").strip().lower()
        if isinstance(handoff_doc, Mapping) and isinstance(handoff_doc.get("fingerprints"), Mapping)
        else ""
    )
    gate1_stale = bool(edl_sha and handoff_edl_sha and edl_sha.lower() != handoff_edl_sha)

    if resolved.handoff_path is None or handoff_doc is None:
        gate1_status = "pending"
    elif gate1_stale:
        gate1_status = "stale"
    else:
        gate1_status = "ready"

    gate1_summary: dict[str, Any] = {
        "gate": "gate1",
        "title": "精剪定稿",
        "status": gate1_status,
        "ready": gate1_status == "ready",
        "stale": gate1_stale,
        "coordinate_domain": resolved.coordinate_domain,
        "is_multicam": resolved.is_multicam,
        "picture_locked": resolved.picture_locked,
        "has_state_json": resolved.has_state_json,
        "edl_path": str(resolved.edl_path) if resolved.edl_path else None,
        "edl_sha256": edl_sha,
        "handoff_path": str(resolved.handoff_path) if resolved.handoff_path else None,
        "handoff_sha256": resolved.handoff_sha256,
        "handoff_canonical_sha256": resolved.handoff_canonical_sha256,
        "edited_video_sha256": resolved.handoff_video_sha256,
        "duration_ms": resolved.handoff_duration_ms,
        "multicam_plan_path": str(resolved.multicam_plan_path) if resolved.multicam_plan_path else None,
        "upstream_machine_qc": str(up_mqc.get("status") or "pending"),
        "upstream_semantic_review": str(up_sem.get("status") or "pending"),
    }

    # ---------- Gate B · 可选空镜选片（含 stale 强标识） ----------
    broll_doc = (
        _safe_read_json_dict(resolved.broll_plan_path, trusted_root=guard_root)
        if resolved.broll_plan_path is not None
        else None
    )
    broll_freshness = check_broll_plan_freshness(
        broll_doc,
        handoff_path=resolved.handoff_path,
        handoff=handoff_doc,
        handoff_sha256=resolved.handoff_sha256,
    )
    broll_schema_errors: list[str] = []
    if resolved.broll_plan_path is None:
        gate_b_status = "not_started"
    elif broll_doc is None:
        gate_b_status = "invalid"
        broll_schema_errors = ["broll_plan.json 无法解析为 JSON 对象"]
    else:
        broll_schema_errors = validate_contract(broll_doc, SCHEMA_BROLL_PLAN)
        if broll_schema_errors:
            gate_b_status = "invalid"
        elif broll_freshness["is_stale"]:
            gate_b_status = "stale"
        elif broll_doc.get("status") == "locked" and broll_doc.get("assets_ready") is True:
            gate_b_status = "locked"
        elif broll_doc.get("status") == "locked":
            gate_b_status = "pending_assets"
        else:
            gate_b_status = "pending"

    broll_plan_sha = (
        file_sha256(resolved.broll_plan_path)
        if resolved.broll_plan_path is not None and resolved.broll_plan_path.is_file()
        else None
    )
    contact_sheet_path: Path | None = None
    if resolved.broll_plan_path is not None and isinstance(broll_doc, Mapping):
        cs_rel = str(broll_doc.get("contact_sheet_rel_path") or "broll_contact_sheet.html").strip()
        if cs_rel:
            cs_cand = (resolved.broll_plan_path.parent / cs_rel).resolve(strict=False)
            if cs_cand.is_file() and is_within_root(cs_cand, guard_root):
                contact_sheet_path = cs_cand

    gate_b_summary: dict[str, Any] = {
        "gate": "gate_b",
        "title": "空镜选片",
        "optional": True,
        "status": gate_b_status,
        "exists": resolved.broll_plan_path is not None,
        "stale": bool(broll_freshness["is_stale"]),
        "stale_reason": broll_freshness["reason"],
        "plan_status": str(broll_doc.get("status")) if isinstance(broll_doc, Mapping) and broll_doc.get("status") is not None else None,
        "assets_ready": bool(broll_doc.get("assets_ready") is True) if isinstance(broll_doc, Mapping) else False,
        "slot_count": len(broll_doc.get("slots") or []) if isinstance(broll_doc, Mapping) and isinstance(broll_doc.get("slots"), list) else 0,
        "plan_hash": broll_doc.get("plan_hash") if isinstance(broll_doc, Mapping) else None,
        "broll_plan_sha256": broll_plan_sha,
        "recorded_handoff_sha256": broll_freshness["recorded_handoff_sha256"],
        "current_handoff_sha256": resolved.handoff_sha256,
        "handoff_bound": bool(broll_freshness["handoff_bound"]),
        "broll_plan_path": str(resolved.broll_plan_path) if resolved.broll_plan_path else None,
        "contact_sheet_path": str(contact_sheet_path) if contact_sheet_path else None,
        "schema_errors": broll_schema_errors,
    }

    # ---------- Gate 2 · 文案编订与选曲锁版 ----------
    if resolved.compiled_spec_path is not None:
        from .polish.copy_sheet import verify_copy_confirmation

        copy_check = verify_copy_confirmation(
            resolved.compiled_spec_path,
            resolved.copy_sheet_path,
        )
    else:
        copy_check = {
            "status": "pending",
            "ok": False,
            "reason": "尚未生成或锁版 polish_spec.compiled.json",
            "copy_sheet_sha256": (
                file_sha256(resolved.copy_sheet_path)
                if resolved.copy_sheet_path is not None and resolved.copy_sheet_path.is_file()
                else None
            ),
            "gate2_snapshot": None,
        }

    copy_status = str(copy_check.get("status") or "pending")
    copy_confirmed = bool(copy_check.get("ok", False))
    gate2_snapshot = (
        dict(copy_check["gate2_snapshot"])
        if isinstance(copy_check.get("gate2_snapshot"), Mapping)
        else None
    )

    style_state_doc = (
        _safe_read_json_dict(resolved.style_state_path, trusted_root=guard_root)
        if resolved.style_state_path is not None
        else None
    )
    bgm_required = resolved.style_state_path is not None
    bgm_confirm_sha256: str | None = None
    bgm_config_sha256: str | None = None
    bgm_confirmed = not bgm_required
    bgm_status = "not_configured"
    bgm_confirmed_at: str | None = None
    no_bgm = False

    if bgm_required:
        if style_state_doc is None:
            bgm_status = "stale"
            bgm_confirmed = False
        else:
            raw_bgm_cfg = style_state_doc.get("bgm_config")
            bgm_cfg = raw_bgm_cfg if isinstance(raw_bgm_cfg, Mapping) else {}
            no_bgm = bool(bgm_cfg.get("no_bgm") is True or str(bgm_cfg.get("bgm_mode") or "").lower() == "none")
            bgm_config_sha256, live_assets = compute_bgm_confirm_sha256(bgm_cfg, resolved.cut_dir)
            raw_stored_bgm = str(style_state_doc.get("bgm_confirm_sha256") or "").strip()
            bgm_confirm_sha256 = raw_stored_bgm or None
            bgm_confirmed_at = style_state_doc.get("bgm_confirmed_at")
            has_missing_asset = "__missing__" in live_assets.values()
            if bgm_confirm_sha256 and bgm_confirm_sha256 == bgm_config_sha256 and not has_missing_asset:
                bgm_confirmed = True
                bgm_status = "confirmed"
            elif bgm_confirm_sha256:
                bgm_confirmed = False
                bgm_status = "stale"
            else:
                bgm_confirmed = False
                bgm_status = "pending"

    if copy_status == "stale" or bgm_status == "stale":
        gate2_status = "stale"
    elif copy_confirmed and bgm_confirmed:
        gate2_status = "confirmed"
    else:
        gate2_status = "pending"

    gate2_summary: dict[str, Any] = {
        "gate": "gate2",
        "title": "包装文案与选曲锁版",
        "status": gate2_status,
        "confirmed": gate2_status == "confirmed",
        "copy_status": copy_status,
        "copy_confirmed": copy_confirmed,
        "copy_sheet_exists": resolved.copy_sheet_path is not None,
        "copy_sheet_path": str(resolved.copy_sheet_path) if resolved.copy_sheet_path else None,
        "copy_sheet_sha256": copy_check.get("copy_sheet_sha256"),
        "copy_confirmed_at": copy_check.get("confirmed_at"),
        "copy_reason": copy_check.get("reason"),
        "gate2_snapshot": gate2_snapshot,
        "bgm_required": bgm_required,
        "bgm_status": bgm_status,
        "bgm_confirmed": bgm_confirmed,
        "bgm_confirm_sha256": bgm_confirm_sha256,
        "bgm_config_sha256": bgm_config_sha256,
        "bgm_confirmed_at": bgm_confirmed_at,
        "no_bgm": no_bgm,
        "style_pack": (
            (style_state_doc.get("pack_id") if isinstance(style_state_doc, Mapping) else None)
            or (gate2_snapshot.get("style_pack") if isinstance(gate2_snapshot, Mapping) else None)
        ),
        "scene": style_state_doc.get("scene") if isinstance(style_state_doc, Mapping) else None,
        "brand_id": style_state_doc.get("brand_id") if isinstance(style_state_doc, Mapping) else None,
    }

    # ---------- Stage 4 · 渲染与机检 ----------
    manifest_doc = (
        _safe_read_json_dict(resolved.polish_manifest_path, trusted_root=guard_root)
        if resolved.polish_manifest_path is not None
        else None
    )
    manifest_inputs = manifest_doc.get("inputs") if isinstance(manifest_doc, Mapping) and isinstance(manifest_doc.get("inputs"), Mapping) else {}
    manifest_outputs = manifest_doc.get("outputs") if isinstance(manifest_doc, Mapping) and isinstance(manifest_doc.get("outputs"), Mapping) else {}
    manifest_qc = manifest_doc.get("qc") if isinstance(manifest_doc, Mapping) and isinstance(manifest_doc.get("qc"), Mapping) else {}
    final_video_blk = manifest_outputs.get("final_video") if isinstance(manifest_outputs.get("final_video"), Mapping) else {}
    mqc_blk = manifest_qc.get("machine_qc") if isinstance(manifest_qc.get("machine_qc"), Mapping) else {}
    rb_blk = manifest_outputs.get("review_board") if isinstance(manifest_outputs.get("review_board"), Mapping) else {}

    final_video_rel = str(final_video_blk.get("rel_path") or "").strip() or None
    final_video_sha = str(final_video_blk.get("sha256") or "").strip().lower() or None
    final_video_exists = False
    final_video_path: Path | None = None
    if final_video_rel:
        fv_cand = Path(final_video_rel).expanduser()
        if not fv_cand.is_absolute():
            fv_cand = (resolved.polish_dir / fv_cand).resolve(strict=False)
        else:
            fv_cand = fv_cand.resolve(strict=False)
        if fv_cand.is_file() and is_within_root(fv_cand, guard_root):
            final_video_exists = True
            final_video_path = fv_cand
    disk_final_video_sha: str | None = None
    if final_video_path is not None:
        try:
            disk_final_video_sha = file_sha256(final_video_path).strip().lower()
        except OSError:
            disk_final_video_sha = None

    manifest_handoff_sha = str(manifest_inputs.get("handoff_sha256") or "").strip().lower() or None
    manifest_copy_sha = str(manifest_inputs.get("copy_sheet_sha256") or "").strip().lower() or None
    manifest_broll_sha = str(manifest_inputs.get("broll_plan_sha256") or "").strip().lower() or None

    render_stale_reasons: list[str] = []
    if manifest_doc is not None:
        live_handoff_shas = {
            s.lower()
            for s in (resolved.handoff_sha256, resolved.handoff_canonical_sha256)
            if isinstance(s, str) and s.strip()
        }
        if manifest_handoff_sha and live_handoff_shas and manifest_handoff_sha not in live_handoff_shas:
            render_stale_reasons.append(
                f"上游 handoff 已变更（成片基于 {manifest_handoff_sha[:12]}，当前为 {(resolved.handoff_sha256 or '')[:12]}）"
            )
        live_copy_sha = str(copy_check.get("copy_sheet_sha256") or "").strip().lower()
        if copy_confirmed and manifest_copy_sha and live_copy_sha and manifest_copy_sha != live_copy_sha:
            render_stale_reasons.append(
                f"Gate 2 文案已重锁（成片基于 {manifest_copy_sha[:12]}，当前锁版为 {live_copy_sha[:12]}）"
            )

    render_stale = bool(render_stale_reasons)
    machine_qc_status = str(mqc_blk.get("status") or "pending").strip().lower()
    if manifest_doc is None:
        render_status = "pending"
    elif render_stale:
        render_status = "stale"
    elif machine_qc_status in {"fail", "failed"}:
        render_status = "failed"
    elif machine_qc_status == "warn":
        render_status = "warn"
    elif machine_qc_status in {"pass", "passed"}:
        render_status = "passed"
    else:
        render_status = "rendered"

    rb_rel = str(rb_blk.get("html_rel_path") or "").strip() or None
    rb_file: Path | None = None
    if rb_rel:
        rb_cand = (resolved.polish_dir / rb_rel).resolve(strict=False)
        if rb_cand.is_file() and is_within_root(rb_cand, guard_root):
            rb_file = rb_cand
    if rb_file is None and resolved.review_board_path is not None:
        rb_file = resolved.review_board_path
        rb_rel = "review/index.html"
    rb_url = f"/media/{eff_project_id}/polish/{resolved.cut_name}/{rb_rel}" if (rb_file is not None and rb_rel) else None

    render_summary: dict[str, Any] = {
        "stage": "render",
        "title": "渲染与机检",
        "status": render_status,
        "manifest_exists": manifest_doc is not None,
        "manifest_path": str(resolved.polish_manifest_path) if resolved.polish_manifest_path else None,
        "updated_at": manifest_doc.get("updated_at") if isinstance(manifest_doc, Mapping) else None,
        "stale": render_stale,
        "stale_reason": "；".join(render_stale_reasons) if render_stale_reasons else None,
        "final_video_rel_path": final_video_rel,
        "final_video_exists": final_video_exists,
        "final_video_sha256": final_video_sha,
        "disk_final_video_sha256": disk_final_video_sha,
        "manifest_handoff_sha256": manifest_handoff_sha,
        "manifest_copy_sheet_sha256": manifest_copy_sha,
        "manifest_broll_plan_sha256": manifest_broll_sha,
        "machine_qc_status": machine_qc_status if manifest_doc is not None else "pending",
        "machine_qc_warnings": list(mqc_blk.get("warnings") or []) if isinstance(mqc_blk.get("warnings"), list) else [],
        "review_board_exists": rb_file is not None,
        "review_board_path": str(rb_file) if rb_file else None,
        "review_board_url": rb_url,
    }

    # ---------- Gate 3 · 人工验收及绑定成片 SHA（强制核验磁盘真实 final.mp4 字节 SHA） ----------
    hr_blk = manifest_qc.get("human_review") if isinstance(manifest_qc.get("human_review"), Mapping) else {}
    raw_hr_status = str(hr_blk.get("status") or "pending").strip().lower()
    reviewed_video_sha = str(hr_blk.get("final_video_sha256") or "").strip().lower() or None
    is_dry_run_manifest = bool(final_video_blk.get("dry_run")) and not final_video_sha
    disk_sha_mismatch = bool(
        manifest_doc is not None
        and not is_dry_run_manifest
        and (
            not final_video_sha
            or not final_video_exists
            or not disk_final_video_sha
            or disk_final_video_sha != final_video_sha
        )
    )
    review_sha_mismatch = bool(
        reviewed_video_sha
        and (
            not final_video_sha
            or reviewed_video_sha != final_video_sha
            or (
                not is_dry_run_manifest
                and (not disk_final_video_sha or reviewed_video_sha != disk_final_video_sha)
            )
        )
    )
    approved_unbound = bool(
        raw_hr_status == "approved"
        and (not reviewed_video_sha or not final_video_sha or not disk_final_video_sha)
    )
    sha_bound = bool(
        final_video_sha
        and reviewed_video_sha
        and disk_final_video_sha
        and reviewed_video_sha == final_video_sha == disk_final_video_sha
    )
    sha_mismatch = bool(review_sha_mismatch or disk_sha_mismatch or approved_unbound)

    if manifest_doc is None:
        gate3_status = "not_ready"
    elif render_stale or sha_mismatch:
        gate3_status = "stale"
    elif raw_hr_status == "approved" and sha_bound:
        gate3_status = "approved"
    elif raw_hr_status == "approved":
        gate3_status = "stale"
    elif raw_hr_status == "changes_requested":
        gate3_status = "changes_requested"
    else:
        gate3_status = "pending"

    gate3_summary: dict[str, Any] = {
        "gate": "gate3",
        "title": "人工验收交付",
        "status": gate3_status,
        "human_review_status": raw_hr_status if manifest_doc is not None else "pending",
        "target_final_video_sha256": final_video_sha,
        "disk_final_video_sha256": disk_final_video_sha,
        "reviewed_final_video_sha256": reviewed_video_sha,
        "sha_bound": sha_bound,
        "sha_mismatch": sha_mismatch,
        "disk_sha_mismatch": disk_sha_mismatch,
        "reviewer": hr_blk.get("reviewer"),
        "reviewed_at": hr_blk.get("reviewed_at"),
        "notes": hr_blk.get("notes"),
        "decision_json_rel_path": hr_blk.get("decision_json_rel_path"),
        "review_board_exists": rb_file is not None,
        "review_board_path": str(rb_file) if rb_file else None,
        "review_board_url": rb_url,
    }

    # ---------- 推荐下一步 ----------
    if gate1_status != "ready":
        if gate1_status == "stale":
            next_step = {
                "stage": "gate1_edit",
                "gate": "gate1",
                "action": "reexport_handoff",
                "reason": "当前 EDL 在导出后已修改，请重新导出当前 Cut 的 handoff.json",
                "command_hint": f"pe export {eff_project_id} --cut {resolved.cut_name}",
            }
        else:
            cmd = (
                f"pe multicam render {eff_project_id}"
                if resolved.is_multicam
                else f"pe export {eff_project_id} --cut {resolved.cut_name}"
            )
            next_step = {
                "stage": "gate1_edit",
                "gate": "gate1",
                "action": "export_handoff",
                "reason": "当前 Cut 尚未产出 handoff.json，请先完成精剪导出",
                "command_hint": cmd,
            }
    elif gate_b_status == "stale":
        next_step = {
            "stage": "gate_b_broll",
            "gate": "gate_b",
            "action": "replan_broll",
            "reason": broll_freshness["reason"] or "检测到过期 (stale) 的 broll_plan.json，请重新规划锁片后再渲染",
            "command_hint": f"pe broll plan {eff_project_id} --cut {resolved.cut_name}",
        }
    elif gate2_status != "confirmed":
        if not copy_confirmed:
            next_step = {
                "stage": "gate2_polish_lock",
                "gate": "gate2",
                "action": "confirm_copy_sheet",
                "reason": str(copy_check.get("reason") or "请先审阅并锁版 Gate 2 画面文字编订.md"),
                "command_hint": (
                    f"pe polish copy apply {resolved.polish_dir / 'polish_spec.json'} "
                    f"--sheet {resolved.polish_dir / '画面文字编订.md'} --approval \"已审阅确认\""
                    if resolved.copy_sheet_path is not None
                    else f"pe polish init {resolved.handoff_path}"
                ),
            }
        else:
            next_step = {
                "stage": "gate2_polish_lock",
                "gate": "gate2",
                "action": "confirm_bgm",
                "reason": "Gate 2 文案已锁版，但音乐配置尚未确认或音频素材已变更，请先锁定 BGM",
                "command_hint": f"POST /api/projects/{eff_project_id}/polish/bgm-confirm?cut={resolved.cut_name}",
            }
    elif render_status in {"pending", "stale", "failed"}:
        if render_status == "stale":
            reason = f"当前成片已过期（{render_summary['stale_reason']}），请重新正式渲染"
        elif render_status == "failed":
            reason = "渲染机检未通过，请排查 machine_qc 告警后重新渲染"
        else:
            reason = "Gate 2 已锁版，可执行正式单遍合成渲染与机检"
        next_step = {
            "stage": "render_qc",
            "gate": "render",
            "action": "render_polish",
            "reason": reason,
            "command_hint": f"pe polish render {resolved.handoff_path}",
        }
    elif gate3_status in {"pending", "stale", "changes_requested"}:
        if gate3_status == "stale":
            reason = "成片版本已更新或审批 SHA 失配，请针对最新成片重新完成 Gate 3 人工验收"
        elif gate3_status == "changes_requested":
            reason = "Gate 3 人工验收要求返修，请调整后重渲并复审"
        else:
            reason = "请打开 Gate 3 离线验收看板完成审片，并导入绑定当前成片 SHA 的审批回执"
        manifest_hint = resolved.polish_manifest_path or (resolved.polish_dir / "polish_manifest.json")
        next_step = {
            "stage": "gate3_review",
            "gate": "gate3",
            "action": "review_dashboard",
            "reason": reason,
            "command_hint": f"pe polish review {manifest_hint} --import-decisions <review_decisions.json>",
        }
    else:
        next_step = {
            "stage": "delivered",
            "gate": None,
            "action": "done",
            "reason": "四闸门全部闭环通过，最新成片可正式交付",
            "command_hint": None,
        }

    stages: list[dict[str, Any]] = [
        {
            "id": "gate1_edit",
            "label": "精剪定稿",
            "gate": "gate1",
            "status": gate1_status,
            "version": resolved.handoff_sha256,
        },
        {
            "id": "gate_b_broll",
            "label": "可选选片",
            "gate": "gate_b",
            "optional": True,
            "status": gate_b_status,
            "version": gate_b_summary["broll_plan_sha256"],
            "stale": gate_b_summary["stale"],
        },
        {
            "id": "gate2_polish_lock",
            "label": "包装锁版",
            "gate": "gate2",
            "status": gate2_status,
            "version": gate2_summary["copy_sheet_sha256"],
            "bgm_version": gate2_summary["bgm_confirm_sha256"],
        },
        {
            "id": "render_qc",
            "label": "渲染与机检",
            "gate": None,
            "status": render_status,
            "version": final_video_sha,
            "stale": render_stale,
        },
        {
            "id": "gate3_review",
            "label": "人审交付",
            "gate": "gate3",
            "status": gate3_status,
            "version": reviewed_video_sha or final_video_sha,
            "target_final_video_sha256": final_video_sha,
        },
    ]

    return {
        "ok": True,
        "project_id": eff_project_id,
        "cut": resolved.cut_name,
        "cut_dir": str(resolved.cut_dir),
        "project_kind": resolved.project_kind,
        "is_multicam": resolved.is_multicam,
        "has_state_json": resolved.has_state_json,
        "coordinate_domain": resolved.coordinate_domain,
        "available_cuts": list(resolved.available_cuts),
        "handoff_sha256": resolved.handoff_sha256,
        "handoff_canonical_sha256": resolved.handoff_canonical_sha256,
        "stages": stages,
        "gates": {
            "gate1": gate1_summary,
            "gate_b": gate_b_summary,
            "gate2": gate2_summary,
            "render": render_summary,
            "gate3": gate3_summary,
        },
        "recommended_next_step": next_step,
        "resolved_cut": resolved.to_dict(),
    }


__all__ = [
    "CUT_LOCK_FILENAME",
    "CutLockTimeoutError",
    "DEFAULT_CUT",
    "ResolvedCut",
    "check_broll_plan_freshness",
    "compute_handoff_fingerprints",
    "cut_write_lock",
    "find_broll_plan_path",
    "find_handoff_candidates",
    "find_handoff_in_dir",
    "find_multicam_sync_path",
    "is_within_root",
    "resolve_cut",
    "summarize_cut_gates",
    "validate_cut_name",
]
