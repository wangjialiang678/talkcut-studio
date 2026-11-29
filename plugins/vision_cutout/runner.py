"""macOS Vision 人像抠图编译缓存与优雅降级运行器（纯 Python stdlib）。

特性：
- 按 `portrait_cutout.swift` 内容 SHA-256 前 12 位编译缓存原生二进制至 `~/.talkcut/cache/bin/`；
- 使用 `fcntl.flock` 文件锁 + 临时产物 `os.replace` 保证并发安全；
- 非 macOS 或无 `swiftc` 时优雅返回 `{"available": False, "ok": False, "reason": ...}`，绝不抛异常阻断封面生产。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # Windows 等无 fcntl 平台
    fcntl = None  # type: ignore[assignment]

DEFAULT_BIN_CACHE_DIR = Path.home() / ".talkcut" / "cache" / "bin"
SWIFT_SOURCE_PATH = Path(__file__).resolve().parent / "portrait_cutout.swift"


def is_vision_available() -> tuple[bool, str]:
    """检测当前环境是否支持 macOS Vision 原生编译与运行。"""
    if platform.system() != "Darwin":
        return False, "non_macos"
    if not shutil.which("swiftc"):
        return False, "swiftc_unavailable"
    if not SWIFT_SOURCE_PATH.is_file():
        return False, "swift_source_missing"
    return True, "ok"


def compute_source_hash(source_path: Path | None = None) -> str:
    src = source_path or SWIFT_SOURCE_PATH
    return hashlib.sha256(src.read_bytes()).hexdigest()[:12]


def ensure_compiled_binary(
    *,
    cache_dir: str | Path | None = None,
    source_path: Path | None = None,
    timeout_sec: float = 90.0,
) -> tuple[Path | None, str]:
    """确保原生 Swift 二进制已按源码 SHA-256 编译并缓存，返回 `(binary_path, reason)`。"""
    avail, reason = is_vision_available()
    if not avail:
        return None, reason

    src = source_path or SWIFT_SOURCE_PATH
    src_hash = compute_source_hash(src)
    bin_dir = Path(cache_dir).expanduser() if cache_dir is not None else DEFAULT_BIN_CACHE_DIR
    bin_dir.mkdir(parents=True, exist_ok=True)
    target_bin = bin_dir / f"portrait_cutout_{src_hash}"

    if target_bin.is_file() and os.access(target_bin, os.X_OK):
        return target_bin, "cached"

    lock_path = bin_dir / f".portrait_cutout_{src_hash}.lock"
    tmp_bin = bin_dir / f".portrait_cutout_{src_hash}.{os.getpid()}.tmp"

    with open(lock_path, "w", encoding="utf-8") as lock_file:
        if fcntl is not None:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            # 获锁后二次检查，避免并发重复编译
            if target_bin.is_file() and os.access(target_bin, os.X_OK):
                return target_bin, "cached"

            swiftc = shutil.which("swiftc")
            if not swiftc:
                return None, "swiftc_unavailable"

            proc = subprocess.run(
                [
                    swiftc,
                    "-O",
                    "-framework",
                    "Vision",
                    "-framework",
                    "CoreImage",
                    "-framework",
                    "AppKit",
                    str(src),
                    "-o",
                    str(tmp_bin),
                ],
                capture_output=True,
                text=True,
                timeout=timeout_sec,
            )
            if proc.returncode != 0:
                if tmp_bin.exists():
                    try:
                        tmp_bin.unlink()
                    except OSError:
                        pass
                return None, f"swiftc_compile_failed:{proc.stderr.strip()[:300]}"

            os.chmod(tmp_bin, 0o755)
            os.replace(tmp_bin, target_bin)
            return target_bin, "compiled"
        except (OSError, subprocess.SubprocessError) as exc:
            if tmp_bin.exists():
                try:
                    tmp_bin.unlink()
                except OSError:
                    pass
            return None, f"compile_exception:{exc}"
        finally:
            if fcntl is not None:
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass


def run_vision_cutout(
    input_image: str | Path,
    *,
    out_png: str | Path | None = None,
    analyze_only: bool = False,
    pad: float = 0.04,
    feather: float = 1.2,
    no_crop: bool = False,
    cache_dir: str | Path | None = None,
    timeout_sec: float = 30.0,
) -> dict[str, Any]:
    """执行人像抠图或仅分析人脸质量。不可用时优雅返回 `available=False` 不抛异常。"""
    bin_path, status = ensure_compiled_binary(cache_dir=cache_dir)
    if bin_path is None:
        return {
            "available": False,
            "ok": False,
            "reason": status,
        }

    cmd = [str(bin_path), str(Path(input_image).resolve())]
    if analyze_only:
        cmd.append("--analyze-only")
    elif out_png is not None:
        cmd.extend(["--out", str(Path(out_png).resolve())])
    cmd.extend(["--pad", f"{pad:.4f}", "--feather", f"{feather:.2f}"])
    if no_crop:
        cmd.append("--no-crop")

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_sec)
        raw_out = proc.stdout.strip()
        if not raw_out:
            return {
                "available": True,
                "ok": False,
                "reason": f"empty_output:rc={proc.returncode}:{proc.stderr.strip()[:200]}",
            }
        data = json.loads(raw_out.splitlines()[-1])
        if isinstance(data, dict):
            data["available"] = True
            data["binary_status"] = status
            return data
        return {"available": True, "ok": False, "reason": "invalid_json_root"}
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        return {"available": True, "ok": False, "reason": f"runtime_error:{exc}"}


def analyze_portrait(input_image: str | Path, *, cache_dir: str | Path | None = None) -> dict[str, Any]:
    """便捷接口：仅运行人脸框、质量分、闭眼 EAR 与张嘴 MAR 分析。"""
    return run_vision_cutout(input_image, analyze_only=True, cache_dir=cache_dir)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TalkCut macOS Vision Cutout Runner")
    parser.add_argument("--in", dest="in_path", required=True)
    parser.add_argument("--out", dest="out_path", required=True)
    args = parser.parse_args(argv)

    task = json.loads(Path(args.in_path).read_text(encoding="utf-8"))
    print(json.dumps({"event": "progress", "pct": 20, "stage": "vision", "msg": "调用 macOS Vision"}), flush=True)
    res = run_vision_cutout(
        task["input_image"],
        out_png=task.get("out_png"),
        analyze_only=bool(task.get("analyze_only", False)),
        pad=float(task.get("pad", 0.04)),
        feather=float(task.get("feather", 1.2)),
        no_crop=bool(task.get("no_crop", False)),
        cache_dir=task.get("cache_dir"),
    )
    print(json.dumps({"event": "progress", "pct": 100, "stage": "done", "msg": "Vision 执行结束"}), flush=True)
    out = Path(args.out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(res, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
