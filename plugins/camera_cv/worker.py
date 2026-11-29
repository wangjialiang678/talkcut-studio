"""`plugins/camera_cv/` 隔离插件入口（遵循 `--in`/`--out` + NDJSON 进度 + 退出码 10 降级协议）。

当 OpenCV / NumPy / 模型依赖缺失且未提供离线 `track_windows` 时，明确写出结构化错误并以退出码 `10`
(`MISSING_DEP`) 干净退出，触发总控自动回退至 Tier 1 `light-director`，绝不崩溃。
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from typing import Any

# 支持直接作为脚本 `python plugins/camera_cv/worker.py` 运行
_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from light_asd_director import HeavyDirectorPolicy, build_heavy_director_plan  # noqa: E402
from yunet_tracker import YuNetFaceTracker, check_cv_runtime, track_detections_across_frames  # noqa: E402


EXIT_OK = 0
EXIT_BAD_ARGS = 2
EXIT_MISSING_DEP = 10
EXIT_RUNTIME_ERROR = 20


def _emit_progress(pct: int, stage: str, msg: str) -> None:
    print(json.dumps({"event": "progress", "pct": pct, "stage": stage, "msg": msg}, ensure_ascii=False), flush=True)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _envelope(
    *,
    ok: bool,
    action: str,
    exit_code: int,
    duration_ms: int,
    data: dict[str, Any] | None = None,
    warnings: list[str] | None = None,
    error: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": "talkcut.plugin_res/v1",
        "ok": ok,
        "plugin": "camera_cv",
        "plugin_version": "1.0.0",
        "action": action,
        "exit_code": exit_code,
        "duration_ms": duration_ms,
        "data": data,
        "warnings": warnings or [],
        "error": error,
    }


def _extract_windows_with_opencv(params: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """当 OpenCV 可用时，对视频抽样运行 YuNet 人脸追踪并构建 <=4s 局部窗口。"""

    import cv2  # type: ignore[import-not-found]

    video_path = str(params.get("video_path") or "")
    if not video_path or not Path(video_path).is_file():
        raise FileNotFoundError(f"视频文件不存在: {video_path}")

    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        raise RuntimeError(f"OpenCV 无法打开视频: {video_path}")

    fps = float(cap.get(cv2.CAP_PROP_FPS) or params.get("fps") or 30.0)
    duration_ms = int(params.get("duration_ms") or 0)
    tracker = YuNetFaceTracker(model_path=params.get("yunet_model_path"))

    sample_stride = max(1, int(round(fps / 2.0)))  # 2Hz 人脸采样
    frame_dets: list[tuple[int, int, list[Any]]] = []
    frame_idx = 0

    _emit_progress(20, "face_track", "正在运行 YuNet 人脸追踪")
    try:
        while True:
            ok_read, frame = cap.read()
            if not ok_read:
                break
            if frame_idx % sample_stride == 0:
                t_ms = int(round((frame_idx / max(1.0, fps)) * 1000.0))
                boxes = tracker.detect_frame(frame, time_ms=t_ms, layout_epoch=0)
                frame_dets.append((t_ms, 0, boxes))
            frame_idx += 1
    finally:
        cap.release()

    if duration_ms <= 0:
        duration_ms = max(1000, int(round((frame_idx / max(1.0, fps)) * 1000.0)))

    tracks = track_detections_across_frames(frame_dets)
    _emit_progress(65, "window_eval", f"追踪到 {len(tracks)} 条人脸轨，构建 4s 导播窗口")

    # 按 4s 切分窗口（在无 Light-ASD 模型权重时保留低置信度并标注警告，绝不瞎切）
    warnings: list[str] = []
    asd_model_path = params.get("light_asd_model_path")
    has_asd_model = bool(asd_model_path and Path(str(asd_model_path)).is_file())
    if not has_asd_model:
        warnings.append("未找到 Light-ASD 权重，仅输出保守证据分（无法确认唇音活跃的区间自动退回全景）")

    windows: list[dict[str, Any]] = []
    step_ms = 4000
    for s_ms in range(0, duration_ms, step_ms):
        e_ms = min(duration_ms, s_ms + step_ms)
        win_tracks: list[dict[str, Any]] = []
        expected_samples = max(1, (e_ms - s_ms) // 500)
        for tid, seq in tracks.items():
            in_win = [b for b in seq if s_ms <= b.time_ms < e_ms]
            if not in_win:
                continue
            avg_x = sum(b.x for b in in_win) / len(in_win)
            avg_y = sum(b.y for b in in_win) / len(in_win)
            avg_w = sum(b.w for b in in_win) / len(in_win)
            avg_h = sum(b.h for b in in_win) / len(in_win)
            cov = min(1.0, len(in_win) / float(expected_samples))
            win_tracks.append(
                {
                    "track_id": tid,
                    "coverage": round(cov, 3),
                    "asd_score": 0.0,  # 无真实 ASD 推理时严禁伪造高分
                    "box": {"x": avg_x, "y": avg_y, "w": avg_w, "h": avg_h},
                }
            )
        windows.append(
            {
                "start_ms": s_ms,
                "end_ms": e_ms,
                "layout_state": "stable",
                "layout_key": f"faces_{len(win_tracks)}",
                "face_tracks": win_tracks,
            }
        )
    return windows, warnings


def main(argv: list[str] | None = None) -> int:
    t0 = time.monotonic()
    parser = argparse.ArgumentParser(description="TalkCut camera_cv Tier 2 heavy-director worker")
    parser.add_argument("--action", default="direct", choices=("probe", "direct"))
    parser.add_argument("--in", dest="in_path", default=None)
    parser.add_argument("--out", dest="out_path", required=True)
    args = parser.parse_args(argv)

    out_path = Path(args.out_path)
    req_data: dict[str, Any] = {}
    if args.in_path:
        try:
            req_data = json.loads(Path(args.in_path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            dur = int((time.monotonic() - t0) * 1000)
            _atomic_write_json(
                out_path,
                _envelope(
                    ok=False,
                    action=args.action,
                    exit_code=EXIT_BAD_ARGS,
                    duration_ms=dur,
                    error={"code": "BAD_ARGS", "message": f"无法解析 --in JSON: {exc}", "retryable": False},
                ),
            )
            return EXIT_BAD_ARGS

    params = req_data.get("params") if isinstance(req_data.get("params"), dict) else req_data
    action = str(req_data.get("action") or args.action)

    if action == "probe":
        rt = check_cv_runtime(params.get("yunet_model_path"))
        dur = int((time.monotonic() - t0) * 1000)
        code = EXIT_OK if rt["available"] else EXIT_MISSING_DEP
        _atomic_write_json(
            out_path,
            _envelope(
                ok=rt["available"],
                action="probe",
                exit_code=code,
                duration_ms=dur,
                data=rt,
                error=None if rt["available"] else {"code": "MISSING_DEP", "message": rt["reason"], "retryable": False},
            ),
        )
        return code

    # action == "direct"
    source_size = params.get("source_size")
    target_size = params.get("target_size") or [1080, 1920]
    duration_ms = params.get("duration_ms")
    if not (isinstance(source_size, list) and len(source_size) == 2 and isinstance(duration_ms, int) and duration_ms > 0):
        dur = int((time.monotonic() - t0) * 1000)
        _atomic_write_json(
            out_path,
            _envelope(
                ok=False,
                action="direct",
                exit_code=EXIT_BAD_ARGS,
                duration_ms=dur,
                error={"code": "BAD_ARGS", "message": "缺少必填参数 source_size=[w,h] 或正整数 duration_ms", "retryable": False},
            ),
        )
        return EXIT_BAD_ARGS

    warnings: list[str] = []
    precomputed_windows = params.get("track_windows")
    if isinstance(precomputed_windows, list):
        _emit_progress(50, "fsm", "使用预计算人脸/唇音窗口运行重导播状态机")
        windows = precomputed_windows
    else:
        # 检查运行时 CV 与模型依赖：缺失时清晰返回退出码 10 触发总控回退 light-director
        rt = check_cv_runtime(params.get("yunet_model_path"))
        require_models = bool(params.get("require_models", True))
        asd_model_path = params.get("light_asd_model_path")
        has_asd = bool(asd_model_path and Path(str(asd_model_path)).is_file())

        if not rt["cv2_available"] or (require_models and (not rt["yunet_model_found"] or not has_asd)):
            missing_parts: list[str] = []
            if not rt["cv2_available"]:
                missing_parts.append(rt["reason"])
            if not rt["yunet_model_found"]:
                missing_parts.append("缺少 face_detection_yunet_2023mar.onnx")
            if not has_asd:
                missing_parts.append("缺少 light-asd-talkset.model 权重")
            dur = int((time.monotonic() - t0) * 1000)
            msg = "camera_cv 依赖/模型未就绪（请回退 light-director）：" + "；".join(missing_parts)
            _atomic_write_json(
                out_path,
                _envelope(
                    ok=False,
                    action="direct",
                    exit_code=EXIT_MISSING_DEP,
                    duration_ms=dur,
                    error={
                        "code": "MISSING_DEP",
                        "message": msg,
                        "retryable": False,
                        "fallback_tier": "light-director",
                    },
                ),
            )
            return EXIT_MISSING_DEP

        try:
            windows, warnings = _extract_windows_with_opencv(params)
        except Exception as exc:
            dur = int((time.monotonic() - t0) * 1000)
            _atomic_write_json(
                out_path,
                _envelope(
                    ok=False,
                    action="direct",
                    exit_code=EXIT_RUNTIME_ERROR,
                    duration_ms=dur,
                    error={"code": "CV_RUNTIME_ERROR", "message": str(exc), "retryable": False},
                ),
            )
            return EXIT_RUNTIME_ERROR

    chapters = params.get("chapters") or []
    chapter_starts = [int(ch.get("start_ms", 0)) for ch in chapters if isinstance(ch, dict)]
    policy = HeavyDirectorPolicy.from_dict(params.get("camera_policy"))
    plan = build_heavy_director_plan(
        windows,
        source_size=(int(source_size[0]), int(source_size[1])),
        target_size=(int(target_size[0]), int(target_size[1])),
        duration_ms=int(duration_ms),
        fps=float(params.get("fps") or 30.0),
        input_video_sha256=str(params.get("input_video_sha256") or ""),
        chapter_starts_ms=chapter_starts,
        policy=policy,
    )
    _emit_progress(100, "done", f"重导播完成，生成 {len(plan['shots'])} 个镜头")

    dur = int((time.monotonic() - t0) * 1000)
    _atomic_write_json(
        out_path,
        _envelope(
            ok=True,
            action="direct",
            exit_code=EXIT_OK,
            duration_ms=dur,
            data={"camera_plan": plan},
            warnings=warnings,
        ),
    )
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
