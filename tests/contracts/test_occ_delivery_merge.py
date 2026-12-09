"""Merge delivery, conflict detection, and recovery contracts."""

from pathlib import Path
import unittest
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _delivery, _git
from tests.contracts._occ_test_base import OccTestBase, command, complete, parsed_prompt
from vocab import BbxError


class OccDeliveryMergeExam(OccTestBase):
    def test_landing_and_merge_recover_after_reference_publication(self):
        def worker(request):
            self.commit(request)
            return complete()

        engine = WorktreeOccEngine(worker)
        self.init(engine, "recover")
        with self.verifier(side_effect=self.verify_output):
            result = engine.run_slice(self.repo, "batch", "recover", auto_stage=True)
        self.assertTrue(result["staged"], result)
        advance = _git.advance

        def interrupted(*args, **kwargs):
            advance(*args, **kwargs)
            raise KeyboardInterrupt

        with patch.object(_delivery.g, "advance", side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                engine.land_batch(self.repo, "batch")
        pending = engine.status(self.repo, "batch")["run"]["pending_landing"]
        resumed = engine.land_batch(self.repo, "batch")
        self.assertEqual(resumed["landed_oid"], pending["landed_oid"])
        (self.repo / "untracked").touch()
        with self.assertRaises(BbxError) as err:
            engine.merge_main(self.repo, "feat/delivery", resumed["landed_oid"])
        self.assertEqual(err.exception.code, "DIRTY_WORKTREE")
        self.assertEqual(command(self.repo, "rev-parse", "HEAD").stdout.strip(), self.base)
        (self.repo / "untracked").unlink()
        with patch.object(_delivery.g, "advance", side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                engine.merge_main(self.repo, "feat/delivery", resumed["landed_oid"])
        merged = engine.merge_main(self.repo, "feat/delivery", resumed["landed_oid"])
        self.assertEqual(merged["main_before"], self.base)
        self.assertEqual(merged["main_after"], resumed["landed_oid"])

    def test_overlapping_slices_do_not_advance_target(self):
        def worker(request):
            self.commit(request, destination="src/shared.txt")
            return complete()

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "alpha", "beta")
        with self.verifier(side_effect=self.verify_output):
            for sid in ("alpha", "beta"):
                result = engine.run_slice(self.repo, "batch", sid, auto_stage=True)
                self.assertTrue(result["staged"], result)
        with self.assertRaises(BbxError) as err:
            engine.land_batch(self.repo, "batch")
        self.assertEqual(err.exception.code, "BATCH_CONFLICT")
        self.assertEqual(command(Path(run["child_wt"]), "rev-parse", "HEAD").stdout.strip(), self.base)
        self.assertIsNone(engine.status(self.repo, "batch")["run"]["pending_landing"])

    def prepare_shared_batch(self, *, write_skew):
        lines = [f"base {index}\n".encode() for index in range(40)]
        path = "src/shared.txt"
        (self.repo / path).write_bytes(b"".join(lines))
        command(self.repo, "add", path)
        command(self.repo, "commit", "-m", "Shared base")
        slices = ("s1", "s2", "s3", "s4")

        def worker(request):
            sid = parsed_prompt(request)["slice_id"]
            modified = lines.copy()
            modified[slices.index(sid) * 10 + 3] = f"{sid}\n".encode()
            self.commit_content(request, path, b"".join(modified))
            return complete()

        checked = []

        def execute(checkout, writable, frozen, log):
            self.assertEqual(frozen, "test -f src/shared.txt")
            present = set((checkout / path).read_text().splitlines()).intersection(slices)
            checked.append(present)
            if write_skew and {"s1", "s3"} <= present:
                log.write(b"duplicate registration\n")
                return 1
            return 0

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, *slices, command_line="test -f src/shared.txt")
        with self.verifier(side_effect=execute):
            batch = engine.run_batch(self.repo, "batch", auto_stage=True, max_attempts=1, head_start_sec=0)
        self.assertTrue(all(row["staged"] for row in batch["results"]), batch)
        checked.clear()
        return engine, run, execute, checked

    def test_shared_final_tree_verifies_once_for_four_slices(self):
        engine, run, execute, checked = self.prepare_shared_batch(write_skew=False)
        with self.verifier(side_effect=execute):
            receipt = engine.land_batch(self.repo, "batch")
        self.assertEqual(checked, [{"s1", "s2", "s3", "s4"}])
        self.assertEqual(receipt["shared_paths_merged"], ["src/shared.txt"])
        self.assertEqual(receipt["landed_oid"], _git.head(Path(run["child_wt"])))

    def test_shared_final_tree_failure_blocks_full_landing_and_isolates_write_skew_in_handoff(self):
        engine, run, execute, checked = self.prepare_shared_batch(write_skew=True)
        child = Path(run["child_wt"])
        with self.verifier(side_effect=execute):
            with self.assertRaises(BbxError) as err:
                engine.land_batch(self.repo, "batch")
            self.assertEqual(err.exception.code, "SHARED_MERGE_VERIFY_FAILED")
            self.assertEqual(checked, [{"s1", "s2", "s3", "s4"}])
            self.assertEqual(_git.head(child), run["base_sha"])
            self.assertIsNone(engine.status(self.repo, "batch")["run"]["pending_landing"])

            checked.clear()
            receipt = engine.land_batch(self.repo, "batch", handoff=True)
        self.assertEqual(checked, [
            {"s1", "s2", "s3", "s4"}, {"s1"}, {"s1", "s2"}, {"s1", "s2", "s3"}, {"s1", "s2", "s4"},
        ])
        self.assertTrue(receipt["partial"])
        self.assertEqual(receipt["landed_oid"], _git.head(child))
        self.assertEqual(receipt["conflicted_slices"], ["s3"])
        self.assertEqual(list(receipt["slice_heads"]), ["s1", "s2", "s4"])
        diagnostic = receipt["conflict_diagnostics"]["s3"]
        self.assertEqual(diagnostic["code"], "SHARED_MERGE_VERIFY_FAILED")
        self.assertIn("duplicate registration", diagnostic["verify"]["output_tail"])
        self.assertEqual((child / "src/shared.txt").read_text().splitlines()[23], "base 23")

    def test_shared_replay_isolates_intervening_dependency_change(self):
        shared, dependency = "src/shared.txt", "src/dependency.txt"
        lines = [f"base {index}\n".encode() for index in range(12)]
        (self.repo / shared).write_bytes(b"".join(lines))
        (self.repo / dependency).write_text("ready\n")
        command(self.repo, "add", shared, dependency)
        command(self.repo, "commit", "-m", "Shared base with dependency")

        def worker(request):
            sid = parsed_prompt(request)["slice_id"]
            if sid == "s2":
                self.commit_content(request, dependency, b"disabled\n")
            else:
                modified = lines.copy()
                modified[0 if sid == "s1" else -1] = f"{sid}\n".encode()
                self.commit_content(request, shared, b"".join(modified))
            return complete()

        dependency_check = f'test "$(cat {dependency})" = ready'
        commands = {"s1": dependency_check, "s2": f"test -f {dependency}", "s3": f"test -f {shared}"}
        engine = WorktreeOccEngine(worker)
        run = engine.batch_init(
            self.repo, branch="feat/delivery", goal="Exam", run_id="batch",
            slices=[{"slice_id": sid, "spec": {"intent": "Update a file", "verify_cmd": verify_cmd,
                     "scope": {"allowed": ["src/**"]}}} for sid, verify_cmd in commands.items()],
        )["run"]
        for sid in commands:
            result = engine.run_slice(self.repo, "batch", sid, auto_stage=True)
            self.assertTrue(result["staged"], result)

        receipt = engine.land_batch(self.repo, "batch", handoff=True)

        self.assertTrue(receipt["partial"])
        self.assertEqual(receipt["conflicted_slices"], ["s2"])
        self.assertEqual(list(receipt["slice_heads"]), ["s1", "s3"])
        self.assertEqual(receipt["shared_paths_merged"], [shared])
        diagnostic = receipt["conflict_diagnostics"]["s2"]
        self.assertEqual(diagnostic["code"], "SHARED_MERGE_VERIFY_FAILED")
        self.assertEqual(diagnostic["verify"]["command"], dependency_check)
        child = Path(run["child_wt"])
        self.assertEqual(receipt["landed_oid"], _git.head(child))
        self.assertEqual((child / dependency).read_text(), "ready\n")
        landed_lines = (child / shared).read_text().splitlines()
        self.assertEqual((landed_lines[0], landed_lines[-1]), ("s1", "s3"))

    def test_shared_replay_restarts_when_text_conflict_hid_a_shared_path(self):
        shared, hidden, blocker = "src/shared.txt", "src/hidden.txt", "src/blocker.txt"
        lines = [f"base {index}\n" for index in range(12)]
        for path in (shared, hidden, blocker):
            (self.repo / path).write_text("".join(lines))
        command(self.repo, "add", shared, hidden, blocker)
        command(self.repo, "commit", "-m", "Shared paths base")
        # The text conflict on blocker hides the shared edit by s2 and s4.
        edits = {"s1": [(shared, 0)], "s2": [(hidden, -1)],
                 "s3": [(shared, -1), (blocker, 0)], "s4": [(hidden, 0), (blocker, 0)]}

        def worker(request):
            sid = parsed_prompt(request)["slice_id"]
            for path, index in edits[sid]:
                modified = lines.copy()
                modified[index] = f"{sid}\n"
                self.commit_content(request, path, "".join(modified).encode())
            return complete()

        dependency_check = f"! grep -qx s1 {shared}"
        commands = {"s1": f"! grep -qx s3 {shared}", "s2": dependency_check,
                    "s3": f"test -f {shared}", "s4": f"test -f {hidden}"}
        engine = WorktreeOccEngine(worker)
        run = engine.batch_init(
            self.repo, branch="feat/delivery", goal="Exam", run_id="batch",
            slices=[{"slice_id": sid, "spec": {"intent": "Update a file", "verify_cmd": verify_cmd,
                     "scope": {"allowed": ["src/**"]}}} for sid, verify_cmd in commands.items()],
        )["run"]
        for sid in commands:
            result = engine.run_slice(self.repo, "batch", sid, auto_stage=True)
            self.assertTrue(result["staged"], result)

        receipt = engine.land_batch(self.repo, "batch", handoff=True)

        self.assertTrue(receipt["partial"])
        self.assertEqual(receipt["conflicted_slices"], ["s2", "s3"])
        self.assertEqual(list(receipt["slice_heads"]), ["s1", "s4"])
        self.assertEqual(receipt["shared_paths_merged"], [])
        diagnostic = receipt["conflict_diagnostics"]["s2"]
        self.assertEqual(diagnostic["code"], "SHARED_MERGE_VERIFY_FAILED")
        self.assertEqual(diagnostic["verify"]["command"], dependency_check)
        self.assertEqual(receipt["conflict_diagnostics"]["s3"]["verify"]["command"], commands["s1"])
        child = Path(run["child_wt"])
        self.assertEqual(receipt["landed_oid"], _git.head(child))
        self.assertEqual((child / shared).read_text(), "s1\n" + "".join(lines[1:]))
        self.assertEqual((child / hidden).read_text(), "s4\n" + "".join(lines[1:]))
        self.assertEqual((child / blocker).read_text(), "s4\n" + "".join(lines[1:]))

    def test_automatic_merge_recovery_closes_partially_landed_run(self):
        def worker(request):
            self.commit(request)
            return complete()

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "ready", "later")
        self.assertTrue(engine.run_slice(self.repo, "batch", "ready", auto_stage=True)["staged"])
        landing = engine.land_batch(self.repo, "batch", handoff=True)
        self.assertTrue(landing["partial"])
        verified = landing["landed_oid"]
        advance = _git.advance

        def interrupt(*args, **kwargs):
            advance(*args, **kwargs)
            raise KeyboardInterrupt

        with patch.object(_git, "advance", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            engine.merge_main(self.repo, "delivery", verified)
        self.assertEqual(_git.head(self.repo), verified)
        _, state = _git.repository(self.repo)
        pending, = state.subdir("merges").glob(".*.pending")
        self.assertIsNone(state.run("batch").get("merged_verified_sha"))

        self.assertEqual(engine.child_create(self.repo, "delivery").instance_id, run["instance_id"])
        self.assertEqual(state.run("batch")["merged_verified_sha"], verified)
        self.assertFalse(pending.exists())
        receipt, = state.records("merges")
        self.assertEqual(receipt["slice_dispositions"]["batch"],
                         {"ready": "engine_landed", "later": "coordinator_resolved"})
        with self.assertRaises(BbxError) as closed:
            engine.run_slice(self.repo, "batch", "later")
        self.assertEqual(closed.exception.code, "RUN_CLOSED")


if __name__ == "__main__":
    unittest.main()
