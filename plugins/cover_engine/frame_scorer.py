"""智能挑帧评分器（零深度学习框架依赖：Pillow + FFmpeg + 可选 macOS Vision）。

核心评分公式（满分 100）：
  S_total = 0.35 * S_sharp + 0.20 * S_exp + 0.25 * S_steady + 0.20 * S_face
- 采样阶段严格避开 `cuts_ms ±400ms` 及片头 800ms / 片尾 1000ms；
- 清晰度：3×3 拉普拉斯卷积方差；
- 曝光：均值亮度 + 过曝率 (Y > 245) + 死黑率 (Y < 15)；
- 稳态：主帧与前后 ±120ms 邻帧灰度 MAD，自动抵御眨眼/甩头/张大嘴；
- 人脸质量：优先接入 `vision_cutout`（face_quality + 闭眼 EAR < 0.17 扣 50 分 + 大张嘴 MAR > 0.42 扣 35 分），
  非 macOS / 不可用时平滑回退启发式评分。
"""

from __future__ import annotations

import math
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any


def sample_candidate_timestamps(
    duration_ms: int,
    cuts_ms: Sequence[int] = (),
    *,
    exclude_margin_ms: int = 400,
    head_ms: int = 800,
    tail_ms: int = 1000,
    max_samples: int = 36,
    min_step_ms: int = 1500,
) -> list[int]:
    """在安全区间内均匀采样候选时刻，严格避开所有切点 ±400ms 与片头片尾边缘。"""
    if duration_ms <= 0:
        return []

    start_bound = min(head_ms, max(0, duration_ms // 6))
    end_bound = max(start_bound + 1, duration_ms - min(tail_ms, max(0, duration_ms // 6)))
    if end_bound <= start_bound:
        return [duration_ms // 2]

    cut_list = [int(c) for c in cuts_ms if isinstance(c, (int, float))]

    def _is_safe(t_ms: int) -> bool:
        return all(abs(t_ms - c) > exclude_margin_ms for c in cut_list)

    span = end_bound - start_bound
    step = max(min_step_ms, span // max(1, max_samples))
    candidates: list[int] = []
    t = start_bound
    while t <= end_bound and len(candidates) < max_samples:
        if _is_safe(t):
            candidates.append(int(t))
        t += step

    # 若密集切点导致常规步长全部命中禁区，细粒度扫描补齐安全帧
    if not candidates:
        fine_step = max(100, span // 80)
        t = start_bound
        while t <= end_bound and len(candidates) < max_samples:
            if _is_safe(t):
                candidates.append(int(t))
            t += fine_step

    if not candidates:
        candidates.append((start_bound + end_bound) // 2)

    return candidates


def _portrait_roi(width: int, height: int) -> tuple[int, int, int, int]:
    if width >= height:
        return (int(width * 0.20), int(height * 0.08), int(width * 0.80), int(height * 0.72))
    return (int(width * 0.15), int(height * 0.12), int(width * 0.85), int(height * 0.60))


def _compute_sharpness_score(gray_roi: Any) -> tuple[float, float]:
    from PIL import ImageFilter, ImageStat

    lap = gray_roi.filter(
        ImageFilter.Kernel(
            size=(3, 3),
            kernel=(0, -1, 0, -1, 4, -1, 0, -1, 0),
            scale=1,
            offset=128,
        )
    )
    var = float(ImageStat.Stat(lap).var[0])
    if var < 18.0:
        # 运动虚焦强惩罚
        score = max(0.0, (var / 18.0) * 20.0)
    else:
        # 平滑映射至 [20, 100]，方差 ~400+ 趋近满分
        score = 20.0 + 80.0 * (1.0 - math.exp(-(var - 18.0) / 220.0))
    return round(min(100.0, max(0.0, score)), 2), round(var, 2)


def _compute_exposure_score(gray_img: Any) -> tuple[float, dict[str, float]]:
    from PIL import ImageStat

    hist = gray_img.histogram()
    total = max(1, sum(hist))
    mean_y = float(ImageStat.Stat(gray_img).mean[0])
    over_ratio = sum(hist[246:]) / total
    under_ratio = sum(hist[:15]) / total

    bell = math.exp(-((mean_y - 128.0) ** 2) / (2.0 * (52.0 ** 2)))
    over_factor = max(0.0, 1.0 - 4.0 * over_ratio)
    under_factor = max(0.0, 1.0 - 1.5 * max(0.0, under_ratio - 0.25))
    score = 100.0 * bell * over_factor * under_factor
    return round(min(100.0, max(0.0, score)), 2), {
        "mean_luma": round(mean_y, 2),
        "overexposed_ratio": round(over_ratio, 4),
        "underexposed_ratio": round(under_ratio, 4),
    }


def _compute_steady_score(
    center_gray_roi: Any,
    prev_gray_roi: Any | None,
    next_gray_roi: Any | None,
) -> tuple[float, float]:
    from PIL import ImageChops, ImageStat

    diffs: list[float] = []
    for neighbor in (prev_gray_roi, next_gray_roi):
        if neighbor is None:
            continue
        if neighbor.size != center_gray_roi.size:
            neighbor = neighbor.resize(center_gray_roi.size)
        diff_img = ImageChops.difference(center_gray_roi, neighbor)
        diffs.append(float(ImageStat.Stat(diff_img).mean[0]))

    if not diffs:
        return 75.0, 0.0
    mad = sum(diffs) / len(diffs)
    score = 100.0 * math.exp(-mad / 14.0)
    return round(min(100.0, max(0.0, score)), 2), round(mad, 2)


def _compute_face_score(
    rgb_roi: Any,
    vision_info: Mapping[str, Any] | None,
) -> tuple[float, str, list[float] | None]:
    if isinstance(vision_info, Mapping) and vision_info.get("available") and vision_info.get("ok"):
        raw_q = vision_info.get("face_quality")
        base = float(raw_q) * 100.0 if isinstance(raw_q, (int, float)) else 65.0
        ear_min = vision_info.get("ear_min")
        mar = vision_info.get("mar")
        if vision_info.get("is_blinking") or (isinstance(ear_min, (int, float)) and ear_min < 0.17):
            base -= 50.0
        if vision_info.get("is_mouth_wide") or (isinstance(mar, (int, float)) and mar > 0.42):
            base -= 35.0
        bbox = vision_info.get("face_bbox_norm")
        bbox_list = [float(v) for v in bbox] if isinstance(bbox, list) and len(bbox) == 4 else None
        return round(min(100.0, max(0.0, base)), 2), "macos_vision", bbox_list

    # 跨平台 / 无 Swift 降级启发式：暖肤色聚簇占比 + 中心区域纹理对称度
    small = rgb_roi.convert("RGB").resize((64, 64))
    pixels = list(small.getdata())
    skin_hits = 0
    for r, g, b in pixels:
        if r > 95 and g > 40 and b > 20 and (max(r, g, b) - min(r, g, b) > 15) and r > g and r > b:
            skin_hits += 1
    skin_ratio = skin_hits / max(1, len(pixels))
    # 理想人像占比在 8%–45% 之间得分最高
    ideal = math.exp(-((skin_ratio - 0.22) ** 2) / (2.0 * (0.18 ** 2)))
    score = 45.0 + 45.0 * ideal
    return round(min(100.0, max(0.0, score)), 2), "heuristic_fallback", None


def score_frame_triplet(
    center_img: Any,
    prev_img: Any | None = None,
    next_img: Any | None = None,
    *,
    vision_info: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """对单组候选帧（center + 可选 ±120ms 邻帧）计算四维综合得分。"""
    w, h = center_img.size
    roi_box = _portrait_roi(w, h)

    center_gray = center_img.convert("L")
    center_gray_roi = center_gray.crop(roi_box)
    prev_gray_roi = prev_img.convert("L").crop(roi_box) if prev_img is not None else None
    next_gray_roi = next_img.convert("L").crop(roi_box) if next_img is not None else None

    s_sharp, lap_var = _compute_sharpness_score(center_gray_roi)
    s_exp, exp_meta = _compute_exposure_score(center_gray)
    s_steady, mad = _compute_steady_score(center_gray_roi, prev_gray_roi, next_gray_roi)
    s_face, face_mode, face_bbox_norm = _compute_face_score(center_img.crop(roi_box), vision_info)

    total = round(0.35 * s_sharp + 0.20 * s_exp + 0.25 * s_steady + 0.20 * s_face, 2)
    return {
        "total_score": total,
        "sharpness_score": s_sharp,
        "laplacian_var": lap_var,
        "exposure_score": s_exp,
        **exp_meta,
        "steady_score": s_steady,
        "neighbor_mad": mad,
        "face_score": s_face,
        "face_detection": face_mode,
        "face_bbox_norm": face_bbox_norm,
    }


def _extract_frame_ffmpeg(video_path: Path, timestamp_ms: int, out_png: Path, *, scale_w: int | None = None) -> bool:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return False
    out_png.parent.mkdir(parents=True, exist_ok=True)
    ts_s = max(0.0, timestamp_ms / 1000.0)
    cmd = [ffmpeg, "-y", "-v", "error", "-ss", f"{ts_s:.3f}", "-i", str(video_path), "-frames:v", "1"]
    if scale_w is not None:
        cmd.extend(["-vf", f"scale={scale_w}:-2"])
    cmd.append(str(out_png))
    proc = subprocess.run(cmd, capture_output=True)
    return proc.returncode == 0 and out_png.is_file()


def _probe_video_duration_ms(video_path: Path) -> int:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return 0
    proc = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(video_path),
        ],
        capture_output=True,
        text=True,
    )
    try:
        return max(0, int(round(float(proc.stdout.strip()) * 1000.0)))
    except ValueError:
        return 0


def _try_vision_analyze(image_path: Path) -> dict[str, Any] | None:
    vision_dir = Path(__file__).resolve().parents[1] / "vision_cutout"
    if not (vision_dir / "runner.py").is_file():
        return None
    if str(vision_dir) not in sys.path:
        sys.path.insert(0, str(vision_dir))
    try:
        import runner as vision_runner  # type: ignore[import-not-found]

        return vision_runner.analyze_portrait(image_path)
    except Exception:  # noqa: BLE001
        return None


def score_video_frames(
    video_path: str | Path,
    *,
    cuts_ms: Sequence[int] = (),
    work_dir: str | Path,
    use_vision: bool = True,
    max_samples: int = 24,
    top_k: int = 5,
) -> dict[str, Any]:
    """从视频抽候选三联帧（±120ms），综合打分并提取 Top-1 原分辨率 PNG。"""
    from PIL import Image

    vid = Path(video_path)
    work = Path(work_dir)
    samples_dir = work / "frame_samples"
    samples_dir.mkdir(parents=True, exist_ok=True)

    duration_ms = _probe_video_duration_ms(vid)
    timestamps = sample_candidate_timestamps(duration_ms, cuts_ms=cuts_ms, max_samples=max_samples)
    scored: list[dict[str, Any]] = []

    for idx, t_ms in enumerate(timestamps):
        c_path = samples_dir / f"cand_{idx:02d}_c.png"
        p_path = samples_dir / f"cand_{idx:02d}_p.png"
        n_path = samples_dir / f"cand_{idx:02d}_n.png"
        if not _extract_frame_ffmpeg(vid, t_ms, c_path, scale_w=480):
            continue
        has_p = _extract_frame_ffmpeg(vid, max(0, t_ms - 120), p_path, scale_w=480)
        has_n = _extract_frame_ffmpeg(vid, min(max(0, duration_ms - 50), t_ms + 120), n_path, scale_w=480)

        with Image.open(c_path) as c_im:
            p_im = Image.open(p_path) if has_p else None
            n_im = Image.open(n_path) if has_n else None
            try:
                metrics = score_frame_triplet(c_im, p_im, n_im, vision_info=None)
            finally:
                if p_im is not None:
                    p_im.close()
                if n_im is not None:
                    n_im.close()

        scored.append({"timestamp_ms": t_ms, "sample_path": str(c_path), **metrics})

    scored.sort(key=lambda item: item["total_score"], reverse=True)

    # 仅对初筛 Top-K 调用 macOS Vision 做精准人脸/闭眼/张嘴复评
    if use_vision and scored:
        for item in scored[:top_k]:
            v_info = _try_vision_analyze(Path(item["sample_path"]))
            if isinstance(v_info, dict) and v_info.get("available") and v_info.get("ok"):
                with Image.open(item["sample_path"]) as c_im:
                    # 复用已算出的清晰度/曝光/稳态，仅更新 face_score 与总分
                    s_face, face_mode, face_bbox = _compute_face_score(
                        c_im.crop(_portrait_roi(*c_im.size)), v_info
                    )
                item["face_score"] = s_face
                item["face_detection"] = face_mode
                item["face_bbox_norm"] = face_bbox
                item["vision"] = v_info
                item["total_score"] = round(
                    0.35 * item["sharpness_score"]
                    + 0.20 * item["exposure_score"]
                    + 0.25 * item["steady_score"]
                    + 0.20 * s_face,
                    2,
                )
        scored.sort(key=lambda item: item["total_score"], reverse=True)

    best_frame_path: str | None = None
    if scored:
        hq_out = work / "cover_source_frame.png"
        if _extract_frame_ffmpeg(vid, scored[0]["timestamp_ms"], hq_out, scale_w=None):
            best_frame_path = str(hq_out)

    return {
        "ok": bool(scored),
        "duration_ms": duration_ms,
        "sampled_count": len(scored),
        "best_frame_path": best_frame_path,
        "best": scored[0] if scored else None,
        "top_candidates": scored[:top_k],
    }
