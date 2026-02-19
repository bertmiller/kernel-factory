from __future__ import annotations

import math
import random
from typing import Any


def choose_parent(
    candidates: list[dict[str, Any]],
    *,
    weight_fitness: float,
    weight_diversity: float,
    softmax_temp: float,
) -> dict[str, Any]:
    if not candidates:
        raise ValueError("No candidates available for parent selection.")

    cycles_values = [float(c.get("cycles", 1e12)) for c in candidates]
    min_cycles = min(cycles_values)
    max_cycles = max(cycles_values)
    denom = max(max_cycles - min_cycles, 1e-9)

    child_counts = [int(c.get("children_generated", 0)) for c in candidates]
    max_children = max(child_counts) if child_counts else 0
    child_denom = max(max_children + 1, 1)

    scored: list[tuple[dict[str, Any], float]] = []
    for item in candidates:
        cycles = float(item.get("cycles", 1e12))
        children = int(item.get("children_generated", 0))

        fitness_norm = (max_cycles - cycles) / denom
        diversity_norm = children / child_denom
        score = (weight_fitness * fitness_norm) + (
            weight_diversity * (1.0 - diversity_norm)
        )
        scored.append((item, score))

    temp = max(softmax_temp, 1e-6)
    logits = [s / temp for _, s in scored]
    max_logit = max(logits)
    weights = [math.exp(v - max_logit) for v in logits]
    total = sum(weights)
    if total <= 0:
        return random.choice(candidates)

    r = random.random() * total
    acc = 0.0
    for (item, _), w in zip(scored, weights):
        acc += w
        if acc >= r:
            return item
    return scored[-1][0]

