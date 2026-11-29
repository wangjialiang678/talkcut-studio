"""sfx_engine 插件子进程入口（支持 --in / --out 与 stdout NDJSON 进度）。"""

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
    parser.add_argument("--in", dest="in_path", required=True, help="输入任务 JSON 路径")
    parser.add_argument("--out", dest="out_path", required=True, help="输出结果 JSON 路径")
    args = parser.parse_args(argv)

    try:
        task = json.loads(Path(args.in_path).read_text(encoding="utf-8"))
        action = str(task.get("action") or "plan_and_mix")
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

        result: dict[str, Any] = {"ok": True, "warnings": []}
        sfx_plan = _load_json_or_path(task.get("sfx_plan"))

        if action in ("plan", "plan_and_mix"):
            handoff = _load_json_or_path(task.get("handoff"))
            if not isinstance(handoff, dict):
                raise ValueError("缺少有效 handoff 数据")
            overlay_spec = _load_json_or_path(task.get("overlay_spec"))
            broll_plan = _load_json_or_path(task.get("broll_plan"))
            existing_plan = _load_json_or_path(task.get("existing_plan"))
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
            voice_path = task.get("voice_path")
            out_audio_path = task.get("out_audio_path")
            if not voice_path or not out_audio_path:
                raise ValueError("mix 模式必须提供 voice_path 与 out_audio_path")
            _emit_progress(65, "mix", "正在预混音效总线并执行 BGM 侧链混音与 ebur128 复测")
            mix_res = mixer.mix_audio_master(
                voice_path,
                sfx_plan,
                out_audio_path,
                work_dir=task.get("work_dir"),
            )
            sfx_plan["post_mix_verification"] = mix_res["post_mix_verification"]
            if task.get("sfx_plan_out"):
                plan_out = Path(str(task["sfx_plan_out"]))
                plan_out.parent.mkdir(parents=True, exist_ok=True)
                plan_out.write_text(json.dumps(sfx_plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            result["mix"] = mix_res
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
