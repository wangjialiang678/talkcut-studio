from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request


DEFAULT_HTTP_TIMEOUT_S = 8.0
PIXABAY_CACHE_TTL_S = 86_400  # >= 24h 合规硬要求
PEXELS_LOW_QUOTA_THRESHOLD = 15


@dataclass
class HttpResponse:
    """统一 HTTP 响应封装（纯 stdlib urllib，便于测试 mock）。"""

    status: int
    headers: dict[str, str]
    body: bytes

    def header(self, name: str, default: str | None = None) -> str | None:
        target = name.lower()
        for k, v in self.headers.items():
            if k.lower() == target:
                return v
        return default

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8", errors="replace"))


HttpTransport = Callable[[str, dict[str, str], float], HttpResponse]


def default_urllib_transport(
    url: str,
    headers: dict[str, str],
    timeout_s: float = DEFAULT_HTTP_TIMEOUT_S,
) -> HttpResponse:
    """纯 stdlib urllib.request HTTP 传输层，零外部重依赖。"""

    req_headers = {"User-Agent": "TalkCut-BrollEngine/1.0", **headers}
    req = urllib.request.Request(url, headers=req_headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            hdrs = {k: v for k, v in resp.headers.items()}
            return HttpResponse(status=int(resp.status), headers=hdrs, body=resp.read())
    except urllib.error.HTTPError as exc:
        hdrs = {k: v for k, v in exc.headers.items()} if exc.headers else {}
        body = exc.read() if exc.fp else b""
        return HttpResponse(status=int(exc.code), headers=hdrs, body=body)


class StockStateStore:
    """SQLite API 缓存（Pixabay 24h 合规）与限流熔断状态持久化。"""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path).expanduser().resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(
                """
                PRAGMA journal_mode = WAL;
                CREATE TABLE IF NOT EXISTS api_cache (
                    cache_key   TEXT PRIMARY KEY,
                    provider    TEXT NOT NULL,
                    payload     TEXT NOT NULL,
                    fetched_at  INTEGER NOT NULL,
                    ttl_seconds INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rate_limit_state (
                    provider        TEXT PRIMARY KEY,
                    remaining       INTEGER,
                    reset_epoch     INTEGER,
                    circuit_until   INTEGER DEFAULT 0
                );
                """
            )

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=20.0)
        conn.row_factory = sqlite3.Row
        return conn

    def get_cache(self, cache_key: str, *, now_epoch: int | None = None) -> Any | None:
        now = int(time.time()) if now_epoch is None else int(now_epoch)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT payload, fetched_at, ttl_seconds FROM api_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
        if row is None:
            return None
        if int(row["fetched_at"]) + int(row["ttl_seconds"]) < now:
            return None
        try:
            return json.loads(row["payload"])
        except json.JSONDecodeError:
            return None

    def set_cache(
        self,
        cache_key: str,
        *,
        provider: str,
        payload: Any,
        ttl_seconds: int = PIXABAY_CACHE_TTL_S,
        now_epoch: int | None = None,
    ) -> None:
        now = int(time.time()) if now_epoch is None else int(now_epoch)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO api_cache (cache_key, provider, payload, fetched_at, ttl_seconds)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    provider = excluded.provider,
                    payload = excluded.payload,
                    fetched_at = excluded.fetched_at,
                    ttl_seconds = excluded.ttl_seconds
                """,
                (cache_key, provider, json.dumps(payload, ensure_ascii=False), now, int(ttl_seconds)),
            )

    def get_rate_limit(self, provider: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT provider, remaining, reset_epoch, circuit_until FROM rate_limit_state WHERE provider = ?",
                (provider,),
            ).fetchone()
        return dict(row) if row is not None else None

    def update_rate_limit(
        self,
        provider: str,
        *,
        remaining: int | None = None,
        reset_epoch: int | None = None,
        circuit_until: int | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO rate_limit_state (provider, remaining, reset_epoch, circuit_until)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(provider) DO UPDATE SET
                    remaining = COALESCE(excluded.remaining, rate_limit_state.remaining),
                    reset_epoch = COALESCE(excluded.reset_epoch, rate_limit_state.reset_epoch),
                    circuit_until = COALESCE(excluded.circuit_until, rate_limit_state.circuit_until)
                """,
                (provider, remaining, reset_epoch, circuit_until if circuit_until is not None else 0),
            )


@dataclass
class StockCandidate:
    """统一在线素材候选数据结构（合规：缩略图仅存本地路径，禁止外链盗链）。"""

    candidate_id: str
    provider: str
    media_type: str  # "video" | "image"
    remote_id: str
    remote_url: str
    download_url: str
    width: int
    height: int
    duration_ms: int
    fps: float | None = None
    preview_thumb_rel_path: str | None = None
    preview_frame_paths: list[str] = field(default_factory=list)
    download_location: str | None = None  # Unsplash 锁定下载回调专用
    motion: dict[str, Any] = field(default_factory=lambda: {"type": "none"})
    score: float = 70.0
    vlm_verified: bool = False
    vlm_scores: dict[str, Any] = field(default_factory=dict)
    license: dict[str, Any] = field(default_factory=dict)
    query_used: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _download_thumb_local(
    url: str | None,
    *,
    cache_dir: Path,
    prefix: str,
    transport: HttpTransport,
    timeout_s: float = DEFAULT_HTTP_TIMEOUT_S,
) -> str | None:
    """将在线缩略图下载至本地 cache/stock_thumbs/，杜绝 Contact Sheet 盗链。"""

    if not url:
        return None
    cache_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
    dest = cache_dir / f"{prefix}_{digest}.jpg"
    if dest.is_file() and dest.stat().st_size > 0:
        return str(dest)
    try:
        resp = transport(url, {}, timeout_s)
        if resp.status == 200 and resp.body:
            dest.write_bytes(resp.body)
            return str(dest)
    except Exception:
        return None
    return None


def _is_acceptable_video_resolution(width: int, height: int) -> bool:
    """显式排除 4K（>=3840 长边或 >=2160 短边）与 <720p（短边 <720）。"""

    if width <= 0 or height <= 0:
        return False
    short_side = min(width, height)
    long_side = max(width, height)
    if long_side >= 3840 or short_side >= 2160:
        return False
    if short_side < 720:
        return False
    return True


def _resolution_1080p_distance(width: int, height: int) -> int:
    short_side = min(width, height)
    long_side = max(width, height)
    return abs(short_side - 1080) * 2 + abs(long_side - 1920)


# ============ 基类与四大免版权 Provider 实现 ============


class BaseStockProvider:
    provider_name: str = "base"

    def __init__(
        self,
        *,
        api_key: str | None,
        thumb_cache_dir: str | Path,
        state_store: StockStateStore | None = None,
        transport: HttpTransport | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        now_fn: Callable[[], int] | None = None,
        timeout_s: float = DEFAULT_HTTP_TIMEOUT_S,
    ) -> None:
        self.api_key = (api_key or "").strip()
        self.thumb_cache_dir = Path(thumb_cache_dir).expanduser().resolve()
        self.thumb_cache_dir.mkdir(parents=True, exist_ok=True)
        self.state_store = state_store
        self.transport = transport or default_urllib_transport
        self.sleep_fn = sleep_fn or time.sleep
        self.now_fn = now_fn or (lambda: int(time.time()))
        self.timeout_s = timeout_s

    def is_configured(self) -> bool:
        return bool(self.api_key)

    def is_circuit_open(self) -> bool:
        if self.state_store is None:
            return False
        st = self.state_store.get_rate_limit(self.provider_name)
        if st is None:
            return False
        return int(st.get("circuit_until") or 0) > self.now_fn()

    def search(
        self,
        query: str,
        *,
        orientation: str = "portrait",
        min_duration_s: float = 2.0,
        limit: int = 6,
    ) -> list[StockCandidate]:
        raise NotImplementedError


class PexelsProvider(BaseStockProvider):
    """P0 主力视频源：原生 orientation、严选 1080p（排 4K 与 <720p）、X-Ratelimit 追踪与 429 退避。"""

    provider_name = "pexels"
    base_url = "https://api.pexels.com/videos/search"

    def is_low_quota(self) -> bool:
        if self.state_store is None:
            return False
        st = self.state_store.get_rate_limit(self.provider_name)
        if st is None:
            return False
        rem = st.get("remaining")
        reset_ep = int(st.get("reset_epoch") or 0)
        now = self.now_fn()
        if reset_ep and now >= reset_ep:
            return False
        return rem is not None and int(rem) < PEXELS_LOW_QUOTA_THRESHOLD

    @staticmethod
    def select_video_file(video_files: Sequence[Mapping[str, Any]], orientation: str) -> Mapping[str, Any] | None:
        valid: list[Mapping[str, Any]] = []
        for vf in video_files:
            if not isinstance(vf, Mapping):
                continue
            ftype = str(vf.get("file_type") or "").lower()
            link = str(vf.get("link") or "")
            if not link or (ftype and "mp4" not in ftype):
                continue
            w = int(vf.get("width") or 0)
            h = int(vf.get("height") or 0)
            if not _is_acceptable_video_resolution(w, h):
                continue
            if orientation == "portrait" and h < w:
                continue
            if orientation == "landscape" and w < h:
                continue
            valid.append(vf)
        if not valid:
            return None
        valid.sort(key=lambda vf: _resolution_1080p_distance(int(vf.get("width") or 0), int(vf.get("height") or 0)))
        return valid[0]

    def search(
        self,
        query: str,
        *,
        orientation: str = "portrait",
        min_duration_s: float = 2.0,
        limit: int = 6,
    ) -> list[StockCandidate]:
        if not self.is_configured() or self.is_circuit_open() or self.is_low_quota():
            return []

        orient_param = orientation if orientation in {"portrait", "landscape", "square"} else "portrait"
        params = urllib.parse.urlencode(
            {
                "query": query,
                "orientation": orient_param,
                "per_page": str(max(limit * 2, 10)),
            }
        )
        url = f"{self.base_url}?{params}"
        headers = {"Authorization": self.api_key}

        resp: HttpResponse | None = None
        for attempt, backoff_s in enumerate((0.0, 2.0, 4.0)):
            if backoff_s > 0:
                self.sleep_fn(backoff_s)
            resp = self.transport(url, headers, self.timeout_s)
            rem_raw = resp.header("X-Ratelimit-Remaining")
            reset_raw = resp.header("X-Ratelimit-Reset")
            rem_val = int(rem_raw) if rem_raw and rem_raw.isdigit() else None
            reset_val = int(reset_raw) if reset_raw and reset_raw.isdigit() else None
            if self.state_store is not None and (rem_val is not None or reset_val is not None):
                self.state_store.update_rate_limit(
                    self.provider_name,
                    remaining=rem_val,
                    reset_epoch=reset_val,
                )
            if resp.status == 429:
                if attempt == 2 and self.state_store is not None:
                    self.state_store.update_rate_limit(
                        self.provider_name,
                        remaining=0,
                        reset_epoch=reset_val or (self.now_fn() + 300),
                        circuit_until=reset_val or (self.now_fn() + 300),
                    )
                continue
            break

        if resp is None or resp.status != 200:
            return []

        data = resp.json()
        videos = data.get("videos") if isinstance(data, Mapping) else []
        results: list[StockCandidate] = []
        for item in videos or []:
            if not isinstance(item, Mapping):
                continue
            dur_s = float(item.get("duration") or 0)
            if dur_s < min_duration_s * 0.85:
                continue
            chosen = self.select_video_file(item.get("video_files") or [], orient_param)
            if chosen is None:
                continue

            vid_id = str(item.get("id") or "")
            pics = [
                str(p.get("picture"))
                for p in (item.get("video_pictures") or [])
                if isinstance(p, Mapping) and p.get("picture")
            ]
            # 抽首/中/尾 3 帧并下载到本地缓存（零盗链）
            picked_urls: list[str] = []
            if pics:
                picked_urls = [pics[0], pics[len(pics) // 2], pics[-1]]
            elif item.get("image"):
                picked_urls = [str(item["image"])]

            local_frames: list[str] = []
            for fidx, purl in enumerate(picked_urls):
                lp = _download_thumb_local(
                    purl,
                    cache_dir=self.thumb_cache_dir,
                    prefix=f"pexels_{vid_id}_{fidx}",
                    transport=self.transport,
                    timeout_s=self.timeout_s,
                )
                if lp:
                    local_frames.append(lp)

            user_info = item.get("user") if isinstance(item.get("user"), Mapping) else {}
            results.append(
                StockCandidate(
                    candidate_id=f"cand_pexels_{vid_id}",
                    provider="pexels",
                    media_type="video",
                    remote_id=vid_id,
                    remote_url=str(item.get("url") or f"https://www.pexels.com/video/{vid_id}/"),
                    download_url=str(chosen["link"]),
                    width=int(chosen.get("width") or 0),
                    height=int(chosen.get("height") or 0),
                    duration_ms=int(round(dur_s * 1000)),
                    fps=float(chosen["fps"]) if chosen.get("fps") else 30.0,
                    preview_thumb_rel_path=local_frames[0] if local_frames else None,
                    preview_frame_paths=local_frames,
                    score=80.0,
                    license={
                        "name": "Pexels License",
                        "attribution_required": False,
                        "author": user_info.get("name"),
                        "author_url": user_info.get("url"),
                        "source_url": str(item.get("url") or ""),
                    },
                    query_used=query,
                )
            )
            if len(results) >= limit:
                break
        return results


class PixabayProvider(BaseStockProvider):
    """P1 主力备用源：客户端强制筛竖屏 + 24h 本地 SQLite api_cache + 本地化缩略图禁盗链。"""

    provider_name = "pixabay"
    base_url = "https://pixabay.com/api/videos/"

    @staticmethod
    def _select_pixabay_stream(videos_map: Mapping[str, Any]) -> tuple[str, int, int, str | None] | None:
        choices: list[tuple[str, int, int, str | None]] = []
        for tier in ("large", "medium", "small"):
            info = videos_map.get(tier)
            if not isinstance(info, Mapping):
                continue
            url = str(info.get("url") or "")
            w = int(info.get("width") or 0)
            h = int(info.get("height") or 0)
            thumb = str(info.get("thumbnail") or "") or None
            if url and _is_acceptable_video_resolution(w, h):
                choices.append((url, w, h, thumb))
        if not choices:
            return None
        choices.sort(key=lambda c: _resolution_1080p_distance(c[1], c[2]))
        return choices[0]

    def search(
        self,
        query: str,
        *,
        orientation: str = "portrait",
        min_duration_s: float = 2.0,
        limit: int = 6,
    ) -> list[StockCandidate]:
        if not self.is_configured() or self.is_circuit_open():
            return []

        cache_key = f"pixabay:{query.strip().lower()}:{orientation}"
        cached_payload = self.state_store.get_cache(cache_key, now_epoch=self.now_fn()) if self.state_store else None
        if cached_payload is None:
            params = urllib.parse.urlencode(
                {
                    "key": self.api_key,
                    "q": query,
                    "per_page": str(max(limit * 3, 15)),
                    "safesearch": "true",
                }
            )
            url = f"{self.base_url}?{params}"
            resp = self.transport(url, {}, self.timeout_s)
            rem_raw = resp.header("X-RateLimit-Remaining")
            if self.state_store is not None and rem_raw and rem_raw.isdigit():
                self.state_store.update_rate_limit(self.provider_name, remaining=int(rem_raw))
            if resp.status == 429:
                if self.state_store is not None:
                    self.state_store.update_rate_limit(
                        self.provider_name,
                        remaining=0,
                        circuit_until=self.now_fn() + 60,
                    )
                return []
            if resp.status != 200:
                return []
            cached_payload = resp.json()
            if self.state_store is not None:
                self.state_store.set_cache(
                    cache_key,
                    provider=self.provider_name,
                    payload=cached_payload,
                    ttl_seconds=PIXABAY_CACHE_TTL_S,
                    now_epoch=self.now_fn(),
                )

        hits = cached_payload.get("hits") if isinstance(cached_payload, Mapping) else []
        strict_matches: list[StockCandidate] = []
        relaxed_matches: list[StockCandidate] = []

        for item in hits or []:
            if not isinstance(item, Mapping):
                continue
            dur_s = float(item.get("duration") or 0)
            if dur_s < min_duration_s * 0.85:
                continue
            vmap = item.get("videos")
            if not isinstance(vmap, Mapping):
                continue
            picked = self._select_pixabay_stream(vmap)
            if picked is None:
                continue
            dl_url, w, h, stream_thumb = picked
            aspect = w / max(1, h)
            is_strict = True
            penalty = 0.0
            if orientation == "portrait":
                if h > w:
                    is_strict = True
                elif aspect <= 1.1:
                    is_strict = False
                    penalty = 15.0
                else:
                    continue
            elif orientation == "landscape":
                if w <= h:
                    continue

            vid_id = str(item.get("id") or "")
            raw_thumb_url = stream_thumb or (
                f"https://i.vimeocdn.com/video/{item['picture_id']}_640x360.jpg"
                if item.get("picture_id")
                else None
            )
            local_thumb = _download_thumb_local(
                raw_thumb_url,
                cache_dir=self.thumb_cache_dir,
                prefix=f"pixabay_{vid_id}",
                transport=self.transport,
                timeout_s=self.timeout_s,
            )
            cand = StockCandidate(
                candidate_id=f"cand_pixabay_{vid_id}",
                provider="pixabay",
                media_type="video",
                remote_id=vid_id,
                remote_url=str(item.get("pageURL") or ""),
                download_url=dl_url,
                width=w,
                height=h,
                duration_ms=int(round(dur_s * 1000)),
                fps=30.0,
                preview_thumb_rel_path=local_thumb,
                preview_frame_paths=[local_thumb] if local_thumb else [],
                score=round(76.0 - penalty, 2),
                license={
                    "name": "Pixabay License",
                    "attribution_required": False,
                    "author": item.get("user"),
                    "source_url": str(item.get("pageURL") or ""),
                },
                query_used=query,
            )
            if is_strict:
                strict_matches.append(cand)
            else:
                relaxed_matches.append(cand)

        chosen_pool = strict_matches if strict_matches else relaxed_matches
        return chosen_pool[:limit]


class CoverrProvider(BaseStockProvider):
    """P2 电影感补充源：精准过滤 is_vertical 布尔字段，保守调用省配额（50 req/hr）。"""

    provider_name = "coverr"
    base_url = "https://api.coverr.co/videos"

    def search(
        self,
        query: str,
        *,
        orientation: str = "portrait",
        min_duration_s: float = 2.0,
        limit: int = 4,
    ) -> list[StockCandidate]:
        if not self.is_configured() or self.is_circuit_open():
            return []

        params = urllib.parse.urlencode({"query": query, "api_key": self.api_key})
        resp = self.transport(f"{self.base_url}?{params}", {}, self.timeout_s)
        if resp.status == 429:
            if self.state_store is not None:
                self.state_store.update_rate_limit(
                    self.provider_name, remaining=0, circuit_until=self.now_fn() + 600
                )
            return []
        if resp.status != 200:
            return []

        data = resp.json()
        hits = data.get("hits") if isinstance(data, Mapping) else (data if isinstance(data, list) else [])
        want_vertical = orientation == "portrait"
        results: list[StockCandidate] = []

        for item in hits or []:
            if not isinstance(item, Mapping):
                continue
            if "is_vertical" in item and bool(item.get("is_vertical")) != want_vertical and orientation in {"portrait", "landscape"}:
                continue
            dur_s = float(item.get("duration") or 0)
            if dur_s and dur_s < min_duration_s * 0.85:
                continue
            urls = item.get("urls") if isinstance(item.get("urls"), Mapping) else {}
            dl_url = str(urls.get("mp4_download") or urls.get("mp4") or "")
            if not dl_url:
                continue
            vid_id = str(item.get("id") or "")
            w = int(item.get("width") or (1080 if want_vertical else 1920))
            h = int(item.get("height") or (1920 if want_vertical else 1080))
            thumb_url = str(item.get("thumbnail") or item.get("poster") or "") or None
            local_thumb = _download_thumb_local(
                thumb_url,
                cache_dir=self.thumb_cache_dir,
                prefix=f"coverr_{vid_id}",
                transport=self.transport,
                timeout_s=self.timeout_s,
            )
            results.append(
                StockCandidate(
                    candidate_id=f"cand_coverr_{vid_id}",
                    provider="coverr",
                    media_type="video",
                    remote_id=vid_id,
                    remote_url=str(item.get("url") or f"https://coverr.co/videos/{vid_id}"),
                    download_url=dl_url,
                    width=w,
                    height=h,
                    duration_ms=int(round((dur_s or 6.0) * 1000)),
                    fps=30.0,
                    preview_thumb_rel_path=local_thumb,
                    preview_frame_paths=[local_thumb] if local_thumb else [],
                    score=78.0,
                    license={
                        "name": "Coverr License",
                        "attribution_required": False,
                        "author": item.get("author") or "Coverr",
                        "source_url": str(item.get("url") or ""),
                    },
                    query_used=query,
                )
            )
            if len(results) >= limit:
                break
        return results


class UnsplashProvider(BaseStockProvider):
    """P3 静图补充源：自动打标 kenBurns 动效 + 仅在锁定 fetch 时回调 links.download_location。"""

    provider_name = "unsplash"
    base_url = "https://api.unsplash.com/search/photos"

    def search(
        self,
        query: str,
        *,
        orientation: str = "portrait",
        min_duration_s: float = 2.0,
        limit: int = 4,
    ) -> list[StockCandidate]:
        del min_duration_s
        if not self.is_configured() or self.is_circuit_open():
            return []

        orient_map = {"portrait": "portrait", "landscape": "landscape", "square": "squarish"}
        params = urllib.parse.urlencode(
            {
                "query": query,
                "orientation": orient_map.get(orientation, "portrait"),
                "per_page": str(max(limit, 6)),
            }
        )
        headers = {"Authorization": f"Client-ID {self.api_key}"}
        resp = self.transport(f"{self.base_url}?{params}", headers, self.timeout_s)
        if resp.status == 429:
            if self.state_store is not None:
                self.state_store.update_rate_limit(
                    self.provider_name, remaining=0, circuit_until=self.now_fn() + 600
                )
            return []
        if resp.status != 200:
            return []

        data = resp.json()
        items = data.get("results") if isinstance(data, Mapping) else []
        results: list[StockCandidate] = []
        for item in items or []:
            if not isinstance(item, Mapping):
                continue
            urls = item.get("urls") if isinstance(item.get("urls"), Mapping) else {}
            links = item.get("links") if isinstance(item.get("links"), Mapping) else {}
            user = item.get("user") if isinstance(item.get("user"), Mapping) else {}
            regular_url = str(urls.get("regular") or "")
            if not regular_url:
                continue
            pid = str(item.get("id") or "")
            local_thumb = _download_thumb_local(
                str(urls.get("small") or urls.get("thumb") or ""),
                cache_dir=self.thumb_cache_dir,
                prefix=f"unsplash_{pid}",
                transport=self.transport,
                timeout_s=self.timeout_s,
            )
            results.append(
                StockCandidate(
                    candidate_id=f"cand_unsplash_{pid}",
                    provider="unsplash",
                    media_type="image",
                    remote_id=pid,
                    remote_url=str(links.get("html") or ""),
                    download_url=regular_url,
                    download_location=str(links.get("download_location") or "") or None,
                    width=int(item.get("width") or 1080),
                    height=int(item.get("height") or 1620),
                    duration_ms=0,
                    fps=None,
                    preview_thumb_rel_path=local_thumb,
                    preview_frame_paths=[local_thumb] if local_thumb else [],
                    motion={
                        "type": "kenBurns",
                        "enabled": True,
                        "zoom_from": 1.0,
                        "zoom_to": 1.12,
                        "start_scale": 1.0,
                        "end_scale": 1.12,
                    },
                    score=72.0,
                    license={
                        "name": "Unsplash License",
                        "attribution_required": True,
                        "author": user.get("name"),
                        "author_url": (user.get("links") or {}).get("html") if isinstance(user.get("links"), Mapping) else None,
                        "source_url": str(links.get("html") or ""),
                    },
                    query_used=query,
                )
            )
            if len(results) >= limit:
                break
        return results

    def trigger_download(self, download_location: str) -> bool:
        """Unsplash API 强制规范：仅在用户锁定正式下载原图时触发 download_location 计次。"""

        if not download_location or not self.is_configured():
            return False
        headers = {"Authorization": f"Client-ID {self.api_key}"}
        resp = self.transport(download_location, headers, self.timeout_s)
        return 200 <= resp.status < 300


# ============ 并发多源协调器 ============


class StockSearchCoordinator:
    """四源并发检索引擎：Pexels 限流自动切 Pixabay，异常隔离，支持 Coverr/Unsplash 智能补位。"""

    def __init__(
        self,
        *,
        thumb_cache_dir: str | Path,
        state_store: StockStateStore | None = None,
        pexels_key: str | None = None,
        pixabay_key: str | None = None,
        coverr_key: str | None = None,
        unsplash_key: str | None = None,
        transport: HttpTransport | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        now_fn: Callable[[], int] | None = None,
    ) -> None:
        common = dict(
            thumb_cache_dir=thumb_cache_dir,
            state_store=state_store,
            transport=transport,
            sleep_fn=sleep_fn,
            now_fn=now_fn,
        )
        self.pexels = PexelsProvider(api_key=pexels_key or os.environ.get("PEXELS_API_KEY"), **common)
        self.pixabay = PixabayProvider(api_key=pixabay_key or os.environ.get("PIXABAY_API_KEY"), **common)
        self.coverr = CoverrProvider(api_key=coverr_key or os.environ.get("COVERR_API_KEY"), **common)
        self.unsplash = UnsplashProvider(api_key=unsplash_key or os.environ.get("UNSPLASH_ACCESS_KEY"), **common)

    def configured_providers(self) -> list[str]:
        out: list[str] = []
        for p in (self.pexels, self.pixabay, self.coverr, self.unsplash):
            if p.is_configured():
                out.append(p.provider_name)
        return out

    def search_multi(
        self,
        queries: Sequence[str],
        *,
        orientation: str = "portrait",
        min_duration_s: float = 2.0,
        limit: int = 6,
        cinematic: bool = False,
        include_images: bool = False,
    ) -> list[dict[str, Any]]:
        query_list = [q.strip() for q in queries if q and q.strip()]
        if not query_list:
            return []
        primary_q = query_list[0]

        # P0/P1 路由：若 Pexels 剩余额度 < 15 或熔断，自动切换 Pixabay 主力
        primary_providers: list[BaseStockProvider] = []
        if self.pexels.is_configured() and not self.pexels.is_circuit_open() and not self.pexels.is_low_quota():
            primary_providers.append(self.pexels)
        if self.pixabay.is_configured() and not self.pixabay.is_circuit_open():
            primary_providers.append(self.pixabay)
        if cinematic and self.coverr.is_configured() and not self.coverr.is_circuit_open():
            primary_providers.append(self.coverr)

        collected: list[StockCandidate] = []
        seen_keys: set[tuple[str, str]] = set()

        def _collect_from(providers: Sequence[BaseStockProvider], q: str) -> None:
            if not providers:
                return
            with ThreadPoolExecutor(max_workers=min(4, len(providers))) as pool:
                fut_map = {
                    pool.submit(p.search, q, orientation=orientation, min_duration_s=min_duration_s, limit=limit): p
                    for p in providers
                }
                for fut in as_completed(fut_map):
                    try:
                        cands = fut.result()
                    except Exception:
                        continue
                    for c in cands:
                        key = (c.provider, c.remote_id)
                        if key not in seen_keys:
                            seen_keys.add(key)
                            collected.append(c)

        _collect_from(primary_providers, primary_q)

        # 若 Pexels 在本次调用中降到 low_quota 且尚未查 Pixabay，确保 Pixabay 补位
        if self.pexels.is_low_quota() and self.pixabay.is_configured() and self.pixabay not in primary_providers:
            _collect_from([self.pixabay], primary_q)

        # 若首词结果不足，尝试次级细化动作词
        if len(collected) < 2 and len(query_list) > 1:
            _collect_from(primary_providers, query_list[1])

        # Coverr / Unsplash 智能补位（防耗尽 50 req/hr 额度）
        supplement: list[BaseStockProvider] = []
        if len(collected) < 2 and not cinematic and self.coverr.is_configured() and not self.coverr.is_circuit_open():
            supplement.append(self.coverr)
        if (len(collected) < 2 or include_images) and self.unsplash.is_configured() and not self.unsplash.is_circuit_open():
            supplement.append(self.unsplash)
        if supplement:
            _collect_from(supplement, primary_q)

        collected.sort(key=lambda c: (-c.score, c.provider, c.remote_id))
        return [c.to_dict() for c in collected[:limit]]


__all__ = [
    "BaseStockProvider",
    "CoverrProvider",
    "DEFAULT_HTTP_TIMEOUT_S",
    "HttpResponse",
    "PEXELS_LOW_QUOTA_THRESHOLD",
    "PIXABAY_CACHE_TTL_S",
    "PexelsProvider",
    "PixabayProvider",
    "StockCandidate",
    "StockSearchCoordinator",
    "StockStateStore",
    "UnsplashProvider",
    "default_urllib_transport",
]
