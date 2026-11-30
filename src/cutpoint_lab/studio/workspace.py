from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from ..io import read_json, write_json

PIPELINE_STAGES = [
    "imported",
    "probing",
    "extracting_audio",
    "transcribing",
    "ai_suggesting",
    "ready",
    "error",
]

_SLUG_PATTERN = re.compile(r"[^a-z0-9一-鿿]+")
_CUT_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9_-]{1,48}$")
DEFAULT_CUT = "default"


def _slugify(name: str, max_length: int = 24) -> str:
    slug = _SLUG_PATTERN.sub("-", name.lower()).strip("-")
    return slug[:max_length] or "video"


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _cut_name(name: str) -> str:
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


def _find_handoff_candidates(directory: Path, *, trusted_root: Path | None = None) -> list[tuple[str, Path]]:
    """按确定性优先级查找项目内的 handoff.json（支持多机位无 state.json 项目直开，且严守符号链接越界校验）。"""
    root_guard = (trusted_root if trusted_root is not None else directory).resolve(strict=False)
    if not is_within_root(directory, root_guard):
        return []
    proj_root = directory.resolve(strict=False)

    found: list[tuple[str, Path]] = []
    seen_cuts: set[str] = set()
    cuts_dir = directory / "cuts"
    if cuts_dir.is_dir() and is_within_root(cuts_dir, proj_root) and is_within_root(cuts_dir, root_guard):
        cut_dirs = [
            p for p in cuts_dir.iterdir()
            if p.is_dir()
            and _CUT_NAME_PATTERN.fullmatch(p.name)
            and is_within_root(p, proj_root)
            and is_within_root(p, root_guard)
        ]
        cut_dirs.sort(key=lambda p: (0 if p.name == DEFAULT_CUT else (1 if p.name == "multicam" else 2), p.name))
        for cdir in cut_dirs:
            primary = cdir / "handoff.json"
            if primary.is_file() and is_within_root(primary, proj_root) and is_within_root(primary, root_guard):
                found.append((cdir.name, primary))
                seen_cuts.add(cdir.name)
                continue
            prefixed = sorted(
                p for p in cdir.glob("handoff-*.json")
                if p.is_file() and is_within_root(p, proj_root) and is_within_root(p, root_guard)
            )
            if prefixed:
                found.append((cdir.name, prefixed[0]))
                seen_cuts.add(cdir.name)
    root_handoff = directory / "handoff.json"
    if (
        root_handoff.is_file()
        and DEFAULT_CUT not in seen_cuts
        and is_within_root(root_handoff, proj_root)
        and is_within_root(root_handoff, root_guard)
    ):
        found.append((DEFAULT_CUT, root_handoff))
    return found


def _find_multicam_sync_path(directory: Path, *, trusted_root: Path | None = None) -> Path | None:
    """查找项目根或任意 cut 目录下的 multicam_sync.json（严守符号链接越界校验）。"""
    root_guard = (trusted_root if trusted_root is not None else directory).resolve(strict=False)
    if not is_within_root(directory, root_guard):
        return None
    proj_root = directory.resolve(strict=False)

    direct = directory / "multicam_sync.json"
    if direct.is_file() and is_within_root(direct, proj_root) and is_within_root(direct, root_guard):
        return direct
    cuts_dir = directory / "cuts"
    if cuts_dir.is_dir() and is_within_root(cuts_dir, proj_root) and is_within_root(cuts_dir, root_guard):
        for cut_name in ("multicam", DEFAULT_CUT):
            cand = cuts_dir / cut_name / "multicam_sync.json"
            if cand.is_file() and is_within_root(cand, proj_root) and is_within_root(cand, root_guard):
                return cand
        for cdir in sorted(cuts_dir.iterdir(), key=lambda p: p.name):
            if (
                cdir.is_dir()
                and _CUT_NAME_PATTERN.fullmatch(cdir.name)
                and is_within_root(cdir, proj_root)
                and is_within_root(cdir, root_guard)
            ):
                cand = cdir / "multicam_sync.json"
                if cand.is_file() and is_within_root(cand, proj_root) and is_within_root(cand, root_guard):
                    return cand
    return None


def _has_fallback_project_artifacts(directory: Path, *, trusted_root: Path | None = None) -> bool:
    """判断无 state.json 的目录是否为有效的多机位或 handoff 项目（拒绝越界符号链接）。"""
    if not directory.is_dir() or directory.name.startswith((".", "_")):
        return False
    if trusted_root is not None and not is_within_root(directory, trusted_root):
        return False
    return bool(
        _find_handoff_candidates(directory, trusted_root=trusted_root)
        or _find_multicam_sync_path(directory, trusted_root=trusted_root)
    )


def _resolve_video_from_handoff(handoff: dict[str, Any], base_dir: Path) -> Path | None:
    edited = handoff.get("edited") if isinstance(handoff.get("edited"), dict) else {}
    for key in ("video_rel_path", "video_path"):
        raw = edited.get(key)
        if isinstance(raw, str) and raw.strip():
            cand = Path(raw.strip()).expanduser()
            if not cand.is_absolute():
                cand = (base_dir / cand).resolve(strict=False)
            if cand.is_file():
                return cand
    source = handoff.get("source") if isinstance(handoff.get("source"), dict) else {}
    for key in ("original_path", "path"):
        raw = source.get(key)
        if isinstance(raw, str) and raw.strip():
            cand = Path(raw.strip()).expanduser()
            if not cand.is_absolute():
                cand = (base_dir / cand).resolve(strict=False)
            if cand.is_file():
                return cand
    return None


def _resolve_video_from_sync(sync_doc: dict[str, Any], base_dir: Path) -> Path | None:
    for angle in sync_doc.get("angles") or []:
        if not isinstance(angle, dict):
            continue
        for key in ("media_path", "path", "proxy_path", "video_path"):
            raw = angle.get(key)
            if isinstance(raw, str) and raw.strip():
                cand = Path(raw.strip()).expanduser()
                if not cand.is_absolute():
                    cand = (base_dir / cand).resolve(strict=False)
                if cand.is_file():
                    return cand
        for seg in angle.get("segments") or []:
            if isinstance(seg, dict):
                raw = seg.get("path") or seg.get("media_path")
                if isinstance(raw, str) and raw.strip():
                    cand = Path(raw.strip()).expanduser()
                    if not cand.is_absolute():
                        cand = (base_dir / cand).resolve(strict=False)
                    if cand.is_file():
                        return cand
    return None


def _synthesize_fallback_state(directory: Path, *, trusted_root: Path | None = None) -> dict[str, Any]:
    """当项目目录缺失 state.json 时，从 handoff.json / multicam_sync.json 只读合成兼容项目状态。"""
    handoff_cands = _find_handoff_candidates(directory, trusted_root=trusted_root)
    sync_path = _find_multicam_sync_path(directory, trusted_root=trusted_root)
    if not handoff_cands and sync_path is None:
        return {}

    primary_cut = DEFAULT_CUT
    handoff_doc: dict[str, Any] = {}
    handoff_path: Path | None = None
    for cut_name, hpath in handoff_cands:
        loaded = _safe_read_json_dict(hpath, trusted_root=trusted_root or directory)
        if loaded is not None:
            primary_cut = cut_name
            handoff_doc = loaded
            handoff_path = hpath
            break

    sync_doc = _safe_read_json_dict(sync_path, trusted_root=trusted_root or directory) if sync_path is not None else None
    is_multicam = bool(sync_doc is not None or isinstance(handoff_doc.get("x_multicam"), dict))

    if handoff_path is None and sync_path is not None and sync_path.parent.parent == directory / "cuts":
        primary_cut = sync_path.parent.name

    theme = handoff_doc.get("theme") if isinstance(handoff_doc.get("theme"), dict) else {}
    name = str(
        theme.get("title")
        or handoff_doc.get("project_id")
        or (sync_doc.get("project_id") if isinstance(sync_doc, dict) else None)
        or directory.name
    )

    edited = handoff_doc.get("edited") if isinstance(handoff_doc.get("edited"), dict) else {}
    source_meta = handoff_doc.get("source") if isinstance(handoff_doc.get("source"), dict) else {}
    duration_ms = 0
    for cand_dur in (
        edited.get("duration_ms"),
        source_meta.get("duration_ms"),
        sync_doc.get("timeline_duration_ms") if isinstance(sync_doc, dict) else None,
        sync_doc.get("duration_ms") if isinstance(sync_doc, dict) else None,
    ):
        if isinstance(cand_dur, (int, float)) and not isinstance(cand_dur, bool) and cand_dur > 0:
            duration_ms = int(cand_dur)
            break
    if duration_ms <= 0 and isinstance(sync_doc, dict):
        angle_durs = [
            int(a.get("duration_ms", 0))
            for a in (sync_doc.get("angles") or [])
            if isinstance(a, dict) and isinstance(a.get("duration_ms"), (int, float))
        ]
        if angle_durs:
            duration_ms = max(angle_durs)

    resolved_video: Path | None = None
    if handoff_path is not None:
        resolved_video = _resolve_video_from_handoff(handoff_doc, handoff_path.parent)
    if resolved_video is None and sync_doc is not None and sync_path is not None:
        resolved_video = _resolve_video_from_sync(sync_doc, sync_path.parent)

    source_block: dict[str, Any] = {}
    if resolved_video is not None:
        source_block = {
            "path": str(resolved_video),
            "filename": resolved_video.name,
            "imported_via": "multicam" if is_multicam else "handoff",
        }

    created_at = str(
        handoff_doc.get("created_at")
        or (sync_doc.get("created_at") if isinstance(sync_doc, dict) else None)
        or time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(directory.stat().st_mtime))
    )

    export_block: dict[str, Any] = {"status": "idle"}
    exports_by_cut: dict[str, Any] = {}
    if resolved_video is not None and handoff_path is not None:
        export_block = {
            "status": "done",
            "cut": primary_cut,
            "video": str(resolved_video),
            "video_name": resolved_video.name,
            "duration_ms": duration_ms,
        }
        exports_by_cut[primary_cut] = dict(export_block)

    return {
        "id": directory.name,
        "name": name,
        "created_at": created_at,
        "stage": "ready",
        "stage_message": "多机位项目就绪（无 state.json 回退加载）" if is_multicam else "已从 handoff.json 载入",
        "error": None,
        "duration_ms": duration_ms,
        "source": source_block,
        "default_cut": primary_cut,
        "is_multicam": is_multicam,
        "synthesized_from_artifacts": True,
        "ai": {},
        "export": export_block,
        "exports_by_cut": exports_by_cut,
    }


def _order_from_groups(groups: Any) -> list[str]:
    order: list[str] = []
    if not isinstance(groups, list):
        return order
    for group in groups:
        if not isinstance(group, dict):
            continue
        segment_ids = group.get("segment_ids")
        if not isinstance(segment_ids, list):
            continue
        order.extend(str(segment_id) for segment_id in segment_ids)
    return order


def _normalize_edl(data: dict[str, Any]) -> dict[str, Any]:
    """把已退役的 groups 语义一次性归并为 EDL.order。"""
    result = dict(data)
    groups = result.pop("groups", None)
    if ("order" not in result or result.get("order") is None) and groups is not None:
        result["order"] = _order_from_groups(groups)
    order = result.get("order")
    if order is not None:
        if not isinstance(order, list):
            raise ValueError("EDL 的 order 必须是数组")
        result["order"] = [str(segment_id) for segment_id in order]
    return result


class Project:
    """单个剪辑项目：workspace/<id>/ 下的文件与 state.json。"""

    def __init__(self, directory: Path, *, workspace_root: Path | None = None):
        self.dir = directory
        self.workspace_root = workspace_root.resolve(strict=False) if workspace_root is not None else None
        self._lock = threading.RLock()

    def _trusted_root(self) -> Path:
        return self.workspace_root if self.workspace_root is not None else self.dir.resolve(strict=False)

    # --- 固定路径 ---
    @property
    def id(self) -> str:
        return self.dir.name

    @property
    def state_path(self) -> Path:
        return self.dir / "state.json"

    @property
    def transcript_path(self) -> Path:
        return self.dir / "transcript.json"

    @property
    def vad_path(self) -> Path:
        return self.dir / "vad.json"

    @property
    def analysis_wav_path(self) -> Path:
        return self.dir / "analysis_16k.wav"

    @property
    def asr_dir(self) -> Path:
        return self.dir / "asr"

    @property
    def ai_dir(self) -> Path:
        return self.dir / "ai"

    @property
    def exports_dir(self) -> Path:
        return self.dir / "exports"

    @property
    def cuts_dir(self) -> Path:
        return self.dir / "cuts"

    @property
    def uploads_dir(self) -> Path:
        return self.dir / "uploads"

    @property
    def content_map_path(self) -> Path:
        return self.dir / "content_map.json"

    @property
    def quote_candidates_path(self) -> Path:
        return self.dir / "quote_candidates.json"

    # --- 状态读写 ---
    def read_state(self) -> dict[str, Any]:
        with self._lock:
            root = self._trusted_root()
            if not is_within_root(self.dir, root):
                return {}
            if not self.state_path.exists() or not is_within_root(self.state_path, root):
                return _synthesize_fallback_state(self.dir, trusted_root=root)
            return read_json(self.state_path)

    def find_fallback_handoff(self, cut: str | None = None) -> tuple[str, Path] | None:
        """按指定 cut（或默认优先级）查找可用的 handoff.json（严守符号链接越界校验）。"""
        candidates = _find_handoff_candidates(self.dir, trusted_root=self._trusted_root())
        if not candidates:
            return None
        if cut:
            for cname, hpath in candidates:
                if cname == cut:
                    return cname, hpath
        return candidates[0]

    def has_multicam_artifacts(self) -> bool:
        root = self._trusted_root()
        if _find_multicam_sync_path(self.dir, trusted_root=root) is not None:
            return True
        found = self.find_fallback_handoff()
        if found is not None:
            doc = _safe_read_json_dict(found[1], trusted_root=root)
            if isinstance(doc, dict) and isinstance(doc.get("x_multicam"), dict):
                return True
        return False

    def update_state(self, **patch: Any) -> dict[str, Any]:
        with self._lock:
            state = self.read_state()
            state.update(patch)
            state["updated_at"] = _now_iso()
            write_json(self.state_path, state)
            return state

    def set_stage(self, stage: str, message: str = "", *, error: str | None = None) -> dict[str, Any]:
        if stage not in PIPELINE_STAGES:
            raise ValueError(f"unknown stage: {stage}")
        return self.update_state(stage=stage, stage_message=message, error=error)

    @property
    def source_path(self) -> Path | None:
        source = self.read_state().get("source") or {}
        raw = source.get("path")
        return Path(raw) if raw else None

    def transcript_ready(self) -> bool:
        root = self._trusted_root()
        if self.transcript_path.is_file() and is_within_root(self.transcript_path, root):
            return True
        found = self.find_fallback_handoff()
        if found is not None:
            doc = _safe_read_json_dict(found[1], trusted_root=root)
            if isinstance(doc, dict) and isinstance(doc.get("segments"), list) and len(doc["segments"]) > 0:
                return True
        return False

    # --- V2 项目级规划产物 ---
    def read_content_map(self) -> dict[str, Any]:
        with self._lock:
            if not self.content_map_path.is_file():
                return {}
            payload = read_json(self.content_map_path)
            if not isinstance(payload, dict):
                raise ValueError("content_map.json 必须是 JSON 对象")
            return payload

    def write_content_map(self, payload: dict[str, Any]) -> Path:
        if not isinstance(payload, dict):
            raise ValueError("content_map 必须是 JSON 对象")
        with self._lock:
            write_json(self.content_map_path, payload)
            return self.content_map_path

    def read_quote_candidates(self) -> dict[str, Any]:
        with self._lock:
            if not self.quote_candidates_path.is_file():
                return {}
            payload = read_json(self.quote_candidates_path)
            if not isinstance(payload, dict):
                raise ValueError("quote_candidates.json 必须是 JSON 对象")
            return payload

    def write_quote_candidates(self, payload: dict[str, Any]) -> Path:
        if not isinstance(payload, dict):
            raise ValueError("quote_candidates 必须是 JSON 对象")
        with self._lock:
            write_json(self.quote_candidates_path, payload)
            return self.quote_candidates_path

    # --- Cut / EDL ---
    def cut_dir(self, name: str = DEFAULT_CUT) -> Path:
        return self.cuts_dir / _cut_name(name)

    def cut_exports_dir(self, name: str = DEFAULT_CUT) -> Path:
        return self.cut_dir(name) / "exports"

    def cut_clip_plan_path(self, name: str = DEFAULT_CUT) -> Path:
        return self.cut_dir(name) / "clip_plan.json"

    def cut_edl_path(self, name: str = DEFAULT_CUT) -> Path:
        return self.cut_dir(name) / "edl.json"

    def cut_compose_report_path(self, name: str) -> Path:
        return self.cut_dir(name) / "compose_report.json"

    def _legacy_selection_path(self) -> Path:
        return self.dir / "selection.json"

    def _edl_path(self, name: str) -> Path:
        return self.cut_edl_path(name)

    def read_edl(self, name: str = DEFAULT_CUT) -> dict[str, Any]:
        """读取某个 Cut；default 在迁移前兼容根目录 selection.json。"""
        name = _cut_name(name)
        with self._lock:
            path = self._edl_path(name)
            if path.is_file():
                data = read_json(path)
            elif name == DEFAULT_CUT and self._legacy_selection_path().is_file():
                data = read_json(self._legacy_selection_path())
            elif name == DEFAULT_CUT:
                return {}
            elif self.cut_dir(name).is_dir() and any(
                (self.cut_dir(name) / fname).is_file()
                for fname in ("handoff.json", "multicam_sync.json", "multicam_plan.json")
            ):
                return {}
            else:
                raise ValueError(f"Cut 不存在：{name}")
            if not isinstance(data, dict):
                raise ValueError("EDL 必须是 JSON 对象")
            return _normalize_edl(data)

    def write_edl(self, name: str, data: dict[str, Any]) -> Path:
        """写入 EDL，并在 default 首次写入时迁移旧 selection.json。"""
        name = _cut_name(name)
        if not isinstance(data, dict):
            raise ValueError("EDL 必须是 JSON 对象")
        with self._lock:
            edl_path = self._edl_path(name)
            legacy = self._legacy_selection_path()
            if name == DEFAULT_CUT and not edl_path.exists() and legacy.is_file():
                stamp = time.strftime("%Y%m%d-%H%M%S")
                backup = self.dir / f"selection.json.bak-{stamp}"
                suffix = 1
                while backup.exists():
                    backup = self.dir / f"selection.json.bak-{stamp}-{suffix}"
                    suffix += 1
                os.replace(legacy, backup)
            payload = _normalize_edl(data)
            edl_path.parent.mkdir(parents=True, exist_ok=True)
            self.cut_exports_dir(name).mkdir(parents=True, exist_ok=True)
            write_json(edl_path, payload)
            return edl_path

    def create_cut(self, name: str, label: str | None, edl: dict[str, Any]) -> dict[str, Any]:
        name = _cut_name(name)
        if name == DEFAULT_CUT:
            raise ValueError("default 是保留的 Cut 名称")
        with self._lock:
            if self.cut_dir(name).exists():
                raise ValueError(f"Cut 已存在：{name}")
            payload = dict(edl)
            if label is not None:
                payload["label"] = str(label)
            self.write_edl(name, payload)
            return self._cut_summary(name)

    def delete_cut(self, name: str) -> None:
        name = _cut_name(name)
        if name == DEFAULT_CUT:
            raise ValueError("default Cut 不可删除")
        with self._lock:
            directory = self.cut_dir(name)
            if not directory.is_dir():
                raise ValueError(f"Cut 不存在：{name}")
            shutil.rmtree(directory)

    def list_cuts(self) -> list[dict[str, Any]]:
        with self._lock:
            names = {DEFAULT_CUT}
            if self.cuts_dir.is_dir():
                names.update(
                    path.name
                    for path in self.cuts_dir.iterdir()
                    if path.is_dir() and _CUT_NAME_PATTERN.fullmatch(path.name)
                )
            return [self._cut_summary(name) for name in sorted(names, key=lambda value: (value != DEFAULT_CUT, value))]

    def _cut_summary(self, name: str) -> dict[str, Any]:
        edl_path = self._edl_path(name)
        legacy = self._legacy_selection_path() if name == DEFAULT_CUT else None
        handoff_path = self.cut_dir(name) / "handoff.json"
        source = edl_path if edl_path.is_file() else (legacy if (legacy and legacy.is_file()) else (handoff_path if handoff_path.is_file() else None))
        edl = self.read_edl(name)
        exports = self.cut_exports_dir(name)
        if name == DEFAULT_CUT and not exports.is_dir():
            exports = self.exports_dir
        has_export = (
            (exports.is_dir() and any(path.is_file() for path in exports.iterdir()))
            or handoff_path.is_file()
            or (self.cut_dir(name) / "edited.mp4").is_file()
        )
        return {
            "name": name,
            "label": edl.get("label") if isinstance(edl, dict) else None,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(source.stat().st_mtime)) if source and source.exists() else None,
            "has_export": has_export,
        }


class Workspace:
    """项目工作区：负责创建、列出、查找项目。"""

    def __init__(self, root: str | Path):
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self._projects: dict[str, Project] = {}
        self._lock = threading.Lock()

    def create_project(self, name: str, *, source_path: Path, imported_via: str) -> Project:
        project_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{_slugify(name)}-{uuid.uuid4().hex[:4]}"
        directory = self.root / project_id
        directory.mkdir(parents=True, exist_ok=False)
        project = Project(directory, workspace_root=self.root)
        for sub in (project.asr_dir, project.ai_dir, project.cut_exports_dir()):
            sub.mkdir(parents=True, exist_ok=True)
        project.update_state(
            id=project_id,
            name=name,
            created_at=_now_iso(),
            stage="imported",
            stage_message="已导入，等待处理",
            error=None,
            source={
                "path": str(source_path),
                "filename": source_path.name,
                "imported_via": imported_via,
            },
            ai={},
            export={"status": "idle"},
        )
        with self._lock:
            self._projects[project_id] = project
        return project

    def get(self, project_id: str, *, allow_fallback: bool = False) -> Project | None:
        if (
            not isinstance(project_id, str)
            or not project_id
            or project_id in {".", ".."}
            or "/" in project_id
            or "\\" in project_id
            or "\x00" in project_id
            or ".." in project_id
        ):
            return None
        directory = self.root / project_id
        if not is_within_root(directory, self.root) or directory.resolve(strict=False) == self.root:
            return None
        with self._lock:
            cached = self._projects.get(project_id)
        if cached:
            if not is_within_root(cached.dir, self.root):
                return None
            if not allow_fallback and not (cached.state_path.is_file() and is_within_root(cached.state_path, self.root)):
                return None
            return cached
        if not directory.is_dir():
            return None
        state_file = directory / "state.json"
        has_state = state_file.is_file() and is_within_root(state_file, self.root)
        if not has_state and not (allow_fallback and _has_fallback_project_artifacts(directory, trusted_root=self.root)):
            return None
        project = Project(directory, workspace_root=self.root)
        with self._lock:
            self._projects.setdefault(project_id, project)
            return self._projects[project_id]

    def list_projects(self, *, include_fallback: bool = False) -> list[dict[str, Any]]:
        summaries: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for entry in sorted(self.root.iterdir(), key=lambda p: p.name, reverse=True):
            if not entry.is_dir() or entry.name.startswith((".", "_")):
                continue
            if not is_within_root(entry, self.root) or entry.resolve(strict=False) == self.root:
                continue
            state_file = entry / "state.json"
            if state_file.is_file() and is_within_root(state_file, self.root):
                try:
                    state = json.loads(state_file.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if not isinstance(state, dict):
                    continue
                pid = str(state.get("id") or entry.name)
                if pid in seen_ids:
                    continue
                seen_ids.add(pid)
                transcript_file = entry / "transcript.json"
                summaries.append(
                    {
                        "id": pid,
                        "name": state.get("name"),
                        "stage": state.get("stage"),
                        "stage_message": state.get("stage_message"),
                        "error": state.get("error"),
                        "created_at": state.get("created_at"),
                        "source": state.get("source"),
                        "duration_ms": state.get("duration_ms"),
                        "transcript_ready": transcript_file.is_file() and is_within_root(transcript_file, self.root),
                    }
                )
            elif include_fallback and _has_fallback_project_artifacts(entry, trusted_root=self.root):
                proj = Project(entry, workspace_root=self.root)
                state = proj.read_state()
                if not state:
                    continue
                pid = str(state.get("id") or entry.name)
                if pid in seen_ids:
                    continue
                seen_ids.add(pid)
                summaries.append(
                    {
                        "id": pid,
                        "name": state.get("name"),
                        "stage": state.get("stage"),
                        "stage_message": state.get("stage_message"),
                        "error": state.get("error"),
                        "created_at": state.get("created_at"),
                        "source": state.get("source"),
                        "duration_ms": state.get("duration_ms"),
                        "default_cut": state.get("default_cut"),
                        "is_multicam": bool(state.get("is_multicam")),
                        "transcript_ready": proj.transcript_ready(),
                    }
                )
        return summaries
