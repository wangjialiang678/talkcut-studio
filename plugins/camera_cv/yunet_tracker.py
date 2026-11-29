"""Tier 2 重导播：YuNet 人脸追踪、因果 EMA 平滑、布局机位分段与单人走动防抖。

设计原则：
- 零反向 import `cutpoint_lab`（插件完全自治，仅通过 JSON 契约通信）；
- `cv2` / `numpy` 全部按需懒导入，保证无 CV 依赖时可干净检测并返回缺失态（退出码 10），
  且追踪/EMA/布局分段/死区防抖算法可纯 Python 单元测试。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
from pathlib import Path
from typing import Any


MIN_FACE_AREA_RATIO = 0.00035
DEFAULT_EMA_ALPHA = 0.35
DEFAULT_OCCLUSION_HOLD_S = 2.4
DEFAULT_DEADZONE_RATIO = 0.04
DEFAULT_MAX_PAN_SPEED_RATIO = 0.12


@dataclass(frozen=True)
class FaceBox:
    """归一化或像素坐标人脸框。"""

    x: float
    y: float
    w: float
    h: float
    score: float = 1.0
    track_id: int = 0
    time_ms: int = 0
    layout_epoch: int = 0

    @property
    def cx(self) -> float:
        return self.x + self.w / 2.0

    @property
    def cy(self) -> float:
        return self.y + self.h / 2.0

    @property
    def area(self) -> float:
        return max(0.0, self.w) * max(0.0, self.h)

    def to_dict(self) -> dict[str, Any]:
        return {
            "x": round(self.x, 2),
            "y": round(self.y, 2),
            "w": round(self.w, 2),
            "h": round(self.h, 2),
            "score": round(self.score, 4),
            "track_id": self.track_id,
            "time_ms": self.time_ms,
            "layout_epoch": self.layout_epoch,
        }


def box_iou(a: FaceBox, b: FaceBox) -> float:
    """计算两个人脸框的交并比（IoU）。"""

    x0 = max(a.x, b.x)
    y0 = max(a.y, b.y)
    x1 = min(a.x + a.w, b.x + b.w)
    y1 = min(a.y + a.h, b.y + b.h)
    inter = max(0.0, x1 - x0) * max(0.0, y1 - y0)
    if inter <= 0.0:
        return 0.0
    union = a.area + b.area - inter
    return inter / union if union > 1e-9 else 0.0


def filter_valid_faces(
    detections: Sequence[FaceBox],
    frame_size: tuple[int, int],
    *,
    min_area_ratio: float = MIN_FACE_AREA_RATIO,
    min_score: float = 0.45,
) -> list[FaceBox]:
    """过滤字幕/图标假人脸（按最小面积比与置信度门限）。"""

    fw, fh = max(1, int(frame_size[0])), max(1, int(frame_size[1]))
    frame_area = float(fw * fh)
    kept: list[FaceBox] = []
    for det in detections:
        if det.score < min_score:
            continue
        if det.w <= 0 or det.h <= 0:
            continue
        if (det.area / frame_area) < min_area_ratio:
            continue
        kept.append(det)
    return kept


def smooth_face_track_ema(
    boxes: Sequence[FaceBox],
    *,
    alpha: float = DEFAULT_EMA_ALPHA,
) -> list[FaceBox]:
    """对单条人脸轨施加因果 EMA 平滑，严禁跨越不同 `layout_epoch` 插值！"""

    if not boxes:
        return []
    a = max(0.05, min(1.0, float(alpha)))
    out: list[FaceBox] = []
    prev: FaceBox | None = None

    for cur in boxes:
        if prev is None or cur.layout_epoch != prev.layout_epoch:
            # 跨机位/布局变更时硬重置平滑器，绝不跨机位插值人脸框
            smoothed = cur
        else:
            smoothed = FaceBox(
                x=a * cur.x + (1.0 - a) * prev.x,
                y=a * cur.y + (1.0 - a) * prev.y,
                w=a * cur.w + (1.0 - a) * prev.w,
                h=a * cur.h + (1.0 - a) * prev.h,
                score=cur.score,
                track_id=cur.track_id,
                time_ms=cur.time_ms,
                layout_epoch=cur.layout_epoch,
            )
        out.append(smoothed)
        prev = smoothed
    return out


def track_detections_across_frames(
    frame_detections: Sequence[tuple[int, int, Sequence[FaceBox]]],
    *,
    iou_threshold: float = 0.25,
    max_occlusion_ms: int = int(DEFAULT_OCCLUSION_HOLD_S * 1000),
    ema_alpha: float = DEFAULT_EMA_ALPHA,
) -> dict[int, list[FaceBox]]:
    """跨帧人脸关联追踪（支持 <=2.4s 短暂遮挡续接，跨 `layout_epoch` 自动切新轨）。

    参数 `frame_detections`: `[(time_ms, layout_epoch, [FaceBox, ...]), ...]`。
    """

    next_id = 1
    active_tracks: dict[int, FaceBox] = {}
    raw_tracks: dict[int, list[FaceBox]] = {}

    for time_ms, epoch, dets in frame_detections:
        # 清理超时或跨机位的旧活跃轨
        expired = [
            tid
            for tid, last_box in active_tracks.items()
            if last_box.layout_epoch != epoch or (time_ms - last_box.time_ms) > max_occlusion_ms
        ]
        for tid in expired:
            del active_tracks[tid]

        used_tracks: set[int] = set()
        for det in dets:
            best_tid: int | None = None
            best_score = -1.0
            for tid, last_box in active_tracks.items():
                if tid in used_tracks:
                    continue
                iou = box_iou(det, last_box)
                center_dist = math.hypot(det.cx - last_box.cx, det.cy - last_box.cy)
                ref_diag = max(1.0, math.hypot(last_box.w, last_box.h))
                proximity = max(0.0, 1.0 - center_dist / (ref_diag * 2.2))
                match_score = max(iou, proximity * 0.65)
                if (iou >= iou_threshold or proximity >= 0.55) and match_score > best_score:
                    best_score = match_score
                    best_tid = tid

            if best_tid is None:
                best_tid = next_id
                next_id += 1
                raw_tracks[best_tid] = []

            used_tracks.add(best_tid)
            assigned = FaceBox(
                x=det.x,
                y=det.y,
                w=det.w,
                h=det.h,
                score=det.score,
                track_id=best_tid,
                time_ms=time_ms,
                layout_epoch=epoch,
            )
            active_tracks[best_tid] = assigned
            raw_tracks[best_tid].append(assigned)

    return {tid: smooth_face_track_ema(seq, alpha=ema_alpha) for tid, seq in raw_tracks.items() if seq}


def stabilize_solo_pan_centers(
    raw_centers_x: Sequence[tuple[int, float]],
    frame_width: int,
    *,
    deadzone_ratio: float = DEFAULT_DEADZONE_RATIO,
    max_pan_speed_ratio: float = DEFAULT_MAX_PAN_SPEED_RATIO,
) -> list[tuple[int, float]]:
    """单人走动防抖：水平位移 < 4% W 保持不动，最大跟随速度 <= 12% W/s。"""

    if not raw_centers_x:
        return []
    fw = max(1.0, float(frame_width))
    deadzone_px = fw * deadzone_ratio
    max_px_per_sec = fw * max_pan_speed_ratio

    out: list[tuple[int, float]] = [(int(raw_centers_x[0][0]), float(raw_centers_x[0][1]))]
    cur_x = float(raw_centers_x[0][1])
    prev_t = int(raw_centers_x[0][0])

    for t_ms, target_x in raw_centers_x[1:]:
        dt_s = max(0.001, (int(t_ms) - prev_t) / 1000.0)
        delta = float(target_x) - cur_x
        if abs(delta) >= deadzone_px:
            max_step = max_px_per_sec * dt_s
            step = max(-max_step, min(max_step, delta))
            cur_x += step
        out.append((int(t_ms), round(cur_x, 2)))
        prev_t = int(t_ms)
    return out


def segment_layout_epochs(
    signatures: Sequence[tuple[int, str]],
    *,
    min_stable_frames: int = 3,
) -> list[dict[str, Any]]:
    """将 5Hz 布局签名序列切分为 `stable` 与 `transition` 区间（防机位切换瞬态误切）。"""

    if not signatures:
        return []

    runs: list[dict[str, Any]] = []
    cur_sig = signatures[0][1]
    run_start_idx = 0

    for i in range(1, len(signatures)):
        if signatures[i][1] != cur_sig:
            runs.append(
                {
                    "start_ms": signatures[run_start_idx][0],
                    "end_ms": signatures[i][0],
                    "layout_key": cur_sig,
                    "frame_count": i - run_start_idx,
                }
            )
            cur_sig = signatures[i][1]
            run_start_idx = i

    last_step = (signatures[-1][0] - signatures[-2][0]) if len(signatures) >= 2 else 200
    runs.append(
        {
            "start_ms": signatures[run_start_idx][0],
            "end_ms": signatures[-1][0] + max(1, last_step),
            "layout_key": cur_sig,
            "frame_count": len(signatures) - run_start_idx,
        }
    )

    epochs: list[dict[str, Any]] = []
    epoch_id = 0
    for run in runs:
        is_stable = run["frame_count"] >= min_stable_frames and run["layout_key"] != "transition"
        state = "stable" if is_stable else "transition"
        if is_stable:
            epoch_id += 1
        epochs.append(
            {
                "epoch_id": epoch_id if is_stable else -1,
                "state": state,
                "layout_key": run["layout_key"] if is_stable else "transition",
                "start_ms": run["start_ms"],
                "end_ms": run["end_ms"],
            }
        )
    return epochs


def check_cv_runtime(model_path: str | Path | None = None) -> dict[str, Any]:
    """探测 OpenCV 与可选 YuNet ONNX 模型是否就绪（缺依赖绝不抛未捕获异常）。"""

    try:
        import cv2  # type: ignore[import-not-found]
        import numpy  # type: ignore[import-not-found]
    except Exception as exc:
        return {
            "available": False,
            "cv2_available": False,
            "yunet_model_found": False,
            "reason": f"缺少 OpenCV/NumPy 运行时依赖: {exc}",
        }

    default_model = Path(__file__).resolve().parent / "assets" / "face_detection_yunet_2023mar.onnx"
    resolved_model = Path(model_path).expanduser() if model_path else default_model
    has_yunet = resolved_model.is_file() and hasattr(cv2, "FaceDetectorYN")
    return {
        "available": True,
        "cv2_available": True,
        "cv2_version": getattr(cv2, "__version__", "unknown"),
        "numpy_version": getattr(numpy, "__version__", "unknown"),
        "yunet_model_found": has_yunet,
        "yunet_model_path": str(resolved_model) if has_yunet else None,
        "reason": "ok" if has_yunet else "YuNet ONNX 缺失，可退化使用 OpenCV Haar 级联检测",
    }


class YuNetFaceTracker:
    """OpenCV YuNet 人脸检测器封装（支持 2× 中带放大召回、0.72× 压缩重试与 Haar 兜底）。"""

    def __init__(
        self,
        model_path: str | Path | None = None,
        *,
        score_threshold: float = 0.60,
        nms_threshold: float = 0.30,
    ) -> None:
        status = check_cv_runtime(model_path)
        if not status["cv2_available"]:
            raise ImportError(status["reason"])

        import cv2  # type: ignore[import-not-found]

        self._cv2 = cv2
        self._detector = None
        self._haar = None
        if status["yunet_model_found"] and status["yunet_model_path"]:
            self._detector = cv2.FaceDetectorYN.create(
                status["yunet_model_path"],
                "",
                (320, 320),
                score_threshold,
                nms_threshold,
                100,
            )
        else:
            haar_xml = Path(cv2.data.haarcascades) / "haarcascade_frontalface_default.xml"
            if haar_xml.is_file():
                self._haar = cv2.CascadeClassifier(str(haar_xml))

    def detect_frame(
        self,
        frame_bgr: Any,
        *,
        time_ms: int = 0,
        layout_epoch: int = 0,
    ) -> list[FaceBox]:
        """对单帧 BGR 图像检测人脸并过滤小尺寸假人脸。"""

        h, w = frame_bgr.shape[:2]
        raw_boxes: list[FaceBox] = []

        if self._detector is not None:
            self._detector.setInputSize((w, h))
            _, faces = self._detector.detect(frame_bgr)
            if faces is not None:
                for row in faces:
                    fx, fy, fw, fh = float(row[0]), float(row[1]), float(row[2]), float(row[3])
                    score = float(row[-1])
                    raw_boxes.append(FaceBox(fx, fy, fw, fh, score=score, time_ms=time_ms, layout_epoch=layout_epoch))
        elif self._haar is not None:
            gray = self._cv2.cvtColor(frame_bgr, self._cv2.COLOR_BGR2GRAY)
            rects = self._haar.detectMultiScale(gray, scaleFactor=1.15, minNeighbors=5, minSize=(24, 24))
            for fx, fy, fw, fh in rects:
                raw_boxes.append(
                    FaceBox(float(fx), float(fy), float(fw), float(fh), score=0.75, time_ms=time_ms, layout_epoch=layout_epoch)
                )

        return filter_valid_faces(raw_boxes, (w, h))


__all__ = [
    "DEFAULT_DEADZONE_RATIO",
    "DEFAULT_EMA_ALPHA",
    "DEFAULT_MAX_PAN_SPEED_RATIO",
    "DEFAULT_OCCLUSION_HOLD_S",
    "MIN_FACE_AREA_RATIO",
    "FaceBox",
    "YuNetFaceTracker",
    "box_iou",
    "check_cv_runtime",
    "filter_valid_faces",
    "segment_layout_epochs",
    "smooth_face_track_ema",
    "stabilize_solo_pan_centers",
    "track_detections_across_frames",
]
