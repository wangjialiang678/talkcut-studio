from __future__ import annotations

from pathlib import Path

BUILTIN_STYLE_PACKS_DIR: Path = Path(__file__).resolve().parent

BUILTIN_STYLE_PACK_IDS: tuple[str, ...] = (
    "signature-interview-v1",
    "dense-knowledge-v2",
    "ceibs-cinema-restraint",
    "supplier-talking-head-v1",
)

__all__ = [
    "BUILTIN_STYLE_PACKS_DIR",
    "BUILTIN_STYLE_PACK_IDS",
]
