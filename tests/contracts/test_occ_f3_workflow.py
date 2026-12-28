"""Merged checks share verdicts only for an identical commit and command."""

from pathlib import Path
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine, _git, _landing, _verify
from contracts.ports.worktree_contract import VerifyResult
from tests.contracts._occ_test_base import OccTestBase, commit_paths, complete, parsed_prompt


class MergedVerificationExam(OccTestBase):
    def test_sorted_failure_and_positive_and_negative_memo(self):
        run = {"slices": {sid: {"lease": {"state": "ABSORBED"},
                                "rounds": [{"spec": {"verify_cmd": sid}}]}
                          for sid in ("a", "b", "c", "d")}}
        memo = {}

        def reverse_results(repo, oid, commands):
            return {cmd: VerifyResult(cmd == "a", int(cmd != "a"), cmd, oid,
                                      "" if cmd == "a" else "VERIFY_NONZERO_EXIT", False)
                    for cmd in reversed(commands)}

        def check(tip, *owners):
            return _landing._shared_failure(self.repo, tip, run, owners, memo)

        with patch.object(_verify, "verify_many", side_effect=reverse_results) as batch:
            failure = check("first", "c", "a", "b")
            self.assertEqual(failure["verify"]["command"], "b")
            self.assertEqual(failure["code"], "SHARED_MERGE_VERIFY_FAILED")
            self.assertIsNone(check("first", "a"))
            self.assertIs(check("first", "a", "b", "d"), failure)
            self.assertEqual(check("first", "c")["verify"]["command"], "c")
            batch.assert_called_once_with(self.repo, "first", ["a", "b", "c"])
            self.assertEqual(check("next", "c")["verify"]["output_tail"], "next")
            self.assertEqual(check("next", "c", "b")["verify"]["command"], "b")
            batch.assert_called_with(self.repo, "next", ["b"])

    def test_handoff_reuses_merged_results_when_replaying_last_prefix(self):
        path = "src/shared.txt"
        lines = [f"line {i}\n" for i in range(40)]
        (self.repo / path).write_text("".join(lines))
        commit_paths(self.repo, "Shared input", path)

        def worker(request):
            sid = parsed_prompt(request)["slice_id"]
            edited = lines.copy()
            edited[2 if sid == "left" else 30] = sid + "\n"
            return complete(request, path, contents={path: "".join(edited)})

        engine = WorktreeOccEngine(worker)
        first = "test -f src/shared.txt"
        second = "test -s src/shared.txt"
        run = self.init(engine, "left", "right", command_line=first)
        engine.update_spec(self.repo, "batch", "right", patch={"verify_cmd": second})
        for sid in run["planned_slices"]:
            self.run_and_stage(engine, sid)
        checks = []

        def gate(checkout, writable, frozen, log):
            content = (checkout / path).read_text().splitlines()
            merged = "left" in content and "right" in content
            checks.append((merged, frozen))
            return int(merged and frozen == second)

        with self.verifier(side_effect=gate):
            receipt = engine.land_batch(self.repo, "batch", handoff=True)
        self.assertTrue(receipt["partial"])
        self.assertEqual(receipt["conflicted_slices"], ["right"])
        diagnostic = receipt["conflict_diagnostics"]["right"]
        self.assertEqual(diagnostic["verify"]["command"], second)
        self.assertEqual(diagnostic["verify"]["reason"], "VERIFY_NONZERO_EXIT")
        self.assertCountEqual(checks, [(True, first), (True, second), (False, first)])
        child = Path(run["child_wt"])
        self.assertEqual(_git.head(child), receipt["slice_heads"]["left"])
        self.assertEqual((child / path).read_text().splitlines()[30], "line 30")
