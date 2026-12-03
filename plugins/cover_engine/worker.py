"""cover_engine 插件子进程入口（支持 --in / --out 与 stdout NDJSON 进度）。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

_PLUGIN_DIR = Path(__file__).resolve().parent
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

import cover_renderer
import frame_scorer


def _emit_progress(pct: int, stage: str, msg: str) -> None:
    print(
        json.dumps({"event": "progress", "pct": pct, "stage": stage, "msg": msg}, ensure_ascii=False),
        flush=True,
    )


def _write_out(out_path: str, payload: dict[str, Any]) -> None:
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _try_run_cutout(source_image: Path, out_png: Path) -> dict[str, Any]:
    vision_dir = _PLUGIN_DIR.parent / "vision_cutout"
    if not (vision_dir / "runner.py").is_file():
        return {"available": False, "ok": False, "reason": "vision_plugin_missing"}
    if str(vision_dir) not in sys.path:
        sys.path.insert(0, str(vision_dir))
    try:
        import runner as vision_runner  # type: ignore[import-not-found]

        return vision_runner.run_vision_cutout(source_image, out_png=out_png)
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "ok": False, "reason": f"vision_error:{exc}"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TalkCut Cover Engine Worker")
    parser.add_argument("--in", dest="in_path", required=True)
    parser.add_argument("--out", dest="out_path", required=True)
    args = parser.parse_args(argv)

    try:
        task = json.loads(Path(args.in_path).read_text(encoding="utf-8"))
        action = str(task.get("action") or "render_covers")
        _emit_progress(5, "init", f"启动 cover_engine action={action}")

        if action == "score_frames":
            _emit_progress(30, "score", "正在抽取候选三联帧并综合评分")
            res = frame_scorer.score_video_frames(
                task["video_path"],
                cuts_ms=task.get("cuts_ms") or (),
                work_dir=task["work_dir"],
                use_vision=bool(task.get("use_vision", True)),
                max_samples=int(task.get("max_samples", 24)),
                top_k=int(task.get("top_k", 5)),
            )
            _emit_progress(100, "done", "挑帧评分完成")
            _write_out(args.out_path, res)
            return 0

        source_image = task.get("source_image_path")
        face_bbox_norm = task.get("face_bbox_norm")
        cutout_path = task.get("cutout_image_path")
        warnings: list[str] = []
        score_res: dict[str, Any] | None = None
        cutout_res: dict[str, Any] | None = None

        if action == "full" and not source_image and task.get("video_path"):
            _emit_progress(20, "score", "正在从成片智能挑帧")
            score_res = frame_scorer.score_video_frames(
                task["video_path"],
                cuts_ms=task.get("cuts_ms") or (),
                work_dir=task.get("work_dir") or task["out_dir"],
                use_vision=bool(task.get("use_vision", True)),
            )
            source_image = score_res.get("best_frame_path")
            if score_res.get("best") and not face_bbox_norm:
                face_bbox_norm = score_res["best"].get("face_bbox_norm")

        if not source_image:
            raise ValueError("缺少有效 source_image_path（或 video_path 挑帧失败）")

        cover_spec_in = task.get("cover_spec") or {}
        template_id = str(cover_spec_in.get("template") or "").strip().lower()
        want_cutout = bool(task.get("enable_cutout", False)) or template_id == "poster-cutout-blue"

        if want_cutout and not cutout_path:
            _emit_progress(45, "cutout", "尝试调用 macOS Vision 人像抠图")
            cut_out_file = Path(task["out_dir"]) / "portrait_cutout.png"
            cutout_res = _try_run_cutout(Path(source_image), cut_out_file)
            if cutout_res.get("ok") and cutout_res.get("cutout_path"):
                cutout_path = cutout_res["cutout_path"]
                if cutout_res.get("face_bbox_norm") and not face_bbox_norm:
                    face_bbox_norm = cutout_res["face_bbox_norm"]
            else:
                warnings.append(f"vision_cutout_fallback:{cutout_res.get('reason', 'unavailable')}")

        _emit_progress(70, "render", "正在并行渲染多画幅封面与缩略图")
        render_res = cover_renderer.render_all_covers(
            source_image_path=source_image,
            out_dir=task["out_dir"],
            cover_spec=cover_spec_in,
            brand_profile=task.get("brand_profile") or {},
            cutout_image_path=cutout_path,
            face_bbox_norm=face_bbox_norm,
            aspects=tuple(task.get("aspects") or ("34", "43", "169")),
        )

        payload: dict[str, Any] = {
            **render_res,
            "warnings": warnings,
        }
        if score_res is not None:
            payload["frame_score"] = score_res
        if cutout_res is not None:
            payload["cutout"] = cutout_res

        qc_path = Path(task["out_dir"]) / "cover_qc.json"
        qc_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        _emit_progress(100, "done", "三画幅封面与缩略图生成完成")
        _write_out(args.out_path, payload)
        return 0
    except Exception as exc:  # noqa: BLE001
        _write_out(
            args.out_path,
            {
                "ok": False,
                "error": {"code": "COVER_ENGINE_ERROR", "message": str(exc), "retryable": False},
            },
        )
        return 20


if __name__ == "__main__":
    raise SystemExit(main())
