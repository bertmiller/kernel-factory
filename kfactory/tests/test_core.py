import unittest
from tempfile import TemporaryDirectory
from pathlib import Path

from kfactory.backends.common import extract_code_from_response
from kfactory.runner import (
    _extract_candidate_idea,
    _recover_candidate_source_from_session,
    _parse_optimize_output_contract,
)
from kfactory.selection import choose_parent
from kfactory.target import source_hash


class TargetTests(unittest.TestCase):
    def test_source_hash_is_deterministic(self) -> None:
        text = "from problem import Problem\nclass KernelBuilder:\n    pass\n"
        self.assertEqual(source_hash(text), source_hash(text))

    def test_source_hash_changes_with_text(self) -> None:
        base = "from problem import Problem\nclass KernelBuilder:\n    pass\n"
        changed = base + "# change\n"
        self.assertNotEqual(source_hash(base), source_hash(changed))


class SelectionTests(unittest.TestCase):
    def test_choose_parent_prefers_better_cycles(self) -> None:
        candidates = [
            {"id": 1, "cycles": 1000.0, "children_generated": 0},
            {"id": 2, "cycles": 2000.0, "children_generated": 0},
        ]
        wins = 0
        for _ in range(200):
            picked = choose_parent(
                candidates,
                weight_fitness=0.9,
                weight_diversity=0.1,
                softmax_temp=0.2,
            )
            if picked["id"] == 1:
                wins += 1
        self.assertGreater(wins, 120)


class OptimizeOutputContractTests(unittest.TestCase):
    def test_parse_optimize_output_contract(self) -> None:
        text = """
<TITLE>Stage scratch reuse</TITLE>
<insights>
Keep staged values in scratch to cut repeated loads.
Watch slot limits when hoisting.
</insights>
<code>print("ok")</code>
"""
        parsed = _parse_optimize_output_contract(text)
        self.assertEqual(parsed["title"], "Stage scratch reuse")
        self.assertIn("Keep staged values in scratch", parsed["insights"])

    def test_extract_code_from_tagged_output(self) -> None:
        text = """
<TITLE>Stage scratch reuse</TITLE>
<insights>Avoid repeated loads from memory.</insights>
<code>
def kernel():
    return 1
</code>
"""
        code = extract_code_from_response(text, "python")
        self.assertIsNotNone(code)
        self.assertIn("def kernel()", code)

    def test_extract_code_from_tagged_output_with_inner_fence(self) -> None:
        text = """
<TITLE>Vectorized rewrite</TITLE>
<insights>Keep loads under slot limits.</insights>
<code>
```python
def kernel():
    return 2
```
</code>
"""
        code = extract_code_from_response(text, "python")
        self.assertIsNotNone(code)
        self.assertEqual(code.strip(), "def kernel():\n    return 2")

    def test_extract_candidate_idea_prefers_title_tag(self) -> None:
        text = """
<TITLE>Pipeline rounds with staged buffers</TITLE>
<insights>Checkpoint after every correct improvement.</insights>
<code>print("ok")</code>
"""
        idea = _extract_candidate_idea(text)
        self.assertEqual(idea, "Pipeline rounds with staged buffers")


class SourceRecoveryTests(unittest.TestCase):
    def test_prefers_target_file_over_checkpoint(self) -> None:
        with TemporaryDirectory() as td:
            root = Path(td)
            (root / "checkpoint.py").write_text("candidate checkpoint\n")
            (root / "perf_takehome.py").write_text("candidate target\n")
            recovered, source = _recover_candidate_source_from_session(
                worktree_path=root,
                target_rel="perf_takehome.py",
                template_text="template\n",
                parent_text="parent\n",
                materialize_source=lambda raw, _template: raw,
            )
            self.assertEqual(recovered, "candidate target\n")
            self.assertEqual(source, "perf_takehome.py")

    def test_uses_target_when_checkpoint_missing(self) -> None:
        with TemporaryDirectory() as td:
            root = Path(td)
            (root / "perf_takehome.py").write_text("candidate target\n")
            recovered, source = _recover_candidate_source_from_session(
                worktree_path=root,
                target_rel="perf_takehome.py",
                template_text="template\n",
                parent_text="parent\n",
                materialize_source=lambda raw, _template: raw,
            )
            self.assertEqual(recovered, "candidate target\n")
            self.assertEqual(source, "perf_takehome.py")

    def test_falls_back_to_checkpoint_when_target_missing(self) -> None:
        with TemporaryDirectory() as td:
            root = Path(td)
            (root / "checkpoint.py").write_text("candidate checkpoint\n")
            recovered, source = _recover_candidate_source_from_session(
                worktree_path=root,
                target_rel="perf_takehome.py",
                template_text="template\n",
                parent_text="parent\n",
                materialize_source=lambda raw, _template: raw,
            )
            self.assertEqual(recovered, "candidate checkpoint\n")
            self.assertEqual(source, "checkpoint.py")

    def test_skips_parent_equivalent_sources(self) -> None:
        with TemporaryDirectory() as td:
            root = Path(td)
            (root / "checkpoint.py").write_text("parent\n")
            (root / "perf_takehome.py").write_text("parent\n")
            recovered, source = _recover_candidate_source_from_session(
                worktree_path=root,
                target_rel="perf_takehome.py",
                template_text="template\n",
                parent_text="parent\n",
                materialize_source=lambda raw, _template: raw,
            )
            self.assertIsNone(recovered)
            self.assertIsNone(source)


if __name__ == "__main__":
    unittest.main()
