from __future__ import annotations

import unittest

from kfactory.config import HarnessConfig
from kfactory.models import TaskType
from kfactory.runner import EvolutionHarness


class _OptimizeFakeDB:
    def __init__(
        self,
        *,
        generations: dict[int, int],
        inflight_by_island: dict[int, int] | None = None,
        upper_generation: int = 999,
    ) -> None:
        self.generations = generations
        self.inflight_by_island = inflight_by_island or {}
        self.upper_generation = upper_generation
        self.enqueued: list[dict] = []
        self.incremented_parent_ids: list[int] = []

    def get_window_state(self, run_id: str) -> dict[str, int]:
        return {"upper_generation": int(self.upper_generation)}

    def get_population(self, run_id: str, island_id: int) -> dict[str, int]:
        return {"generation": int(self.generations[island_id])}

    def count_inflight_optimize(self, run_id: str, island_id: int) -> int:
        return int(self.inflight_by_island.get(island_id, 0))

    def get_parent_candidates(self, run_id: str, island_id: int) -> list[dict[str, float | int]]:
        return [{"id": island_id + 1000, "cycles": 1000.0, "children_generated": 0}]

    def increment_parent_children(self, parent_id: int) -> None:
        self.incremented_parent_ids.append(int(parent_id))

    def enqueue_task(self, **kwargs):
        self.enqueued.append(kwargs)
        return len(self.enqueued)


class OptimizeSchedulerTests(unittest.TestCase):
    def test_initial_generations_use_single_task_per_island(self) -> None:
        harness = EvolutionHarness.__new__(EvolutionHarness)
        harness.run_id = "run_test"
        harness.config = HarnessConfig(
            num_populations=3,
            optimize_queue_depth_per_island=2,
            initial_single_task_generations=2,
            max_generations=20,
        )
        harness._generation_ceiling = None
        fake_db = _OptimizeFakeDB(generations={0: 0, 1: 1, 2: 0})
        harness.db = fake_db

        harness._enqueue_optimize_tasks()

        self.assertEqual(len(fake_db.enqueued), 3)
        by_island = {0: 0, 1: 0, 2: 0}
        for task in fake_db.enqueued:
            self.assertEqual(task["task_type"], TaskType.OPTIMIZE)
            island_id = int(task["island_id"])
            by_island[island_id] += 1
        self.assertEqual(by_island, {0: 1, 1: 1, 2: 1})

    def test_post_initial_generations_refill_to_configured_depth(self) -> None:
        harness = EvolutionHarness.__new__(EvolutionHarness)
        harness.run_id = "run_test"
        harness.config = HarnessConfig(
            num_populations=2,
            optimize_queue_depth_per_island=2,
            initial_single_task_generations=2,
            max_generations=20,
        )
        harness._generation_ceiling = None
        fake_db = _OptimizeFakeDB(generations={0: 2, 1: 3}, inflight_by_island={0: 0, 1: 1})
        harness.db = fake_db

        harness._enqueue_optimize_tasks()

        self.assertEqual(len(fake_db.enqueued), 3)
        by_island = {0: 0, 1: 0}
        for task in fake_db.enqueued:
            self.assertEqual(task["task_type"], TaskType.OPTIMIZE)
            island_id = int(task["island_id"])
            by_island[island_id] += 1
        self.assertEqual(by_island, {0: 2, 1: 1})


if __name__ == "__main__":
    unittest.main()
