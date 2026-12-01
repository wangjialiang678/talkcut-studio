#!/usr/bin/env python3
"""TalkCut Studio 统一测试入口。

用法：
  - 全量测试（默认兼容原有行为）：`uv run scripts/run_tests.py`
  - 快速核心测试（~15s 内并发跑完核心逻辑 + 契约 + AST 零重依赖门禁）：`uv run scripts/run_tests.py --fast`
  - 查看 `--fast` 跳过的慢速/重渲染测试清单：`uv run scripts/run_tests.py --list-slow`
  - 调节 `--fast` 并发度或透传 unittest 参数：`uv run scripts/run_tests.py --fast --jobs 4 -v`
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


# 含真实长视频合成、FFmpeg 多轮重编码、Playwright/Chrome 渲染或隔离插件 venv 子进程的慢速 E2E 测试文件；
# `--fast` 模式跳过此类文件，保留全部核心算法、契约校验、AST 零重依赖门禁与轻量定向测试。
SLOW_TEST_FILES: frozenset[str] = frozenset(
    {
        "test_asr_local.py",
        "test_audio_master_handoff_qa.py",
        "test_audit_fixes.py",
        "test_broll_contact_sheet.py",
        "test_broll_stock_providers.py",
        "test_cli_flow.py",
        "test_cover_and_cutout.py",
        "test_direct_copy.py",
        "test_dogfood_hotfixes.py",
        "test_export_acceleration.py",
        "test_export_modes.py",
        "test_ffmpeg_export_integration.py",
        "test_light_director.py",
        "test_multicam_cli_e2e.py",
        "test_multicam_core.py",
        "test_multicam_nle_export.py",
        "test_multicam_render_e2e.py",
        "test_nle_export.py",
        "test_overlay_bridge.py",
        "test_plugin_runner.py",
        "test_polish_orchestrator.py",
        "test_polish_v3_dual_style.py",
        "test_prep.py",
        "test_sfx_engine.py",
        "test_sfx_engine_v2.py",
        "test_smart_cut.py",
        "test_sprint2_integration.py",
        "test_sprint2_motion_sfx.py",
        "test_sprint2_p1_fixes_b.py",
        "test_sprint2_subtitle_visual.py",
        "test_sprint2_template_vlm_g1.py",
        "test_sprint3_fx_craft.py",
        "test_sprint3_visual_alignment.py",
        "test_sprint4_audio_filler.py",
        "test_sprint4_emphasis_and_lt.py",
        "test_sprint5_roi3_clock_atomic_nle.py",
        "test_studio_gate2_bgm.py",
        "test_v2_cli_wiring.py",
        "test_v2_studio_api.py",
        "test_visual_ass.py",
        "test_visual_ass_v3.py",
    }
)

# 位于慢速 E2E 文件内、但自身纯逻辑/AST 无重媒体依赖的必跑门禁目标；
# `--fast` 模式精准纳入这些目标，确保 CLI 顶层导入 AST、字幕精校 AST 与口癖核心规则不随慢测漏检。
FAST_EXTRA_TARGETS: tuple[str, ...] = (
    "tests.test_cli_flow.CliSourceGuardTests",
    "tests.test_sprint2_subtitle_visual.SubtitlePolisherTests",
    "tests.test_sprint4_audio_filler.FiveCategoryFillerDetectTests",
)

_UNITTEST_RAN_RE = re.compile(r"^Ran\s+(\d+)\s+tests?\s+in\b", re.MULTILINE)


def _ensure_supported_python() -> None:
    if sys.version_info >= (3, 11):
        return
    for name in ("python3.14", "python3.13", "python3.12", "python3.11"):
        candidate = shutil.which(name)
        if candidate:
            os.execv(candidate, [candidate, *sys.argv])
    raise SystemExit("Python 3.11+ is required. Install python3.11 or run with a newer interpreter.")


def _discover_test_files(tests_dir: Path, *, fast: bool) -> tuple[list[Path], list[Path]]:
    all_files = sorted(tests_dir.glob("test_*.py"))
    if not fast:
        return all_files, []
    selected: list[Path] = []
    skipped: list[Path] = []
    for path in all_files:
        if path.name in SLOW_TEST_FILES:
            skipped.append(path)
        else:
            selected.append(path)
    return selected, skipped


def _parse_tests_run(stderr_text: str) -> int | None:
    matches = _UNITTEST_RAN_RE.findall(stderr_text or "")
    if not matches:
        return None
    return sum(int(m) for m in matches)


def _run_unittest_streaming(
    cmd: list[str],
    *,
    root: Path,
    env: dict[str, str],
) -> tuple[int, int | None]:
    """实时透传 stderr 并解析 unittest 实际执行测试数，防零收集假绿。"""
    proc = subprocess.Popen(
        cmd,
        cwd=root,
        env=env,
        stderr=subprocess.PIPE,
        text=True,
    )
    stderr_lines: list[str] = []
    assert proc.stderr is not None
    for line in proc.stderr:
        sys.stderr.write(line)
        sys.stderr.flush()
        stderr_lines.append(line)
    returncode = proc.wait()
    ran = _parse_tests_run("".join(stderr_lines))
    return returncode, ran


def _run_unittest_shard(
    targets: list[str],
    *,
    root: Path,
    env: dict[str, str],
    extra_args: list[str],
) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, "-m", "unittest", *extra_args, *targets]
    return subprocess.run(cmd, cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def main(argv: list[str] | None = None) -> int:
    _ensure_supported_python()
    parser = argparse.ArgumentParser(
        description="Run TalkCut Studio test suite (default: full unittest discovery; --fast: core + contracts + AST gates).",
    )
    parser.add_argument(
        "--fast",
        action="store_true",
        help="快速模式：跳过含真视频重渲染/Chrome/插件 venv 的慢速 E2E 文件，并并发执行核心逻辑、契约与 AST 零重依赖门禁",
    )
    parser.add_argument(
        "--jobs",
        "-j",
        type=int,
        default=None,
        help="--fast 模式并发 worker 数（默认 min(4, CPU 核数)；传 1 可退回单进程）",
    )
    parser.add_argument(
        "--list-slow",
        action="store_true",
        help="打印 `--fast` 模式跳过的慢速测试文件列表后退出",
    )
    args, extra_args = parser.parse_known_args(argv)

    root = Path(__file__).resolve().parents[1]
    tests_dir = root / "tests"

    if args.list_slow:
        _selected, skipped = _discover_test_files(tests_dir, fast=True)
        for path in skipped:
            print(path.relative_to(root).as_posix())
        return 0

    env = os.environ.copy()
    existing_py = env.get("PYTHONPATH", "")
    src_path = str(root / "src")
    env["PYTHONPATH"] = f"{src_path}{os.pathsep}{existing_py}" if existing_py else src_path

    if not args.fast:
        cmd = [sys.executable, "-m", "unittest", "discover", "-s", "tests", *extra_args]
        returncode, ran = _run_unittest_streaming(cmd, root=root, env=env)
        if returncode == 0 and (ran is None or ran == 0):
            print(
                "[run_tests] ERROR: Ran 0 tests — zero-collection guard triggered (refusing false green).",
                file=sys.stderr,
                flush=True,
            )
            return 1
        return returncode

    env["TALKCUT_FAST_TESTS"] = "1"
    selected, skipped = _discover_test_files(tests_dir, fast=True)
    if not selected and not FAST_EXTRA_TARGETS:
        print("No fast test files discovered under tests/.", file=sys.stderr)
        return 1

    targets = [f"tests.{path.stem}" for path in selected] + list(FAST_EXTRA_TARGETS)
    default_jobs = max(1, min(4, os.cpu_count() or 2))
    workers = max(1, min(8, int(args.jobs))) if args.jobs is not None else default_jobs
    workers = min(workers, len(targets))

    print(
        f"[run_tests --fast] running {len(selected)} core/contract/AST test files + "
        f"{len(FAST_EXTRA_TARGETS)} pinned AST/core gates "
        f"(skipped {len(skipped)} slow video/Chrome/plugin E2E files, workers={workers})",
        file=sys.stderr,
        flush=True,
    )
    t0 = time.monotonic()

    if workers == 1:
        cmd = [sys.executable, "-m", "unittest", *extra_args, *targets]
        returncode, ran = _run_unittest_streaming(cmd, root=root, env=env)
        if returncode == 0 and (ran is None or ran == 0):
            print(
                "[run_tests --fast] ERROR: Ran 0 tests — zero-collection guard triggered (refusing false green).",
                file=sys.stderr,
                flush=True,
            )
            returncode = 1
        elapsed = time.monotonic() - t0
        print(f"[run_tests --fast] finished in {elapsed:.2f}s (ran={ran or 0}, exit={returncode})", file=sys.stderr, flush=True)
        return returncode

    # 按文件大小降序轮转分桶，让各并发分片耗时更均衡；补充 AST 门禁均摊到各分片
    weighted = sorted(selected, key=lambda p: p.stat().st_size, reverse=True)
    shards: list[list[str]] = [[] for _ in range(workers)]
    for idx, path in enumerate(weighted):
        shards[idx % workers].append(f"tests.{path.stem}")
    for idx, extra_target in enumerate(FAST_EXTRA_TARGETS):
        shards[idx % workers].append(extra_target)

    exit_code = 0
    total_ran = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [
            pool.submit(_run_unittest_shard, shard, root=root, env=env, extra_args=extra_args)
            for shard in shards
            if shard
        ]
        for shard_idx, fut in enumerate(futures, start=1):
            proc = fut.result()
            shard_ran = _parse_tests_run(proc.stderr or "")
            if shard_ran is not None:
                total_ran += shard_ran
            if proc.returncode != 0:
                exit_code = proc.returncode
                print(f"\n--- [shard {shard_idx} FAILED (exit={proc.returncode})] ---", file=sys.stderr)
                if proc.stdout:
                    print(proc.stdout, file=sys.stderr, end="")
                if proc.stderr:
                    print(proc.stderr, file=sys.stderr, end="")
            elif "-v" in extra_args or "--verbose" in extra_args:
                if proc.stderr:
                    print(proc.stderr, file=sys.stderr, end="")
            else:
                # 汇总通过分片的最后两行统计（Ran X tests in Ys / OK）
                tail = [ln.strip() for ln in (proc.stderr or "").splitlines() if ln.strip()][-2:]
                print(f"  [shard {shard_idx}] {' | '.join(tail)}", file=sys.stderr)

    if exit_code == 0 and total_ran == 0:
        print(
            "[run_tests --fast] ERROR: Ran 0 tests across all shards — zero-collection guard triggered (refusing false green).",
            file=sys.stderr,
            flush=True,
        )
        exit_code = 1

    elapsed = time.monotonic() - t0
    status = "OK" if exit_code == 0 else f"FAILED (exit={exit_code})"
    print(f"[run_tests --fast] {status} in {elapsed:.2f}s (total_ran={total_ran})", file=sys.stderr, flush=True)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
