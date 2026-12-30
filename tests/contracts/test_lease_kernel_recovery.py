"""Lease handoff, candidate recovery and failed publication prefixes."""

import json
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine, _git, _landing, _lease_state, _verify
from contracts.ports.runner_contract import StopConfirmation
from contracts.ports.worktree_contract import BranchContract
from tests._support.lease import LeaseKernelBase, spec
from tests.contracts._occ_test_base import DEFAULT_VERIFY_CMD, command, commit_paths, complete
from vocab import BbxError


class LeaseRecoveryExam(LeaseKernelBase):
    def _interrupt_conflicted_handoff(self, interruption):
        slices = [dict(slice_id=sid, intent="Write one file", verify_cmd=DEFAULT_VERIFY_CMD,
                       scope={"allowed": [f"src/{sid}.txt"]}) for sid in ("one", "two")]
        self.engine.batch_init(self.repo, run_id="batch", branch="delivery", slices=slices)
        for sid in ("one", "two"):
            self.run_and_stage(self.engine, sid)
        (self.child / "src/two.txt").write_text("external\n")
        commit_paths(self.child, "Concurrent change", "src/two.txt")
        with interruption, self.assertRaises(KeyboardInterrupt):
            self.engine.land_batch(self.repo, "batch", handoff=True)
        run = self.repo_state.run("batch")
        self.assertEqual(run["pending_f3_landing"]["conflicted_slices"], ["two"])
        self.assertEqual([row["slice_id"] for row in run["publication_leases"]], ["one"])
        self.check_error("SCOPE_CONFLICT", self.submit, "busy", spec("one"))
        self.submit("other", spec("two"))
        return run

    def test_published_handoff_settles_before_rechecking_conflicted_scope(self):
        run = self._interrupt_conflicted_handoff(self.interrupt_after_advance())
        pending = run["pending_f3_landing"]
        self.assertEqual(_git.head(self.child), pending["landed_oid"])
        with patch.object(_git, "advance") as advance:
            recovered = self.engine.land_batch(self.repo, "batch")
            self.assertEqual(recovered["mode"], "handoff")
            self.assertEqual(recovered["landed_oid"], pending["landed_oid"])
            settled = self.repo_state.run("batch")
            self.assertEqual(settled["partial_landed"], pending)
            self.assertIsNone(settled["pending_f3_landing"])
            self.assertNotIn("publication_leases", settled)
            self.assertIsNone(_git.ref_oid(self.repo, _landing.prepared_ref(run)))
            self.check_error("SCOPE_CONFLICT", self.engine.land_batch, self.repo, "batch", handoff=True)
            advance.assert_not_called()
        self.submit("released", spec("one"))

    def test_unpublished_handoff_rechecks_conflicted_scope_after_cancellation(self):
        run = self._interrupt_conflicted_handoff(self.interrupt_after_checkout(self.child))
        with patch.object(_landing, "_prepare") as prepare:
            self.check_error("SCOPE_CONFLICT", self.engine.land_batch, self.repo, "batch")
            prepare.assert_not_called()
        self.assertEqual(_git.head(self.child), run["pending_f3_landing"]["current_tip"])
        self.assertFalse((self.child / "src/one.txt").exists())
        self.assertIsNone(self.repo_state.run("batch")["pending_f3_landing"])
        self.assertIsNone(_git.ref_oid(self.repo, _landing.prepared_ref(run)))

    def test_published_handoff_requires_matching_frozen_lease(self):
        run = self._interrupt_conflicted_handoff(self.interrupt_after_advance())
        run["publication_leases"][0]["generation"] += 1
        self.repo_state.save_run(run)
        self.check_error("LEASE_MISMATCH", self.engine.land_batch, self.repo, "batch")
        self.assertEqual(self.repo_state.run("batch")["pending_f3_landing"], run["pending_f3_landing"])

    def test_contract_change_before_publication_allows_withdrawing_reverified_stage(self):
        ticket, = self.submit("recover", dict(spec("one"), context_refs=["base.txt"], verify_cmd="false")).tickets
        rid = ticket.run_id
        self.job(ticket.lease_id)
        self.assertEqual(self.wait(ticket.lease_id)["state"], "ESCALATED")
        self.engine.update_spec(self.repo, rid, "one", patch={"verify_cmd": DEFAULT_VERIFY_CMD})
        staged = self.engine.reverify_slice(self.repo, rid, "one", auto_stage=True)
        before = self.repo_state.run(rid)
        item = before["slices"]["one"]
        self.assertTrue(item["rounds"][-1]["dynamic_read_pins"])
        self.engine.branch_configure(self.repo, "delivery", BranchContract(goal="Changed"))
        with self.assertRaises(BbxError) as denied:
            self.engine.land_batch(self.repo, rid)
        self.assertEqual(denied.exception.code, "BRANCH_CONTRACT_CHANGED")
        self.engine.settle_context_leases(self.unexpected_worker)
        reset = self.engine.recast_slice(self.repo, rid, "one")
        self.assertEqual(reset["old_staged_oid"], staged["staged_oid"])
        self.assertIsNone(_git.ref_oid(self.repo, staged["staged_ref"]))
        after = self.repo_state.run(rid)
        self.assertEqual(before["request"], after["request"])
        for field in ("recovery", "rounds", "attempts_used"):
            self.assertEqual(item[field], after["slices"]["one"][field])
        self.engine.settle_context_leases(self.unexpected_worker)

    def test_escalated_candidate_reverifies_under_new_lease_with_absorbed_sibling(self):
        def worker(request):
            return complete(request)

        one, two = self.submit("recover", spec("one"), {**spec("two"), "verify_cmd": "exit 1"}).tickets
        run_id = one.run_id
        self.job(one.lease_id)
        self.assertEqual(self.wait(one.lease_id)["state"], "ABSORBED")
        self.check_error("LEASE_REQUIRED", self.engine.run_slice, self.repo, run_id, "one")
        self.engine = WorktreeOccEngine(worker)
        original = self.job(two.lease_id)
        self.assertEqual(self.wait(two.lease_id)["state"], "ESCALATED")
        self.engine = WorktreeOccEngine(self.unexpected_worker)
        self.assertFalse(self.engine.reverify_slice(self.repo, run_id, "two")["ok"])
        self.engine.update_spec(self.repo, run_id, "two", patch={"verify_cmd": DEFAULT_VERIFY_CMD})
        other, = self.submit("other", spec("two")).tickets
        self.check_error("SCOPE_CONFLICT", self.engine.reverify_slice, self.repo, run_id, "two")
        self.abort(other.lease_id, lambda _: StopConfirmation(True))
        verified = self.engine.reverify_slice(self.repo, run_id, "two", auto_stage=True)
        self.assertEqual(verified["staged_oid"], original["pinned_oid"])
        self.assertNotEqual(verified["lease_id"], two.lease_id)
        self.assertGreater(verified["generation"], two.generation)
        self.assertEqual(self.repo_state.run(run_id)["slices"]["two"]["attempts_used"], 1)
        with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
            self.engine.land_batch(self.repo, run_id)
        self.engine.branch_configure(self.repo, "delivery", BranchContract(goal="Changed"))
        self.assertTrue(self.engine.land_batch(self.repo, run_id)["advanced"])
        self.assertFalse(self.engine.open_leases(self.repo, "delivery"))
        self.assertTrue(all((self.child / f"src/{sid}.txt").is_file() for sid in ("one", "two")))

    def test_merge_conflict_preserves_candidate_for_same_session_rebase_and_publication(self):
        def worker(request):
            if request.session_id:
                self.assertEqual(request.session_id, "original")
                conflict, = json.loads(request.prompt)["rebase_conflicts"]
                self.assertEqual((conflict["target"], conflict["candidate"]), ("target\n", "candidate\n"))
                content = b"resolved\n"
            else:
                content = b"candidate\n"
            return complete(request, "base.txt", session_id="original", contents={"base.txt": content.decode()})

        self.engine = WorktreeOccEngine(worker)
        ticket, = self.submit("conflict", spec("one", "base.txt")).tickets
        key, run_id = ticket.lease_id, ticket.run_id
        original = self.job(key)
        (self.child / "base.txt").write_text("target\n")
        commit_paths(self.child, "Concurrent change", "base.txt")
        replay = _landing._replay

        def advance_before_replay(*args):
            command(self.child, "commit", "--allow-empty", "-m", "New tip")
            return replay(*args)

        with patch.object(_landing, "_replay", side_effect=advance_before_replay):
            self.check_error("BRANCH_CAS_FAILED", self.wait, key)
        self.assertEqual(self.engine.open_leases(self.repo, "delivery")[0].state, "SUBMITTED")
        conflict = self.wait(key)
        self.assertEqual((conflict["state"], conflict["reason"]), ("ESCALATED", "BATCH_CONFLICT"))
        self.assertEqual(conflict["candidate_oid"], original["pinned_oid"])
        result = self.engine.run_slice(self.repo, run_id, "one", rebase_target=True, auto_stage=True)
        self.assertTrue(result["staged"], result)
        self.assertNotEqual(result["lease_id"], key)
        self.assertTrue(self.engine.land_batch(self.repo, run_id)["advanced"])
        self.assertEqual((self.child / "base.txt").read_text(), "resolved\n")

    def test_failed_merged_verification_allows_continuation_but_pins_still_apply(self):
        ticket, = self.submit("verify", spec("one", pins=["base.txt"])).tickets
        key, run_id = ticket.lease_id, ticket.run_id
        self.job(key)
        with self.verifier(return_value=1):
            self.assertEqual(self.wait(key)["state"], "ESCALATED")
        result = self.engine.run_slice(self.repo, run_id, "one", continue_turn=True, auto_stage=True)
        self.assertTrue(result["staged"], result)
        self.assertGreater(result["generation"], ticket.generation)
        self.assertNotEqual(result["lease_id"], key)
        (self.child / "base.txt").write_text("drift")
        commit_paths(self.child, "Pin changed", "base.txt")
        self.check_error("API_PIN_DRIFT", self.engine.land_batch, self.repo, run_id)

    def _failing_prefix(self, size):
        suffix = f"bad{size}"
        prefix = [dict(spec(f"good{size}{index}"), verify_cmd=f"test ! -f src/{suffix}.txt")
                  for index in range(size)]
        tickets = self.submit(f"prefix-{size}", *prefix,
                              dict(spec(suffix), verify_cmd=f"test -f src/{suffix}.txt")).tickets
        for ticket in tickets:
            self.assertTrue(self.job(ticket.lease_id)["ok"])
        return tickets[:-1], tickets[-1]

    def test_wait_failed_ticket_recovers_published_single_and_group_prefix_once(self):
        for size in (1, 2):
            with self.subTest(size=size):
                prefix, failed = self._failing_prefix(size)
                with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
                    self.wait(failed.lease_id)
                tip = _git.head(self.child)
                pending = self.repo_state.run(failed.run_id)
                self.assertIsNone(pending["pending_landing"])
                journal = pending["pending_f3_landing"]
                self.assertEqual(journal["mode"], "absorb_group")
                self.assertEqual(journal["lease_ids"], [t.lease_id for t in prefix])
                self.assertEqual(set(journal["group_verifies"]), {t.slice_id for t in prefix})
                anchor = journal["anchor_lease"]
                self.assertEqual((anchor["lease_id"], anchor["state"]), (prefix[0].lease_id, "SUBMITTED"))
                slot = pending["slices"][prefix[0].slice_id]["lease"]
                self.assertEqual((slot["lease_id"], slot["state"]), (prefix[0].lease_id, "UNKNOWN"))
                self.assertEqual([r["lease_id"] for r in pending["publication_leases"]],
                                 [*journal["lease_ids"][1:], failed.lease_id])
                evidence = journal["first_failure"]
                self.assertEqual(evidence["lease_id"], failed.lease_id)
                self.assertEqual(evidence["failure_attribution"]["failure_class"], "multi_candidate_interaction")
                self.assertNotIn("lease", pending["slices"][failed.slice_id])
                self.assertEqual(pending["publication_leases"][-1]["state"], "SUBMITTED")
                with (patch.object(_git, "advance", side_effect=AssertionError("duplicate CAS")),
                      patch.object(_verify, "verify_many", side_effect=AssertionError("duplicate verification"))):
                    receipt = self.wait(failed.lease_id)
                    self.assertEqual(receipt["lease_id"], failed.lease_id)
                    self.assertEqual(receipt["state"], "ESCALATED")
                    self.assertEqual(receipt["failure_attribution"], evidence["failure_attribution"])
                    self.assertEqual(receipt["join_verify"], evidence["join_verify"])
                    self.assertEqual(self.wait(failed.lease_id), receipt)
                    for member in prefix:
                        self.assertEqual(self.wait()["lease_id"], member.lease_id)
                self.assertEqual(_git.head(self.child), tip)
                self.assertFalse(self.engine.open_leases(self.repo, "delivery"))
                settled = self.repo_state.run(failed.run_id)
                self.assertIsNone(settled["pending_landing"])
                self.assertIsNone(settled["pending_f3_landing"])
                self.assertNotIn("publication_leases", settled)
                self.assertNotIn("anchor_lease", settled["partial_landed"])

    def test_legacy_group_with_independently_aborted_failure_releases_published_prefix(self):
        prefix, failed = self._failing_prefix(2)
        with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
            self.wait(failed.lease_id)
        state = self.repo_state
        with state.policy_lock(), state.run_lock(failed.run_id):
            run = state.run(failed.run_id)
            anchor = run["pending_f3_landing"].pop("anchor_lease")
            del run["slices"][anchor["slice_id"]]["lease"]
            run["publication_leases"].insert(0, anchor)
            row = run["publication_leases"].pop()
            _lease_state.transition(row, "ABORTED", "withdrawn")
            run["slices"][failed.slice_id]["lease"] = row
            _lease_state.save_run(state, run)
        with (patch.object(_git, "advance", side_effect=AssertionError("duplicate publication")),
              patch.object(_verify, "verify_many", side_effect=AssertionError("duplicate verification"))):
            for member in prefix:
                self.assertEqual(self.wait(member.lease_id)["state"], "ABSORBED")
        settled = state.run(failed.run_id)
        self.assertEqual(settled["slices"][failed.slice_id]["lease"]["state"], "ABORTED")
        self.assertNotIn("first_failure", settled["partial_landed"])
        self.assertFalse(self.engine.open_leases(self.repo, "delivery"))

    def test_abort_failed_ticket_cancels_unpublished_group_without_promoting_evidence(self):
        prefix, failed = self._failing_prefix(2)
        with self.interrupt_after_checkout(self.child), self.assertRaises(KeyboardInterrupt):
            self.wait(failed.lease_id)
        self.assertEqual(self.abort(failed.lease_id)["state"], "ABORTED")
        run = self.repo_state.run(failed.run_id)
        self.assertIsNone(run["pending_f3_landing"])
        self.assertEqual(_git.head(self.child), self.base)
        self.assertNotIn("failure_attribution", run["slices"][failed.slice_id]["rounds"][-1])
        for member in prefix:
            item = run["slices"][member.slice_id]
            self.assertEqual(item["lease"]["state"], "SUBMITTED")
            self.assertNotIn("join_verify", item["rounds"][-1])
        self.assertEqual(self.wait(prefix[0].lease_id)["group_lease_ids"], [t.lease_id for t in prefix])

    def test_abort_prefix_after_publication_preserves_unreported_failure(self):
        prefix, failed = self._failing_prefix(2)
        with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
            self.wait(failed.lease_id)
        self.assertEqual(self.abort(prefix[0].lease_id)["state"], "ABSORBED")
        with patch.object(_verify, "verify_many", side_effect=AssertionError("duplicate verification")):
            receipt = self.wait(failed.lease_id)
        self.assertEqual(receipt["state"], "ESCALATED")
        self.assertEqual(receipt["failure_attribution"]["failure_class"], "multi_candidate_interaction")
        self.assertFalse(self.engine.open_leases(self.repo, "delivery"))
