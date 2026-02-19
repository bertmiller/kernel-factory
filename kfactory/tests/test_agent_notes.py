from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from kfactory.runner import (
    _AGENT_NOTES_MAX_BYTES,
    _AGENT_NOTES_PER_FILE_MAX,
    _PRIOR_ATTEMPTS_MAX_BYTES,
    _capture_agent_notes,
    _inject_parent_notes,
    _inject_prior_attempts,
    _is_unfilled_progress_template,
    _write_note_templates,
)


class CaptureAgentNotesTests(unittest.TestCase):
    def test_no_notes_dir_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(_capture_agent_notes(Path(tmp)))

    def test_empty_notes_dir_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "notes").mkdir()
            self.assertIsNone(_capture_agent_notes(Path(tmp)))

    def test_progress_file_captured(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            notes = Path(tmp) / "notes"
            notes.mkdir()
            (notes / "progress.md").write_text("# Progress\nstep 1")
            result = _capture_agent_notes(Path(tmp))
            self.assertIsNotNone(result)
            self.assertIn("progress.md", result)
            self.assertIn("step 1", result["progress.md"])

    def test_unrecognized_file_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            notes = Path(tmp) / "notes"
            notes.mkdir()
            (notes / "probes.md").write_text("# Probes\ndata here")
            result = _capture_agent_notes(Path(tmp))
            self.assertIsNone(result)

    def test_empty_file_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            notes = Path(tmp) / "notes"
            notes.mkdir()
            (notes / "progress.md").write_text("  \n  ")
            self.assertIsNone(_capture_agent_notes(Path(tmp)))

    def test_large_file_truncated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            notes = Path(tmp) / "notes"
            notes.mkdir()
            big_content = "x" * (_AGENT_NOTES_PER_FILE_MAX + 5000)
            (notes / "progress.md").write_text(big_content)
            result = _capture_agent_notes(Path(tmp))
            self.assertIsNotNone(result)
            self.assertLessEqual(
                len(result["progress.md"].encode("utf-8")),
                _AGENT_NOTES_PER_FILE_MAX,
            )

    def test_total_cap_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            notes = Path(tmp) / "notes"
            notes.mkdir()
            content = "a" * (_AGENT_NOTES_MAX_BYTES + 1)
            (notes / "progress.md").write_text(content)
            result = _capture_agent_notes(Path(tmp))
            self.assertIsNotNone(result)
            total = sum(len(v.encode("utf-8")) for v in result.values())
            self.assertLessEqual(total, _AGENT_NOTES_MAX_BYTES)

    def test_unrecognized_files_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            notes = Path(tmp) / "notes"
            notes.mkdir()
            (notes / "random.txt").write_text("should be ignored")
            self.assertIsNone(_capture_agent_notes(Path(tmp)))


class InjectParentNotesTests(unittest.TestCase):
    def test_creates_dir_and_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp)
            notes_data = {
                "progress.md": "# Inherited progress",
            }
            _inject_parent_notes(wt, notes_data)
            self.assertTrue((wt / "notes").is_dir())
            content = (wt / "notes" / "parent_session.md").read_text()
            self.assertIn("# Inherited progress", content)

    def test_preexisting_dir_ok(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp)
            (wt / "notes").mkdir()
            _inject_parent_notes(wt, {"progress.md": "data"})
            content = (wt / "notes" / "parent_session.md").read_text()
            self.assertIn("data", content)

    def test_unrecognized_filenames_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp)
            _inject_parent_notes(wt, {"evil.sh": "rm -rf /"})
            self.assertFalse((wt / "notes" / "evil.sh").exists())
            self.assertFalse((wt / "notes" / "parent_session.md").exists())

    def test_roundtrip_capture_inject(self) -> None:
        """Capture from one worktree, inject into another, verify content."""
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src"
            dst = Path(tmp) / "dst"
            src.mkdir()
            dst.mkdir()
            (src / "notes").mkdir()
            (src / "notes" / "progress.md").write_text("progress data")

            captured = _capture_agent_notes(src)
            self.assertIsNotNone(captured)

            _inject_parent_notes(dst, captured)
            content = (dst / "notes" / "parent_session.md").read_text()
            self.assertIn("progress data", content)


class WriteNoteTemplatesTests(unittest.TestCase):
    def test_creates_progress_file_with_substitutions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp)
            _write_note_templates(wt, run_id="run_abc", island_id=3, parent_id=42)
            progress = (wt / "notes" / "progress.md").read_text()
            self.assertIn("run_abc", progress)
            self.assertIn("baseline_cycles: unknown", progress)
            self.assertNotIn("{{ISLAND_ID}}", progress)

    def test_preexisting_dir_ok(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp)
            (wt / "notes").mkdir()
            _write_note_templates(wt, run_id="r1", island_id=0, parent_id=1)
            self.assertTrue((wt / "notes" / "progress.md").exists())

    def test_templates_are_capturable(self) -> None:
        """Templates written by _write_note_templates can be captured back."""
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp)
            _write_note_templates(wt, run_id="r1", island_id=1, parent_id=10)
            captured = _capture_agent_notes(wt)
            self.assertIsNotNone(captured)
            self.assertIn("progress.md", captured)


def _make_attempt(
    id: int,
    status: str = "accepted",
    cycles: float | None = 2000.0,
    progress: str = "# Progress\nsome notes",
    optimize_title: str = "",
    reason: str = "",
) -> dict:
    meta: dict = {"agent_notes": {"progress.md": progress}}
    if optimize_title:
        meta["optimize_title"] = optimize_title
    if reason:
        meta["reason"] = reason
    return {
        "id": id,
        "status": status,
        "cycles": cycles,
        "metadata_json": meta,
    }


class InjectPriorAttemptsTests(unittest.TestCase):
    def test_empty_list_no_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp)
            _inject_prior_attempts(wt, [])
            self.assertFalse((wt / "notes" / "prior_attempts.md").exists())

    def test_single_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp)
            attempts = [_make_attempt(10, "accepted", 1800.0, "tried unrolling")]
            _inject_prior_attempts(wt, attempts)
            content = (wt / "notes" / "prior_attempts.md").read_text()
            self.assertIn("Attempt 10", content)
            self.assertIn("accepted", content)
            self.assertIn("1800.0 cycles", content)
            self.assertIn("tried unrolling", content)

    def test_multiple_attempts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp)
            attempts = [
                _make_attempt(10, "accepted", 1800.0, "loop unrolling worked"),
                _make_attempt(11, "rejected", None, "tiling broke correctness", reason="duplicate candidate"),
            ]
            _inject_prior_attempts(wt, attempts)
            content = (wt / "notes" / "prior_attempts.md").read_text()
            self.assertIn("Attempt 10", content)
            self.assertIn("Attempt 11", content)
            self.assertIn("loop unrolling worked", content)
            self.assertIn("tiling broke correctness", content)
            self.assertIn("duplicate candidate", content)

    def test_size_limit_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp)
            big_notes = "x" * (_PRIOR_ATTEMPTS_MAX_BYTES + 1000)
            attempts = [_make_attempt(i, "accepted", 2000.0, big_notes) for i in range(5)]
            _inject_prior_attempts(wt, attempts)
            content = (wt / "notes" / "prior_attempts.md").read_text()
            self.assertLessEqual(
                len(content.encode("utf-8")), _PRIOR_ATTEMPTS_MAX_BYTES + 500
            )

    def test_no_notes_attempt_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp)
            attempts = [
                {"id": 10, "status": "accepted", "cycles": 2000.0, "metadata_json": {}},
                _make_attempt(11, "accepted", 1900.0, "real notes here"),
            ]
            _inject_prior_attempts(wt, attempts)
            content = (wt / "notes" / "prior_attempts.md").read_text()
            self.assertNotIn("Attempt 10", content)
            self.assertIn("Attempt 11", content)

    def test_optimize_title_included(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp)
            attempts = [_make_attempt(10, "accepted", 1800.0, "notes", optimize_title="Loop Unrolling")]
            _inject_prior_attempts(wt, attempts)
            content = (wt / "notes" / "prior_attempts.md").read_text()
            self.assertIn("Loop Unrolling", content)

    def test_rejection_reason_included(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp)
            attempts = [_make_attempt(10, "rejected", None, "tried X", reason="duplicate candidate")]
            _inject_prior_attempts(wt, attempts)
            content = (wt / "notes" / "prior_attempts.md").read_text()
            self.assertIn("duplicate candidate", content)

    def test_unfilled_template_skipped(self) -> None:
        """Attempts with only the unfilled progress template should not be injected."""
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp)
            _write_note_templates(wt, run_id="r1", island_id=0, parent_id=1)
            unfilled = (wt / "notes" / "progress.md").read_text()
            attempts = [_make_attempt(10, "rejected", None, unfilled)]
            # Clear the worktree so we can detect whether injection happens
            import shutil
            shutil.rmtree(wt / "notes")
            _inject_prior_attempts(wt, attempts)
            self.assertFalse((wt / "notes" / "prior_attempts.md").exists())

    def test_unfilled_template_mixed_with_real(self) -> None:
        """Unfilled templates are skipped but real attempts still injected."""
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp)
            _write_note_templates(wt, run_id="r1", island_id=0, parent_id=1)
            unfilled = (wt / "notes" / "progress.md").read_text()
            attempts = [
                _make_attempt(10, "rejected", None, unfilled),
                _make_attempt(11, "accepted", 1800.0, "tried loop unrolling — worked great"),
                _make_attempt(12, "rejected", None, unfilled),
            ]
            import shutil
            shutil.rmtree(wt / "notes")
            _inject_prior_attempts(wt, attempts)
            content = (wt / "notes" / "prior_attempts.md").read_text()
            self.assertNotIn("Attempt 10", content)
            self.assertNotIn("Attempt 12", content)
            self.assertIn("Attempt 11", content)
            self.assertIn("tried loop unrolling", content)


class IsUnfilledProgressTemplateTests(unittest.TestCase):
    def test_unfilled_template_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp)
            _write_note_templates(wt, run_id="r1", island_id=0, parent_id=1)
            content = (wt / "notes" / "progress.md").read_text()
            self.assertTrue(_is_unfilled_progress_template(content))

    def test_real_notes_not_flagged(self) -> None:
        self.assertFalse(_is_unfilled_progress_template("# Progress\ntried loop unrolling"))

    def test_partially_filled_not_flagged(self) -> None:
        content = (
            "# Optimization progress\n"
            "baseline_cycles: 1406\n"
            "best_cycles: 1350\n"
            "active_direction: loop unrolling\n"
        )
        self.assertFalse(_is_unfilled_progress_template(content))


if __name__ == "__main__":
    unittest.main()
