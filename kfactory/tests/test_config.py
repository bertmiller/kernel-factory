import unittest

from kfactory.config import HarnessConfig


class HarnessConfigTests(unittest.TestCase):
    def test_from_mapping_supports_nested_sections(self) -> None:
        data = {
            "paths": {
                "source": {"source_takehome_dir": "my_takehome"},
                "prompts": {"prompts_dir": "my_prompts"},
            },
            "evolution": {
                "topology": {"num_populations": 3, "workers": 2},
                "generations": {"initial_single_task_generations": 5},
                "randomness": {"cycle_seed": 99, "correctness_seeds": [1, 2, 3]},
            },
            "runtime": {
                "backends": {"backend_weights": {"codex": 1.0, "claude": 0.0}}
            },
            "workspace": {"lifecycle": {"keep_failed_worktrees": False}},
        }

        config = HarnessConfig.from_mapping(data)

        self.assertEqual(config.source_takehome_dir, "my_takehome")
        self.assertEqual(config.prompts_dir, "my_prompts")
        self.assertEqual(config.num_populations, 3)
        self.assertEqual(config.workers, 2)
        self.assertEqual(config.initial_single_task_generations, 5)
        self.assertEqual(config.cycle_seed, 99)
        self.assertEqual(config.correctness_seeds, [1, 2, 3])
        self.assertEqual(config.backend_weights, {"codex": 1.0, "claude": 0.0})
        self.assertFalse(config.keep_failed_worktrees)

    def test_top_level_values_override_nested_values(self) -> None:
        data = {
            "runtime": {"timeouts": {"agent_timeout_seconds": 700}},
            "agent_timeout_seconds": 1200,
        }

        config = HarnessConfig.from_mapping(data)

        self.assertEqual(config.agent_timeout_seconds, 1200)



if __name__ == "__main__":
    unittest.main()
