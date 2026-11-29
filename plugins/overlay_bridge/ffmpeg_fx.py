from __future__ import annotations

import math
import os
import struct
import tempfile
import zlib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any


def _even(value: float) -> int:
    """向最近偶数取整（保证 YUV420p 色度抽样不闪变、FFmpeg scale/crop 不报错）。"""

    n = max(2, int(round(value)))
    return n if n % 2 == 0 else n + 1


def _clamp(val: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, val))


def _extract_focus_intervals(camera_plan: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None) -> list[tuple[int, int]]:
    """提取 camera_plan 中处于特写（mode == 'focus'）的时间段，用于禁用跳切二次推近。"""

    if camera_plan is None:
        return []
    shots = camera_plan.get("shots", []) if isinstance(camera_plan, Mapping) else list(camera_plan)
    intervals: list[tuple[int, int]] = []
    for sh in shots:
        if not isinstance(sh, Mapping):
            continue
        if str(sh.get("mode", "")).lower() == "focus":
            s = int(sh.get("start_ms", 0))
            e = int(sh.get("end_ms", 0))
            if e > s:
                intervals.append((s, e))
    intervals.sort()
    return intervals


def _is_inside_focus(start_ms: int, end_ms: int, focus_intervals: Sequence[tuple[int, int]]) -> bool:
    mid = (start_ms + end_ms) // 2
    return any(fs <= mid < fe for fs, fe in focus_intervals)


def _extract_eligible_cuts(
    cuts: Sequence[Mapping[str, Any] | int],
    duration_ms: int,
) -> tuple[list[int], list[dict[str, Any]]]:
    """按 03-polish §2.2 #12 规则筛选跳切切点：
    - 仅作用于 kind ∈ {"sentence_cut", "reorder"}（或显式 jump_cut_eligible=True）的语义切点；
    - 严格跳过高频 gap_compact（以及 word_cut / recommended_zoom_toggle=False），避免呼吸压实时镜头抽风。
    """

    eligible: list[int] = []
    skipped: list[dict[str, Any]] = []

    for item in cuts:
        if isinstance(item, int):
            if 0 < item < duration_ms:
                eligible.append(item)
            continue
        if not isinstance(item, Mapping):
            continue

        tms = int(item.get("timeline_ms", item.get("at_ms", -1)))
        if not (0 < tms < duration_ms):
            continue

        kind = str(item.get("kind") or "sentence_cut").strip()
        recommended = item.get("recommended_zoom_toggle")
        explicit_elig = item.get("jump_cut_eligible")

        if kind == "gap_compact":
            skipped.append({"timeline_ms": tms, "kind": kind, "reason": "skip_gap_compact"})
            continue
        if recommended is False:
            skipped.append({"timeline_ms": tms, "kind": kind, "reason": "recommended_zoom_toggle_false"})
            continue
        if explicit_elig is False:
            skipped.append({"timeline_ms": tms, "kind": kind, "reason": "jump_cut_eligible_false"})
            continue
        if kind not in {"sentence_cut", "reorder"} and explicit_elig is not True:
            skipped.append({"timeline_ms": tms, "kind": kind, "reason": "non_semantic_cut_kind"})
            continue

        eligible.append(tms)

    eligible_sorted = sorted(set(eligible))
    return eligible_sorted, skipped


def _resolve_zoom_target(
    face_box: Sequence[float] | Mapping[str, Any] | None,
    *,
    zoom_normal: float,
    zoom_closeup: float,
    zoom_no_face: float,
) -> tuple[float, float, float, str]:
    """根据人脸占比确定安全推近倍率与焦点 (fx, fy)：特写 face.w > 0.35 仅推 1.07 防切额头，无脸 1.06，常规 1.14。"""

    if face_box is None:
        return float(zoom_no_face), 0.5, 0.40, "no_face"

    if isinstance(face_box, Mapping):
        fx_left = float(face_box.get("x", 0.35))
        fy_top = float(face_box.get("y", 0.20))
        fw = float(face_box.get("w", face_box.get("width", 0.25)))
        fh = float(face_box.get("h", face_box.get("height", 0.25)))
    else:
        fx_left, fy_top, fw, fh = (float(face_box[0]), float(face_box[1]), float(face_box[2]), float(face_box[3]))

    cx = max(0.05, min(0.95, fx_left + fw * 0.5))
    # 焦点略偏头顶以上，防止放大时裁切额头
    cy = max(0.05, min(0.90, fy_top + fh * 0.38))

    if fw > 0.35:
        return float(zoom_closeup), cx, cy, "closeup_face"
    return float(zoom_normal), cx, cy, "normal_face"


def compile_jump_cut_zoom(
    *,
    duration_ms: int,
    width: int,
    height: int,
    fps: float = 30.0,
    cuts: Sequence[Mapping[str, Any] | int] = (),
    chapters: Sequence[Mapping[str, Any]] = (),
    camera_plan: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    face_box: Sequence[float] | Mapping[str, Any] | None = None,
    zoom_normal: float = 1.14,
    zoom_closeup: float = 1.07,
    zoom_no_face: float = 1.06,
    drift_ratio: float = 0.0,
    reset_on_chapter: bool = True,
    input_label: str = "0:v",
    output_label: str = "v_zoom",
) -> dict[str, Any]:
    """生成纯 FFmpeg 跳切交替推近滤镜（零浏览器、零 zoompan 帧率漂移、总帧数严格守恒）。"""

    if duration_ms <= 0:
        raise ValueError("duration_ms 必须为正整数")

    eligible_cuts, skipped_cuts = _extract_eligible_cuts(cuts, duration_ms)
    focus_intervals = _extract_focus_intervals(camera_plan)
    chapter_starts = {
        int(ch.get("start_ms", 0))
        for ch in chapters
        if isinstance(ch, Mapping) and 0 < int(ch.get("start_ms", 0)) < duration_ms
    }

    # 汇总全部时间切分边界（语义跳切点 + 章节边界 + camera_plan 特写起止）
    boundaries: set[int] = {0, duration_ms}
    boundaries.update(eligible_cuts)
    if reset_on_chapter:
        boundaries.update(chapter_starts)
    for fs, fe in focus_intervals:
        if 0 < fs < duration_ms:
            boundaries.add(fs)
        if 0 < fe < duration_ms:
            boundaries.add(fe)

    sorted_bounds = sorted(boundaries)
    eligible_set = set(eligible_cuts)
    target_zoom, fx, fy, face_mode = _resolve_zoom_target(
        face_box,
        zoom_normal=zoom_normal,
        zoom_closeup=zoom_closeup,
        zoom_no_face=zoom_no_face,
    )

    segments: list[dict[str, Any]] = []
    skipped_focus_segments: list[dict[str, int]] = []
    k = 0

    for idx in range(len(sorted_bounds) - 1):
        s_ms = sorted_bounds[idx]
        e_ms = sorted_bounds[idx + 1]
        if e_ms <= s_ms:
            continue

        if idx > 0:
            if reset_on_chapter and s_ms in chapter_starts:
                k = 0
            elif s_ms in eligible_set:
                k += 1

        in_focus = _is_inside_focus(s_ms, e_ms, focus_intervals)
        if in_focus:
            zoom = 1.0
            reason = "skipped_camera_focus"
            skipped_focus_segments.append({"start_ms": s_ms, "end_ms": e_ms})
        elif k % 2 == 1:
            zoom = target_zoom
            reason = f"push_{face_mode}"
        else:
            zoom = 1.0
            reason = "base_1.0"

        segments.append(
            {
                "seg_index": len(segments),
                "start_ms": s_ms,
                "end_ms": e_ms,
                "toggle_k": k,
                "zoom": round(zoom, 4),
                "reason": reason,
            }
        )

    # 合并相邻 zoom 相同段，进一步精简 FFmpeg filtergraph 节点数
    merged_segments: list[dict[str, Any]] = []
    for seg in segments:
        if merged_segments and abs(merged_segments[-1]["zoom"] - seg["zoom"]) < 1e-6:
            merged_segments[-1]["end_ms"] = seg["end_ms"]
        else:
            merged_segments.append(dict(seg))
    for i, seg in enumerate(merged_segments):
        seg["seg_index"] = i

    # 全程无缩放直接短路 null（零像素重采样）
    if all(abs(seg["zoom"] - 1.0) < 1e-6 for seg in merged_segments):
        return {
            "kind": "jumpCutZoom",
            "filter_complex": f"[{input_label}]null[{output_label}]",
            "output_label": output_label,
            "segments": merged_segments,
            "eligible_cuts_ms": eligible_cuts,
            "skipped_cuts": skipped_cuts,
            "skipped_focus_ranges": skipped_focus_segments,
            "face_mode": face_mode,
            "drift_ratio": float(drift_ratio),
            "preserves_frame_count": True,
        }

    m = len(merged_segments)
    split_labels = "".join(f"[jcs{i}]" for i in range(m))
    lines = [f"[{input_label}]split={m}{split_labels};"]
    concat_inputs: list[str] = []

    for i, seg in enumerate(merged_segments):
        s_s = seg["start_ms"] / 1000.0
        e_s = seg["end_ms"] / 1000.0
        dur_s = max(0.001, e_s - s_s)
        z = float(seg["zoom"])
        out_seg = f"jcseg{i}"
        concat_inputs.append(f"[{out_seg}]")

        if abs(z - 1.0) < 1e-6:
            # 1.0 倍段零缩放开销，显式统一 setsar=1 防止与缩放段 concat 时 SAR 失配
            lines.append(
                f"[jcs{i}]trim=start={s_s:.6f}:end={e_s:.6f},setpts=PTS-STARTPTS,setsar=1[{out_seg}];"
            )
        elif drift_ratio > 0.0:
            # 极缓推进模式（预先放大至 z + drift_ratio，使用 eval=frame + 偶数对齐 crop 防闪烁）
            z_max = z + float(drift_ratio)
            sw = _even(width * z_max)
            sh = _even(height * z_max)
            # 随着 t 从 0 -> dur_s，crop 框宽从 sw*(z_max/z) 略微收窄到 width，再 scale 到 WxH
            w_start = _even(sw / z_max * (z_max / z))
            w_end = width
            h_start = _even(sh / z_max * (z_max / z))
            h_end = height
            cw_expr = f"trunc(({w_start}+({w_end}-{w_start})*min(1,t/{dur_s:.6f}))/2)*2"
            ch_expr = f"trunc(({h_start}+({h_end}-{h_start})*min(1,t/{dur_s:.6f}))/2)*2"
            cx_expr = f"trunc((iw-ow)*{fx:.4f}/2)*2"
            cy_expr = f"trunc((ih-oh)*{fy:.4f}/2)*2"
            lines.append(
                f"[jcs{i}]trim=start={s_s:.6f}:end={e_s:.6f},setpts=PTS-STARTPTS,"
                f"scale={sw}:{sh}:flags=lanczos,"
                f"crop=w='{cw_expr}':h='{ch_expr}':x='{cx_expr}':y='{cy_expr}':eval=frame,"
                f"scale={width}:{height}:flags=lanczos,setsar=1[{out_seg}];"
            )
        else:
            # 极速交替模式（零 eval=frame，lanczos 偶数对齐静态裁切 + setsar=1）
            sw = _even(width * z)
            sh = _even(height * z)
            ox = _clamp(int(round((sw - width) * fx)), 0, max(0, sw - width))
            oy = _clamp(int(round((sh - height) * fy)), 0, max(0, sh - height))
            ox = ox - (ox % 2)
            oy = oy - (oy % 2)
            lines.append(
                f"[jcs{i}]trim=start={s_s:.6f}:end={e_s:.6f},setpts=PTS-STARTPTS,"
                f"scale={sw}:{sh}:flags=lanczos,crop={width}:{height}:{ox}:{oy},setsar=1[{out_seg}];"
            )

    lines.append(f"{''.join(concat_inputs)}concat=n={m}:v=1:a=0[{output_label}]")
    return {
        "kind": "jumpCutZoom",
        "filter_complex": "\n".join(lines),
        "output_label": output_label,
        "segments": merged_segments,
        "eligible_cuts_ms": eligible_cuts,
        "skipped_cuts": skipped_cuts,
        "skipped_focus_ranges": skipped_focus_segments,
        "face_mode": face_mode,
        "drift_ratio": float(drift_ratio),
        "preserves_frame_count": True,
    }


def compile_ken_burns(
    *,
    src: str,
    duration_s: float,
    width: int,
    height: int,
    fps: float = 30.0,
    motion: str = "zoom_in",
    zoom_range: Sequence[float] = (1.0, 1.12),
    focus_xy: Sequence[float] = (0.5, 0.45),
    input_label: str = "0:v",
    output_label: str = "v_kb",
) -> dict[str, Any]:
    """生成 2× 超采样防抖静图 Ken Burns 推拉滤镜链（对齐 03-polish §2.2 #13）。"""

    valid_motions = {"zoom_in", "zoom_out", "pan_left", "pan_right", "focus_box"}
    if motion not in valid_motions:
        raise ValueError(f"不支持的 kenBurns 运动模式 {motion!r}，允许 {sorted(valid_motions)}")
    if duration_s <= 0:
        raise ValueError("duration_s 必须大于 0")

    z0 = max(1.0, float(zoom_range[0]))
    z1 = max(z0, float(zoom_range[1]))
    dz = max(0.01, z1 - z0)
    fx = max(0.0, min(1.0, float(focus_xy[0])))
    fy = max(0.0, min(1.0, float(focus_xy[1])))

    total_frames = max(1, int(round(duration_s * fps)))
    super_w = _even(width * 2)
    super_h = _even(height * 2)

    if motion == "zoom_in":
        z_expr = f"min({z0:.4f}+{dz:.4f}*on/{total_frames},{z1:.4f})"
        x_expr = f"(iw-iw/zoom)*{fx:.4f}"
        y_expr = f"(ih-ih/zoom)*{fy:.4f}"
    elif motion == "zoom_out":
        z_expr = f"max({z1:.4f}-{dz:.4f}*on/{total_frames},{z0:.4f})"
        x_expr = f"(iw-iw/zoom)*{fx:.4f}"
        y_expr = f"(ih-ih/zoom)*{fy:.4f}"
    elif motion == "pan_left":
        z_expr = f"{z1:.4f}"
        x_expr = f"(iw-iw/zoom)*(1-on/{total_frames})"
        y_expr = f"(ih-ih/zoom)*{fy:.4f}"
    elif motion == "pan_right":
        z_expr = f"{z1:.4f}"
        x_expr = f"(iw-iw/zoom)*(on/{total_frames})"
        y_expr = f"(ih-ih/zoom)*{fy:.4f}"
    else:  # focus_box
        z_expr = f"min({z0:.4f}+{dz:.4f}*on/{total_frames},{z1:.4f})"
        x_expr = f"(iw-iw/zoom)*{fx:.4f}"
        y_expr = f"(ih-ih/zoom)*{fy:.4f}"

    vf = (
        f"[{input_label}]scale={super_w}:{super_h}:force_original_aspect_ratio=increase,"
        f"crop={super_w}:{super_h},"
        f"zoompan=z='{z_expr}':x='{x_expr}':y='{y_expr}':d={total_frames}:s={width}x{height}:fps={fps:.3f},"
        f"format=yuv420p[{output_label}]"
    )
    return {
        "kind": "kenBurns",
        "src": src,
        "motion": motion,
        "supersample_factor": 2,
        "supersample_size": [super_w, super_h],
        "frame_count": total_frames,
        "filter_complex": vf,
        "output_label": output_label,
        "preserves_frame_count": True,
    }


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    length = struct.pack(">I", len(data))
    crc = struct.pack(">I", zlib.crc32(chunk_type + data) & 0xFFFFFFFF)
    return length + chunk_type + data + crc


def generate_rounded_mask_png(path: str | Path, width: int, height: int, radius: int = 20) -> Path:
    """生成 PiP 圆角白底黑框灰度遮罩 PNG（供 FFmpeg alphamerge 20× 加速圆角，缺 Pillow 时纯 stdlib 写出）。"""

    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    w = max(2, int(width))
    h = max(2, int(height))
    r = max(0, min(int(radius), min(w, h) // 2))

    try:
        from PIL import Image, ImageDraw

        img = Image.new("L", (w, h), 0)
        draw = ImageDraw.Draw(img)
        draw.rounded_rectangle([0, 0, w - 1, h - 1], radius=r, fill=255)
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(dir=out.parent, prefix=f".{out.name}.", suffix=".tmp.png", delete=False) as f:
                tmp_path = Path(f.name)
            img.save(tmp_path, format="PNG")
            os.replace(tmp_path, out)
            tmp_path = None
        finally:
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
        return out
    except ImportError:
        pass

    # 纯 stdlib 8-bit 灰度 PNG 编码器（抗锯齿圆角遮罩）
    raw_rows = bytearray()
    for y in range(h):
        raw_rows.append(0)  # PNG filter type 0 (None)
        dy_top = r - y if y < r else 0
        dy_bot = y - (h - 1 - r) if y > (h - 1 - r) else 0
        dy = dy_top or dy_bot
        if dy == 0 or r == 0:
            raw_rows.extend(b"\xff" * w)
        else:
            row = bytearray(b"\xff" * w)
            for x in range(r):
                dx = r - x
                dist = math.hypot(dx, dy)
                if dist > r + 0.5:
                    val = 0
                elif dist < r - 0.5:
                    val = 255
                else:
                    val = int(round(255 * (r + 0.5 - dist)))
                row[x] = val
                row[w - 1 - x] = val
            raw_rows.extend(row)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0)  # 8-bit grayscale
    idat = zlib.compress(bytes(raw_rows), level=6)
    png_bytes = b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")

    tmp_path = out.with_suffix(".tmp.png")
    tmp_path.write_bytes(png_bytes)
    os.replace(tmp_path, out)
    return out


def compile_transition(
    *,
    transition_type: str,
    width: int,
    height: int,
    fps: float = 30.0,
    at_ms: int = 0,
    start_ms: int | None = None,
    end_ms: int | None = None,
    duration_ms: int = 267,
    peak_opacity: float = 0.85,
    max_zoom: float = 1.08,
    src: str | None = None,
    box: Sequence[int] | None = None,
    from_edge: str = "right",
    radius: int = 20,
    in_ms: int = 260,
    out_ms: int = 220,
    input_label: str = "v_in",
    pip_input_label: str = "1:v",
    mask_input_label: str = "2:v",
    output_label: str = "v_tr",
    mask_output_path: str | Path | None = None,
) -> dict[str, Any]:
    """生成严格保持总帧数守恒的 FFmpeg 原生转场滤镜（flash_white / zoom_cut / pip_slide，严禁 xfade 破坏声画同步）。"""

    ttype = str(transition_type).strip()
    if ttype not in {"flash_white", "zoom_cut", "pip_slide"}:
        raise ValueError(f"不支持的转场类型 {ttype!r}（允许 flash_white / zoom_cut / pip_slide）")

    if ttype == "flash_white":
        eff_at_ms = int(start_ms if start_ms is not None and at_ms == 0 else at_ms)
        dur_s = max(0.05, int(duration_ms) / 1000.0)
        d_in = round(dur_s * 0.25, 6)
        d_out = round(dur_s - d_in, 6)
        at_s = max(0.0, eff_at_ms / 1000.0)
        end_s = at_s + dur_s
        peak = max(0.05, min(1.0, float(peak_opacity)))

        # 极速零 geq 写法：color=white@peak + fade alpha=1 + overlay enable=between
        fc = (
            f"color=c=white@{peak:.3f}:s={width}x{height}:r={fps:.3f}:d={dur_s:.6f},"
            f"format=yuva420p,"
            f"fade=t=in:st=0:d={d_in:.6f}:alpha=1,"
            f"fade=t=out:st={d_in:.6f}:d={d_out:.6f}:alpha=1,"
            f"setpts=PTS-STARTPTS+{at_s:.6f}/TB[tr_flash];\n"
            f"[{input_label}][tr_flash]overlay=0:0:eof_action=pass:shortest=0:"
            f"enable='between(t,{at_s:.6f},{end_s:.6f})'[{output_label}]"
        )
        return {
            "kind": "transition",
            "transition_type": "flash_white",
            "at_ms": eff_at_ms,
            "duration_ms": int(duration_ms),
            "filter_complex": fc,
            "output_label": output_label,
            "preserves_frame_count": True,
        }

    if ttype == "zoom_cut":
        eff_at_ms = int(start_ms if start_ms is not None and at_ms == 0 else at_ms)
        dur_s = max(0.08, int(duration_ms) / 1000.0)
        half_s = dur_s / 2.0
        win_start = max(0.0, eff_at_ms / 1000.0 - half_s)
        win_end = win_start + dur_s
        z = max(1.02, min(1.30, float(max_zoom)))
        sw = _even(width * z)
        sh = _even(height * z)
        ox = ((sw - width) // 2) & ~1
        oy = ((sh - height) // 2) & ~1

        # 局部 ±4 帧（half_s）窗口叠加微推近而不改变原片总帧数
        fc = (
            f"[{input_label}]split=2[tr_zc_base][tr_zc_src];\n"
            f"[tr_zc_src]trim=start={win_start:.6f}:end={win_end:.6f},"
            f"scale={sw}:{sh}:flags=lanczos,crop={width}:{height}:{ox}:{oy},setsar=1,"
            f"setpts=PTS-STARTPTS+{win_start:.6f}/TB[tr_zc_push];\n"
            f"[tr_zc_base][tr_zc_push]overlay=0:0:eof_action=pass:shortest=0:"
            f"enable='between(t,{win_start:.6f},{win_end:.6f})'[{output_label}]"
        )
        return {
            "kind": "transition",
            "transition_type": "zoom_cut",
            "at_ms": eff_at_ms,
            "duration_ms": int(duration_ms),
            "max_zoom": z,
            "filter_complex": fc,
            "output_label": output_label,
            "preserves_frame_count": True,
        }

    # pip_slide：圆角 Alpha 遮罩 alphamerge + cubic ease-out 滑入/滑出
    s_ms = int(start_ms if start_ms is not None else at_ms)
    e_ms = int(end_ms if end_ms is not None else (s_ms + max(1000, int(duration_ms))))
    if e_ms <= s_ms:
        raise ValueError("pip_slide 要求 end_ms > start_ms")

    if box is not None and len(box) == 4:
        bx, by, bw, bh = (int(box[0]), int(box[1]), _even(box[2]), _even(box[3]))
    else:
        bw = _even(width * 0.78) if height >= width else _even(width * 0.42)
        bh = _even(bw * 9 / 16)
        bx = (width - bw) // 2
        by = int(height * 0.16)

    mask_path_str: str | None = None
    if mask_output_path is not None:
        mp = generate_rounded_mask_png(mask_output_path, bw, bh, radius=radius)
        mask_path_str = str(mp)

    s_s = s_ms / 1000.0
    e_s = e_ms / 1000.0
    d_in = min((e_s - s_s) * 0.4, max(0.05, int(in_ms) / 1000.0))
    d_out = min((e_s - s_s) * 0.4, max(0.05, int(out_ms) / 1000.0))

    edge = str(from_edge).lower()
    if edge == "left":
        x_off, y_off = -bw - 20, by
    elif edge == "top":
        x_off, y_off = bx, -bh - 20
    elif edge == "bottom":
        x_off, y_off = bx, height + 20
    else:  # right
        x_off, y_off = width + 20, by

    if edge in {"left", "right"}:
        x_expr = (
            f"if(lt(t-{s_s:.6f},{d_in:.6f}),"
            f"{x_off}+({bx}-{x_off})*(1-pow(1-(t-{s_s:.6f})/{d_in:.6f},3)),"
            f"if(gt(t,{e_s:.6f}-{d_out:.6f}),"
            f"{bx}+({x_off}-{bx})*pow((t-({e_s:.6f}-{d_out:.6f}))/{d_out:.6f},3),"
            f"{bx}))"
        )
        y_expr = str(by)
    else:
        x_expr = str(bx)
        y_expr = (
            f"if(lt(t-{s_s:.6f},{d_in:.6f}),"
            f"{y_off}+({by}-{y_off})*(1-pow(1-(t-{s_s:.6f})/{d_in:.6f},3)),"
            f"if(gt(t,{e_s:.6f}-{d_out:.6f}),"
            f"{by}+({y_off}-{by})*pow((t-({e_s:.6f}-{d_out:.6f}))/{d_out:.6f},3),"
            f"{by}))"
        )

    fc = (
        f"[{pip_input_label}]scale={bw}:{bh}:force_original_aspect_ratio=increase,"
        f"crop={bw}:{bh},format=rgba,setpts=PTS-STARTPTS+{s_s:.6f}/TB[pip_rgb];\n"
        f"[{mask_input_label}]scale={bw}:{bh},format=gray[pip_mask];\n"
        f"[pip_rgb][pip_mask]alphamerge[pip_rounded];\n"
        f"[{input_label}][pip_rounded]overlay=x='{x_expr}':y='{y_expr}':"
        f"eof_action=pass:shortest=0:enable='between(t,{s_s:.6f},{e_s:.6f})'[{output_label}]"
    )
    return {
        "kind": "transition",
        "transition_type": "pip_slide",
        "src": src,
        "start_ms": s_ms,
        "end_ms": e_ms,
        "box": [bx, by, bw, bh],
        "from_edge": edge,
        "radius": int(radius),
        "mask_png_path": mask_path_str,
        "filter_complex": fc,
        "output_label": output_label,
        "preserves_frame_count": True,
    }


def compile_ffmpeg_fx_bundle(
    ffmpeg_events: Sequence[Mapping[str, Any]],
    canvas: Mapping[str, Any],
    *,
    cuts: Sequence[Mapping[str, Any] | int] = (),
    chapters: Sequence[Mapping[str, Any]] = (),
    camera_plan: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    face_box: Sequence[float] | Mapping[str, Any] | None = None,
    workdir: str | Path | None = None,
) -> dict[str, Any]:
    """批量编译 `overlay_spec` 中所有 `renderer_track == 'ffmpeg_native'` 动效。"""

    w = int(canvas["width"])
    h = int(canvas["height"])
    fps = float(canvas["fps"])
    dur_ms = int(canvas["duration_ms"])

    compiled_items: list[dict[str, Any]] = []
    for idx, ev in enumerate(ffmpeg_events):
        kind = str(ev["kind"])
        payload = ev.get("payload") if isinstance(ev.get("payload"), Mapping) else {}

        if kind == "jumpCutZoom":
            ev_cuts = payload.get("cuts") if isinstance(payload.get("cuts"), list) else cuts
            res = compile_jump_cut_zoom(
                duration_ms=dur_ms,
                width=w,
                height=h,
                fps=fps,
                cuts=ev_cuts,
                chapters=chapters,
                camera_plan=camera_plan,
                face_box=payload.get("face_box", face_box),
                zoom_normal=float(payload.get("zoom_normal", 1.14)),
                zoom_closeup=float(payload.get("zoom_closeup", 1.07)),
                zoom_no_face=float(payload.get("zoom_no_face", 1.06)),
                drift_ratio=float(payload.get("drift_ratio", 0.0)),
                reset_on_chapter=bool(payload.get("reset_on_chapter", True)),
            )
            res["event_id"] = str(ev.get("event_id", f"jc_{idx}"))
            compiled_items.append(res)

        elif kind == "kenBurns":
            ev_dur_s = max(0.2, (int(ev["end_ms"]) - int(ev["start_ms"])) / 1000.0)
            res = compile_ken_burns(
                src=str(payload.get("src") or ""),
                duration_s=float(payload.get("duration_s", ev_dur_s)),
                width=w,
                height=h,
                fps=fps,
                motion=str(payload.get("motion") or "zoom_in"),
                zoom_range=payload.get("zoom_range") or (1.0, 1.12),
                focus_xy=payload.get("focus_xy") or (0.5, 0.45),
            )
            res["event_id"] = str(ev.get("event_id", f"kb_{idx}"))
            compiled_items.append(res)

        elif kind == "transition":
            ttype = str(payload.get("type") or payload.get("mode") or "flash_white")
            mask_path = (Path(workdir) / f"pip_mask_{ev.get('event_id', idx)}.png") if (workdir and ttype == "pip_slide") else None
            res = compile_transition(
                transition_type=ttype,
                width=w,
                height=h,
                fps=fps,
                at_ms=int(payload.get("at_ms", ev["start_ms"])),
                start_ms=int(ev["start_ms"]),
                end_ms=int(ev["end_ms"]),
                duration_ms=int(payload.get("duration_ms", max(100, int(ev["end_ms"]) - int(ev["start_ms"])))),
                peak_opacity=float(payload.get("peak_opacity", 0.85)),
                max_zoom=float(payload.get("max_zoom", 1.08)),
                src=payload.get("src"),
                box=payload.get("box"),
                from_edge=str(payload.get("from_edge", "right")),
                radius=int(payload.get("radius", 20)),
                mask_output_path=mask_path,
            )
            res["event_id"] = str(ev.get("event_id", f"tr_{idx}"))
            compiled_items.append(res)

    return {
        "count": len(compiled_items),
        "items": compiled_items,
        "all_preserve_frame_count": all(item.get("preserves_frame_count", False) for item in compiled_items),
    }


__all__ = [
    "compile_ffmpeg_fx_bundle",
    "compile_jump_cut_zoom",
    "compile_ken_burns",
    "compile_transition",
    "generate_rounded_mask_png",
]
