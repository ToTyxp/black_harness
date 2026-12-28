"""Reverify against the latest worker receipt and frozen contract."""

import unittest
from unittest.mock import Mock

from boxes.worktree_occ import WorktreeOccEngine, _candidate_tree, _git, _stage
from contracts.ports.runner_contract import TurnResult
from tests.contracts._occ_test_base import OccTestBase, complete, parsed_prompt
from vocab import BbxError


class OccReverifyExam(OccTestBase):
    def test_first_inline_patch_survives_stripping_before_its_first_run(self):
        worker = Mock(side_effect=self.edit_worker)
        engine = WorktreeOccEngine(worker)
        args = self.repo, "batch", "one"
        initial = self.init(engine, "one", command_line="false")
        first = engine.run_slice(*args)
        self.assertFalse(first["ok"])
        self.assertTrue(first["fence_ok"])
        patch = {"edits": [dict(op="create", path="src/one.txt", new="replacement")]}
        engine.update_spec(*args, patch=patch)
        state = self.repo_state
        run = state.run("batch")
        item = run["slices"]["one"]
        self.assertEqual(run["manifest"], initial["manifest"])
        self.assertNotIn("edits", item["rounds"][0]["spec"])
        # The stable writer projects only the spec onto its known fields.
        del item["spec"]["edits"]
        state.save_run(run)
        changed = engine.update_spec(*args, patch={"verify_cmd": "true"})
        self.assertEqual(changed["missing"], ["edits"])
        before = state.run("batch")
        item = before["slices"]["one"]
        self.assertIs(item["inline_edits"], True)
        with self.assertRaises(BbxError) as denied:
            _candidate_tree.owner(item, item["rounds"][0])
        self.assertEqual(denied.exception.code, "CANDIDATE_REBUILD_REQUIRED")
        for method in (engine.reverify_slice, engine.run_slice):
            with self.subTest(method=method), self.assertRaises(BbxError) as denied:
                method(*args, auto_stage=True)
            self.assertEqual(denied.exception.code, "SPEC_INCOMPLETE")
            self.assertEqual(state.run("batch"), before)
        self.assertIsNone(_git.ref_oid(self.repo, _git.staged_ref("batch", "one")))
        self.assertFalse(engine.update_spec(*args, patch=patch)["missing"])
        with self.assertRaises(BbxError) as denied:
            engine.reverify_slice(*args, auto_stage=True)
        self.assertEqual(denied.exception.code, "CANDIDATE_REBUILD_REQUIRED")
        rebuilt = self.run_and_stage(engine, "one")
        self.assertNotEqual(rebuilt["staged_oid"], first["pinned_oid"])
        worker.assert_called_once()

    def test_pending_stage_cannot_publish_a_worker_export_after_edits_are_stripped(self):
        engine = WorktreeOccEngine(self.edit_worker)
        self.init(engine, "one")
        first = engine.run_slice(self.repo, "batch", "one")
        self.assertTrue(first["ok"], first)
        state = self.repo_state
        run = state.run("batch")
        run["slices"]["one"].update(inline_edits=True, pending_stage=first["pinned_oid"])
        state.save_run(run)
        with self.assertRaises(BbxError) as denied:
            engine.reverify_slice(self.repo, "batch", "one", auto_stage=True)
        self.assertEqual(denied.exception.code, "SPEC_INCOMPLETE")
        with state.slice_transaction("batch", "one"), self.assertRaises(BbxError) as denied:
            _stage.stage(self.repo, state, "batch", "one")
        self.assertEqual(denied.exception.code, "CANDIDATE_REBUILD_REQUIRED")
        self.assertEqual(state.run("batch"), run)
        self.assertIsNone(_git.ref_oid(self.repo, _git.staged_ref("batch", "one")))

    def test_session_and_candidate_skip_failed_reverify_but_require_worker_pins(self):
        calls = []

        def worker(request):
            calls.append(request.session_id)
            return complete(request, session_id="thread")

        engine = WorktreeOccEngine(worker)
        self.init(engine, "one")
        first = engine.run_slice(self.repo, "batch", "one")
        engine.reverify_slice(self.repo, "batch", "one")
        state = self.repo_state
        run = state.run("batch")
        original, rejected = run["slices"]["one"]["rounds"]
        rejected.update(ok=False, fence_ok=False, reason="GIT_FENCE_DENY")
        del rejected["dynamic_read_pins"], rejected["runner_authority"]
        pins = original.pop("dynamic_read_pins")
        state.save_run(run)
        with self.assertRaises(BbxError) as denied:
            engine.reverify_slice(self.repo, "batch", "one")
        self.assertEqual(denied.exception.code, "CANDIDATE_REBUILD_REQUIRED")
        original["dynamic_read_pins"] = pins
        state.save_run(run)
        verified = engine.reverify_slice(self.repo, "batch", "one")
        self.assertEqual(verified["pinned_oid"], first["pinned_oid"])
        self.assertEqual(verified["dynamic_read_pins"], pins)
        self.assertEqual(calls, [None])
        state.save_run(run)
        engine.update_spec(self.repo, "batch", "one", patch={"context_refs": []})
        resumed = engine.run_slice(self.repo, "batch", "one", continue_turn=True)
        self.assertTrue(resumed["ok"], resumed)
        self.assertEqual(resumed["dynamic_read_pins"], pins)
        self.assertEqual(calls, [None, "thread"])

    def test_only_retirement_accepts_a_three_line_legacy_export(self):
        engine = WorktreeOccEngine(self.edit_worker)
        self.init(engine, "one")
        engine.run_slice(self.repo, "batch", "one")
        engine.reverify_slice(self.repo, "batch", "one")
        state = self.repo_state
        run = state.run("batch")
        item = run["slices"]["one"]
        worker, verified = item["rounds"]
        raw = _git.output(self.repo, "cat-file", "commit", item["head_sha"])
        marker = b"Format: f3-pure-git\n"
        self.assertEqual(raw.count(marker), 1)
        for replacement in (b"Format: other\n", marker * 2, b""):
            oid = _git.line(self.repo, "hash-object", "-w", "-t", "commit", "--stdin",
                            input=raw.replace(marker, replacement))
            item["head_sha"] = oid
            for row in item["rounds"]:
                row.update(pinned_oid=oid, head_sha=oid, full_commits=[oid])
            with self.subTest(replacement=replacement), self.assertRaises(BbxError) as rejected:
                _candidate_tree.audit(self.repo, run, item, verified)
            self.assertEqual(rejected.exception.code, "GIT_FENCE_DENY")
        del worker["dynamic_read_pins"], worker["candidate_delta"]
        del verified["dynamic_read_pins"], verified["runner_authority"]
        _git.publish_ref(self.repo, _git.imported_ref("batch", "one"), oid)
        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted):
                if interrupted:
                    verified.update(state="started", ok=False, fence_ok=None)
                state.save_run(run)
                engine.update_spec(self.repo, "batch", "one", patch={
                    "edits": [dict(op="create", path="src/one.txt", new="replacement")]})
                saved = state.run("batch")["slices"]["one"]
                self.assertEqual(saved["recasts"][-1]["reason"], "SUPERSEDED_LEGACY_CANDIDATE")
                self.assertEqual(saved["recasts"][-1]["previous_head_sha"], oid)
                self.assertEqual(saved["head_sha"], self.base)
                self.assertIsNone(saved["session_id"])
                self.assertEqual(saved["attempts_used"], item["attempts_used"])
                if interrupted:
                    last = saved["rounds"][-1]
                    self.assertEqual((last["state"], last["reason"]), ("finished", "SUPERSEDED_LEGACY_CANDIDATE"))
                else:
                    self.assertEqual(saved["rounds"], item["rounds"])
                with self.assertRaises(BbxError) as denied:
                    engine.reverify_slice(self.repo, "batch", "one")
                self.assertEqual(denied.exception.code, "NO_COMPLETED_CANDIDATE")
        self.assertTrue(engine.run_slice(self.repo, "batch", "one")["ok"])
        self.assertFalse(list((engine._config_dir / "context-leases").glob("*.json")))

    def test_blocked_without_a_previous_candidate_cannot_reverify(self):
        engine = WorktreeOccEngine(lambda req: TurnResult(True, 0, worker_state="blocked"))
        self.init(engine, "blocked")
        row = engine.run_slice(self.repo, "batch", "blocked")
        self.assertNotIn("pinned_oid", row)
        engine.update_spec(self.repo, "batch", "blocked", patch={"verify_cmd": "exit 2"})
        with self.assertRaises(BbxError) as caught:
            engine.reverify_slice(self.repo, "batch", "blocked")
        self.assertEqual(caught.exception.code, "NO_COMPLETED_CANDIDATE")

    def test_blocked_reverify_rejects_latest_unsuccessful_turn_at_same_head(self):
        def worker(request):
            if parsed_prompt(request)["round_id"] == "r1":
                return complete(request)
            return TurnResult(False, 75, worker_state="blocked", can_retry_salvage=True)

        engine = WorktreeOccEngine(worker)
        self.init(engine, "blocked")
        first = engine.run_slice(self.repo, "batch", "blocked")
        second = engine.run_slice(self.repo, "batch", "blocked")
        self.assertTrue(second["fence_ok"], second)
        self.assertEqual(second["pinned_oid"], first["pinned_oid"])
        engine.update_spec(self.repo, "batch", "blocked", patch={"verify_cmd": "test -f src/blocked.txt"})
        with self.assertRaises(BbxError) as caught:
            engine.reverify_slice(self.repo, "batch", "blocked")
        self.assertEqual(caught.exception.code, "NO_COMPLETED_CANDIDATE")
        self.assertIn("r2", caught.exception.message)
        self.assertIn("no successful blocked receipt", caught.exception.message)

    def test_latest_blocked_round_overrides_completed_receipt_at_same_head(self):
        def worker(request):
            if parsed_prompt(request)["round_id"] == "r1":
                return complete(request)
            return TurnResult(True, 0, worker_state="blocked")

        engine = WorktreeOccEngine(worker)
        self.init(engine, "blocked")
        first = engine.run_slice(self.repo, "batch", "blocked")
        self.assertTrue(first["ok"], first)
        engine.update_spec(self.repo, "batch", "blocked", patch={"verify_cmd": "exit 1"})
        blocked = engine.run_slice(self.repo, "batch", "blocked", expect_round=1)
        self.assertTrue(blocked["fence_ok"], blocked)
        self.assertEqual(blocked["pinned_oid"], first["pinned_oid"])

        with self.assertRaises(BbxError) as caught:
            engine.reverify_slice(self.repo, "batch", "blocked", expect_round=2)
        self.assertEqual(caught.exception.code, "NO_COMPLETED_CANDIDATE")
        self.assertIn("latest worker round r2, worker_state=blocked", caught.exception.message)
        self.assertIn("verify_cmd is unchanged", caught.exception.message)

        engine.update_spec(self.repo, "batch", "blocked", patch={"verify_cmd": "test -f src/blocked.txt"})
        verified = engine.reverify_slice(self.repo, "batch", "blocked", expect_round=2)
        self.assertTrue(verified["ok"], verified)
        self.assertEqual(verified["pinned_oid"], first["pinned_oid"])


if __name__ == "__main__":
    unittest.main()
