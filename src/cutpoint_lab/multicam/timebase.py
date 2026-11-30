"""多机位三坐标时间基与整数端点线性漂移映射（纯 Python stdlib，零第三方依赖）。

严格区分三套时间坐标：
- `source`：某台物理相机/录音文件内部的时间位置（整数毫秒 / 微秒）
- `session`：整场录制在主参考时钟上的统一时间位置（未做文字精剪）
- `output`：Paper Edit 文字精剪与调速后的成片输出时间位置

符号约定（与 `prep/sync.py` 完全一致）：
- `offset_us = t_session_us - t_source_us`
  - `offset_us > 0`：该机位开机晚于主参考时钟，主轴时刻 `t_session` 对应源文件更早位置 `t_source = t_session - offset_us`；
  - `offset_us < 0`：该机位开机早于主参考时钟，主轴时刻 `t_session` 对应源文件更晚位置 `t_source = t_session - offset_us`。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from typing import Any


@dataclass(frozen=True)
class SyncAnchor:
    """单个同步锚点：在主参考时钟 `session_ms` 处测得源媒体对应位置与微秒偏移。"""

    session_ms: int
    source_ms: int
    offset_us: int
    confidence: float
    peak_ratio: float
    reliable: bool
    manual: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_ms": int(self.session_ms),
            "source_ms": int(self.source_ms),
            "offset_us": int(self.offset_us),
            "confidence": round(float(self.confidence), 4),
            "peak_ratio": round(float(self.peak_ratio), 3),
            "reliable": bool(self.reliable),
            "manual": bool(self.manual),
        }


def resolve_rational_fps(fps: float | Fraction | tuple[int, int]) -> tuple[int, int]:
    """将帧率规范化为精确有理数 `(fps_num, fps_den)`（兼容 NTSC 23.976 / 29.97 / 59.94）。"""

    if isinstance(fps, tuple) and len(fps) == 2:
        num, den = int(fps[0]), int(fps[1])
        if num > 0 and den > 0:
            frac = Fraction(num, den)
            return (frac.numerator, frac.denominator)
    if isinstance(fps, Fraction) and fps > 0:
        return (fps.numerator, fps.denominator)

    val = float(fps or 30.0)
    if val <= 0:
        return (30, 1)
    for num, den in ((24000, 1001), (30000, 1001), (60000, 1001)):
        if abs(val - (num / den)) < 0.015:
            return (num, den)
    return (max(1, int(round(val))), 1)


def fps_fraction(fps_num: int, fps_den: int = 1) -> Fraction:
    """返回精确有理数帧率 `Fraction(fps_num, fps_den)`。"""

    return Fraction(max(1, int(fps_num)), max(1, int(fps_den)))


def ms_to_frames(ms: int, fps_num: int, fps_den: int = 1) -> int:
    """使用有理数精确换算整数毫秒到帧号。"""

    frac = Fraction(int(ms), 1000) * fps_fraction(fps_num, fps_den)
    return max(0, int(round(frac)))


def frames_to_ms(frames: int, fps_num: int, fps_den: int = 1) -> int:
    """使用有理数精确换算帧号到整数毫秒。"""

    frac = Fraction(int(frames) * 1000, 1) / fps_fraction(fps_num, fps_den)
    return max(0, int(round(frac)))


def _valid_anchors_sorted(anchors: Sequence[Mapping[str, Any] | SyncAnchor]) -> list[tuple[int, int]]:
    """提取可靠锚点 `(session_ms, offset_us)` 并按 `session_ms` 升序去重。"""

    pts: dict[int, int] = {}
    for item in anchors:
        if isinstance(item, SyncAnchor):
            ok = item.reliable or item.manual
            s_ms = int(item.session_ms)
            off_us = int(item.offset_us)
        else:
            ok = bool(item.get("reliable", False) or item.get("manual", False))
            s_ms = int(item.get("session_ms", 0))
            off_us = int(item.get("offset_us", 0))
        if ok:
            pts[s_ms] = off_us
    return sorted(pts.items(), key=lambda kv: kv[0])


def estimate_drift_ppm_from_anchors(anchors: Sequence[Mapping[str, Any] | SyncAnchor]) -> float:
    """根据可靠锚点估算相对晶振漂移率（ppm）。

    采用相邻锚点斜率的中位数（天然抗个别离群锚点，零 NumPy 依赖）。
    符号定义：若 `offset_us` 随 `session_ms` 递增，表示源媒体走得比主钟慢（`drift_ppm > 0`）。
    """

    pts = _valid_anchors_sorted(anchors)
    if len(pts) < 2:
        return 0.0

    # 使用所有间距 >= 60s 的锚点对斜率取中位数（Theil-Sen 稳健估计，纯 stdlib）
    slopes: list[float] = []
    for i in range(len(pts)):
        t0, o0 = pts[i]
        for j in range(i + 1, len(pts)):
            t1, o1 = pts[j]
            dt_ms = t1 - t0
            if dt_ms >= 30_000:
                # do_us / (dt_ms * 1000 us) * 1e6 = do_us * 1000 / dt_ms
                slopes.append((o1 - o0) * 1000.0 / float(dt_ms))
    if not slopes:
        t0, o0 = pts[0]
        t1, o1 = pts[-1]
        dt_ms = max(1, t1 - t0)
        return round((o1 - o0) * 1000.0 / float(dt_ms), 3)

    slopes.sort()
    mid = len(slopes) // 2
    if len(slopes) % 2 == 1:
        med = slopes[mid]
    else:
        med = 0.5 * (slopes[mid - 1] + slopes[mid])
    return round(med, 3)


def interpolate_offset_us(
    clip: Mapping[str, Any],
    session_ms: int,
) -> int:
    """在整数端点锚点间做分段线性插值，返回 `session_ms` 处的精确微秒偏移 `offset_us`。

    - 0 个可靠锚点：退回 `clip["offset_us"]`；
    - 1 个可靠锚点：返回该锚点常数偏移；
    - >=2 个可靠锚点：区间内精确使用 `Fraction` 线性插值，端点外按端段斜率有界外推（钳位在 ±500ppm 内防失控）。
    """

    fallback_us = int(clip.get("offset_us", 0))
    anchors = clip.get("anchors") or []
    pts = _valid_anchors_sorted(anchors)
    if not pts:
        return fallback_us
    if len(pts) == 1:
        return pts[0][1]

    t = int(session_ms)
    if t < pts[0][0]:
        t0, o0 = pts[0]
        t1, o1 = pts[1]
        dt = t1 - t0
        if dt <= 0:
            return o0
        # 左端点外推：严格锚定首点 (t0, o0)，仅钳位斜率至 ±500ppm（0.5 us/ms），保证端点连续
        max_do = Fraction(dt, 2)
        clamped_do = max(-max_do, min(max_do, Fraction(o1 - o0)))
        exact = Fraction(o0) + clamped_do * Fraction(t - t0, dt)
        return int(round(exact))

    if t > pts[-1][0]:
        t0, o0 = pts[-2]
        t1, o1 = pts[-1]
        dt = t1 - t0
        if dt <= 0:
            return o1
        # 右端点外推：严格锚定末点 (t1, o1)，仅钳位斜率至 ±500ppm（0.5 us/ms），避免端点跳变
        max_do = Fraction(dt, 2)
        clamped_do = max(-max_do, min(max_do, Fraction(o1 - o0)))
        exact = Fraction(o1) + clamped_do * Fraction(t - t1, dt)
        return int(round(exact))

    if t == pts[0][0]:
        return pts[0][1]
    if t == pts[-1][0]:
        return pts[-1][1]

    t0, o0 = pts[0]
    t1, o1 = pts[1]
    for i in range(len(pts) - 1):
        if pts[i][0] <= t <= pts[i + 1][0]:
            t0, o0 = pts[i]
            t1, o1 = pts[i + 1]
            break

    dt = t1 - t0
    if dt <= 0:
        return o0

    exact = Fraction(o0) + Fraction((o1 - o0) * (t - t0), dt)
    return int(round(exact))


def session_to_source_ms(clip: Mapping[str, Any], session_ms: int) -> tuple[int, int]:
    """将主轴时刻 `session_ms` 映射为物理片段源时刻 `(source_ms, offset_us)`。"""

    off_us = interpolate_offset_us(clip, session_ms)
    src_us = int(session_ms) * 1000 - off_us
    src_ms = int(round(Fraction(src_us, 1000)))
    return src_ms, off_us


def max_drift_error_ms(drift_ppm: float, segment_duration_ms: int) -> float:
    """计算定速段（portable-reanchor 模式）在中心重锚下的最大音画残差上界（ms）：|rho| * L / 2。"""

    return abs(float(drift_ppm)) * 1e-6 * max(0, int(segment_duration_ms)) * 0.5


def max_piece_duration_for_drift_budget(
    drift_ppm: float,
    max_error_ms: float = 12.0,
    hard_cap_ms: int = 120_000,
) -> int:
    """根据允许的漂移误差上限反推单个定速执行段的最大安全时长（ms）。"""

    rho = abs(float(drift_ppm)) * 1e-6
    if rho <= 1e-9:
        return hard_cap_ms
    safe_ms = int((2.0 * max(1.0, float(max_error_ms))) / rho)
    return max(2_000, min(hard_cap_ms, safe_ms))


def resolve_angle_clip_at_session(
    angle: Mapping[str, Any],
    session_start_ms: int,
    session_end_ms: int,
    *,
    tolerance_ms: int = 80,
) -> dict[str, Any] | None:
    """查找覆盖 `[session_start_ms, session_end_ms)` 最多重叠的机位物理分卷。"""

    best_clip: dict[str, Any] | None = None
    best_overlap = 0
    for clip in angle.get("clips") or []:
        if not isinstance(clip, Mapping):
            continue
        cs = int(clip.get("session_start_ms", 0)) - tolerance_ms
        ce = int(clip.get("session_end_ms", 0)) + tolerance_ms
        ov = min(session_end_ms, ce) - max(session_start_ms, cs)
        if ov > best_overlap:
            best_overlap = ov
            best_clip = dict(clip)
    return best_clip


def is_interval_overlapping_any(
    start_ms: int,
    end_ms: int,
    ranges: Sequence[Sequence[int]],
) -> bool:
    """检查半开区间 `[start_ms, end_ms)` 是否与任一区间 `[rs, re)` 存在正交集。"""

    for r in ranges:
        if len(r) < 2:
            continue
        rs, re_ = int(r[0]), int(r[1])
        if min(end_ms, re_) > max(start_ms, rs):
            return True
    return False


def clamp_source_window(
    source_start_ms: int,
    duration_ms: int,
    source_duration_ms: int,
) -> tuple[int, int]:
    """将 `[source_start_ms, source_start_ms + duration_ms)` 严格钳位在合法源媒体范围内。"""

    avail = max(1, int(source_duration_ms))
    dur = max(1, min(int(duration_ms), avail))
    s0 = max(0, min(int(source_start_ms), avail - dur))
    s1 = min(avail, s0 + dur)
    if s1 <= s0:
        s0 = max(0, avail - 1)
        s1 = avail
    return s0, s1


__all__ = [
    "SyncAnchor",
    "clamp_source_window",
    "estimate_drift_ppm_from_anchors",
    "fps_fraction",
    "frames_to_ms",
    "interpolate_offset_us",
    "is_interval_overlapping_any",
    "max_drift_error_ms",
    "max_piece_duration_for_drift_budget",
    "ms_to_frames",
    "resolve_angle_clip_at_session",
    "resolve_rational_fps",
    "session_to_source_ms",
]
