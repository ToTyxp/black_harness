"""Lease group publication recovery, drift and receipt delivery."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from boxes.worktree_occ import _git, _landing, _lease_state, _verify
from tests._support.lease import LeaseKernelBase, spec
from tests.contracts._occ_test_base import commit_paths
from vocab import BbxError


class LeaseGroupRecoveryExam(LeaseKernelBase):
    def test_absorb_group_wal_recovers_after_advance_and_restores_siblings_on_abort(self):
        one, two = self.submit("wal-abort", spec("one"), spec("two")).tickets
        self.job(one.lease_id)
        self.job(two.lease_id)
        with self.interrupt_after_checkout(self.child), self.assertRaises(KeyboardInterrupt):
            self.wait(one.lease_id)
        state = self.repo_state
        pending = state.run(one.run_id)
        self.assertEqual(pending["pending_f3_landing"]["mode"], "absorb_group")
        anchor = pending["pending_f3_landing"]["anchor_lease"]
        self.assertEqual((anchor["lease_id"], anchor["state"]), (one.lease_id, "SUBMITTED"))
        slot = pending["slices"]["one"]["lease"]
        self.assertEqual(slot, {**anchor, "state": "UNKNOWN", "detail": "",
                                "pool_instance_id": f"publishing-{one.run_id}"})
        self.assertEqual([r["lease_id"] for r in pending["publication_leases"]], [two.lease_id])
        self.assertNotIn("lease", pending["slices"]["two"])
        self.assertTrue(pending["slices"]["two"]["claimed"])
        self.check_error("LEASE_REQUIRED", self.engine.update_spec, self.repo, one.run_id, "two",
                         patch={"intent": "Change during publication"})
        self.assertEqual(state.run(one.run_id), pending)
        self.assertCountEqual([(r.lease_id, r.state) for r in self.engine.open_leases(self.repo, "delivery")],
                              [(one.lease_id, "SUBMITTED"), (two.lease_id, "SUBMITTED")])
        journals, found = _lease_state.pending_leases(state, pending["target_ref"], pending["instance_id"], ())
        self.assertEqual(journals, [one.run_id])
        self.assertEqual([(r.lease_id, r.state) for r in found],
                         [(one.lease_id, "SUBMITTED"), (two.lease_id, "SUBMITTED")])
        for change in ({"state": "ABORTED"}, {"lease_id": two.lease_id}):
            with patch.dict(slot, change):
                self.check_error("LEASE_MISMATCH", _landing.restore_group, pending)
        with patch.dict(pending["slices"]["two"], {"recovery": pending["publication_leases"][0]}):
            self.assertRaises(BbxError, _lease_state.require_manual_publication, pending)
        self.check_error("LEASE_REQUIRED", self.engine.land_batch, self.repo, one.run_id)
        aborted = self.abort(one.lease_id)
        self.assertEqual(aborted["state"], "ABORTED")
        self.assertEqual(_git.head(self.child), self.base)
        restored = state.run(one.run_id)
        self.assertIsNone(restored["pending_f3_landing"])
        self.assertNotIn("publication_leases", restored)
        self.assertEqual(restored["slices"]["two"]["lease"]["state"], "SUBMITTED")
        self.assertEqual(self.wait(two.lease_id)["state"], "ABSORBED")

        three, four = self.submit("wal-finish", spec("three"), spec("four")).tickets
        self.job(three.lease_id)
        self.job(four.lease_id)
        with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
            self.wait(three.lease_id)
        tip = _git.head(self.child)
        self.check_error("LEASE_REQUIRED", self.engine.land_batch, self.repo, three.run_id)
        with (patch.object(_git, "advance", side_effect=AssertionError("second publication")),
              patch.object(_verify, "verify_many", side_effect=AssertionError("second verify"))):
            settled = self.wait(three.lease_id)
            self.assertEqual(settled["state"], "ABSORBED")
            self.assertEqual(settled["group_lease_ids"], [three.lease_id, four.lease_id])
            self.assertEqual(settled["group_landed_oid"], tip)
            self.assertEqual(self.wait(four.lease_id)["state"], "ABSORBED")
        self.assertNotIn("anchor_lease", state.run(three.run_id)["landed"])
        self.assertFalse(self.engine.open_leases(self.repo, "delivery"))

    def test_absorb_group_abort_after_advance_settles_all_members(self):
        one, two = self.submit("wal-abort-adv", spec("one"), spec("two")).tickets
        self.job(one.lease_id)
        self.job(two.lease_id)
        with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
            self.wait(one.lease_id)
        tip = _git.head(self.child)
        self.assertEqual(self.abort(one.lease_id)["state"], "ABSORBED")
        self.assertFalse(self.engine.open_leases(self.repo, "delivery"))
        first_receipt = self.wait()
        self.assertEqual(first_receipt["group_landed_oid"], tip)
        self.assertEqual(self.wait()["landed_oid"], tip)

    def test_streaming_ready_slice_cannot_block_prior_unreported_receipts(self):
        one, two, three, four = self.submit("stream", *(spec(s) for s in ("one", "two", "three", "four"))).tickets
        for ticket in (one, two, three):
            self.job(ticket.lease_id)
        verify_many = _verify.verify_many
        arriving = [four]

        def finish_during_join(*args, **kwargs):
            if arriving:
                self.job(arriving.pop().lease_id)
            return verify_many(*args, **kwargs)

        with patch.object(_verify, "verify_many", side_effect=finish_during_join):
            receipt = self.wait(one.lease_id)
        self.assertEqual(receipt["group_lease_ids"], [one.lease_id, two.lease_id, three.lease_id])
        self.assertEqual(self.engine.open_leases(self.repo, "delivery")[0].state, "SUBMITTED")
        (self.child / "base.txt").write_text("dirty\n")
        with (patch.object(_landing, "_replay", side_effect=AssertionError("unexpected replay")),
              patch.object(_verify, "verify_many", side_effect=AssertionError("unexpected check"))):
            self.assertEqual(self.wait()["lease_id"], two.lease_id)
            selected = self.engine.wait_any(self.repo, branch="delivery", timeout_sec=0,
                                            lease_ids=[four.lease_id, three.lease_id])
            self.assertEqual(selected["lease_id"], three.lease_id)
            self.assertEqual(selected["group_landed_oid"], receipt["group_landed_oid"])
        self.check_error("DIRTY_WORKTREE", self.wait, four.lease_id)
        self.abort(four.lease_id)

    def test_unreported_failure_precedes_ready_suffix_on_dirty_checkout(self):
        one, two, three = self.submit(
            "failure-first", dict(spec("one"), verify_cmd="test ! -f src/two.txt"),
            dict(spec("two"), verify_cmd="test -f src/two.txt"), spec("three"),
        ).tickets
        for ticket in (one, two, three):
            self.assertTrue(self.job(ticket.lease_id)["ok"])
        self.assertEqual(self.wait(one.lease_id)["state"], "ABSORBED")
        items = self.repo_state.run(one.run_id)["slices"]
        self.assertEqual(items["two"]["lease"]["state"], "ESCALATED")
        self.assertIs(items["two"]["reported"], False)
        self.assertEqual(items["three"]["lease"]["state"], "SUBMITTED")
        (self.child / "base.txt").write_text("dirty\n")
        with (patch.object(_landing, "_replay", side_effect=AssertionError("unexpected replay")),
              patch.object(_verify, "verify_many", side_effect=AssertionError("unexpected check"))):
            receipt = self.wait()
        self.assertEqual((receipt["lease_id"], receipt["state"]), (two.lease_id, "ESCALATED"))
        self.assertEqual(receipt["failure_attribution"]["failure_class"], "multi_candidate_interaction")
        self.assertEqual(receipt["failure_attribution"], items["two"]["rounds"][-1]["failure_attribution"])
        self.check_error("DIRTY_WORKTREE", self.wait)
        self.abort(three.lease_id)

    def _drift_first_ready_slice(self, explicit):
        one, two = self.submit("drift-first", spec("one", pins=["base.txt"]), spec("two")).tickets
        for ticket in (one, two):
            self.assertTrue(self.job(ticket.lease_id)["ok"])
        (self.child / "base.txt").write_text("drift\n")
        commit_paths(self.child, "Advance pinned input", "base.txt")
        first = self.wait(one.lease_id) if explicit else self.wait()
        self.assertEqual((first["lease_id"], first["state"], first["reason"]),
                         (one.lease_id, "ESCALATED", "API_PIN_DRIFT"))
        self.assertFalse((self.child / "src/one.txt").exists())
        self.assertEqual((self.child / "src/two.txt").read_text(), "two\n")
        items = self.repo_state.run(one.run_id)["slices"]
        self.assertIs(items["one"]["reported"], True)
        self.assertIs(items["two"]["reported"], False)
        self.assertEqual(items["two"]["lease"]["state"], "ABSORBED")
        with patch.object(_verify, "verify_many", side_effect=AssertionError("duplicate verification")):
            self.assertEqual(self.wait()["lease_id"], two.lease_id)
            self.assertEqual(self.wait(one.lease_id), first)
        self.assertEqual(self.wait()["pending"], [])

    def test_unfiltered_wait_publishes_healthy_peer_before_reporting_first_drift(self):
        self._drift_first_ready_slice(False)

    def test_explicit_wait_for_drift_publishes_healthy_peer(self):
        self._drift_first_ready_slice(True)

    def test_drift_during_join_rebuilds_group_without_reporting_peer(self):
        one, two = self.submit("drift-recheck", spec("one", pins=["base.txt"]), spec("two")).tickets
        for ticket in (one, two):
            self.job(ticket.lease_id)
        verify_many = _verify.verify_many
        changed = False

        def advance_during_join(*args, **kwargs):
            nonlocal changed
            result = verify_many(*args, **kwargs)
            if not changed:
                changed = True
                (self.child / "base.txt").write_text("new input\n")
                commit_paths(self.child, "Change pin during verification", "base.txt")
            return result

        with patch.object(_verify, "verify_many", side_effect=advance_during_join):
            receipt = self.wait(one.lease_id)
        self.assertEqual(receipt["reason"], "API_PIN_DRIFT")
        self.assertFalse((self.child / "src/one.txt").exists())
        self.assertTrue((self.child / "src/two.txt").exists())
        self.assertEqual(self.wait()["lease_id"], two.lease_id)
        self.assertEqual(self.wait()["pending"], [])

    def test_concurrent_waiters_claim_distinct_remaining_group_receipts(self):
        one, two, three = self.submit("claim-group", spec("one"), spec("two"), spec("three")).tickets
        for ticket in (one, two, three):
            self.job(ticket.lease_id)
        self.assertEqual(self.wait()["lease_id"], one.lease_id)
        scanned = Barrier(2, timeout=10)

        def scan_together(*args, **kwargs):
            journals, found = _lease_state.pending_leases(*args, **kwargs)
            if found and found[0].lease_id == two.lease_id:
                scanned.wait()
            return journals, found

        with (patch("boxes.worktree_occ._leases._pending_leases", side_effect=scan_together),
              ThreadPoolExecutor(max_workers=2) as pool):
            waits = [pool.submit(self.wait) for _ in range(2)]
            receipts = [future.result() for future in waits]
        self.assertCountEqual([r["lease_id"] for r in receipts], [two.lease_id, three.lease_id])
        self.assertEqual(self.wait()["pending"], [])
        for receipt in receipts:
            self.assertEqual(self.wait(receipt["lease_id"]), receipt)

    def test_unfiltered_wait_rescans_when_submitted_ticket_was_claimed_after_scan(self):
        one, two = self.submit("claim-submitted", spec("one"), spec("two")).tickets
        for ticket in (one, two):
            self.job(ticket.lease_id)
        competing = []

        def settle_after_scan(*args, **kwargs):
            result = _lease_state.pending_leases(*args, **kwargs)
            if not competing:
                competing.append(one.lease_id)
                self.assertEqual(self.wait()["lease_id"], one.lease_id)
            return result

        with patch("boxes.worktree_occ._leases._pending_leases", side_effect=settle_after_scan):
            self.assertEqual(self.wait()["lease_id"], two.lease_id)
        self.assertEqual(self.wait()["pending"], [])

    def test_single_receipt_keeps_its_group_head_and_new_submit_retires_unreported_members(self):
        one, two, three, four = self.submit(
            "single-head", spec("one"), spec("two"), spec("three"), spec("four"),
        ).tickets
        self.job(one.lease_id)
        first = self.wait(one.lease_id)
        first_head = _git.head(self.child)
        self.assertEqual(first["group_lease_ids"], [one.lease_id])
        self.assertEqual(first["group_landed_oid"], first_head)
        self.assertEqual(first["landed_oid"], first_head)
        self.assertEqual(self.wait(one.lease_id), first)
        for ticket in (two, three, four):
            self.job(ticket.lease_id)
        group = self.wait(two.lease_id)
        self.assertEqual(group["group_lease_ids"], [two.lease_id, three.lease_id, four.lease_id])
        self.assertNotEqual(group["group_landed_oid"], first_head)
        self.assertEqual(self.wait(one.lease_id), first)
        self.assertEqual(self.wait()["lease_id"], three.lease_id)
        items = self.repo_state.run(one.run_id)["slices"]
        self.assertIs(items["two"]["reported"], True)
        self.assertIs(items["four"]["reported"], False)
        new, = self.submit("group-two", spec("five")).tickets
        self.assertIs(self.repo_state.run(one.run_id)["slices"]["four"]["reported"], True)
        self.assertEqual(self.wait(), {"ok": True, "timed_out": True, "pending": [new.lease_id]})
        self.abort(new.lease_id)

    def test_unfiltered_wait_skips_delivered_single_ticket_without_reported_field(self):
        one, two = self.submit("single-upgrade", spec("one"), spec("two")).tickets
        self.job(one.lease_id)
        first = self.wait(one.lease_id)
        state = self.repo_state
        with state.policy_lock(), state.run_lock(one.run_id):
            run = state.run(one.run_id)
            del run["slices"]["one"]["reported"]
            _lease_state.save_run(state, run)
        self.job(two.lease_id)
        self.assertEqual(self.wait()["lease_id"], two.lease_id)
        self.assertEqual(self.wait(one.lease_id), first)
        self.assertEqual(self.wait()["pending"], [])

    def test_absorb_group_conflict_truncates_prefix_and_escalates_conflicting_slice(self):
        one, two, three = self.submit(
            "conflict-group", spec("one"), spec("two"), spec("three"),
        ).tickets
        for ticket in (one, two, three):
            self.job(ticket.lease_id)
        (self.child / "src").mkdir(exist_ok=True)
        (self.child / "src/two.txt").write_text("concurrent\n")
        commit_paths(self.child, "Concurrent two edit", "src/two.txt")
        first = self.wait(one.lease_id)
        self.assertEqual(first["state"], "ABSORBED")
        self.assertEqual((self.child / "src/one.txt").read_text(), "one\n")
        second = self.wait(two.lease_id)
        self.assertEqual((second["state"], second["reason"]), ("ESCALATED", "BATCH_CONFLICT"))
        third = self.wait(three.lease_id)
        self.assertEqual(third["state"], "ABSORBED")
        self.assertEqual((self.child / "src/three.txt").read_text(), "three\n")
