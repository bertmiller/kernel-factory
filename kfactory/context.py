from __future__ import annotations

import json
from typing import Any

from .db import EvolutionDB


def build_context_pack(
    db: EvolutionDB,
    *,
    run_id: str,
    parent_id: int,
    recent_titles_limit: int = 12,
) -> str:
    recent_optimize_titles: list[dict[str, Any]] = []
    recent_titles_fn = getattr(db, "list_recent_optimize_titles", None)
    if callable(recent_titles_fn):
        try:
            rows = recent_titles_fn(run_id, recent_titles_limit)
        except Exception:
            rows = []
        if isinstance(rows, list):
            recent_optimize_titles = [item for item in rows if isinstance(item, dict)]
    payload = {
        "recent_optimize_titles": recent_optimize_titles,
    }
    return json.dumps(payload, indent=2, sort_keys=True)
