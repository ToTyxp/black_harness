"""Exercise interrupted publication and recovery across dirty rollbacks."""

import json
from pathlib import Path
from unittest.mock import patch

from assembly._defaults import STABLE_RELEASES
from boxes.codex_runner._stops import record_stop
from boxes.worktree_occ import _git, _landing, _verify
from contracts.policies.model_policy import get_worker_context_policy
from contracts.ports.runner_contract import PoolBinding, TurnResult
from contracts.primitives.batch_edits import ContextRead
from tests.assembly._assembly_test_base import review_for_merge
from tests.assembly._dirty_rollback_base import _DirtyRollbackBase
from tests.assembly.fixtures import change, git
from tests.contracts._occ_test_base import OccTestBase, complete


class DirtyRollbackRecoveryTests(_DirtyRollbackBase):
    def test_failed_candidate_allows_rollback_before_and_after_cleanup(self):
        current = self.publish_current()
        stable, = STABLE_RELEASES
        self.repo = self.tmp / "project"
        self.init_repo(self.repo, {"AGENTS.md": "Rules\n"})
        branch = "feat/cleanup"
        self.local("branch", str(self.repo), "--branch", branch, "--goal", "Deliver", "--gate", "true")
        failed = self.submit_and_wait(branch, "old", "false")
        self.assertEqual(failed["state"], "ESCALATED")
        self.publish("--rollback", stable)
        self.publish("--target-sha", current)
        tip = self.submit_and_wait(branch, "new", "true")["landed_oid"]
        review_for_merge(self, self.repo, branch, tip)
        self.local("merge-main", str(self.repo), branch, tip, "--cleanup")
        self.publish("--rollback", stable)
        self.assertFalse(list((self.cfg_dir / "context-leases").glob("*.json")))

    def test_rollback_preserves_unpublishable_stages_for_explicit_withdrawal(self):
        current = self.publish_current()
        stable, = STABLE_RELEASES
        self.repo = self.tmp / "project"
        base = self.init_repo(self.repo, {"AGENTS.md": "Rules\n", "one": "base\n"})
        occ = self.runtime.occ
        spec = dict(slice_id="one", intent="Edit", scope=dict(allowed=["one"]), verify_cmd="true")

        def worker(request, *, request_id):
            return complete(request, "one")

        for case, code in (("protected", "GIT_FENCE_DENY"), ("oversize", "CONTEXT_ROUNDS_EXCEEDED"),
                           ("exhausted", "BUDGET_ATTEMPTS_EXHAUSTED")):
            with self.subTest(case=case):
                branch = f"feat/{case}"
                args = ("--branch", branch, "--goal", "Recover", "--gate", "true",
                        "--max-attempts", "1" if case == "exhausted" else "2")
                child = Path(self.cli("branch", *args)["child_wt"])
                occ.batch_init(self.repo, branch=branch, run_id=case, slices=[spec])
                with patch.object(self.runtime.runner, "run_turn", worker):
                    first = occ.run_slice(self.repo, case, "one", auto_stage=True)
                self.assertTrue(first["staged"])
                self.assertEqual(first["dynamic_read_pins"][0]["path"], "AGENTS.md")
                if case == "protected":
                    self.cli("branch", *args, "--protect", "one")
                    target = base
                else:
                    content = "x" * get_worker_context_policy().max_initial_bytes if case == "oversize" else "other\n"
                    target = change(child, "one", content)
                failure = self.cli("land-batch", case, error=True)
                self.assertEqual(failure["code"], code if case == "protected" else "BATCH_CONFLICT")
                self.publish("--rollback", stable)
                self.assertEqual(self.cli("land-batch", case, error=True)["code"], "GIT_FENCE_DENY")
                self.publish("--target-sha", current)
                reset = self.cli("recast", case, "one", "--reason", "Withdraw")
                self.assertEqual(reset["old_staged_oid"], first["staged_oid"])
                self.assertEqual(git(child, "rev-parse", "HEAD").stdout.strip(), target)
        self.publish("--rollback", stable)
        self.assertFalse(list((self.cfg_dir / "context-leases").glob("*.json")))

    def test_session_export_survives_stable_reverify_and_interrupted_batch_publication(self):
        current = self.publish_current()
        stable, = STABLE_RELEASES
        self.repo = self.tmp / "project"
        base = self.init_repo(self.repo)
        branch = "feat/session"
        child = Path(self.cli("branch", "--branch", branch, "--goal", "Recover", "--gate", "true")["child_wt"])
        occ = self.runtime.occ
        occ.batch_init(self.repo, branch=branch, run_id="batch", slices=[dict(
            slice_id="one", intent="Edit", scope=dict(allowed=["one"]), verify_cmd="true",
            context_refs=["README.md"])])

        def worker(request, *, request_id):
            return complete(request, "one", session_id="session")

        with patch.object(self.runtime.runner, "run_turn", side_effect=worker) as dispatch:
            first = occ.run_slice(self.repo, "batch", "one")
            self.assertTrue(first["dynamic_read_pins"])
            oid = first["pinned_oid"]
            self.publish("--rollback", stable)
            denied = self.cli("reverify", "batch", "one", "--auto-stage", error=True)
            self.assertEqual(denied["reason"], "GIT_FENCE_DENY")
            item = self.cli("status", "batch")["run"]["slices"]["one"]
            self.assertEqual(item["session_id"], "session")
            self.assertNotIn("dynamic_read_pins", item["rounds"][-1])
            self.publish("--target-sha", current)
            checked = occ.reverify_slice(self.repo, "batch", "one", auto_stage=True, expect_round=2)
            self.assertEqual(checked["staged_oid"], oid)
            self.assertEqual(checked["candidate_round_id"], first["round_id"])
            self.assertEqual(checked["dynamic_read_pins"], first["dynamic_read_pins"])
            dispatch.assert_called_once()
        with OccTestBase().interrupt_after_checkout(child), self.assertRaises(KeyboardInterrupt):
            occ.land_batch(self.repo, "batch")
        before = occ.status(self.repo, "batch")["run"]
        self.assertIsNone(before["pending_landing"])
        self.assertEqual(before["pending_f3_landing"]["landed_oid"], oid)
        self.assertTrue(before["publication_leases"])
        self.assertEqual((child / "one").read_text(), "one\n")
        self.publish("--rollback", stable)
        self.assertEqual(self.cli("land-batch", "batch", error=True)["code"], "GIT_FENCE_DENY")
        self.assertEqual(git(child, "rev-parse", "HEAD").stdout.strip(), base)
        self.assertEqual(self.cli("status", "batch")["run"], before)
        self.publish("--target-sha", current)
        self.assertEqual(self.cli("land-batch", "batch")["landed_oid"], oid)
        self.assertEqual(git(child, "rev-parse", "HEAD").stdout.strip(), oid)
        after = occ.status(self.repo, "batch")["run"]
        self.assertIsNone(after["pending_f3_landing"])
        self.assertNotIn("publication_leases", after)
        self.assertEqual(after["slices"]["one"]["attempts_used"], item["attempts_used"])

    def recovery_branch(self):
        current = self.publish_current()
        self.repo = self.tmp / "project"
        self.init_repo(self.repo)
        branch = "feat/interrupted"
        result = self.cli("branch", "--branch", branch, "--goal", "Recover", "--gate", "true", "--max-attempts", "2")
        return current, branch, Path(result["child_wt"])

    def test_absorb_group_rollback_after_checkout_publishes_once_on_wait(self):
        self.check_group_rollback(published=False)

    def test_absorb_group_rollback_after_ref_update_settles_all_on_abort(self):
        self.check_group_rollback(published=True)

    def interrupt_group_publication(self, names, *, published, recovery=None):
        current, branch, child = self.recovery_branch()
        occ = self.runtime.occ
        base = git(child, "rev-parse", "HEAD").stdout.strip()
        specs = [dict(slice_id=name, intent=f"Add {name}", scope=dict(allowed=[name]),
                      verify_cmd=f"test -s {name}") for name in names]
        if names[-1] == "bad":
            specs[0]["verify_cmd"] += " && test ! -f bad"
        if recovery is not None:
            self.assertEqual(names[-1], recovery)
            specs[-1]["verify_cmd"] = "false"
        batch = occ.submit(self.repo, branch=branch, request_id="group", slices=specs)
        ids = [ticket.lease_id for ticket in batch.tickets]
        self.assertEqual([ticket.slice_id for ticket in batch.tickets], list(names))

        def worker(request, *, request_id):
            name, = json.loads(request.prompt)["scope"]["allowed"]
            return complete(request, name, contents={name: name + "\n"})

        with patch.object(self.runtime.runner, "run_turn", side_effect=worker):
            for ticket in reversed(batch.tickets):
                result = occ.run_job(self.repo, lease_id=ticket.lease_id, generation=ticket.generation)
                if ticket.slice_id == recovery:
                    self.assertFalse(result["local_verify"]["ok"])
                    self.assertFalse(occ.reverify_slice(self.repo, batch.run_id, recovery)["ok"])
                    occ.update_spec(self.repo, batch.run_id, recovery, patch={"verify_cmd": f"test -s {recovery}"})
                    staged = occ.reverify_slice(self.repo, batch.run_id, recovery, auto_stage=True)
                    self.assertEqual(staged["staged_oid"], result["pinned_oid"])
                else:
                    self.assertTrue(result["ok"], result)

        # The checkout precedes the ref commit. Group settlement follows it.
        interrupt = (patch("boxes.worktree_occ._absorb._settle", side_effect=KeyboardInterrupt)
                     if published else OccTestBase().interrupt_after_checkout(child))
        with interrupt, self.assertRaises(KeyboardInterrupt):
            occ.wait_any(self.repo, branch=branch, lease_ids=[ids[0]], timeout_sec=0)
        before = occ.status(self.repo, batch.run_id)["run"]
        return current, branch, child, base, batch, ids, before

    def check_group_rollback(self, *, published):
        stable, = STABLE_RELEASES
        occ = self.runtime.occ
        names = ("one", "two")
        current, branch, child, base, batch, ids, before = self.interrupt_group_publication(
            names, published=published)
        pending = before["pending_f3_landing"]
        tip = pending["landed_oid"]
        prepared = _landing.prepared_ref(before)
        ref = before["target_ref"]
        self.assertNotEqual(tip, base)
        self.assertEqual((pending["current_tip"], before["prepared_oid"]), (base, tip))
        self.assertIsNone(before["pending_landing"])
        self.assertEqual((pending["mode"], pending["lease_ids"]), ("absorb_group", ids))
        self.check_group_reservations(before, ids)
        self.assertEqual(set(pending["group_verifies"]), set(names))
        for name in names:
            check = pending["group_verifies"][name]
            self.assertEqual((check["command"], check["ok"]), (f"test -s {name}", True))
            self.assertEqual((child / name).read_text(), name + "\n")

        def check_interruption():
            self.assertEqual(_git.ref_oid(self.repo, prepared), tip)
            self.assertEqual(_git.ref_oid(self.repo, ref), tip if published else base)
            self.assertTrue(_git.clean(child, expected=tip))

        check_interruption()
        self.publish("--rollback", stable)
        self.check_group_locked(branch, ids, before)
        wait = ("wait", "--branch", branch, "--lease-ids", ids[0], "--timeout-sec", "0")
        abort = ("abort", "--branch", branch, "--lease-id", ids[1])
        land = ("land-batch", batch.run_id)
        for args in (wait, abort, land):
            self.check_group_denied(args)
            self.check_group_locked(branch, ids, before)
            check_interruption()

        self.publish("--target-sha", current)
        self.assertEqual(self.cli(*land, error=True)["code"], "LEASE_REQUIRED")
        check_interruption()
        first = self.cli(*(abort if published else wait))
        self.assertEqual((first["state"], first["lease_id"]), ("ABSORBED", ids[1 if published else 0]))
        self.assertEqual((first["group_lease_ids"], first["group_landed_oid"]), (ids, tip))
        settled = self.cli("status", batch.run_id)["run"]
        self.assertIsNone(settled["pending_f3_landing"])
        self.assertIsNone(settled["pending_landing"])
        self.assertNotIn("publication_leases", settled)
        self.assertNotIn("prepared_oid", settled)
        self.assertIsNone(_git.ref_oid(self.repo, prepared))
        self.assertFalse(occ.open_leases(self.repo, branch))
        self.assertEqual(settled["landed"]["slice_heads"], pending["slice_heads"])
        self.assertNotIn("anchor_lease", settled["landed"])
        if published:
            self.assertEqual(settled["landed"], {k: v for k, v in pending.items() if k != "anchor_lease"})
        for name, lid in zip(names, ids):
            item = settled["slices"][name]
            self.assertEqual((item["lease"]["lease_id"], item["lease"]["state"]), (lid, "ABSORBED"))
            self.assertEqual(item["attempts_used"], before["slices"][name]["attempts_used"])
            check = settled["landed"]["group_verifies"][name]
            self.assertEqual((check["command"], check["ok"]), (f"test -s {name}", True))
            self.assertEqual(item["rounds"][-1]["join_verify"], check)
            args = ("wait", "--branch", branch, "--lease-ids", lid, "--timeout-sec", "0")
            receipt = self.cli(*args)
            self.assertEqual((receipt["state"], receipt["lease_id"]), ("ABSORBED", lid))
            self.assertEqual((receipt["group_lease_ids"], receipt["group_landed_oid"]), (ids, tip))
            self.assertEqual(receipt["landed_oid"], pending["slice_heads"][name])
            self.assertEqual(receipt["join_verify"], check)
            repeated = self.cli(*args)
            receipt.pop("preflight_event_id", None)
            repeated.pop("preflight_event_id", None)
            self.assertEqual(repeated, receipt)
        self.assertEqual(git(child, "rev-parse", "HEAD").stdout.strip(), tip)
        self.assertFalse(git(child, "status", "--porcelain").stdout)
        self.assertEqual(git(child, "rev-list", "--reverse", f"{base}..HEAD").stdout.splitlines(),
                         [pending["slice_heads"][name] for name in names])
        self.assertEqual(git(child, "reflog", "show", "--format=%H", ref).stdout.splitlines().count(tip), 1)

    def test_failed_member_is_reserved_across_rollback_before_ref_update(self):
        self.check_failed_group_rollback(("one", "bad"), published=False)

    def test_failed_member_is_reserved_across_rollback_after_ref_update(self):
        self.check_failed_group_rollback(("one", "two", "bad"), published=True)

    def test_single_prefix_and_failure_cannot_be_partially_settled_after_ref_update(self):
        self.check_failed_group_rollback(("one", "bad"), published=True)

    def check_failed_group_rollback(self, names, *, published):
        stable, = STABLE_RELEASES
        current, branch, child, base, batch, ids, before = self.interrupt_group_publication(
            names, published=published)
        pending = before["pending_f3_landing"]
        tip = pending["landed_oid"]
        self.assertIsNone(before["pending_landing"])
        self.assertEqual(pending["lease_ids"], ids[:-1])
        self.assertEqual(set(pending["group_verifies"]), set(names[:-1]))
        self.check_group_reservations(before, ids)
        self.assertNotIn("lease", before["slices"]["bad"])
        evidence = pending["first_failure"]
        self.assertEqual(evidence["lease_id"], ids[-1])
        self.assertEqual(evidence["failure_attribution"]["failure_class"], "multi_candidate_interaction")
        self.publish("--rollback", stable)
        self.check_group_locked(branch, ids, before)
        for args in (("abort", "--branch", branch, "--lease-id", ids[-1]),
                     ("wait", "--branch", branch, "--lease-ids", ids[0], "--timeout-sec", "0"),
                     ("land-batch", batch.run_id)):
            self.check_group_denied(args)
            self.check_group_locked(branch, ids, before)
            self.assertEqual(_git.ref_oid(self.repo, before["target_ref"]), tip if published else base)
        self.publish("--target-sha", current)
        occ = self.runtime.occ
        if published:
            with (patch("boxes.worktree_occ._verify.verify_many", side_effect=AssertionError("duplicate verify")),
                  patch.object(_git, "advance", side_effect=AssertionError("duplicate CAS"))):
                receipt = occ.abort_lease(self.repo, branch=branch, lease_id=ids[-1])
            self.assertEqual(receipt["failure_attribution"], evidence["failure_attribution"])
            self.assertEqual(receipt["join_verify"], evidence["join_verify"])
        else:
            receipt = occ.wait_any(self.repo, branch=branch, lease_ids=[ids[-1]], timeout_sec=0)
        self.assertEqual(receipt["state"], "ESCALATED")
        self.assertEqual(receipt["failure_attribution"]["failure_class"], "multi_candidate_interaction")
        settled = occ.status(self.repo, batch.run_id)["run"]
        self.assertIsNone(settled["pending_f3_landing"])
        self.assertNotIn("publication_leases", settled)
        self.assertNotIn("first_failure", settled["partial_landed"])
        self.assertNotIn("anchor_lease", settled["partial_landed"])
        self.assertFalse(occ.open_leases(self.repo, branch))
        self.assertFalse((child / "bad").exists())
        self.assertEqual([settled["slices"][name]["lease"]["state"] for name in names],
                         [*(["ABSORBED"] * (len(names) - 1)), "ESCALATED"])
        self.assertEqual(git(child, "rev-list", "--count", f"{base}..HEAD").stdout.strip(), str(len(names) - 1))
        if published:
            self.assertEqual(_git.ref_oid(self.repo, before["target_ref"]), tip)

    def test_stable_single_ticket_reconciliation_preserves_outstanding_failure_on_upgrade(self):
        stable, = STABLE_RELEASES
        record = _landing.record_landing

        def single_journal(repo, state, run, prepared):
            # The single-ticket format keeps both leases on their slices.
            if (anchor := prepared.pop("anchor_lease", None)) is not None:
                run["slices"][anchor["slice_id"]]["lease"] = anchor
            for row in run.pop("publication_leases"):
                run["slices"][row["slice_id"]]["lease"] = row
            prepared["lease_id"], = prepared.pop("lease_ids")
            del prepared["mode"], prepared["group_verifies"]
            record(repo, state, run, prepared)

        with patch.object(_landing, "record_landing", side_effect=single_journal):
            current, branch, child, base, batch, ids, before = self.interrupt_group_publication(
                ("one", "bad"), published=True)
        pending = before["pending_landing"]
        evidence = pending["first_failure"]
        self.publish("--rollback", stable)
        delivered = self.cli("wait", "--branch", branch, "--lease-ids", ids[0], "--timeout-sec", "0")
        self.assertEqual(delivered["state"], "ABSORBED")
        partial = self.cli("status", batch.run_id)["run"]
        self.assertIsNone(partial["pending_landing"])
        self.assertEqual(partial["partial_landed"]["first_failure"], evidence)
        self.publish("--target-sha", current)
        occ = self.runtime.occ
        with (patch("boxes.worktree_occ._verify.verify_many", side_effect=AssertionError("duplicate verify")),
              patch.object(_git, "advance", side_effect=AssertionError("duplicate CAS"))):
            receipt = occ.wait_any(self.repo, branch=branch, timeout_sec=0)
            self.assertEqual((receipt["lease_id"], receipt["state"]), (ids[-1], "ESCALATED"))
            self.assertEqual(receipt["failure_attribution"], evidence["failure_attribution"])
            self.assertEqual(receipt["join_verify"], evidence["join_verify"])
            self.assertEqual(occ.wait_any(self.repo, branch=branch, lease_ids=[ids[-1]], timeout_sec=0), receipt)
            self.assertEqual(occ.wait_any(self.repo, branch=branch, lease_ids=[ids[0]], timeout_sec=0)["state"],
                             "ABSORBED")
        settled = occ.status(self.repo, batch.run_id)["run"]
        self.assertNotIn("first_failure", settled["partial_landed"])
        self.assertFalse(occ.open_leases(self.repo, branch))
        self.assertEqual(git(child, "rev-parse", "HEAD").stdout.strip(), pending["landed_oid"])
        self.assertEqual(git(child, "rev-list", "--count", f"{base}..HEAD").stdout.strip(), "1")

    def check_group_reservations(self, run, ids):
        anchor = run["pending_f3_landing"]["anchor_lease"]
        self.assertEqual((anchor["lease_id"], anchor["state"]), (ids[0], "SUBMITTED"))
        self.assertEqual(run["slices"][anchor["slice_id"]]["lease"],
                         {**anchor, "state": "UNKNOWN", "detail": "",
                          "pool_instance_id": f"publishing-{run['run_id']}"})
        self.assertEqual([row["lease_id"] for row in run["publication_leases"]], ids[1:])
        for row in run["publication_leases"]:
            self.assertEqual(row["state"], "SUBMITTED")
            self.assertNotIn("lease", run["slices"][row["slice_id"]])

    def check_group_denied(self, args):
        denied = self.cli(*args, error=True)
        if args[0] == "wait":
            self.assertEqual(denied["state"], "UNKNOWN", denied)
        else:
            self.assertEqual(denied["code"], "LEASE_NOT_FOUND" if args[0] == "abort" else "LEASE_REQUIRED")

    def check_group_locked(self, branch, ids, before):
        status = self.cli("status")
        row = next(entry for entry in status["branches"] if entry["branch"] == branch)
        self.assertCountEqual([(lease["lease_id"], lease["state"]) for lease in row["open_leases"]],
                              [(ids[0], "UNKNOWN"), *((lid, "SUBMITTED") for lid in ids[1:])])
        self.assertEqual(self.cli("status", before["run_id"])["run"], before)

    def test_stable_handoff_cannot_replace_group_with_staged_recovery(self):
        stable, = STABLE_RELEASES
        current, branch, child, base, batch, ids, before = self.interrupt_group_publication(
            ("one", "two", "three"), published=True, recovery="three")
        rid = batch.run_id
        pending = before["pending_f3_landing"]
        tip = pending["landed_oid"]
        self.assertEqual(pending["lease_ids"], ids[:2])
        self.check_group_reservations(before, ids[:2])
        third = before["slices"]["three"]
        self.assertEqual(third["recovery"]["state"], "ESCALATED")
        self.assertTrue(third["staged_oid"])
        self.assertNotIn("lease", third)
        self.assertEqual(_git.head(child), tip)
        self.assertFalse((child / "three").exists())

        self.publish("--rollback", stable)
        self.check_group_locked(branch, ids[:2], before)
        for extra in ((), ("--handoff",)):
            self.check_group_denied(("land-batch", rid, *extra))
            self.check_group_locked(branch, ids[:2], before)
        self.check_group_denied(("abort", "--branch", branch, "--lease-id", ids[1]))
        self.check_group_locked(branch, ids[:2], before)
        denied = self.cli("abort", "--branch", branch, "--lease-id", ids[0], error=True)
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["state"], "UNKNOWN")
        after = self.cli("status", rid)["run"]
        for key in ("pending_f3_landing", "publication_leases", "prepared_oid"):
            self.assertEqual(after[key], before[key])
        self.assertEqual(after["slices"]["three"], third)
        self.check_group_locked(branch, ids[:2], after)
        self.assertEqual(_git.ref_oid(self.repo, _landing.prepared_ref(before)), tip)
        self.assertEqual(_git.head(child), tip)

        self.publish("--target-sha", current)
        occ = self.runtime.occ
        self.assertCountEqual([(row.lease_id, row.state) for row in occ.open_leases(self.repo, branch)],
                              [(lid, "SUBMITTED") for lid in ids[:2]])
        with (patch.object(_verify, "verify_many", side_effect=AssertionError("duplicate verify")),
              patch.object(_git, "advance", side_effect=AssertionError("duplicate CAS"))):
            receipt = occ.wait_any(self.repo, branch=branch, lease_ids=[ids[0]], timeout_sec=0)
        self.assertEqual((receipt["state"], receipt["group_landed_oid"]), ("ABSORBED", tip))
        self.assertEqual(receipt["group_lease_ids"], ids[:2])
        settled = occ.status(self.repo, rid)["run"]
        self.assertIsNone(settled["pending_f3_landing"])
        self.assertNotIn("publication_leases", settled)
        self.assertNotIn("prepared_oid", settled)
        self.assertNotIn("anchor_lease", settled["partial_landed"])
        for name in ("one", "two"):
            self.assertEqual(settled["slices"][name]["lease"]["state"], "ABSORBED")
        self.assertFalse(occ.open_leases(self.repo, branch))
        self.cli("land-batch", rid, "--handoff")
        self.assertEqual((child / "three").read_text(), "three\n")
        self.assertEqual(git(child, "rev-list", "--reverse", f"{base}..HEAD").stdout.splitlines(),
                         [pending["slice_heads"]["one"], tip, _git.head(child)])
        self.assertFalse(git(child, "status", "--porcelain").stdout)

    def interrupted_batch(self, **fields):
        current, branch, child = self.recovery_branch()
        self.runtime.occ.batch_init(self.repo, branch=branch, run_id="batch", slices=[dict(
            slice_id="one", intent="Edit", scope=dict(allowed=["one"]), verify_cmd="true", **fields)])
        return current, child

    def test_stable_rejections_after_interrupted_recovery_rebase_allow_only_withdrawal(self):
        self.check_recovery_withdrawal(host_failed=False)

    def test_stable_reverify_after_unstarted_ticket_and_scope_change_allows_withdrawal(self):
        self.check_recovery_withdrawal(host_failed=True)

    def check_recovery_withdrawal(self, *, host_failed):
        current, branch, child = self.recovery_branch()
        stable, = STABLE_RELEASES
        occ = self.runtime.occ
        allowed = ["one", "two"] if host_failed else ["one"]
        spec = dict(slice_id="one", intent="Edit", scope=dict(allowed=allowed), verify_cmd="false")
        receipt = occ.submit(self.repo, branch=branch, request_id="recover", slices=[spec])
        ticket, = receipt.tickets
        rid = ticket.run_id
        with patch.object(self.runtime.runner, "run_turn", side_effect=lambda request, **kw: complete(request, "one")):
            if host_failed:
                occ.handoff_camp(self.repo, receipt, failure="JOB_HOST_START_FAILED")
                occ.recast_slice(self.repo, rid, "one")
                occ.update_spec(self.repo, rid, "one", patch={"scope": {"allowed": ["one"]}})
                first = occ.run_slice(self.repo, rid, "one")
            else:
                first = occ.run_job(self.repo, lease_id=ticket.lease_id, generation=ticket.generation)
        self.assertFalse(first["local_verify"]["ok"])
        lease = occ.status(self.repo, rid)["run"]["slices"]["one"]["recovery" if host_failed else "lease"]
        self.assertEqual(lease["state"], "ESCALATED")
        self.assertEqual(lease["write_scope"], allowed)
        change(child, "README.md", "advance")
        with patch.object(_verify, "verify", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            occ.run_slice(self.repo, rid, "one", rebase_target=True)
        before = occ.status(self.repo, rid)["run"]["slices"]["one"]
        ref = _git.imported_ref(rid, "one")
        imported = _git.ref_oid(self.repo, ref)
        self.assertEqual(imported, before["rounds"][-1]["pinned_oid"])
        self.assertNotEqual(imported, first["pinned_oid"])
        self.publish("--rollback", stable)
        for step in (1, 2):
            denied = self.cli("reverify", rid, "one", error=True)
            self.assertEqual(denied["reason"], "GIT_FENCE_DENY")
            self.assertEqual(denied["generation"], before["generation"] + step)
            self.assertEqual(denied["pinned_oid"], first["pinned_oid"])
        patch_scope = dict(scope=dict(allowed=["one"], protected=["one"]))
        updated = self.cli("update-spec", rid, "one", "--patch", json.dumps(patch_scope))
        protected = self.cli("reverify", rid, "one", error=True)
        self.assertEqual(protected["reason"], "PROTECTED_PATH")
        self.assertEqual(protected["spec_version"], updated["spec_version"])
        self.assertEqual(protected["pinned_oid"], first["pinned_oid"])
        self.assertEqual(protected["generation"], denied["generation"] + 1)
        rejected = self.cli("run", rid, "one", error=True)
        self.assertEqual(rejected["reason"], "WORKER_GIT_DENY")
        self.assertEqual(rejected["generation"], protected["generation"] + 1)
        self.assertEqual(rejected["attempt_states"], {})
        self.assertFalse(rejected["turn"]["started_attempt_ids"])
        self.assertFalse(Path(before["wt_real"]).exists())
        self.publish("--target-sha", current)
        failed = self.cli("status", rid)["run"]["slices"]["one"]
        self.assertEqual(failed["attempts_used"], before["attempts_used"])
        self.assertEqual(_git.ref_oid(self.repo, ref), imported)
        self.assertEqual(self.cli("run", rid, "one", "--continue", error=True)["code"], "REBASE_INTERRUPTED")
        reset = self.cli("recast", rid, "one")
        self.assertEqual(reset["abandoned_imported_oid"], imported)
        self.assertEqual(reset["abandoned_rebase"], before["pending_f3_rebase"])
        after = self.cli("status", rid)["run"]["slices"]["one"]
        self.assertIsNone(after["pending_f3_rebase"])
        self.assertEqual(after["head_sha"], before["base_sha"])
        self.assertEqual(after["rounds"], failed["rounds"])
        self.assertEqual(after["recovery"], before["recovery"])
        self.assertEqual(after["attempts_used"], before["attempts_used"])
        self.assertEqual(self.cli("reverify", rid, "one", error=True)["code"], "NO_COMPLETED_CANDIDATE")
        tip = self.submit_and_wait(branch, "done", "true")["landed_oid"]
        review_for_merge(self, self.repo, branch, tip)
        self.local("merge-main", str(self.repo), branch, tip)
        self.assertEqual(_git.ref_oid(self.repo, ref), imported)
        collected = self.local("gc", str(self.repo), "--apply")
        self.assertIn(ref, collected["removed_refs"], collected)
        self.assertIsNone(_git.ref_oid(self.repo, ref))

    def test_stable_reverify_charges_interrupted_context_export_once(self):
        current, _ = self.interrupted_batch()
        stable, = STABLE_RELEASES
        occ = self.runtime.occ
        args = self.repo, "batch", "one"

        def worker(request, *, request_id):
            key = request.budget.attempt_id
            binding = PoolBinding("pool", "thread", key, request.lease_id, request.generation)
            request.on_pool_binding(binding)
            request.confirm_start(key)
            record_stop(self.cfg_dir, request_id, key, binding)
            if request.session_id:
                return complete(request, "one", session_id="thread")
            return TurnResult(True, 0, worker_state="need_context", session_id="thread",
                              reads=(ContextRead("README.md", 1, 1),))

        with (patch.object(self.runtime.runner, "run_turn", worker),
              patch.object(_verify, "verify", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt)):
            occ.run_slice(*args)
        before = occ.status(self.repo, "batch")["run"]["slices"]["one"]
        attempt, = before["rounds"]
        parent = attempt["budget"]["attempt_id"]
        self.assertEqual((attempt["state"], before["attempts_used"]), ("started", 1))
        self.assertEqual(attempt["attempt_states"], {parent: "started"})
        self.assertEqual(attempt["context_attempt_states"], {parent + ":ctx1": "started"})
        self.assertNotIn("lease", before)
        self.assertFalse(list((self.cfg_dir / "context-leases").glob("*.json")))
        self.publish("--rollback", stable)
        denied = self.cli("reverify", "batch", "one", error=True)
        self.assertEqual(denied["code"], "NO_COMPLETED_CANDIDATE")
        recovered = self.cli("status", "batch")["run"]["slices"]["one"]
        row, = recovered["rounds"]
        self.assertEqual(row["recovery_error"]["code"], "GIT_FENCE_DENY")
        self.assertEqual(recovered["attempts_used"], 1)
        for field in ("attempt_states", "context_attempt_states", "prior_turn_ids", "pinned_oid"):
            self.assertEqual(row[field], attempt[field])
        self.publish("--target-sha", current)
        with patch.object(self.runtime.runner, "run_turn", side_effect=lambda request, **kw: complete(request, "one")):
            result = occ.run_slice(*args, auto_stage=True)
        self.assertTrue(result["staged"], result)
        self.assertEqual(result["attempt_no"], 2)
        self.assertEqual(occ.status(self.repo, "batch")["run"]["slices"]["one"]["attempts_used"], 2)

    def test_stable_verify_patch_allows_withdrawing_interrupted_rebase_export(self):
        edits = [dict(op="create", path="one", new="initial")]
        current, child = self.interrupted_batch(edits=edits)
        stable, = STABLE_RELEASES
        occ = self.runtime.occ
        args = self.repo, "batch", "one"
        first = occ.run_slice(*args)
        change(child, "README.md", "advance")
        with patch.object(_verify, "verify", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            occ.run_slice(*args, rebase_target=True)
        before = occ.status(self.repo, "batch")["run"]["slices"]["one"]
        pending = before["pending_f3_rebase"]
        exported = before["rounds"][-1]
        self.assertIsNone(before["staged_oid"])
        self.assertEqual(before["head_sha"], first["pinned_oid"])
        self.assertEqual(_git.ref_oid(self.repo, _git.imported_ref("batch", "one")), exported["pinned_oid"])
        self.assertNotEqual(exported["pinned_oid"], first["pinned_oid"])
        for key in ("generation", "spec_version"):
            self.assertEqual(pending[key], exported[key])
        self.publish("--rollback", stable)
        updated = self.cli("update-spec", "batch", "one", "--patch", json.dumps({"verify_cmd": "test -f one"}))
        self.assertNotIn("edits", updated["spec"])
        self.assertGreater(updated["spec_version"], pending["spec_version"])
        self.publish("--target-sha", current)
        self.assertEqual(self.cli("run", "batch", "one", "--continue", error=True)["code"], "SPEC_INCOMPLETE")
        reset = self.cli("recast", "batch", "one")
        self.assertEqual(reset["abandoned_imported_oid"], exported["pinned_oid"])
        self.assertEqual(reset["abandoned_rebase"], pending)
        after = self.cli("status", "batch")["run"]["slices"]["one"]
        self.assertIsNone(after["pending_f3_rebase"])
        self.assertEqual(after["head_sha"], before["base_sha"])
        self.assertEqual(after["attempts_used"], before["attempts_used"])
        self.assertEqual(after["rounds"], [before["rounds"][0], dict(
            exported, state="finished", ok=False, reason="SLICE_RECAST")])
        occ.update_spec(*args, patch={"edits": [dict(op="create", path="one", new="replacement")]})
        self.assertEqual(self.cli("reverify", "batch", "one", error=True)["code"], "NO_COMPLETED_CANDIDATE")
        rebuilt = occ.run_slice(*args, auto_stage=True)
        self.assertNotEqual(rebuilt["staged_oid"], exported["pinned_oid"])
        self.assertEqual(git(self.repo, "show", rebuilt["staged_oid"] + ":one").stdout, "replacement")
