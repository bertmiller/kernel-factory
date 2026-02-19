from __future__ import annotations

import hashlib
from pathlib import Path

def source_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def read_target(path: str | Path) -> str:
    return Path(path).read_text()


def write_target(path: str | Path, text: str) -> None:
    Path(path).write_text(text)
