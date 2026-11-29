#!/usr/bin/env python3
"""Paper Edit Studio 启动入口。

用法：
    scripts/studio_web.py [--workspace workspace] [--port PORT]（默认 0=系统自动分配，8765 已让给 WorkBuddy） [--open]
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cutpoint_lab.studio.server import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
