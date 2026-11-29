"""Tier 2 重导播：Light-ASD 唇音激活决策、防碰撞单人裁切与 2–4 人导播节奏状态机。

严格对齐 `docs/design/04-polish-orchestrator-camera-qa-nle.md` §2.4：
- 证据门槛：`best.coverage >= 0.65` 且 `best.score >= 0.8` 且（多人时）`best.score - second.score >= 1.0`；
- 保守退全景：画外音（`no_audible_face`）、重叠说话（`ambiguous_activity`）、无人脸（`no_face`）、
  覆盖率不足（`insufficient_face_coverage`）、过短音频证据（`short_audio_evidence`, `< 0.4s`）、
  机位切换过渡（`layout_transition`）、防碰撞裁切失败（`unsafe_single_person_crop`）一律退回 `wide`
  并明确记入 `review_ranges[]`；
- 导播节奏铁律：
  - 短插话 `< 1.4s` 不切特写（`brief_interjection_context`）；
  - 新话题/新发言开头 `0.8s` 先全景建立空间再切特写（`establish_context`）；
  - 连续特写满 `20.0s` 强制回切 `2.0s` 全景呼吸（`conversation_context`）；
- 产出严格通过 `talkcut.camera_plan/v1` 校验（零空洞、偶数裁切框、不越界）。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
from typing import Any


SCHEMA_CAMERA_PLAN = "talkcut.camera_plan/v1"


@dataclass(frozen=True)
class HeavyDirectorPolicy:
    """2–4 人重导播节奏与证据门限参数。"""

    min_face_coverage: float = 0.65
    min_asd_score: float = 0.80
    min_score_margin: float = 1.00
    min_audio_evidence_ms: int = 400
    minimum_turn_ms: int = 1400
    establish_ms: int = 800
    context_every_ms: int = 20000
    context_duration_ms: int = 2000
    headroom_ratio: float = 0.38

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> HeavyDirectorPolicy:
        if not isinstance(raw, Mapping):
            return cls()
        kwargs: dict[str, Any] = {}
        if isinstance(raw.get("breather_interval_ms"), (int, float)) and raw["breather_interval_ms"] > 0:
            kwargs["context_every_ms"] = int(raw["breather_interval_ms"])
        if isinstance(raw.get("breather_duration_ms"), (int, float)) and raw["breather_duration_ms"] > 0:
            kwargs["context_duration_ms"] = int(raw["breather_duration_ms"])
        if isinstance(raw.get("establish_ms"), (int, float)) and raw["establish_ms"] >= 0:
            kwargs["establish_ms"] = int(raw["establish_ms"])
        if isinstance(raw.get("minimum_turn_ms"), (int, float)) and raw["minimum_turn_ms"] >= 0:
            kwargs["minimum_turn_ms"] = int(raw["minimum_turn_ms"])
        return cls(**kwargs)

    def to_contract_dict(self) -> dict[str, float]:
        return {
            "min_shot_s": round(self.minimum_turn_ms / 1000.0, 3),
            "establish_s": round(self.establish_ms / 1000.0, 3),
            "context_every_s": round(self.context_every_ms / 1000.0, 3),
            "context_duration_s": round(self.context_duration_ms / 1000.0, 3),
        }


def _even_floor(val: float) -> int:
    iv = int(math.floor(val))
    return max(0, iv - (iv % 2))


def _even_round(val: float) -> int:
    iv = int(round(val))
    if iv % 2 != 0:
        iv = iv - 1 if iv > 0 else 0
    return max(0, iv)


def _clamp_even_rect(
    x: float,
    y: float,
    w: float,
    h: float,
    src_w: int,
    src_h: int,
) -> list[int]:
    max_w = _even_floor(src_w)
    max_h = _even_floor(src_h)
    cw = max(64, min(max_w, _even_round(w)))
    ch = max(64, min(max_h, _even_round(h)))
    if cw % 2 != 0:
        cw = max(64, cw - 1)
    if ch % 2 != 0:
        ch = max(64, ch - 1)
    cx = max(0, min(max_w - cw, _even_round(x)))
    cy = max(0, min(max_h - ch, _even_round(y)))
    if cx % 2 != 0:
        cx = max(0, cx - 1)
    if cy % 2 != 0:
        cy = max(0, cy - 1)
    return [cx, cy, cw, ch]


def compute_collision_safe_crop(
    speaker_face: Mapping[str, Any],
    other_faces: Sequence[Mapping[str, Any]],
    source_size: tuple[int, int],
    target_size: tuple[int, int] = (1080, 1920),
    *,
    panel_bounds: Sequence[int] | None = None,
    headroom_ratio: float = 0.38,
) -> list[int] | None:
    """计算包含完整头部（头顶余量 `0.38*fh`）与肩部、且绝不切入其他稳定人脸的单人特写框。

    若收缩后仍无法完整容纳说话人头部，或与分屏面板 `panel_bounds` 求交过小，则返回 `None`
    （触发上层 `unsafe_single_person_crop` 保守退全景）。
    """

    src_w, src_h = int(source_size[0]), int(source_size[1])
    tgt_w, tgt_h = int(target_size[0]), int(target_size[1])
    target_ar = tgt_w / max(1, tgt_h)

    fx = float(speaker_face["x"])
    fy = float(speaker_face["y"])
    fw = float(speaker_face["w"])
    fh = float(speaker_face["h"])
    if fw <= 4 or fh <= 4:
        return None

    # 说话人头部必须完整保留的硬保护盒
    head_left = max(0.0, fx - 0.15 * fw)
    head_right = min(float(src_w), fx + 1.15 * fw)
    head_top = max(0.0, fy - headroom_ratio * fh)
    head_bottom = min(float(src_h), fy + 1.15 * fh)
    fcx = fx + fw / 2.0

    # 分屏面板水平硬边界
    bound_left = 0.0
    bound_right = float(src_w)
    bound_top = 0.0
    bound_bottom = float(src_h)
    if panel_bounds is not None and len(panel_bounds) == 4:
        px, py, pw, ph = (float(v) for v in panel_bounds)
        bound_left = max(bound_left, px)
        bound_right = min(bound_right, px + pw)
        bound_top = max(bound_top, py)
        bound_bottom = min(bound_bottom, py + ph)

    # 避让其他覆盖率 >= 0.5 的人脸盒（按左右位置向内收缩安全水平边界）
    for other in other_faces:
        cov = float(other.get("coverage", 1.0))
        if cov < 0.5:
            continue
        ox = float(other["x"])
        ow = float(other["w"])
        ocx = ox + ow / 2.0
        if ocx < fcx:
            # 另一张脸在左侧 → 左边界不可侵入其右缘
            bound_left = max(bound_left, ox + ow + 8.0)
        elif ocx > fcx:
            # 另一张脸在右侧 → 右边界不可侵入其左缘
            bound_right = min(bound_right, ox - 8.0)

    # 检验收缩后的水平安全带宽能否完整包住说话人头部
    if bound_left > head_left or bound_right < head_right:
        return None

    avail_w = bound_right - bound_left
    avail_h = bound_bottom - bound_top
    if avail_w < max(64.0, (head_right - head_left) * 1.15) or avail_h < 64.0:
        return None

    # 期望特写高度：人脸约占框高 28%（肩上中特写），并按目标纵横比约束在安全带内
    desired_h = min(avail_h, max(fh / 0.28, (head_bottom - head_top) * 1.6))
    desired_w = desired_h * target_ar
    if desired_w > avail_w:
        desired_w = avail_w
        desired_h = desired_w / target_ar
    if desired_h > avail_h:
        desired_h = avail_h
        desired_w = desired_h * target_ar

    if desired_w < 64.0 or desired_h < 64.0:
        return None
    if desired_w < (head_right - head_left) or desired_h < (head_bottom - head_top):
        return None

    cx = fcx - desired_w / 2.0
    cx = max(bound_left, min(bound_right - desired_w, cx))
    cy = head_top - max(0.0, desired_h * 0.08)
    cy = max(bound_top, min(bound_bottom - desired_h, cy))

    rect = _clamp_even_rect(cx, cy, desired_w, desired_h, src_w, src_h)
    rx, ry, rw, rh = rect
    # 二次确认偶数化后不切头、不撞其他脸
    if rx > head_left + 2 or (rx + rw) < head_right - 2 or ry > head_top + 2:
        return None
    for other in other_faces:
        if float(other.get("coverage", 1.0)) < 0.5:
            continue
        ox, oy, ow, oh = float(other["x"]), float(other["y"]), float(other["w"]), float(other["h"])
        inter_w = max(0.0, min(rx + rw, ox + ow) - max(rx, ox))
        inter_h = max(0.0, min(ry + rh, oy + oh) - max(ry, oy))
        if inter_w * inter_h > 0.0:
            return None

    return rect


def evaluate_window_evidence(
    window: Mapping[str, Any],
    *,
    source_size: tuple[int, int],
    target_size: tuple[int, int],
    policy: HeavyDirectorPolicy,
) -> dict[str, Any]:
    """对单个 <=4s 局部窗口执行 Light-ASD 证据驱动判决。

    返回：`{"decision": "focus"|"wide", "reason": str, "speaker_id": str|None,
           "crop_rect": [x,y,w,h], "confidence": float, "needs_review": bool}`。
    """

    src_w, src_h = int(source_size[0]), int(source_size[1])
    full_crop = _clamp_even_rect(0, 0, src_w, src_h, src_w, src_h)

    s_ms = int(window.get("start_ms", 0))
    e_ms = int(window.get("end_ms", s_ms))
    dur_ms = max(0, e_ms - s_ms)
    speaker_id = window.get("audio_speaker_id")
    layout_state = str(window.get("layout_state") or "stable")
    layout_key = str(window.get("layout_key") or "single")

    def _wide(reason: str, *, needs_review: bool = True, conf: float = 0.7) -> dict[str, Any]:
        return {
            "decision": "wide",
            "reason": reason,
            "speaker_id": str(speaker_id) if speaker_id else None,
            "crop_rect": full_crop,
            "confidence": conf,
            "layout_key": layout_key,
            "needs_review": needs_review,
        }

    if layout_state == "transition":
        return _wide("layout_transition", needs_review=True, conf=0.6)

    if dur_ms < policy.min_audio_evidence_ms:
        return _wide("short_audio_evidence", needs_review=True, conf=0.65)

    if window.get("unknown_audio_speaker") is True:
        return _wide("unknown_audio_speaker", needs_review=True, conf=0.65)

    tracks = [t for t in (window.get("face_tracks") or []) if isinstance(t, Mapping)]
    if not tracks:
        return _wide("no_face", needs_review=True, conf=0.6)

    # 按唇音激活分数降序排序
    ranked = sorted(tracks, key=lambda t: float(t.get("asd_score", -9.0)), reverse=True)
    best = ranked[0]
    best_cov = float(best.get("coverage", 0.0))
    best_score = float(best.get("asd_score", -9.0))

    if best_cov < policy.min_face_coverage:
        return _wide("insufficient_face_coverage", needs_review=True, conf=0.62)

    # 画外音 / 背影：没有足够自信开口的人脸
    if best_score < policy.min_asd_score:
        return _wide("no_audible_face", needs_review=True, conf=0.65)

    # 多人重叠说话或模棱两可：领先幅度 < 1.0 → 绝不瞎切，退回全景
    if len(ranked) >= 2:
        second_score = float(ranked[1].get("asd_score", -9.0))
        if (best_score - second_score) < policy.min_score_margin:
            return _wide("ambiguous_activity", needs_review=True, conf=0.68)

    other_faces = [t for t in ranked[1:] if isinstance(t.get("box"), Mapping)]
    best_box = best.get("box")
    if not isinstance(best_box, Mapping):
        return _wide("no_face", needs_review=True, conf=0.6)

    other_box_list = [
        {**dict(t["box"]), "coverage": float(t.get("coverage", 1.0))}
        for t in other_faces
    ]
    panel_bounds = best.get("panel_bounds")
    crop = compute_collision_safe_crop(
        best_box,
        other_box_list,
        (src_w, src_h),
        target_size,
        panel_bounds=panel_bounds if isinstance(panel_bounds, Sequence) else None,
        headroom_ratio=policy.headroom_ratio,
    )
    if crop is None:
        return _wide("unsafe_single_person_crop", needs_review=True, conf=0.7)

    conf = max(0.70, min(0.99, 0.72 + 0.12 * min(2.0, best_score - policy.min_asd_score)))
    resolved_spk = str(best.get("speaker_id") or speaker_id or f"track_{best.get('track_id', 0)}")
    return {
        "decision": "focus",
        "reason": "audio_visual_match",
        "speaker_id": resolved_spk,
        "crop_rect": crop,
        "confidence": round(conf, 3),
        "layout_key": layout_key,
        "needs_review": False,
    }


def build_heavy_director_plan(
    windows: Sequence[Mapping[str, Any]],
    *,
    source_size: tuple[int, int],
    target_size: tuple[int, int] = (1080, 1920),
    duration_ms: int,
    fps: float = 30.0,
    input_video_sha256: str = "",
    chapter_starts_ms: Sequence[int] = (),
    policy: HeavyDirectorPolicy | None = None,
) -> dict[str, Any]:
    """根据窗口级 Light-ASD 证据执行 2–4 人导播节奏状态机并输出 `talkcut.camera_plan/v1`。"""

    pol = policy or HeavyDirectorPolicy()
    src_w, src_h = int(source_size[0]), int(source_size[1])
    safe_duration = max(1, int(duration_ms))
    full_crop = _clamp_even_rect(0, 0, src_w, src_h, src_w, src_h)

    if not windows:
        return {
            "schema_version": SCHEMA_CAMERA_PLAN,
            "tier": "heavy-director",
            "input_video_sha256": input_video_sha256,
            "source_size": [src_w, src_h],
            "target_size": [int(target_size[0]), int(target_size[1])],
            "fps": round(float(fps), 4),
            "duration_ms": safe_duration,
            "manual_override": False,
            "policy": pol.to_contract_dict(),
            "roi_calibration": None,
            "shots": [
                {
                    "id": "shot_0001",
                    "start_ms": 0,
                    "end_ms": safe_duration,
                    "mode": "wide",
                    "speaker_id": None,
                    "crop_rect": full_crop,
                    "render_style": "letterbox_center",
                    "shot_reason": "no_face",
                    "confidence": 0.7,
                }
            ],
            "review_ranges": [
                {
                    "start_ms": 0,
                    "end_ms": safe_duration,
                    "speaker_id": None,
                    "reason": "no_face",
                    "fallback_mode": "wide",
                }
            ],
        }

    # 1. 逐窗口独立判决并填补时间轴缝隙，确保 [0, duration_ms] 严密覆盖
    sorted_wins = sorted(windows, key=lambda w: int(w.get("start_ms", 0)))
    evaluated_spans: list[dict[str, Any]] = []
    review_ranges: list[dict[str, Any]] = []
    cursor = 0

    for win in sorted_wins:
        s_ms = max(cursor, min(safe_duration, int(win.get("start_ms", cursor))))
        e_ms = max(s_ms, min(safe_duration, int(win.get("end_ms", s_ms))))
        if s_ms > cursor:
            evaluated_spans.append(
                {
                    "start_ms": cursor,
                    "end_ms": s_ms,
                    "decision": "wide",
                    "reason": "gap_context",
                    "speaker_id": None,
                    "crop_rect": full_crop,
                    "confidence": 0.85,
                    "layout_key": "gap",
                }
            )
        if e_ms <= s_ms:
            continue

        ev = evaluate_window_evidence(
            win,
            source_size=(src_w, src_h),
            target_size=target_size,
            policy=pol,
        )
        if ev["needs_review"]:
            review_ranges.append(
                {
                    "start_ms": s_ms,
                    "end_ms": e_ms,
                    "speaker_id": ev["speaker_id"],
                    "reason": ev["reason"],
                    "fallback_mode": "wide",
                }
            )
        evaluated_spans.append(
            {
                "start_ms": s_ms,
                "end_ms": e_ms,
                "decision": ev["decision"],
                "reason": ev["reason"],
                "speaker_id": ev["speaker_id"],
                "crop_rect": ev["crop_rect"],
                "confidence": ev["confidence"],
                "layout_key": ev["layout_key"],
            }
        )
        cursor = e_ms

    if cursor < safe_duration:
        evaluated_spans.append(
            {
                "start_ms": cursor,
                "end_ms": safe_duration,
                "decision": "wide",
                "reason": "tail_context",
                "speaker_id": None,
                "crop_rect": full_crop,
                "confidence": 0.85,
                "layout_key": "tail",
            }
        )

    # 2. 按相同 (decision, speaker_id, layout_key) 归并连续发言轮次，识别短插话 (<1.4s)
    turns: list[dict[str, Any]] = []
    for sp in evaluated_spans:
        if (
            turns
            and turns[-1]["decision"] == sp["decision"]
            and turns[-1]["speaker_id"] == sp["speaker_id"]
            and turns[-1]["layout_key"] == sp["layout_key"]
            and turns[-1]["reason"] == sp["reason"]
            and turns[-1]["crop_rect"] == sp["crop_rect"]
        ):
            turns[-1]["end_ms"] = sp["end_ms"]
        else:
            turns.append(dict(sp))

    # 3. 应用导播节奏铁律：短插话退全景、新话题/开场 0.8s 先全景后特写、每 20s 插入 2s 全景呼吸
    chapter_set = {int(c) for c in chapter_starts_ms if 0 <= int(c) < safe_duration}
    chapter_set.add(0)

    final_shots: list[dict[str, Any]] = []
    prev_speaker: str | None = None

    def _emit_shot(
        s_ms: int,
        e_ms: int,
        mode: str,
        speaker_id: str | None,
        crop_rect: list[int],
        reason: str,
        conf: float,
        layout_key: str,
    ) -> None:
        if e_ms <= s_ms:
            return
        render_style = "fill_portrait" if mode == "focus" else "letterbox_center"
        if (
            final_shots
            and final_shots[-1]["mode"] == mode
            and final_shots[-1]["crop_rect"] == crop_rect
            and final_shots[-1]["speaker_id"] == speaker_id
            and final_shots[-1]["shot_reason"] == reason
            and final_shots[-1].get("_layout_key") == layout_key
        ):
            final_shots[-1]["end_ms"] = e_ms
        else:
            final_shots.append(
                {
                    "id": f"shot_{len(final_shots) + 1:04d}",
                    "start_ms": s_ms,
                    "end_ms": e_ms,
                    "mode": mode,
                    "speaker_id": speaker_id,
                    "crop_rect": list(crop_rect),
                    "render_style": render_style,
                    "shot_reason": reason,
                    "confidence": conf,
                    "_layout_key": layout_key,
                }
            )

    for turn in turns:
        ts = turn["start_ms"]
        te = turn["end_ms"]
        dur = te - ts
        lkey = str(turn.get("layout_key") or "single")

        if turn["decision"] != "focus":
            _emit_shot(ts, te, "wide", turn["speaker_id"], full_crop, turn["reason"], turn["confidence"], lkey)
            prev_speaker = None
            continue

        # 铁律 A：短插话 < 1.4s 绝不切特写，保持全景
        if dur < pol.minimum_turn_ms:
            _emit_shot(ts, te, "wide", turn["speaker_id"], full_crop, "brief_interjection_context", 0.82, lkey)
            continue

        # 铁律 B：新话题（落在章节起点）或开场先给 0.8s 全景建立空间再切特写
        cur = ts
        near_chapter = any(abs(cur - ch) <= 300 for ch in chapter_set)
        is_new_speaker_turn = (prev_speaker is None) or (turn["speaker_id"] != prev_speaker)
        if (near_chapter or (cur == 0 and is_new_speaker_turn)) and pol.establish_ms > 0:
            est_end = min(te, cur + pol.establish_ms)
            if (te - est_end) >= pol.minimum_turn_ms:
                _emit_shot(cur, est_end, "wide", turn["speaker_id"], full_crop, "establish_context", 0.90, lkey)
                cur = est_end

        # 铁律 C：连续特写满 20s 自动插入 2s 全景呼吸
        while cur < te:
            rem = te - cur
            if pol.context_every_ms > 0 and rem > pol.context_every_ms + pol.context_duration_ms + 800:
                focus_end = cur + pol.context_every_ms
                _emit_shot(
                    cur,
                    focus_end,
                    "focus",
                    turn["speaker_id"],
                    turn["crop_rect"],
                    turn["reason"],
                    turn["confidence"],
                    lkey,
                )
                breather_end = min(te, focus_end + pol.context_duration_ms)
                _emit_shot(
                    focus_end,
                    breather_end,
                    "wide",
                    turn["speaker_id"],
                    full_crop,
                    "conversation_context",
                    0.88,
                    lkey,
                )
                cur = breather_end
            else:
                _emit_shot(
                    cur,
                    te,
                    "focus",
                    turn["speaker_id"],
                    turn["crop_rect"],
                    turn["reason"],
                    turn["confidence"],
                    lkey,
                )
                cur = te

        prev_speaker = turn["speaker_id"]

    # 剥离内部 _layout_key 并重排编号确保首尾严密对齐 [0, safe_duration]
    cleaned_shots: list[dict[str, Any]] = []
    for idx, sh in enumerate(final_shots, start=1):
        entry = {k: v for k, v in sh.items() if not k.startswith("_")}
        entry["id"] = f"shot_{idx:04d}"
        cleaned_shots.append(entry)

    if cleaned_shots:
        cleaned_shots[0]["start_ms"] = 0
        cleaned_shots[-1]["end_ms"] = safe_duration

    return {
        "schema_version": SCHEMA_CAMERA_PLAN,
        "tier": "heavy-director",
        "input_video_sha256": input_video_sha256,
        "source_size": [src_w, src_h],
        "target_size": [int(target_size[0]), int(target_size[1])],
        "fps": round(float(fps), 4),
        "duration_ms": safe_duration,
        "manual_override": False,
        "policy": pol.to_contract_dict(),
        "roi_calibration": None,
        "shots": cleaned_shots,
        "review_ranges": review_ranges,
    }


__all__ = [
    "SCHEMA_CAMERA_PLAN",
    "HeavyDirectorPolicy",
    "build_heavy_director_plan",
    "compute_collision_safe_crop",
    "evaluate_window_evidence",
]
