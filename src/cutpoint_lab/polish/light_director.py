"""三档横转竖构图与双人访谈纯 FFmpeg 轻导播引擎（Layer 1 零重依赖）。

覆盖：
- 双人/多人访谈自动探测与激活决策（联动 brand_profile.camera）
- Tier 0 `center`：横片居中 + 安全区垫底，零 CV，保护 PPT/代码演示
- Tier 1 `light-director`：纯 Python stdlib + FFmpeg 10Hz 左右嘴部 ROI `tblend`/灰度帧差
  活动曲线 + 说话人相关性映射 + 防抽风迟滞状态机（FSM）
- 统一产出并通过 `talkcut.camera_plan/v1` 契约校验的 `camera_plan.json`
- 生成单遍 FFmpeg 构图/切镜滤镜图（支持 `<= 60` 段 split+concat 与 `> 60` 段逐帧表达式降级）
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
import math
from pathlib import Path
import statistics
import subprocess
from typing import Any

from ..contracts import SCHEMA_CAMERA_PLAN, validate_contract


@dataclass(frozen=True)
class LightDirectorPolicy:
    """Tier 1 轻导播防抽风迟滞状态机策略参数。"""

    sample_hz: float = 10.0
    min_shot_s: float = 2.2
    switch_confirm_s: float = 0.5
    lead_margin: float = 0.45
    both_active_tau: float = 0.85
    both_active_confirm_s: float = 0.6
    both_silent_tau: float = 0.15
    both_silent_confirm_s: float = 1.0
    establish_s: float = 0.8
    context_every_s: float = 20.0
    context_duration_s: float = 2.0
    cut_snap_s: float = 0.25
    speaker_corr_threshold: float = 0.35
    visual_weight: float = 0.65
    diar_weight: float = 0.35
    smooth_window: int = 5

    @classmethod
    def from_brand_profile(
        cls,
        brand_profile: Mapping[str, Any] | None = None,
    ) -> LightDirectorPolicy:
        """从 brand_profile.camera（及可选 light_policy 子节）构建策略。"""

        if not isinstance(brand_profile, Mapping):
            return cls()
        camera_cfg = brand_profile.get("camera")
        if not isinstance(camera_cfg, Mapping):
            return cls()

        kwargs: dict[str, Any] = {}
        min_shot_ms = camera_cfg.get("min_shot_ms")
        if isinstance(min_shot_ms, (int, float)) and not isinstance(min_shot_ms, bool) and min_shot_ms > 0:
            kwargs["min_shot_s"] = max(1.0, float(min_shot_ms) / 1000.0)

        breather_interval_ms = camera_cfg.get("breather_interval_ms")
        if (
            isinstance(breather_interval_ms, (int, float))
            and not isinstance(breather_interval_ms, bool)
            and breather_interval_ms > 0
        ):
            kwargs["context_every_s"] = max(5.0, float(breather_interval_ms) / 1000.0)

        breather_duration_ms = camera_cfg.get("breather_duration_ms")
        if (
            isinstance(breather_duration_ms, (int, float))
            and not isinstance(breather_duration_ms, bool)
            and breather_duration_ms > 0
        ):
            kwargs["context_duration_s"] = max(0.8, float(breather_duration_ms) / 1000.0)

        light_policy = camera_cfg.get("light_policy")
        if isinstance(light_policy, Mapping):
            valid_fields = {f for f in cls.__dataclass_fields__}
            for key, val in light_policy.items():
                if key in valid_fields and isinstance(val, (int, float)) and not isinstance(val, bool):
                    kwargs[key] = int(val) if key == "smooth_window" else float(val)

        return cls(**kwargs)

    def to_contract_dict(self) -> dict[str, float]:
        return {
            "min_shot_s": round(self.min_shot_s, 3),
            "switch_confirm_s": round(self.switch_confirm_s, 3),
            "establish_s": round(self.establish_s, 3),
            "context_every_s": round(self.context_every_s, 3),
            "context_duration_s": round(self.context_duration_s, 3),
            "both_active_tau": round(self.both_active_tau, 3),
            "both_silent_tau": round(self.both_silent_tau, 3),
        }


# ============ 几何与画幅辅助 ============


def even_floor(value: float) -> int:
    """向下取偶整数（不小于 0）。"""

    iv = int(math.floor(value))
    return max(0, iv - (iv % 2))


def even_round(value: float) -> int:
    """四舍五入至最近偶数（不小于 0）。"""

    iv = int(round(value))
    if iv % 2 != 0:
        iv = iv - 1 if iv > 0 else 0
    return max(0, iv)


def clamp_even_rect(
    x: float,
    y: float,
    w: float,
    h: float,
    src_w: int,
    src_h: int,
    *,
    min_size: int = 64,
) -> list[int]:
    """将裁切框规范化为偶数对齐、边界合法的 `[x, y, w, h]`。"""

    max_w = even_floor(src_w)
    max_h = even_floor(src_h)
    cw = max(min_size, min(max_w, even_round(w)))
    ch = max(min_size, min(max_h, even_round(h)))
    if cw % 2 != 0:
        cw = max(min_size, cw - 1)
    if ch % 2 != 0:
        ch = max(min_size, ch - 1)

    cx = even_round(x)
    cy = even_round(y)
    cx = max(0, min(max_w - cw, cx))
    cy = max(0, min(max_h - ch, cy))
    if cx % 2 != 0:
        cx = max(0, cx - 1)
    if cy % 2 != 0:
        cy = max(0, cy - 1)
    return [cx, cy, cw, ch]


def normalize_aspect_label(target_aspect: str) -> str:
    """统一画幅字符串表示（如 '9x16' -> '9:16'，'16x9' -> '16:9'）。"""

    raw = (target_aspect or "9:16").strip().lower().replace("x", ":")
    if raw in {"9:16", "portrait", "vertical"}:
        return "9:16"
    if raw in {"16:9", "landscape", "horizontal"}:
        return "16:9"
    if raw == "source":
        return "source"
    raise ValueError(f"不支持的目标画幅: {target_aspect!r}（仅支持 9:16 / 16:9 / source）")


def resolve_target_size(
    target_aspect: str,
    source_size: tuple[int, int] = (1920, 1080),
) -> tuple[int, int]:
    """根据目标画幅解析输出分辨率 `(width, height)`。"""

    norm = normalize_aspect_label(target_aspect)
    if norm == "9:16":
        return (1080, 1920)
    if norm == "16:9":
        return (1920, 1080)
    return (max(64, even_floor(source_size[0])), max(64, even_floor(source_size[1])))


def parse_calibrate_roi(
    spec: str,
    source_size: tuple[int, int],
) -> tuple[list[int], list[int]]:
    """解析 `--calibrate-roi Lx,Ly,Lw,Lh:Rx,Ry,Rw,Rh` 并做偶数与边界归一化。"""

    parts = [p.strip() for p in spec.split(":")]
    if len(parts) != 2:
        raise ValueError("ROI 校准格式必须为 'Lx,Ly,Lw,Lh:Rx,Ry,Rw,Rh'")

    rects: list[list[int]] = []
    for part in parts:
        nums = [n.strip() for n in part.split(",")]
        if len(nums) != 4:
            raise ValueError(f"ROI 框必须包含 4 个整数: {part!r}")
        vals = [int(n) for n in nums]
        rects.append(clamp_even_rect(vals[0], vals[1], vals[2], vals[3], source_size[0], source_size[1], min_size=16))
    return rects[0], rects[1]


def compute_side_crop_rects(
    source_size: tuple[int, int],
    left_roi: Sequence[int],
    right_roi: Sequence[int],
    target_size: tuple[int, int] = (1080, 1920),
) -> tuple[list[int], list[int]]:
    """基于左右嘴部 ROI 质心计算互不越过中线的单人竖屏特写裁切框。"""

    src_w, src_h = source_size
    tgt_w, tgt_h = target_size
    target_ar = tgt_w / max(1, tgt_h)

    # 竖屏特写框宽度：取 `src_h * target_ar` 与 `src_w * 0.50` 较小值，避免越过中线带入另一人肩膀
    half_w = even_floor(src_w / 2.0)
    ideal_w = even_round(src_h * target_ar)
    crop_w = max(64, min(ideal_w, half_w))
    crop_h = max(64, min(even_floor(src_h), even_round(crop_w / target_ar)))
    # 再反推确保严格偶数且不越界
    crop_w = min(half_w, max(64, even_floor(crop_w)))
    crop_h = min(even_floor(src_h), max(64, even_floor(crop_h)))

    lx_center = left_roi[0] + left_roi[2] / 2.0
    rx_center = right_roi[0] + right_roi[2] / 2.0
    ly_center = left_roi[1] + left_roi[3] / 2.0
    ry_center = right_roi[1] + right_roi[3] / 2.0

    # 左特写严格约束在 [0, half_w]
    left_x = even_round(lx_center - crop_w / 2.0)
    left_x = max(0, min(max(0, half_w - crop_w), left_x))
    left_y = even_round(ly_center - crop_h * 0.36)
    crop_left = clamp_even_rect(left_x, left_y, crop_w, crop_h, half_w, src_h)

    # 右特写严格约束在 [half_w, src_w]
    right_x = even_round(rx_center - crop_w / 2.0)
    right_x = max(half_w, min(even_floor(src_w) - crop_w, right_x))
    right_y = even_round(ry_center - crop_h * 0.36)
    crop_right = clamp_even_rect(right_x, right_y, crop_w, crop_h, src_w, src_h)
    if crop_right[0] < half_w:
        crop_right[0] = min(even_floor(src_w) - crop_right[2], half_w)

    return crop_left, crop_right


# ============ 2.1 双人访谈自动探测与激活策略 ============


def detect_framing_recommendation(
    source_size: tuple[int, int] | Mapping[str, Any],
    speakers: Sequence[Mapping[str, Any]] | str | None = None,
    target_aspect: str | Mapping[str, Any] | None = "9:16",
    brand_profile: Mapping[str, Any] | None = None,
    *,
    requested_framing: str = "auto",
    handoff: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """根据源画幅、说话人占比与品牌配置决策构图导播档位或生成确认提示。

    规则严格对齐 `04-polish-orchestrator-camera-qa-nle.md` §2.1：
    - 若传入 `handoff`（位置首参或 `handoff=` 关键字参数）且其 `x_multicam.picture_locked` 为真，
      直接返回 `recommend=False` / `recommended_tier="center"`，绝不对物理多机位锁版成片叠加虚拟裁切；
    - 过滤占比 < 8% 或累计时长 < 3000ms 的偶发杂音说话人；
    - 横屏（`width/height >= 1.2`）转 9:16 且检出 >=2 有效说话人：
      - 若 `brand_profile.camera.interview_auto_camera == True`：自动激活 `interview_default_tier`
        （>=3 人附带 `heavy-director` 升级提示）；
      - 若 `interview_auto_camera == False`：返回 `interview_camera_prompt` 请用户/Agent 确认；
    - 单人或原片本为竖屏：自动选 `center`；
    - 显式传入 `center`/`light-director`/`heavy-director` 时无条件服从。
    """

    handoff_obj: Mapping[str, Any] | None = handoff
    resolved_brand = brand_profile
    if isinstance(source_size, Mapping):
        handoff_obj = source_size
        edited_meta = handoff_obj.get("edited") if isinstance(handoff_obj.get("edited"), Mapping) else {}
        source_meta = handoff_obj.get("source") if isinstance(handoff_obj.get("source"), Mapping) else {}
        src_w = int(edited_meta.get("width") or source_meta.get("width") or 1920)
        src_h = int(edited_meta.get("height") or source_meta.get("height") or 1080)
        if isinstance(speakers, str):
            resolved_aspect = speakers
            if isinstance(target_aspect, Mapping) and resolved_brand is None:
                resolved_brand = target_aspect
            resolved_speakers: Sequence[Mapping[str, Any]] = handoff_obj.get("speakers") or ()
        else:
            resolved_speakers = speakers if speakers is not None else (handoff_obj.get("speakers") or ())
            resolved_aspect = str(target_aspect or "9:16") if isinstance(target_aspect, str) else "9:16"
    else:
        src_w, src_h = int(source_size[0]), int(source_size[1])
        resolved_speakers = speakers if isinstance(speakers, Sequence) and not isinstance(speakers, str) else ()
        resolved_aspect = str(target_aspect or "9:16") if isinstance(target_aspect, str) else "9:16"

    src_ar = src_w / max(1, src_h)
    norm_aspect = normalize_aspect_label(resolved_aspect)

    # 归一化说话人占比与时长，过滤偶发背景杂音说话人
    raw_totals = [int(s.get("total_ms", 0) or 0) for s in resolved_speakers if isinstance(s, Mapping)]
    sum_total = sum(v for v in raw_totals if v > 0)
    active_speakers: list[dict[str, Any]] = []
    for spk in resolved_speakers:
        if not isinstance(spk, Mapping):
            continue
        total_ms = int(spk.get("total_ms", 0) or 0)
        raw_ratio = spk.get("ratio")
        if isinstance(raw_ratio, (int, float)) and not isinstance(raw_ratio, bool):
            ratio = float(raw_ratio)
        elif sum_total > 0:
            ratio = total_ms / sum_total
        else:
            ratio = 0.0
        if ratio >= 0.08 and total_ms >= 3000:
            active_speakers.append(
                {
                    "speaker_id": str(spk.get("speaker_id") or f"spk_{len(active_speakers)}"),
                    "label": str(spk.get("label") or spk.get("speaker_id") or f"说话人{len(active_speakers) + 1}"),
                    "total_ms": total_ms,
                    "ratio": round(ratio, 4),
                }
            )

    active_speakers.sort(key=lambda item: item["total_ms"], reverse=True)
    is_landscape_to_portrait = (src_ar >= 1.2) and (norm_aspect == "9:16")
    is_multi_speaker = len(active_speakers) >= 2

    framing_req = (requested_framing or "auto").strip().lower()
    if framing_req not in {"auto", "center", "light-director", "heavy-director"}:
        raise ValueError(f"非法 framing 参数: {requested_framing!r}")

    # 物理多机位锁版保护：绝不在已锁画的多机位成片上叠加单机位虚拟裁切
    x_mc = handoff_obj.get("x_multicam") if isinstance(handoff_obj, Mapping) else None
    is_picture_locked = bool(
        (isinstance(x_mc, Mapping) and x_mc.get("picture_locked") is True)
        or (isinstance(handoff_obj, Mapping) and handoff_obj.get("picture_locked") is True)
    )
    if is_picture_locked and framing_req == "auto":
        return {
            "requested_framing": "auto",
            "selected_tier": "center",
            "recommended_tier": "center",
            "recommend": False,
            "picture_locked": True,
            "reason": "已由物理多机位导播锁版 (picture_locked)，跳过单机位虚拟裁切",
            "auto_activated": False,
            "needs_confirmation": False,
            "is_landscape_to_portrait": is_landscape_to_portrait,
            "is_multi_speaker": is_multi_speaker,
            "active_speakers": active_speakers,
            "upgrade_hint": None,
            "interview_camera_prompt": None,
        }

    camera_cfg = (
        resolved_brand.get("camera", {})
        if isinstance(resolved_brand, Mapping) and isinstance(resolved_brand.get("camera"), Mapping)
        else {}
    )
    interview_auto = bool(camera_cfg.get("interview_auto_camera", False))
    default_tier = str(camera_cfg.get("interview_default_tier", "light-director") or "light-director")
    if default_tier not in {"light-director", "heavy-director"}:
        default_tier = "light-director"

    # 显式指定档位时无条件服从
    if framing_req != "auto":
        return {
            "requested_framing": framing_req,
            "selected_tier": framing_req,
            "recommended_tier": framing_req,
            "auto_activated": False,
            "needs_confirmation": False,
            "is_landscape_to_portrait": is_landscape_to_portrait,
            "is_multi_speaker": is_multi_speaker,
            "active_speakers": active_speakers,
            "upgrade_hint": None,
            "interview_camera_prompt": None,
        }

    # 单人或非横转竖场景：默认 Tier 0 center，零 CV 开销
    if not (is_landscape_to_portrait and is_multi_speaker):
        return {
            "requested_framing": "auto",
            "selected_tier": "center",
            "recommended_tier": "center",
            "auto_activated": False,
            "needs_confirmation": False,
            "is_landscape_to_portrait": is_landscape_to_portrait,
            "is_multi_speaker": is_multi_speaker,
            "active_speakers": active_speakers,
            "upgrade_hint": None,
            "interview_camera_prompt": None,
        }

    # 横转竖 + >=2 有效说话人
    recommended_tier = "heavy-director" if len(active_speakers) >= 3 else default_tier
    upgrade_hint = (
        "检出 3 位及以上有效说话人，建议升级为 heavy-director（YuNet+Light-ASD 多人唇音导播）"
        if len(active_speakers) >= 3 and default_tier != "heavy-director"
        else None
    )

    if interview_auto:
        return {
            "requested_framing": "auto",
            "selected_tier": default_tier,
            "recommended_tier": recommended_tier,
            "auto_activated": True,
            "needs_confirmation": False,
            "is_landscape_to_portrait": True,
            "is_multi_speaker": True,
            "active_speakers": active_speakers,
            "upgrade_hint": upgrade_hint,
            "interview_camera_prompt": None,
        }

    speaker_summary = "、".join(
        f"{s['label']} ({int(round(s['ratio'] * 100))}%)" for s in active_speakers
    )
    prompt = {
        "kind": "interview_camera_prompt",
        "message": (
            f"检测到横屏转 9:16 竖屏且包含 {len(active_speakers)} 位有效说话人（{speaker_summary}），"
            "请选择导播构图档位："
        ),
        "recommended_tier": recommended_tier,
        "upgrade_hint": upgrade_hint,
        "speakers": active_speakers,
        "options": [
            {
                "tier": "light-director",
                "label": "极速双人切特写（light-director）",
                "description": "固定机位双人访谈首选，纯 FFmpeg 10Hz 嘴部帧差，零 PyTorch/OpenCV，20 秒级出片",
                "recommended": recommended_tier == "light-director",
            },
            {
                "tier": "heavy-director",
                "label": "精准唇音重导播（heavy-director）",
                "description": "适合变机位、走动或 3–4 人圆桌访谈，使用隔离 plugins/camera_cv (YuNet + Light-ASD)",
                "recommended": recommended_tier == "heavy-director",
            },
            {
                "tier": "center",
                "label": "横片居中保全景（center）",
                "description": "保持完整横屏画面居中 + 上下渐变安全区，绝不裁切 PPT/代码/同框画面",
                "recommended": False,
            },
        ],
    }

    return {
        "requested_framing": "auto",
        "selected_tier": "center",
        "recommended_tier": recommended_tier,
        "auto_activated": False,
        "needs_confirmation": True,
        "is_landscape_to_portrait": True,
        "is_multi_speaker": True,
        "active_speakers": active_speakers,
        "upgrade_hint": upgrade_hint,
        "interview_camera_prompt": prompt,
    }


# ============ 2.2 Tier 0: center 构图生成器 ============


def build_center_camera_plan(
    source_size: tuple[int, int],
    duration_ms: int,
    target_aspect: str = "9:16",
    *,
    fps: float = 30.0,
    input_video_sha256: str = "",
    brand_profile: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """生成 Tier 0 `center` 标准 `talkcut.camera_plan/v1`（零 CV，保全景）。"""

    src_w, src_h = int(source_size[0]), int(source_size[1])
    target_w, target_h = resolve_target_size(target_aspect, (src_w, src_h))
    norm_aspect = normalize_aspect_label(target_aspect)
    safe_duration = max(1, int(duration_ms))

    full_crop = clamp_even_rect(0, 0, src_w, src_h, src_w, src_h)
    src_ar = src_w / max(1, src_h)
    if norm_aspect == "9:16" and src_ar >= 1.05:
        render_style = "letterbox_center"
    elif norm_aspect == "9:16":
        render_style = "fill_portrait"
    else:
        render_style = "fill_landscape"

    policy = LightDirectorPolicy.from_brand_profile(brand_profile)
    plan: dict[str, Any] = {
        "schema_version": SCHEMA_CAMERA_PLAN,
        "tier": "center",
        "input_video_sha256": input_video_sha256,
        "source_size": [src_w, src_h],
        "target_size": [target_w, target_h],
        "fps": round(float(fps), 4),
        "duration_ms": safe_duration,
        "manual_override": False,
        "policy": policy.to_contract_dict(),
        "roi_calibration": None,
        "shots": [
            {
                "id": "shot_0001",
                "start_ms": 0,
                "end_ms": safe_duration,
                "mode": "wide",
                "speaker_id": None,
                "crop_rect": full_crop,
                "render_style": render_style,
                "shot_reason": "center_static",
                "confidence": 1.0,
            }
        ],
        "review_ranges": [],
    }
    errors = validate_camera_plan(plan)
    if errors:
        raise ValueError(f"生成的 center camera_plan 未通过契约校验: {'; '.join(errors)}")
    return plan


# ============ 2.3 Tier 1: light-director 算法流水线 ============


def _default_mouth_rois(source_size: tuple[int, int]) -> tuple[list[int], list[int]]:
    """当视频过短或静态无运动时的合理双人默认嘴部 ROI 兜底。"""

    src_w, src_h = source_size
    roi_w = max(32, even_round(src_w * 0.14))
    roi_h = max(32, even_round(src_h * 0.20))
    left_roi = clamp_even_rect(src_w * 0.25 - roi_w / 2, src_h * 0.44 - roi_h / 2, roi_w, roi_h, src_w, src_h, min_size=16)
    right_roi = clamp_even_rect(src_w * 0.75 - roi_w / 2, src_h * 0.44 - roi_h / 2, roi_w, roi_h, src_w, src_h, min_size=16)
    return left_roi, right_roi


def locate_mouth_rois_from_grid_energy(
    left_grid: Sequence[Sequence[float]],
    right_grid: Sequence[Sequence[float]],
    source_size: tuple[int, int],
) -> tuple[list[int], list[int]]:
    """根据左右 4×4 网格运动能量峰值质心定位双人嘴部 ROI（纯函数，易于单测）。"""

    src_w, src_h = source_size
    roi_w = max(32, even_round(src_w * 0.12))
    roi_h = max(32, even_round(src_h * 0.18))

    def _peak_center(
        grid: Sequence[Sequence[float]],
        x_min_ratio: float,
        x_max_ratio: float,
        y_min_ratio: float,
        y_max_ratio: float,
    ) -> tuple[float, float]:
        rows = len(grid)
        cols = len(grid[0]) if rows > 0 else 0
        if rows == 0 or cols == 0:
            return ((x_min_ratio + x_max_ratio) / 2.0 * src_w, (y_min_ratio + y_max_ratio) / 2.0 * src_h)

        total_w = 0.0
        acc_c = 0.0
        acc_r = 0.0
        max_val = max(max(row) for row in grid) if rows > 0 else 0.0
        if max_val <= 1e-9:
            return ((x_min_ratio + x_max_ratio) / 2.0 * src_w, (y_min_ratio + y_max_ratio) / 2.0 * src_h)

        # 对高于峰值 50% 的网格做加权质心，稳定抗单点抖动
        threshold = max_val * 0.50
        for r, row in enumerate(grid):
            for c, val in enumerate(row):
                if val >= threshold:
                    total_w += val
                    acc_r += (r + 0.5) * val
                    acc_c += (c + 0.5) * val

        norm_c = (acc_c / total_w) / cols if total_w > 0 else 0.5
        norm_r = (acc_r / total_w) / rows if total_w > 0 else 0.5
        cx = (x_min_ratio + norm_c * (x_max_ratio - x_min_ratio)) * src_w
        cy = (y_min_ratio + norm_r * (y_max_ratio - y_min_ratio)) * src_h
        return (cx, cy)

    lx, ly = _peak_center(left_grid, 0.10, 0.45, 0.20, 0.70)
    rx, ry = _peak_center(right_grid, 0.55, 0.90, 0.20, 0.70)

    left_roi = clamp_even_rect(lx - roi_w / 2.0, ly - roi_h / 2.0, roi_w, roi_h, src_w, src_h, min_size=16)
    right_roi = clamp_even_rect(rx - roi_w / 2.0, ry - roi_h / 2.0, roi_w, roi_h, src_w, src_h, min_size=16)
    return left_roi, right_roi


def auto_calibrate_mouth_rois(
    video_path: str | Path,
    source_size: tuple[int, int],
    duration_ms: int,
    *,
    ffmpeg_bin: str = "ffmpeg",
) -> dict[str, Any]:
    """Step 1：通过轻量 FFmpeg 4Hz 320×180 灰度 `tblend` 帧差网格扫描自动定位双人嘴部 ROI。"""

    vpath = Path(video_path)
    scan_w, scan_h = 320, 180
    frame_bytes = scan_w * scan_h
    sample_sec = min(15.0, max(1.0, duration_ms / 1000.0))

    # 使用 tblend=all_mode=difference 直接由 FFmpeg 输出相邻帧绝对差灰度图
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-v",
        "error",
        "-t",
        f"{sample_sec:.3f}",
        "-i",
        str(vpath),
        "-an",
        "-sn",
        "-vf",
        f"fps=4,scale={scan_w}:{scan_h},format=gray,tblend=all_mode=difference",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "gray",
        "-",
    ]
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        left_roi, right_roi = _default_mouth_rois(source_size)
        return {
            "method": "default_fallback",
            "left_mouth_roi": left_roi,
            "right_mouth_roi": right_roi,
        }

    raw = proc.stdout or b""
    n_frames = len(raw) // frame_bytes
    if proc.returncode != 0 or n_frames < 1:
        left_roi, right_roi = _default_mouth_rois(source_size)
        return {
            "method": "default_fallback",
            "left_mouth_roi": left_roi,
            "right_mouth_roi": right_roi,
        }

    # 累积时间热力图到左右 4×4 区域（左：10%..45%W × 20%..70%H；右：55%..90%W × 20%..70%H）
    lx0, lx1 = int(scan_w * 0.10), int(scan_w * 0.45)
    rx0, rx1 = int(scan_w * 0.55), int(scan_w * 0.90)
    y0, y1 = int(scan_h * 0.20), int(scan_h * 0.70)
    cell_h = max(1, (y1 - y0) // 4)
    l_cell_w = max(1, (lx1 - lx0) // 4)
    r_cell_w = max(1, (rx1 - rx0) // 4)

    left_grid = [[0.0] * 4 for _ in range(4)]
    right_grid = [[0.0] * 4 for _ in range(4)]

    mv = memoryview(raw)
    for fi in range(n_frames):
        frame = mv[fi * frame_bytes : (fi + 1) * frame_bytes]
        for gr in range(4):
            ry_start = y0 + gr * cell_h
            ry_end = min(y1, ry_start + cell_h)
            for row_y in range(ry_start, ry_end):
                row_off = row_y * scan_w
                for gc in range(4):
                    lc_s = lx0 + gc * l_cell_w
                    lc_e = min(lx1, lc_s + l_cell_w)
                    left_grid[gr][gc] += sum(frame[row_off + lc_s : row_off + lc_e])

                    rc_s = rx0 + gc * r_cell_w
                    rc_e = min(rx1, rc_s + r_cell_w)
                    right_grid[gr][gc] += sum(frame[row_off + rc_s : row_off + rc_e])

    left_roi, right_roi = locate_mouth_rois_from_grid_energy(left_grid, right_grid, source_size)
    return {
        "method": "auto_grid_motion",
        "left_mouth_roi": left_roi,
        "right_mouth_roi": right_roi,
    }


def extract_mouth_activity_curves(
    video_path: str | Path,
    left_roi: Sequence[int],
    right_roi: Sequence[int],
    *,
    sample_hz: float = 10.0,
    ffmpeg_bin: str = "ffmpeg",
) -> tuple[list[float], list[float]]:
    """Step 2：单遍 FFmpeg 提取 10Hz 左右嘴部 ROI（64×48 拼 128×48）`tblend` 灰度帧差活动曲线。"""

    lx, ly, lw, lh = (int(v) for v in left_roi)
    rx, ry, rw, rh = (int(v) for v in right_roi)
    patch_w, patch_h = 64, 48
    frame_w = patch_w * 2
    frame_bytes = frame_w * patch_h
    patch_pixels = float(patch_w * patch_h)

    filter_complex = (
        f"[0:v]fps={sample_hz:.3f},format=gray,tblend=all_mode=difference,split=2[a][b];"
        f"[a]crop={lw}:{lh}:{lx}:{ly},scale={patch_w}:{patch_h}[la];"
        f"[b]crop={rw}:{rh}:{rx}:{ry},scale={patch_w}:{patch_h}[ra];"
        "[la][ra]hstack=inputs=2[out]"
    )
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-v",
        "error",
        "-i",
        str(video_path),
        "-an",
        "-sn",
        "-filter_complex",
        filter_complex,
        "-map",
        "[out]",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "gray",
        "-",
    ]
    proc = subprocess.run(
        cmd,
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=300,
    )
    if proc.returncode != 0:
        err = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"FFmpeg 嘴部帧差提取失败 (exit={proc.returncode}): {err}")

    raw = proc.stdout or b""
    n_frames = len(raw) // frame_bytes
    if n_frames == 0:
        return [0.0], [0.0]

    # tblend=all_mode=difference 从第 2 帧开始产出差分，前置 0.0 与首帧对齐
    energy_l: list[float] = [0.0]
    energy_r: list[float] = [0.0]
    mv = memoryview(raw)
    for fi in range(n_frames):
        base = fi * frame_bytes
        sum_l = 0
        sum_r = 0
        for row_y in range(patch_h):
            off = base + row_y * frame_w
            sum_l += sum(mv[off : off + patch_w])
            sum_r += sum(mv[off + patch_w : off + frame_w])
        energy_l.append(sum_l / patch_pixels)
        energy_r.append(sum_r / patch_pixels)

    return energy_l, energy_r


def smooth_moving_average(values: Sequence[float], window: int = 5) -> list[float]:
    """对称滑动均值平滑（默认 5 帧 = 0.5s @ 10Hz）。"""

    n = len(values)
    if n == 0:
        return []
    w = max(1, int(window))
    if w == 1:
        return [float(v) for v in values]

    half = w // 2
    prefix = [0.0] * (n + 1)
    for i, v in enumerate(values):
        prefix[i + 1] = prefix[i] + float(v)

    out: list[float] = []
    for i in range(n):
        lo = max(0, i - half)
        hi = min(n, i + half + 1)
        out.append((prefix[hi] - prefix[lo]) / max(1, hi - lo))
    return out


def normalize_activity_curve(
    raw_values: Sequence[float],
    *,
    smooth_window: int = 5,
) -> list[float]:
    """5 帧滑动均值 + 基于底噪基线与 MAD 的稳健归一化，消除左右灯光/背景纹理差异。

    静默段映射到接近 `0.0`（`<= 0.15`），正常开口活动映射到 `~1.0`（`>= 0.85`）。
    """

    smoothed = smooth_moving_average(raw_values, window=smooth_window)
    n = len(smoothed)
    if n == 0:
        return []

    sorted_vals = sorted(smoothed)
    med = statistics.median(sorted_vals)
    abs_devs = sorted(abs(v - med) for v in sorted_vals)
    mad = statistics.median(abs_devs)

    p15 = sorted_vals[min(n - 1, int(n * 0.15))]
    p90 = sorted_vals[min(n - 1, int(n * 0.90))]
    span = p90 - p15
    robust_scale = max(1.4826 * mad, span * 0.85)
    if robust_scale <= 1e-6:
        # 全程几乎静止：若整体能量本身极低则全 0，否则按均值微弱响应
        return [0.0 for _ in smoothed]

    baseline = p15
    out: list[float] = []
    for v in smoothed:
        norm = max(0.0, (v - baseline) / robust_scale)
        out.append(round(min(2.0, norm), 6))
    return out


def correlate_speakers_to_sides(
    z_left: Sequence[float],
    z_right: Sequence[float],
    speakers: Sequence[Mapping[str, Any]],
    *,
    sample_hz: float = 10.0,
    corr_threshold: float = 0.35,
) -> dict[str, str]:
    """Step 3：利用 `handoff.json` 说话人独占时段与左右活动差分建立 `{speaker_id -> left|right}` 映射。"""

    n = min(len(z_left), len(z_right))
    if n == 0 or not speakers:
        return {}

    # 按有效发言时长取前 2 位主说话人
    candidates: list[tuple[str, int, list[tuple[int, int]]]] = []
    for spk in speakers:
        if not isinstance(spk, Mapping):
            continue
        sid = str(spk.get("speaker_id") or "").strip()
        if not sid:
            continue
        turns: list[tuple[int, int]] = []
        raw_turns = spk.get("turns")
        if isinstance(raw_turns, Sequence):
            for t in raw_turns:
                if isinstance(t, Mapping):
                    s = int(t.get("start_ms", 0) or 0)
                    e = int(t.get("end_ms", 0) or 0)
                    if e > s:
                        turns.append((s, e))
        total_ms = int(spk.get("total_ms", 0) or sum(e - s for s, e in turns))
        if turns and total_ms >= 1000:
            candidates.append((sid, total_ms, turns))

    candidates.sort(key=lambda item: item[1], reverse=True)
    if len(candidates) < 2:
        return {}

    spk_a, _, turns_a = candidates[0]
    spk_b, _, turns_b = candidates[1]

    def _mask_frames(turns: list[tuple[int, int]]) -> set[int]:
        idxs: set[int] = set()
        for s_ms, e_ms in turns:
            i0 = max(0, int(math.floor(s_ms * sample_hz / 1000.0)))
            i1 = min(n, int(math.ceil(e_ms * sample_hz / 1000.0)))
            idxs.update(range(i0, i1))
        return idxs

    frames_a = _mask_frames(turns_a)
    frames_b = _mask_frames(turns_b)
    only_a = sorted(frames_a - frames_b)
    only_b = sorted(frames_b - frames_a)
    if not only_a or not only_b:
        return {}

    bias_a = sum(z_left[i] - z_right[i] for i in only_a) / len(only_a)
    bias_b = sum(z_left[i] - z_right[i] for i in only_b) / len(only_b)

    if (bias_a * bias_b < 0) and abs(bias_a - bias_b) >= corr_threshold:
        if bias_a > 0:
            return {spk_a: "left", spk_b: "right"}
        return {spk_a: "right", spk_b: "left"}
    return {}


def fuse_visual_and_diarization(
    z_left: Sequence[float],
    z_right: Sequence[float],
    speakers: Sequence[Mapping[str, Any]],
    speaker_side_map: Mapping[str, str],
    *,
    sample_hz: float = 10.0,
    visual_weight: float = 0.65,
    diar_weight: float = 0.35,
) -> tuple[list[float], list[float]]:
    """按 `0.65 * visual + 0.35 * diar_bonus` 融合视觉帧差与说话人归属先验。"""

    n = min(len(z_left), len(z_right))
    if not speaker_side_map:
        return ([float(z_left[i]) for i in range(n)], [float(z_right[i]) for i in range(n)])

    diar_l = [0.0] * n
    diar_r = [0.0] * n
    for spk in speakers:
        if not isinstance(spk, Mapping):
            continue
        sid = str(spk.get("speaker_id") or "")
        side = speaker_side_map.get(sid)
        if side not in {"left", "right"}:
            continue
        turns = spk.get("turns")
        if not isinstance(turns, Sequence):
            continue
        target_arr = diar_l if side == "left" else diar_r
        for t in turns:
            if not isinstance(t, Mapping):
                continue
            s_ms = int(t.get("start_ms", 0) or 0)
            e_ms = int(t.get("end_ms", 0) or 0)
            i0 = max(0, int(math.floor(s_ms * sample_hz / 1000.0)))
            i1 = min(n, int(math.ceil(e_ms * sample_hz / 1000.0)))
            for idx in range(i0, i1):
                target_arr[idx] = 1.0

    fused_l = [round(visual_weight * float(z_left[i]) + diar_weight * diar_l[i], 6) for i in range(n)]
    fused_r = [round(visual_weight * float(z_right[i]) + diar_weight * diar_r[i], 6) for i in range(n)]
    return fused_l, fused_r


def run_light_director_fsm(
    scores_left: Sequence[float],
    scores_right: Sequence[float],
    *,
    duration_ms: int,
    source_size: tuple[int, int],
    target_size: tuple[int, int] = (1080, 1920),
    crop_left: Sequence[int] | None = None,
    crop_right: Sequence[int] | None = None,
    cuts_ms: Sequence[int] = (),
    chapter_starts_ms: Sequence[int] = (),
    speaker_side_map: Mapping[str, str] | None = None,
    policy: LightDirectorPolicy | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Step 4：防抽风迟滞导播状态机（WIDE / LEFT / RIGHT），产出合法连续镜头表与预警区间。

    强制不变量：
    - 开场与章节切换后前 `establish_s`（0.8s）保持 `WIDE` 建立空间关系；
    - 常规镜头驻留时长 `>= min_shot_s`（2.2s），绝不闪切；
    - 切换目标需领先 `>= lead_margin`（0.45）且持续 `>= switch_confirm_s`（0.5s）；
    - 双侧同时活跃持续 `>= 0.6s` 退回 `WIDE` 并记入 `review_ranges[]`（`ambiguous_activity`）；
    - 双侧静默持续 `>= 1.0s` 退回 `WIDE`；
    - 单人连续特写满 `context_every_s`（20s）强制回切 `context_duration_s`（2s）全景呼吸；
    - 切点落在 `cuts_ms ± 250ms` 内时吸附到硬切接缝。
    """

    pol = policy or LightDirectorPolicy()
    safe_duration = max(1, int(duration_ms))
    src_w, src_h = int(source_size[0]), int(source_size[1])
    full_crop = clamp_even_rect(0, 0, src_w, src_h, src_w, src_h)

    if crop_left is None or crop_right is None:
        default_l_roi, default_r_roi = _default_mouth_rois((src_w, src_h))
        auto_cl, auto_cr = compute_side_crop_rects((src_w, src_h), default_l_roi, default_r_roi, target_size)
        rect_left = list(crop_left) if crop_left is not None else auto_cl
        rect_right = list(crop_right) if crop_right is not None else auto_cr
    else:
        rect_left = clamp_even_rect(crop_left[0], crop_left[1], crop_left[2], crop_left[3], src_w, src_h)
        rect_right = clamp_even_rect(crop_right[0], crop_right[1], crop_right[2], crop_right[3], src_w, src_h)

    side_to_speaker: dict[str, str | None] = {"left": None, "right": None}
    if speaker_side_map:
        for sid, side in speaker_side_map.items():
            if side in {"left", "right"} and side_to_speaker[side] is None:
                side_to_speaker[side] = str(sid)

    dt = 1.0 / max(1.0, pol.sample_hz)
    n = min(len(scores_left), len(scores_right))
    if n == 0:
        return (
            [
                {
                    "id": "shot_0001",
                    "start_ms": 0,
                    "end_ms": safe_duration,
                    "mode": "wide",
                    "speaker_id": None,
                    "crop_rect": full_crop,
                    "render_style": "letterbox_center",
                    "shot_reason": "empty_curve_wide",
                    "confidence": 1.0,
                }
            ],
            [],
        )

    # 章节建立空间关系区间（含 t=0 开场）
    establish_windows: list[tuple[float, float]] = [(0.0, pol.establish_s)]
    for ch_ms in chapter_starts_ms:
        ch_s = max(0.0, float(ch_ms) / 1000.0)
        if ch_s > 0.0:
            establish_windows.append((ch_s, ch_s + pol.establish_s))

    def _in_establish_window(t_sec: float) -> bool:
        return any(w_s <= t_sec < w_e for w_s, w_e in establish_windows)

    state = "WIDE"
    shot_start_idx = 0
    shot_reason = "establish_context"
    # 当前镜头最小驻留时长（开场/章节建立用 establish_s，全景呼吸用 context_duration_s，常规用 min_shot_s）
    current_min_hold_s = pol.establish_s
    continuous_focus_s = 0.0

    # 确认计数器（以秒累计）
    lead_side: str | None = None
    lead_dur_s = 0.0
    both_active_dur_s = 0.0
    both_silent_dur_s = 0.0

    raw_segments: list[dict[str, Any]] = []
    review_ranges: list[dict[str, Any]] = []
    both_active_span_start: int | None = None

    def _flush_segment(end_idx: int) -> None:
        if end_idx <= shot_start_idx:
            return
        seg_l = [float(scores_left[k]) for k in range(shot_start_idx, end_idx)]
        seg_r = [float(scores_right[k]) for k in range(shot_start_idx, end_idx)]
        if state == "LEFT":
            diff_avg = sum(a - b for a, b in zip(seg_l, seg_r)) / max(1, len(seg_l))
            conf = max(0.55, min(0.98, 0.70 + 0.25 * max(0.0, diff_avg)))
        elif state == "RIGHT":
            diff_avg = sum(b - a for a, b in zip(seg_l, seg_r)) / max(1, len(seg_l))
            conf = max(0.55, min(0.98, 0.70 + 0.25 * max(0.0, diff_avg)))
        else:
            conf = 0.85 if shot_reason != "both_active_wide" else 0.72

        raw_segments.append(
            {
                "state": state,
                "start_ms": int(round(shot_start_idx * dt * 1000.0)),
                "end_ms": int(round(end_idx * dt * 1000.0)),
                "shot_reason": shot_reason,
                "confidence": round(conf, 3),
            }
        )

    def _transition_to(new_state: str, idx: int, reason: str, min_hold_s: float) -> None:
        nonlocal state, shot_start_idx, shot_reason, current_min_hold_s, continuous_focus_s
        nonlocal lead_side, lead_dur_s, both_active_dur_s, both_silent_dur_s
        if new_state == state and reason == shot_reason:
            return
        _flush_segment(idx)
        state = new_state
        shot_start_idx = idx
        shot_reason = reason
        current_min_hold_s = min_hold_s
        if new_state == "WIDE":
            continuous_focus_s = 0.0
        lead_side = None
        lead_dur_s = 0.0
        both_active_dur_s = 0.0
        both_silent_dur_s = 0.0

    for i in range(n):
        t_s = i * dt
        sl = float(scores_left[i])
        sr = float(scores_right[i])

        # 更新连续特写计时
        if state in {"LEFT", "RIGHT"}:
            continuous_focus_s += dt
        else:
            continuous_focus_s = 0.0

        is_both_active = (sl >= pol.both_active_tau) and (sr >= pol.both_active_tau)
        is_both_silent = (sl <= pol.both_silent_tau) and (sr <= pol.both_silent_tau)

        # 追踪重叠活跃区间（供 review_ranges 输出）
        if is_both_active:
            both_active_dur_s += dt
            if both_active_span_start is None:
                both_active_span_start = i
        else:
            if both_active_span_start is not None and both_active_dur_s >= pol.both_active_confirm_s:
                r_start = int(round(both_active_span_start * dt * 1000.0))
                r_end = int(round(i * dt * 1000.0))
                if r_end > r_start:
                    review_ranges.append(
                        {
                            "start_ms": r_start,
                            "end_ms": r_end,
                            "speaker_id": None,
                            "reason": "ambiguous_activity",
                            "fallback_mode": "wide",
                        }
                    )
            both_active_span_start = None
            both_active_dur_s = 0.0

        if is_both_silent:
            both_silent_dur_s += dt
        else:
            both_silent_dur_s = 0.0

        # 计算单侧领先候选
        instant_lead: str | None = None
        if not is_both_active and not is_both_silent:
            if (sl - sr) >= pol.lead_margin and sl > pol.both_silent_tau:
                instant_lead = "LEFT"
            elif (sr - sl) >= pol.lead_margin and sr > pol.both_silent_tau:
                instant_lead = "RIGHT"

        if instant_lead is not None and instant_lead == lead_side:
            lead_dur_s += dt
        elif instant_lead is not None:
            lead_side = instant_lead
            lead_dur_s = dt
        else:
            lead_side = None
            lead_dur_s = 0.0

        elapsed_s = (i - shot_start_idx) * dt

        # 规则 1：章节/开场建立区间强制保持 WIDE（已满足当前最小驻留后切回）
        if _in_establish_window(t_s):
            if state != "WIDE" and elapsed_s >= current_min_hold_s - 1e-9:
                _transition_to("WIDE", i, "establish_context", pol.establish_s)
            continue

        # 规则 2：未满当前镜头最短驻留时长（min_shot_s / establish_s / context_duration_s），禁止切换
        if elapsed_s + 1e-9 < current_min_hold_s:
            continue

        # 规则 3：单人连续特写满 context_every_s (20s) → 强制切 2s 全景呼吸
        if state in {"LEFT", "RIGHT"} and continuous_focus_s + 1e-9 >= pol.context_every_s:
            _transition_to("WIDE", i, "conversation_context", pol.context_duration_s)
            continue

        # 规则 4：双侧同时开口 → 保守退回 WIDE
        if state in {"LEFT", "RIGHT"} and both_active_dur_s + 1e-9 >= pol.both_active_confirm_s:
            _transition_to("WIDE", i, "both_active_wide", pol.min_shot_s)
            continue

        # 规则 5：双侧静默 → 保守退回 WIDE
        if state in {"LEFT", "RIGHT"} and both_silent_dur_s + 1e-9 >= pol.both_silent_confirm_s:
            _transition_to("WIDE", i, "silence_wide", pol.min_shot_s)
            continue

        # 规则 6：单侧持续领先 >= switch_confirm_s → 切向目标侧特写
        if (
            lead_side is not None
            and lead_side != state
            and lead_dur_s + 1e-9 >= pol.switch_confirm_s
        ):
            _transition_to(lead_side, i, "audio_visual_match", pol.min_shot_s)

    # 收尾闭合当前段与未闭合的重叠活跃区间
    _flush_segment(n)
    if both_active_span_start is not None and both_active_dur_s >= pol.both_active_confirm_s:
        r_start = int(round(both_active_span_start * dt * 1000.0))
        r_end = min(safe_duration, int(round(n * dt * 1000.0)))
        if r_end > r_start:
            review_ranges.append(
                {
                    "start_ms": r_start,
                    "end_ms": r_end,
                    "speaker_id": None,
                    "reason": "ambiguous_activity",
                    "fallback_mode": "wide",
                }
            )

    # 强制严格对齐 [0, duration_ms]
    if not raw_segments:
        raw_segments = [
            {
                "state": "WIDE",
                "start_ms": 0,
                "end_ms": safe_duration,
                "shot_reason": "center_static",
                "confidence": 1.0,
            }
        ]
    else:
        raw_segments[0]["start_ms"] = 0
        raw_segments[-1]["end_ms"] = safe_duration

    # 裁剪可能超过 safe_duration 的尾部段
    trimmed: list[dict[str, Any]] = []
    for seg in raw_segments:
        s_ms = max(0, min(safe_duration, int(seg["start_ms"])))
        e_ms = max(0, min(safe_duration, int(seg["end_ms"])))
        if e_ms > s_ms:
            trimmed.append({**seg, "start_ms": s_ms, "end_ms": e_ms})
    if trimmed:
        trimmed[0]["start_ms"] = 0
        trimmed[-1]["end_ms"] = safe_duration

    # 硬切接缝吸附（±cut_snap_s，默认 ±250ms）
    snap_tol_ms = int(round(pol.cut_snap_s * 1000.0))
    sorted_cuts = sorted({int(c) for c in cuts_ms if 0 < int(c) < safe_duration})
    if sorted_cuts and len(trimmed) > 1 and snap_tol_ms > 0:
        for idx in range(len(trimmed) - 1):
            boundary = trimmed[idx]["end_ms"]
            best_cut: int | None = None
            best_dist = snap_tol_ms + 1
            for c_ms in sorted_cuts:
                dist = abs(c_ms - boundary)
                if dist <= snap_tol_ms and dist < best_dist:
                    best_cut = c_ms
                    best_dist = dist
            if best_cut is not None:
                prev_start = trimmed[idx]["start_ms"]
                next_end = trimmed[idx + 1]["end_ms"]
                if best_cut - prev_start >= 400 and next_end - best_cut >= 400:
                    trimmed[idx]["end_ms"] = best_cut
                    trimmed[idx + 1]["start_ms"] = best_cut

    # 构造标准 shots 并合并属性完全一致的相邻段
    shots: list[dict[str, Any]] = []
    for seg in trimmed:
        st = seg["state"]
        if st == "LEFT":
            mode = "focus"
            crop_rect = list(rect_left)
            render_style = "fill_portrait"
            speaker_id = side_to_speaker.get("left") or "left_speaker"
        elif st == "RIGHT":
            mode = "focus"
            crop_rect = list(rect_right)
            render_style = "fill_portrait"
            speaker_id = side_to_speaker.get("right") or "right_speaker"
        else:
            mode = "wide"
            crop_rect = list(full_crop)
            render_style = "letterbox_center"
            speaker_id = None

        if (
            shots
            and shots[-1]["mode"] == mode
            and shots[-1]["crop_rect"] == crop_rect
            and shots[-1]["speaker_id"] == speaker_id
            and shots[-1]["shot_reason"] == seg["shot_reason"]
        ):
            shots[-1]["end_ms"] = seg["end_ms"]
        else:
            shots.append(
                {
                    "id": f"shot_{len(shots) + 1:04d}",
                    "start_ms": seg["start_ms"],
                    "end_ms": seg["end_ms"],
                    "mode": mode,
                    "speaker_id": speaker_id,
                    "crop_rect": crop_rect,
                    "render_style": render_style,
                    "shot_reason": seg["shot_reason"],
                    "confidence": seg["confidence"],
                }
            )

    # 尾段防短尾巴（若最后一段 < 500ms 且存在前段，则并入前段避免末帧闪切）
    if len(shots) >= 2 and (shots[-1]["end_ms"] - shots[-1]["start_ms"]) < 500:
        shots[-2]["end_ms"] = shots[-1]["end_ms"]
        shots.pop()

    # 重新编号确保顺序严格递增
    for idx, shot in enumerate(shots):
        shot["id"] = f"shot_{idx + 1:04d}"

    return shots, review_ranges


def generate_light_director_plan(
    video_path: str | Path,
    source_size: tuple[int, int],
    duration_ms: int,
    *,
    target_aspect: str = "9:16",
    fps: float = 30.0,
    input_video_sha256: str = "",
    speakers: Sequence[Mapping[str, Any]] = (),
    cuts_ms: Sequence[int] = (),
    chapters: Sequence[Mapping[str, Any]] = (),
    brand_profile: Mapping[str, Any] | None = None,
    calibrate_roi: str | None = None,
    ffmpeg_bin: str = "ffmpeg",
) -> dict[str, Any]:
    """端到端执行 Tier 1 `light-director` 并返回已通过契约校验的 `talkcut.camera_plan/v1`。"""

    src_w, src_h = int(source_size[0]), int(source_size[1])
    target_size = resolve_target_size(target_aspect, (src_w, src_h))
    policy = LightDirectorPolicy.from_brand_profile(brand_profile)

    if calibrate_roi:
        left_roi, right_roi = parse_calibrate_roi(calibrate_roi, (src_w, src_h))
        roi_cal = {
            "method": "manual_calibrate_roi",
            "left_mouth_roi": left_roi,
            "right_mouth_roi": right_roi,
        }
    else:
        roi_cal = auto_calibrate_mouth_rois(video_path, (src_w, src_h), duration_ms, ffmpeg_bin=ffmpeg_bin)
        left_roi = roi_cal["left_mouth_roi"]
        right_roi = roi_cal["right_mouth_roi"]

    crop_left, crop_right = compute_side_crop_rects((src_w, src_h), left_roi, right_roi, target_size)

    raw_l, raw_r = extract_mouth_activity_curves(
        video_path,
        left_roi,
        right_roi,
        sample_hz=policy.sample_hz,
        ffmpeg_bin=ffmpeg_bin,
    )
    z_l = normalize_activity_curve(raw_l, smooth_window=policy.smooth_window)
    z_r = normalize_activity_curve(raw_r, smooth_window=policy.smooth_window)

    speaker_side_map = correlate_speakers_to_sides(
        z_l,
        z_r,
        speakers,
        sample_hz=policy.sample_hz,
        corr_threshold=policy.speaker_corr_threshold,
    )
    fused_l, fused_r = fuse_visual_and_diarization(
        z_l,
        z_r,
        speakers,
        speaker_side_map,
        sample_hz=policy.sample_hz,
        visual_weight=policy.visual_weight,
        diar_weight=policy.diar_weight,
    )

    chapter_starts = [
        int(ch.get("start_ms", 0) or 0)
        for ch in chapters
        if isinstance(ch, Mapping) and int(ch.get("start_ms", 0) or 0) > 0
    ]

    shots, review_ranges = run_light_director_fsm(
        fused_l,
        fused_r,
        duration_ms=duration_ms,
        source_size=(src_w, src_h),
        target_size=target_size,
        crop_left=crop_left,
        crop_right=crop_right,
        cuts_ms=cuts_ms,
        chapter_starts_ms=chapter_starts,
        speaker_side_map=speaker_side_map,
        policy=policy,
    )

    roi_cal["speaker_side_map"] = speaker_side_map
    roi_cal["crop_left"] = crop_left
    roi_cal["crop_right"] = crop_right

    plan: dict[str, Any] = {
        "schema_version": SCHEMA_CAMERA_PLAN,
        "tier": "light-director",
        "input_video_sha256": input_video_sha256,
        "source_size": [src_w, src_h],
        "target_size": [target_size[0], target_size[1]],
        "fps": round(float(fps), 4),
        "duration_ms": max(1, int(duration_ms)),
        "manual_override": False,
        "policy": policy.to_contract_dict(),
        "roi_calibration": roi_cal,
        "shots": shots,
        "review_ranges": review_ranges,
    }
    errors = validate_camera_plan(plan)
    if errors:
        raise ValueError(f"生成的 light-director camera_plan 未通过契约校验: {'; '.join(errors)}")
    return plan


# ============ 2.5 契约校验与 FFmpeg 构图滤镜生成 ============


def validate_camera_plan(plan: Mapping[str, Any]) -> list[str]:
    """强校验 `talkcut.camera_plan/v1`（含人工微调后的边界、偶数对齐、连续性与时长闭环）。"""

    errors = validate_contract(plan, SCHEMA_CAMERA_PLAN)
    if errors:
        return errors

    # 补充校验：render_style 与 review_ranges 结构完整性
    shots = plan.get("shots", [])
    valid_styles = {"letterbox_center", "fill_portrait", "fill_landscape"}
    for idx, shot in enumerate(shots):
        style = shot.get("render_style")
        if style is not None and style not in valid_styles:
            errors.append(f"shots[{idx}].render_style: 非法值 {style!r}")

    review_ranges = plan.get("review_ranges")
    if review_ranges is not None:
        if not isinstance(review_ranges, list):
            errors.append("review_ranges: 必须为数组 (list)")
        else:
            for idx, rr in enumerate(review_ranges):
                if not isinstance(rr, Mapping):
                    errors.append(f"review_ranges[{idx}]: 必须为对象 (dict)")
                    continue
                s_ms = rr.get("start_ms")
                e_ms = rr.get("end_ms")
                if not (isinstance(s_ms, int) and isinstance(e_ms, int) and 0 <= s_ms < e_ms):
                    errors.append(f"review_ranges[{idx}]: 起止时间必须满足 0 <= start_ms < end_ms")
    return errors


def _format_color_hex(color: str) -> str:
    cleaned = (color or "#0E0D0C").strip()
    if cleaned.startswith("#"):
        return "0x" + cleaned[1:]
    if cleaned.startswith("0x") or cleaned.startswith("0X"):
        return cleaned
    return "0x0E0D0C"


def _shot_transform_chain(
    shot: Mapping[str, Any],
    *,
    target_w: int,
    target_h: int,
    bg_color_ff: str,
    landscape_y: int,
) -> str:
    cx, cy, cw, ch = (int(v) for v in shot["crop_rect"])
    render_style = str(shot.get("render_style") or "")
    if not render_style:
        render_style = "letterbox_center" if shot.get("mode") == "wide" and target_h > target_w else "fill_portrait"

    if render_style == "letterbox_center" and target_h > target_w:
        # 横屏完整居中放入 9:16 安全窗（不裁切 PPT/代码）
        scaled_h = even_floor(target_w * ch / max(1, cw))
        scaled_h = max(64, min(target_h, scaled_h))
        pad_y = max(0, min(target_h - scaled_h, even_round(landscape_y)))
        return (
            f"crop={cw}:{ch}:{cx}:{cy},"
            f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease:force_divisible_by=2:flags=lanczos,"
            f"pad={target_w}:{target_h}:(ow-iw)/2:{pad_y}:color={bg_color_ff},"
            "setsar=1"
        )

    return f"crop={cw}:{ch}:{cx}:{cy},scale={target_w}:{target_h}:flags=lanczos,setsar=1"


def _build_piecewise_expr(shots: Sequence[Mapping[str, Any]], rect_idx: int) -> str:
    """构造逐帧 FFmpeg 分段条件表达式（用于 >60 段长访谈，避免 split=N 内存爆炸）。"""

    # 自后向前嵌套 if(between(t,s,e), val, fallback)
    expr = str(int(shots[-1]["crop_rect"][rect_idx]))
    for shot in reversed(shots[:-1]):
        s_s = shot["start_ms"] / 1000.0
        e_s = shot["end_ms"] / 1000.0
        val = int(shot["crop_rect"][rect_idx])
        expr = f"if(between(t,{s_s:.3f},{e_s:.3f}),{val},{expr})"
    return expr


def build_camera_filtergraph(
    camera_plan: Mapping[str, Any],
    *,
    input_label: str = "0:v",
    output_label: str = "v_cam",
    bg_color: str = "#0E0D0C",
    landscape_y: int = 620,
    max_split_shots: int = 60,
) -> dict[str, Any]:
    """将 `talkcut.camera_plan/v1` 编译为单遍 FFmpeg 滤镜片段。

    - 1 段镜头：零 split，直接构图；
    - 2..60 段镜头：`split=N` + 逐段 `trim+setpts+crop+scale` + `concat`；
    - >60 段超长视频：自动切换为 `crop=...:eval=frame` 逐帧条件表达式，防 `split` OOM 与 `ARG_MAX`。
    """

    errors = validate_camera_plan(camera_plan)
    if errors:
        raise ValueError(f"非法 camera_plan，拒绝编译滤镜图: {'; '.join(errors)}")

    target_w, target_h = int(camera_plan["target_size"][0]), int(camera_plan["target_size"][1])
    shots: list[dict[str, Any]] = list(camera_plan["shots"])
    bg_ff = _format_color_hex(bg_color)
    n_shots = len(shots)

    if n_shots == 1:
        chain = _shot_transform_chain(
            shots[0],
            target_w=target_w,
            target_h=target_h,
            bg_color_ff=bg_ff,
            landscape_y=landscape_y,
        )
        return {
            "mode": "single_shot",
            "shot_count": 1,
            "filters": [f"[{input_label}]{chain}[{output_label}]"],
            "has_focus_shots": shots[0].get("mode") == "focus",
        }

    if n_shots <= max_split_shots:
        split_labels = "".join(f"[cam_s{i}]" for i in range(n_shots))
        lines = [f"[{input_label}]split={n_shots}{split_labels}"]
        part_labels: list[str] = []
        for i, shot in enumerate(shots):
            s_s = shot["start_ms"] / 1000.0
            e_s = shot["end_ms"] / 1000.0
            chain = _shot_transform_chain(
                shot,
                target_w=target_w,
                target_h=target_h,
                bg_color_ff=bg_ff,
                landscape_y=landscape_y,
            )
            pl = f"[cam_p{i}]"
            part_labels.append(pl)
            lines.append(f"[cam_s{i}]trim=start={s_s:.6f}:end={e_s:.6f},setpts=PTS-STARTPTS,{chain}{pl}")
        lines.append(f"{''.join(part_labels)}concat=n={n_shots}:v=1:a=0[{output_label}]")
        return {
            "mode": "split_concat",
            "shot_count": n_shots,
            "filters": lines,
            "has_focus_shots": any(s.get("mode") == "focus" for s in shots),
        }

    # 超长视频（> 60 段）：改用逐帧 crop 条件表达式，避免 split=N 缓存帧 OOM
    expr_x = _build_piecewise_expr(shots, 0)
    expr_y = _build_piecewise_expr(shots, 1)
    expr_w = _build_piecewise_expr(shots, 2)
    expr_h = _build_piecewise_expr(shots, 3)
    # 强制偶数对齐并用 scale 归一化到目标分辨率
    filter_expr = (
        f"[{input_label}]"
        f"crop=w='{expr_w}':h='{expr_h}':x='{expr_x}':y='{expr_y}':eval=frame,"
        f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease:force_divisible_by=2:flags=lanczos,"
        f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2:color={bg_ff},setsar=1"
        f"[{output_label}]"
    )
    return {
        "mode": "frame_expression",
        "shot_count": n_shots,
        "filters": [filter_expr],
        "has_focus_shots": any(s.get("mode") == "focus" for s in shots),
    }


__all__ = [
    "LightDirectorPolicy",
    "auto_calibrate_mouth_rois",
    "build_camera_filtergraph",
    "build_center_camera_plan",
    "clamp_even_rect",
    "compute_side_crop_rects",
    "correlate_speakers_to_sides",
    "detect_framing_recommendation",
    "even_floor",
    "even_round",
    "extract_mouth_activity_curves",
    "fuse_visual_and_diarization",
    "generate_light_director_plan",
    "locate_mouth_rois_from_grid_energy",
    "normalize_activity_curve",
    "normalize_aspect_label",
    "parse_calibrate_roi",
    "resolve_target_size",
    "run_light_director_fsm",
    "smooth_moving_average",
    "validate_camera_plan",
]
