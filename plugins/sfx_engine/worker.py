"""sfx_engine 插件子进程入口（支持 --action / --in / --out 与 stdout NDJSON 进度）。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

# 确保同目录模块可直接导入
_PLUGIN_DIR = Path(__file__).resolve().parent
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

import freesound
import mixer
import planner
import synth_pack


def _emit_progress(pct: int, stage: str, msg: str) -> None:
    print(
        json.dumps({"event": "progress", "pct": pct, "stage": stage, "msg": msg}, ensure_ascii=False),
        flush=True,
    )


def _write_out(out_path: str | None, payload: dict[str, Any]) -> None:
    if out_path:
        target = Path(out_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    else:
        print(json.dumps(payload, ensure_ascii=False))


def _load_json_or_path(val: Any) -> Any:
    if isinstance(val, (str, Path)):
        p = Path(val)
        if p.is_file():
            return json.loads(p.read_text(encoding="utf-8"))
    return val


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TalkCut SFX Engine Worker")
    parser.add_argument(
        "--action",
        dest="action",
        default=None,
        help="执行动作：plan | mix | plan_and_mix | preview-5s | list_assets | search_freesound（默认读取 --in JSON 的 action 字段）",
    )
    parser.add_argument("--in", dest="in_path", required=True, help="输入任务 JSON 路径")
    parser.add_argument("--out", dest="out_path", required=True, help="输出结果 JSON 路径")
    args = parser.parse_args(argv)

    try:
        raw_task = json.loads(Path(args.in_path).read_text(encoding="utf-8"))
        # 兼容 plugin_req/v1 嵌套 params 或平铺 task 结构
        task = raw_task.get("params") if isinstance(raw_task.get("params"), dict) else raw_task
        raw_action = args.action or raw_task.get("action") or task.get("action") or "plan_and_mix"
        action = str(raw_action).strip().lower()
        _emit_progress(5, "init", f"开始执行 sfx_engine action={action}")

        if action == "list_assets":
            manifest = synth_pack.load_core_manifest()
            _emit_progress(100, "done", "核心拟音清单已加载")
            _write_out(args.out_path, {"ok": True, "manifest": manifest})
            return 0

        if action == "search_freesound":
            query = str(task.get("query") or "")
            limit = int(task.get("limit", 5))
            _emit_progress(30, "search", f"检索 Freesound CC0: {query}")
            items = freesound.search_freesound_cc0(query, limit=limit)
            _emit_progress(100, "done", f"找到 {len(items)} 条 CC0 候选")
            _write_out(args.out_path, {"ok": True, "results": items})
            return 0

        if action in ("preview-5s", "preview_5s"):
            speech_audio = task.get("speech_audio") or task.get("voice_path")
            output_path = task.get("output_path") or task.get("out_audio_path")
            if not speech_audio or not output_path:
                raise ValueError("preview-5s 模式必须提供 speech_audio (或 voice_path) 与 output_path (或 out_audio_path)")
            _emit_progress(30, "preview", "正在生成 5 秒实时混听试听音频")
            preview_res = mixer.render_preview_5s(
                speech_audio,
                task.get("bgm_path"),
                output_path,
                start_ms=int(task.get("start_ms", 0)),
                duration_ms=int(task.get("duration_ms", 5000)),
                gain_mode=str(task.get("gain_mode") or "static"),
                bgm_volume_db=float(task.get("bgm_volume_db", -18.0)) if task.get("bgm_volume_db") is not None else -18.0,
                target_lufs=float(task.get("target_lufs", -16.0)) if task.get("target_lufs") is not None else -16.0,
                true_peak_dbtp=float(task.get("true_peak_dbtp", -1.0)) if task.get("true_peak_dbtp") is not None else -1.0,
                outro_fade_sec=float(task.get("outro_fade_sec", 1.2)) if task.get("outro_fade_sec") is not None else 1.2,
                dry_windows=task.get("dry_windows"),
                bgm_segments=task.get("bgm_segments"),
                no_bgm=bool(task.get("no_bgm", False)),
                bgm_mode=task.get("bgm_mode"),
                sidechain=task.get("sidechain"),
                macro_swell=task.get("macro_swell"),
                work_dir=task.get("work_dir"),
            )
            _emit_progress(100, "done", "5 秒试听音频已生成")
            _write_out(
                args.out_path,
                {
                    "ok": True,
                    "action": "preview-5s",
                    "output_path": preview_res["output_path"],
                    "measured_lufs": preview_res["measured_lufs"],
                    "measured_tp_dbtp": preview_res["measured_tp_dbtp"],
                    "is_silence": preview_res["is_silence"],
                    "preview": preview_res,
                    "warnings": [],
                },
            )
            return 0

        result: dict[str, Any] = {"ok": True, "warnings": []}
        sfx_plan = _load_json_or_path(task.get("sfx_plan"))

        if action in ("plan", "plan_and_mix"):
            handoff = _load_json_or_path(task.get("handoff"))
            if not isinstance(handoff, dict):
                raise ValueError("缺少有效 handoff 数据")
            overlay_spec = _load_json_or_path(task.get("overlay_spec"))
            broll_plan = _load_json_or_path(task.get("broll_plan"))
            existing_plan = _load_json_or_path(task.get("existing_plan"))
            effective_plan = _load_json_or_path(task.get("effective_plan"))
            style_audio = _load_json_or_path(task.get("style_audio"))
            sections = _load_json_or_path(task.get("sections"))
            managed_origins = set(task["managed_origins"]) if task.get("managed_origins") else None
            _emit_progress(25, "plan", "正在编排反吵闹音效时间轴")
            sfx_plan = planner.build_sfx_plan(
                handoff,
                overlay_spec=overlay_spec,
                broll_plan=broll_plan,
                existing_plan=existing_plan,
                managed_origins=managed_origins,
                density=str(task.get("density") or "standard"),
                bgm=task.get("bgm"),
                effective_plan=effective_plan if isinstance(effective_plan, dict) else None,
                style_audio=style_audio if isinstance(style_audio, dict) else None,
                sections=sections if isinstance(sections, dict) else None,
                bgm_segments=task.get("bgm_segments"),
                dry_windows=task.get("dry_windows"),
                gain_mode=task.get("gain_mode"),
                opening_end_ms=task.get("opening_end_ms"),
                schema_version=task.get("schema_version"),
            )
            if task.get("sfx_plan_out"):
                plan_out = Path(str(task["sfx_plan_out"]))
                plan_out.parent.mkdir(parents=True, exist_ok=True)
                plan_out.write_text(json.dumps(sfx_plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            result["sfx_plan"] = sfx_plan
            _emit_progress(50, "plan_done", f"已编排 {len(sfx_plan.get('events', []))} 个音效事件")

        if action in ("mix", "plan_and_mix"):
            if not isinstance(sfx_plan, dict):
                raise ValueError("mix 模式需要有效的 sfx_plan")
            voice_path = task.get("speech_audio") or task.get("voice_path")
            out_audio_path = task.get("output_path") or task.get("out_audio_path")
            if not voice_path or not out_audio_path:
                raise ValueError("mix 模式必须提供 speech_audio (或 voice_path) 与 output_path (或 out_audio_path)")
            raw_target_dur = task.get("target_duration_ms", task.get("duration_ms"))
            target_duration_ms = int(raw_target_dur) if raw_target_dur is not None else None
            _emit_progress(65, "mix", "正在预混音效总线并执行多段 BGM 终混与 ebur128 复测")
            mix_res = mixer.mix_audio_master(
                voice_path,
                sfx_plan,
                out_audio_path,
                work_dir=task.get("work_dir"),
                target_duration_ms=target_duration_ms,
            )
            sfx_plan["post_mix_verification"] = mix_res["post_mix_verification"]
            if task.get("sfx_plan_out"):
                plan_out = Path(str(task["sfx_plan_out"]))
                plan_out.parent.mkdir(parents=True, exist_ok=True)
                plan_out.write_text(json.dumps(sfx_plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            result["mix"] = mix_res
            result["output_path"] = mix_res["output_path"]
            result["measured_lufs"] = mix_res["measured_lufs"]
            result["measured_tp_dbtp"] = mix_res["measured_tp_dbtp"]
            result["sfx_plan"] = sfx_plan

        _emit_progress(100, "done", "sfx_engine 执行完成")
        _write_out(args.out_path, result)
        return 0

    except mixer.AudioQCFailedError as exc:
        _write_out(
            args.out_path,
            {
                "ok": False,
                "error": {"code": "AUDIO_QC_FAILED", "message": str(exc), "retryable": False},
            },
        )
        return 13
    except Exception as exc:  # noqa: BLE001
        _write_out(
            args.out_path,
            {
                "ok": False,
                "error": {"code": "SFX_ENGINE_ERROR", "message": str(exc), "retryable": False},
            },
        )
        return 20


if __name__ == "__main__":
    raise SystemExit(main())
