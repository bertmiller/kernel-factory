from __future__ import annotations

import json
import random
import string
import time
from pathlib import Path
from typing import Any


def utc_ts() -> float:
    return time.time()


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def ensure_dir(path: str | Path) -> Path:
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    return p


def json_dumps(data: Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


def short_id(prefix: str = "") -> str:
    rand = "".join(random.choices(string.ascii_lowercase + string.digits, k=8))
    if prefix:
        return f"{prefix}{rand}"
    return rand

