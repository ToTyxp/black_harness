"""Merge delivery, conflict detection, and recovery contracts."""

from pathlib import Path
import unittest

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _delivery, _git
from contracts.ports.worktree_contract import BranchContract
from tests.contracts._occ_test_base import DEFAULT_VERIFY_CMD, OccTestBase, command, commit_paths, complete, parsed_prompt
from vocab import BbxError


class OccDeliveryMergeExam(OccTestBase):
    def test_landing_rechecks_link_chain_against_latest_protection_on_both_trees(self):
        (self.repo / "src/hop").symlink_to("protected.txt")
        commit_paths(self.repo, "Intermediate link", "src")
        (self.repo / "src/link").symlink_to("hop")
        commit_paths(self.repo, "Indirect link", "src")
        link = _git.head(self.repo)
        (self.repo / "src/other").touch()
        commit_paths(self.repo, "Unrelated change", "src")
        other = _git.head(self.repo)
        for source, landed in ((link, other), (other, link)):
            prepared = {"commit_map": [{"source_oid": source, "landed_oid": landed, "slice_id": "one"}]}
            _delivery._check_landing_protection(self.repo, {}, prepared, ("docs/**",))
            with self.assertRaises(BbxError) as denied:
                _delivery._check_landing_protection(self.repo, {}, prepared, ("SRC/PROTECTED.txt",))
            self.assertEqual(denied.exception.code, "GIT_FENCE_DENY")
            self.assertIn("protected.txt", str(denied.exception))

    def test_landing_protection_matches_unicode_question_mark(self):
        (self.repo / "src/é.py").touch()
        commit_paths(self.repo, "Add protected file", "src")
        tip = _git.head(self.repo)
        prepared = {"commit_map": [{"source_oid": tip, "landed_oid": tip, "slice_id": "one"}]}
        with self.assertRaises(BbxError) as denied:
            _delivery._check_landing_protection(self.repo, {}, prepared, ("src/?.py",))
        self.assertEqual(denied.exception.code, "GIT_FENCE_DENY")

    def test_main_advisories_only_cover_changed_sources_and_stay_in_memory(self):
        (self.repo / "boxes").mkdir()
        (self.repo / "boxes/unchanged.py").write_text("# line\n" * 600)
        (self.repo / "boxes/growing.py").write_text("# line\n" * 500)
        commit_paths(self.repo, "Existing source", "boxes")
        engine = WorktreeOccEngine(self.edit_worker)
        engine.branch_configure(self.repo, "delivery", BranchContract(goal="Delivery"))
        child = engine.resolve_child_worktree(self.repo, "delivery").child_wt
        (child / "boxes/changed.py").write_text("# line\n" * 501)
        (child / "boxes/unchanged.py").write_text("# smaller\n" * 599)
        (child / "boxes/growing.py").write_text("# line\n" * 502)
        commit_paths(child, "Change source", "boxes")
        self.approve_delivery(engine)
        verified = _git.head(child)
        receipt = engine.merge_main(self.repo, "delivery", verified, cleanup=True)
        self.assertEqual(receipt.hotspot_advisories, (
            "boxes/growing.py (502 lines [+2, was 500])", "boxes/changed.py (501 lines [new])",
        ))
        self.assertEqual(_git.head(self.repo), verified)
        self.assertNotIn("hotspot_advisories", Path(receipt.merge_record).read_text())

    def test_landing_and_merge_recover_after_reference_publication(self):
        engine = WorktreeOccEngine(self.edit_worker)
        self.init(engine, "recover")
        self.run_and_stage(engine, "recover")
        with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
            engine.land_batch(self.repo, "batch")
        pending = engine.status(self.repo, "batch")["run"]["pending_landing"]
        resumed = engine.land_batch(self.repo, "batch")
        self.assertEqual(resumed["landed_oid"], pending["landed_oid"])
        self.approve_delivery(engine)
        (self.repo / "untracked").touch()
        with self.assertRaises(BbxError) as err:
            engine.merge_main(self.repo, "feat/delivery", resumed["landed_oid"])
        self.assertEqual(err.exception.code, "DIRTY_WORKTREE")
        self.assertEqual(command(self.repo, "rev-parse", "HEAD").stdout.strip(), self.base)
        (self.repo / "untracked").unlink()
        with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
            engine.merge_main(self.repo, "feat/delivery", resumed["landed_oid"])
        merged = engine.merge_main(self.repo, "feat/delivery", resumed["landed_oid"])
        self.assertEqual(merged.main_before, self.base)
        self.assertEqual(merged.main_after, resumed["landed_oid"])

    def test_overlapping_slices_do_not_advance_target(self):
        def worker(request):
            self.edit(request, destination="src/shared.txt")
            return complete(request, "src/shared.txt")

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "alpha", "beta")
        for sid in ("alpha", "beta"):
            self.run_and_stage(engine, sid)
        with self.assertRaises(BbxError) as err:
            engine.land_batch(self.repo, "batch")
        self.assertEqual(err.exception.code, "BATCH_CONFLICT")
        self.assertEqual(command(Path(run["child_wt"]), "rev-parse", "HEAD").stdout.strip(), self.base)
        self.assertIsNone(engine.status(self.repo, "batch")["run"]["pending_landing"])

    def test_recovered_reader_rejects_pin_changed_by_prior_slice_in_same_batch(self):
        dependency = "src/writer.txt"
        (self.repo / dependency).write_text("original\n")
        commit_paths(self.repo, "Pin dependency", dependency)
        engine = WorktreeOccEngine(self.edit_worker)
        engine.branch_configure(self.repo, "delivery", BranchContract(goal="Delivery"))
        child = engine.resolve_child_worktree(self.repo, "delivery").child_wt
        before = _git.head(child)
        batch = engine.submit(self.repo, branch="delivery", request_id="recover", slices=[
            {"slice_id": "writer", "scope": {"allowed": [dependency]},
             "intent": "Change dependency", "verify_cmd": DEFAULT_VERIFY_CMD},
            {"slice_id": "reader", "scope": {"allowed": ["src/reader.txt"]},
             "intent": "Use dependency", "verify_cmd": DEFAULT_VERIFY_CMD, "read_pins": [dependency]},
        ])
        run_id = batch.tickets[0].run_id
        for ticket in batch.tickets:
            key = ticket.lease_id
            engine.run_job(self.repo, lease_id=key, generation=ticket.generation)
            with self.verifier(return_value=1):
                result = engine.wait_any(self.repo, branch="delivery", lease_ids=[key], timeout_sec=0)
            self.assertEqual(result["state"], "ESCALATED", result)
        for sid in ("writer", "reader"):
            result = engine.run_slice(self.repo, run_id, sid, continue_turn=True, auto_stage=True)
            self.assertTrue(result["staged"], result)

        with self.assertRaises(BbxError) as err:
            engine.land_batch(self.repo, run_id)
        self.assertEqual(err.exception.code, "API_PIN_DRIFT")
        self.assertEqual(_git.head(child), before)
        self.assertIsNone(engine.status(self.repo, run_id)["run"]["pending_landing"])

    def prepare_shared_batch(self, *, write_skew):
        lines = [f"base {index}\n".encode() for index in range(40)]
        path = "src/shared.txt"
        (self.repo / path).write_bytes(b"".join(lines))
        commit_paths(self.repo, "Shared base", path)
        slices = ("s1", "s2", "s3", "s4")

        def worker(request):
            sid = parsed_prompt(request)["slice_id"]
            modified = lines.copy()
            modified[slices.index(sid) * 10 + 3] = f"{sid}\n".encode()
            self.write_content(request, path, b"".join(modified))
            return complete(request, path)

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
            for sid in slices:
                self.run_and_stage(engine, sid)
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

    def land_shared_replay(self, worker, commands):
        engine = WorktreeOccEngine(worker)
        run = engine.batch_init(
            self.repo, branch="feat/delivery", goal="Exam", run_id="batch",
            slices=[{"slice_id": sid, "spec": {"intent": "Update a file", "verify_cmd": verify_cmd,
                     "scope": {"allowed": ["src/**"]}}} for sid, verify_cmd in commands.items()],
        )["run"]
        for sid in commands:
            self.run_and_stage(engine, sid)
        return engine.land_batch(self.repo, "batch", handoff=True), Path(run["child_wt"])

    def test_shared_replay_isolates_intervening_dependency_change(self):
        shared, dependency = "src/shared.txt", "src/dependency.txt"
        lines = [f"base {index}\n".encode() for index in range(12)]
        (self.repo / shared).write_bytes(b"".join(lines))
        (self.repo / dependency).write_text("ready\n")
        commit_paths(self.repo, "Shared base with dependency", shared, dependency)

        def worker(request):
            sid = parsed_prompt(request)["slice_id"]
            if sid == "s2":
                self.write_content(request, dependency, b"disabled\n")
            else:
                modified = lines.copy()
                modified[0 if sid == "s1" else -1] = f"{sid}\n".encode()
                self.write_content(request, shared, b"".join(modified))
            return complete(request, dependency if sid == "s2" else shared)

        dependency_check = f'test "$(cat {dependency})" = ready'
        commands = {"s1": dependency_check, "s2": f"test -f {dependency}", "s3": f"test -f {shared}"}
        receipt, child = self.land_shared_replay(worker, commands)

        self.assertTrue(receipt["partial"])
        self.assertEqual(receipt["conflicted_slices"], ["s2"])
        self.assertEqual(list(receipt["slice_heads"]), ["s1", "s3"])
        self.assertEqual(receipt["shared_paths_merged"], [shared])
        diagnostic = receipt["conflict_diagnostics"]["s2"]
        self.assertEqual(diagnostic["code"], "SHARED_MERGE_VERIFY_FAILED")
        self.assertEqual(diagnostic["verify"]["command"], dependency_check)
        self.assertEqual(receipt["landed_oid"], _git.head(child))
        self.assertEqual((child / dependency).read_text(), "ready\n")
        landed_lines = (child / shared).read_text().splitlines()
        self.assertEqual((landed_lines[0], landed_lines[-1]), ("s1", "s3"))

    def test_shared_replay_restarts_when_text_conflict_hid_a_shared_path(self):
        shared, hidden, blocker = "src/shared.txt", "src/hidden.txt", "src/blocker.txt"
        lines = [f"base {index}\n" for index in range(12)]
        for path in (shared, hidden, blocker):
            (self.repo / path).write_text("".join(lines))
        commit_paths(self.repo, "Shared paths base", shared, hidden, blocker)
        # The text conflict on blocker hides the shared edit by s2 and s4.
        edits = {"s1": [(shared, 0)], "s2": [(hidden, -1)],
                 "s3": [(shared, -1), (blocker, 0)], "s4": [(hidden, 0), (blocker, 0)]}

        def worker(request):
            sid = parsed_prompt(request)["slice_id"]
            for path, index in edits[sid]:
                modified = lines.copy()
                modified[index] = f"{sid}\n"
                self.write_content(request, path, "".join(modified).encode())
            return complete(request, *(name for name, _ in edits[sid]))

        dependency_check = f"! grep -qx s1 {shared}"
        commands = {"s1": f"! grep -qx s3 {shared}", "s2": dependency_check,
                    "s3": f"test -f {shared}", "s4": f"test -f {hidden}"}
        receipt, child = self.land_shared_replay(worker, commands)

        self.assertTrue(receipt["partial"])
        self.assertEqual(receipt["conflicted_slices"], ["s2", "s3"])
        self.assertEqual(list(receipt["slice_heads"]), ["s1", "s4"])
        self.assertEqual(receipt["shared_paths_merged"], [])
        diagnostic = receipt["conflict_diagnostics"]["s2"]
        self.assertEqual(diagnostic["code"], "SHARED_MERGE_VERIFY_FAILED")
        self.assertEqual(diagnostic["verify"]["command"], dependency_check)
        self.assertEqual(receipt["conflict_diagnostics"]["s3"]["verify"]["command"], commands["s1"])
        self.assertEqual(receipt["landed_oid"], _git.head(child))
        self.assertEqual((child / shared).read_text(), "s1\n" + "".join(lines[1:]))
        self.assertEqual((child / hidden).read_text(), "s4\n" + "".join(lines[1:]))
        self.assertEqual((child / blocker).read_text(), "s4\n" + "".join(lines[1:]))

    def test_automatic_merge_recovery_closes_partially_landed_run(self):
        engine = WorktreeOccEngine(self.edit_worker)
        run = self.init(engine, "ready", "later")
        self.run_and_stage(engine, "ready")
        landing = engine.land_batch(self.repo, "batch", handoff=True)
        self.assertTrue(landing["partial"])
        self.approve_delivery(engine)
        verified = landing["landed_oid"]
        with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
            engine.merge_main(self.repo, "delivery", verified)
        self.assertEqual(_git.head(self.repo), verified)
        state = self.repo_state
        pending, = state.subdir("merges").glob(".*.pending")
        self.assertIsNone(state.run("batch").get("merged_verified_sha"))

        self.assertEqual(engine.branch_configure(self.repo, "delivery", BranchContract()).instance_id, run["instance_id"])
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
