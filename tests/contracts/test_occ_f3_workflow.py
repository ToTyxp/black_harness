"""Merged checks share verdicts only for an identical commit and command."""

from pathlib import Path
import threading
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine, _git, _landing, _verify
from contracts.ports.worktree_contract import VerifyResult
from tests._support.lease import LeaseKernelBase, spec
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


class PartialLandingAncestryExam(LeaseKernelBase):
    def partial_batch(self, *remaining):
        first, *tickets = self.submit("history", spec("first"), *(spec(sid) for sid in remaining)).tickets
        self.job(first.lease_id)
        self.assertEqual(self.wait(first.lease_id)["state"], "ABSORBED")
        for ticket in tickets:
            self.assertTrue(self.job(ticket.lease_id)["ok"])
        return self.repo_state.run(first.run_id), tickets

    def assert_unpublished(self, before, tip):
        self.assertEqual(_git.head(self.child), tip)
        after = self.repo_state.run(before["run_id"])
        self.assertEqual(after["partial_landed"], before["partial_landed"])
        self.assertFalse(after["landed"])
        self.assertIsNone(after["pending_landing"])
        self.assertIsNone(after["pending_f3_landing"])
        for sid in before["planned_slices"][1:]:
            item = after["slices"][sid]
            self.assertEqual(item["lease"]["state"], "SUBMITTED")
            self.assertNotIn("join_verify", item["rounds"][-1])
            ref = _git.imported_ref(before["run_id"], sid)
            self.assertEqual(_git.ref_oid(self.repo, ref), before["slices"][sid]["lease"]["candidate_oid"])

    def test_rollback_and_side_branch_block_absorption_until_prior_landing_is_restored(self):
        run, (ticket,) = self.partial_batch("next")
        prior = run["partial_landed"]["landed_oid"]
        _git.git(self.child, "reset", "--hard", run["base_sha"])
        for rewrite in (False, True):
            if rewrite:
                _git.git(self.child, "commit", "--allow-empty", "-m", "Alternate history")
            tip = _git.head(self.child)
            self.assertTrue(_git.ancestor(self.repo, run["base_sha"], tip))
            self.assertFalse(_git.ancestor(self.repo, prior, tip))
            with patch.object(_landing, "_replay", side_effect=AssertionError("lost prior landing")):
                self.check_error("BATCH_CONFLICT", self.wait, ticket.lease_id)
            self.assert_unpublished(run, tip)
        _git.git(self.child, "reset", "--hard", prior)
        _git.git(self.child, "commit", "--allow-empty", "-m", "Fast forward")
        advanced = _git.head(self.child)
        self.assertEqual(self.wait(ticket.lease_id)["state"], "ABSORBED")
        self.assertTrue(_git.ancestor(self.repo, advanced, _git.head(self.child)))
        self.assertTrue((self.child / "src/first.txt").exists())
        self.assertTrue((self.child / "src/next.txt").exists())

    def test_group_rechecks_prior_landing_after_verification(self):
        run, tickets = self.partial_batch("second", "third")
        verify_many = _verify.verify_many

        def rewind_after_verify(*args, **kwargs):
            results = verify_many(*args, **kwargs)
            _git.git(self.child, "reset", "--hard", run["base_sha"])
            return results

        with patch.object(_verify, "verify_many", side_effect=rewind_after_verify), \
                patch.object(_git, "advance", side_effect=AssertionError("target was rewritten")):
            self.check_error("BATCH_CONFLICT", self.wait, tickets[0].lease_id)
        self.assert_unpublished(run, run["base_sha"])

    def test_prior_ancestor_query_error_propagates_without_publication(self):
        run, (ticket,) = self.partial_batch("next")
        prior = run["partial_landed"]["landed_oid"]
        git = _git.git

        def missing_object(repo, *args, **kwargs):
            if args == ("merge-base", "--is-ancestor", prior, prior):
                return git(repo, "merge-base", "--is-ancestor", "0" * len(prior), prior, **kwargs)
            return git(repo, *args, **kwargs)

        with patch.object(_git, "git", side_effect=missing_object):
            self.check_error("GIT_FAILED", self.wait, ticket.lease_id)
        self.assert_unpublished(run, prior)


class GroupFunnelAndBisectionExam(LeaseKernelBase):
    def python_absorption(self, *, grouped, valid):
        path = "src/function.py"
        base = "def f(left,\n    # separate hunks\n    right):\n    pass\n"
        (self.child / path).write_text(base)
        (self.child / "src/untouched.py").write_text("def broken\n")
        commit_paths(self.child, "Python inputs", "src")
        change = dict(spec("rename", path), edits=[dict(op="edit", path=path, old="left", new="shared")])
        slices = [spec("prefix"), change, spec("tail")] if grouped else [change]
        tickets = self.submit("python", *slices).tickets
        jobs = [self.job(ticket.lease_id) for ticket in tickets]
        self.assertTrue(all(job["ok"] for job in jobs), jobs)
        target = base.replace("right", "other" if valid else "shared")
        (self.child / path).write_text(target)
        commit_paths(self.child, "Concurrent argument rename", path)
        tip = _git.head(self.child)
        index = 1 if grouped else 0
        ticket = tickets[index]
        receipt = self.wait(ticket.lease_id)
        if valid:
            self.assertEqual(receipt["state"], "ABSORBED")
            self.assertEqual((self.child / path).read_text(), target.replace("left", "shared"))
            if grouped:
                self.assertEqual(receipt["group_lease_ids"], [t.lease_id for t in tickets])
            return
        self.assertEqual((receipt["state"], receipt["reason"]), ("ESCALATED", "BATCH_CONFLICT"))
        self.assertEqual((self.child / path).read_text(), target)
        self.assertEqual(_git.ref_oid(self.repo, _git.imported_ref(ticket.run_id, "rename")), jobs[index]["pinned_oid"])
        run = self.repo_state.run(ticket.run_id)
        self.assertNotIn("join_verify", run["slices"]["rename"]["rounds"][-1])
        if grouped:
            self.assertEqual(self.wait(tickets[0].lease_id)["state"], "ABSORBED")
            self.assertEqual(run["partial_landed"]["slice_heads"], {"prefix": _git.head(self.child)})
            self.assertEqual(run["slices"]["tail"]["lease"]["state"], "SUBMITTED")
            self.assertFalse((self.child / "src/tail.txt").exists())
        else:
            self.assertEqual(_git.head(self.child), tip)
            self.assertIsNone(run["pending_landing"])

    def test_single_absorption_rejects_invalid_python_merge(self):
        self.python_absorption(grouped=False, valid=False)

    def test_single_absorption_accepts_valid_python_merge(self):
        self.python_absorption(grouped=False, valid=True)

    def test_group_absorption_stops_before_invalid_python_merge(self):
        self.python_absorption(grouped=True, valid=False)

    def test_group_absorption_accepts_valid_python_merge(self):
        self.python_absorption(grouped=True, valid=True)

    def test_fresh_four_slice_group_verifies_terminal_once_within_linear_budget(self):
        slices = [dict(spec(sid), verify_cmd=f"test -f src/{sid}.txt")
                  for sid in ("one", "two", "three", "four")]
        tickets = self.submit("quad", *slices).tickets
        calls = []
        orig_verify_many = _verify.verify_many

        def spy_verify_many(repo, oid, commands, **kwargs):
            calls.append((oid, list(commands)))
            return orig_verify_many(repo, oid, commands, **kwargs)

        with self.verifier(return_value=0) as exec_spy:
            for ticket in tickets:
                self.job(ticket.lease_id)
            self.assertEqual(exec_spy.call_count, 4)
            with patch.object(_verify, "verify_many", side_effect=spy_verify_many):
                first = self.wait(tickets[0].lease_id)
                self.assertEqual(first["state"], "ABSORBED")
                self.assertEqual(first["group_lease_ids"], [t.lease_id for t in tickets])
                self.assertEqual(first["group_landed_oid"], _git.head(self.child))
                for ticket in tickets[1:]:
                    follow = self.wait(ticket.lease_id)
                    self.assertEqual(follow["state"], "ABSORBED")
                    self.assertEqual(follow["group_lease_ids"], first["group_lease_ids"])
                    self.assertEqual(follow["group_landed_oid"], first["group_landed_oid"])
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0], first["group_landed_oid"])
            self.assertEqual(calls[0][1], sorted(s["verify_cmd"] for s in slices))
            self.assertLessEqual(exec_spy.call_count, 8)

    def test_later_slice_breaking_prior_absorbed_obligation_is_caught_at_terminal(self):
        tickets = self.submit(
            "regression-batch",
            {**spec("p0"), "verify_cmd": "test ! -f src/forbidden.txt"},
            {**spec("s1"), "verify_cmd": "test -f src/s1.txt"},
            {
                **spec("s2", "src/forbidden.txt"),
                "verify_cmd": "test -f src/forbidden.txt",
                "edits": [{"op": "create", "path": "src/forbidden.txt", "new": "forbidden\n"}],
            },
        ).tickets
        p0, s1, s2 = tickets
        self.job(p0.lease_id)
        self.assertEqual(self.wait(p0.lease_id)["state"], "ABSORBED")
        self.job(s1.lease_id)
        self.job(s2.lease_id)
        first = self.wait(s1.lease_id)
        self.assertEqual(first["state"], "ABSORBED")
        second = self.wait(s2.lease_id)
        self.assertEqual(second["state"], "ESCALATED")
        self.assertEqual(second["failure_attribution"]["failure_class"], "regression_obligation")
        self.assertEqual(second["failure_attribution"]["failed_cmd"], "test ! -f src/forbidden.txt")
        self.assertEqual(second["failure_attribution"]["contributing_slices"], ["p0", "s2"])
        self.assertTrue((self.child / "src/s1.txt").exists())
        self.assertFalse((self.child / "src/forbidden.txt").exists())

    def test_regression_uses_owners_of_the_reported_group_failure_when_probe_differs(self):
        cmd_a = "test ! -f src/add.txt || test ! -f src/breaker.txt"
        cmd_b = "test ! -f src/breaker.txt"
        a, b, add, breaker = self.submit(
            "two-obligations", dict(spec("a"), verify_cmd=cmd_a), dict(spec("b"), verify_cmd=cmd_b),
            dict(spec("add"), verify_cmd="test -f src/add.txt"),
            dict(spec("breaker"), verify_cmd="test -f src/breaker.txt"),
        ).tickets
        for ticket in (a, b):
            self.job(ticket.lease_id)
        for ticket in (a, b):
            self.assertEqual(self.wait(ticket.lease_id)["state"], "ABSORBED")
        for ticket in (add, breaker):
            self.job(ticket.lease_id)
        failures = {}
        verify_many = _verify.verify_many

        def capture(repo, oid, commands, **kwargs):
            results = verify_many(repo, oid, commands, **kwargs)
            failed = tuple(cmd for cmd in commands if not results[cmd].ok)
            if failed:
                failures[failed] = oid
            return results

        with patch.object(_verify, "verify_many", side_effect=capture):
            receipt = self.wait(breaker.lease_id)
        self.assertIn((cmd_b,), failures)
        self.assertEqual(receipt["state"], "ESCALATED")
        self.assertEqual(receipt["join_verify"]["command"], cmd_a)
        self.assertEqual(receipt["failure_attribution"], {
            "failure_class": "regression_obligation", "tree_oid": failures[cmd_a, cmd_b],
            "failed_cmd": cmd_a, "contributing_slices": ["a", "breaker"],
        })
        self.assertNotEqual(failures[cmd_b,], failures[cmd_a, cmd_b])
        self.assertEqual(self.wait(add.lease_id)["state"], "ABSORBED")

    def test_probe_only_regression_does_not_mask_candidate_interaction(self):
        obligation = "test ! -f src/b.txt || test -f src/a.txt"
        own = "test ! -f src/p.txt"
        prior, a, b = self.submit(
            "probe-only", dict(spec("p"), verify_cmd=obligation),
            dict(spec("a"), verify_cmd="test -f src/a.txt"), dict(spec("b"), verify_cmd=own),
        ).tickets
        self.job(prior.lease_id)
        self.assertEqual(self.wait(prior.lease_id)["state"], "ABSORBED")
        self.job(a.lease_id)
        self.job(b.lease_id)
        receipt = self.wait(b.lease_id)
        self.assertEqual(receipt["state"], "ESCALATED")
        self.assertEqual(receipt["join_verify"]["command"], own)
        attribution = receipt["failure_attribution"]
        self.assertEqual(attribution["failure_class"], "interaction_failure")
        self.assertEqual(attribution["failed_cmd"], own)
        self.assertEqual(attribution["contributing_slices"], ["b"])
        self.assertEqual(self.wait(a.lease_id)["state"], "ABSORBED")

    def test_single_ticket_partial_landing_does_not_prove_earlier_commands_at_tip(self):
        obligation = "test ! -f src/b.txt"
        a, b, c = self.submit(
            "single-history", dict(spec("a"), verify_cmd=obligation),
            dict(spec("b"), verify_cmd="test -f src/b.txt"),
            dict(spec("c"), verify_cmd="test -f src/c.txt"),
        ).tickets
        self.job(a.lease_id)
        self.assertEqual(self.wait(a.lease_id)["state"], "ABSORBED")
        self.job(b.lease_id)
        # Reproduce a single-ticket publisher which runs only B's command at B's tip.
        state = self.repo_state
        with state.policy_lock(), state.run_lock(a.run_id):
            run = state.run(a.run_id)
            earlier = run["partial_landed"]
            run["partial_landed"] = None
            state.save_run(run)
        self.assertEqual(self.wait(b.lease_id)["state"], "ABSORBED")
        with state.policy_lock(), state.run_lock(a.run_id):
            run = state.run(a.run_id)
            partial = run["partial_landed"]
            partial["slice_heads"].update(earlier["slice_heads"])
            partial["commit_map"][:0] = earlier["commit_map"]
            state.save_run(run)
        self.job(c.lease_id)
        tip = _git.head(self.child)
        self.check_error("BASELINE_VERIFY_FAILED", self.wait, c.lease_id)
        self.assertEqual(_git.head(self.child), tip)
        item = state.run(c.run_id)["slices"]["c"]
        self.assertEqual(item["lease"]["state"], "SUBMITTED")
        self.assertNotIn("failure_attribution", item["rounds"][-1])
        self.assertNotIn("join_verify", item["rounds"][-1])

    def test_cumulative_pass_at_exact_tip_proves_nondeterministic_prior_command(self):
        cmd = "test -f src/a.txt"
        a, b, c = self.submit(
            "confirmed-history", dict(spec("a"), verify_cmd=cmd),
            dict(spec("b"), verify_cmd="test -f src/b.txt"),
            dict(spec("c"), verify_cmd="test -f src/c.txt"),
        ).tickets
        for ticket in (a, b):
            self.job(ticket.lease_id)
            self.assertEqual(self.wait(ticket.lease_id)["state"], "ABSORBED")
        self.job(c.lease_id)
        tip = _git.head(self.child)
        with self.verifier(return_value=1):
            receipt = self.wait(c.lease_id)
        self.assertEqual(receipt["failure_attribution"], {
            "failure_class": "nondeterministic_command", "tree_oid": tip,
            "failed_cmd": cmd, "contributing_slices": ["c"],
        })

    def test_other_run_breaking_baseline_obligation_leaves_innocent_candidate_submitted(self):
        self.assert_baseline_recovery()

    def test_mixed_join_failure_keeps_original_ticket_until_baseline_repaired(self):
        verify_many = _verify.verify_many
        own = "test -f src/innocent.txt"
        injected = []

        def incomplete_join(repo, oid, commands):
            results = verify_many(repo, oid, commands)
            if own in commands and "test ! -f src/other.txt" in commands and not injected:
                self.assertTrue(results[own].ok)
                self.assertEqual(results["test ! -f src/other.txt"].reason, "VERIFY_NONZERO_EXIT")
                results[own] = VerifyResult(False, 0, own, "missing evidence", "VERIFY_POSTCHECK_FAILED", False)
                injected.append(oid)
            return results

        with patch.object(_verify, "verify_many", side_effect=incomplete_join):
            self.assert_baseline_recovery()
        self.assertEqual(len(injected), 1)

    def _assert_prior_postcheck_baseline_recovery(self, fail_limit):
        run_check = _verify._run_check
        log_facts = _verify._log_facts
        active_cmd = threading.local()
        injected = []

        def track_command(checkout, command, *args, **kwargs):
            active_cmd.value = command
            try:
                return run_check(checkout, command, *args, **kwargs)
            finally:
                active_cmd.value = None

        def broken_evidence(log, checkout):
            if (getattr(active_cmd, "value", None) == "test ! -f src/other.txt"
                    and (checkout / "src/other.txt").exists()
                    and len(injected) < fail_limit):
                injected.append(checkout.name)
                raise OSError("log evidence unavailable")
            return log_facts(log, checkout)

        with patch.object(_verify, "_run_check", side_effect=track_command), \
                patch.object(_verify, "_log_facts", side_effect=broken_evidence):
            self.assert_baseline_recovery()
        self.assertEqual(len(injected), fail_limit)

    def test_prior_postcheck_failure_with_nonzero_exit_still_checks_baseline_and_resumes(self):
        self._assert_prior_postcheck_baseline_recovery(1)

    def test_persistent_prior_postcheck_failure_with_nonzero_exit_still_checks_baseline_and_resumes(self):
        self._assert_prior_postcheck_baseline_recovery(2)

    def test_two_slice_group_first_prefix_setup_failure_still_checks_baseline_and_resumes(self):
        prior, first, second = self.submit(
            "two-slice-baseline",
            dict(spec("prior"), verify_cmd="test ! -f src/other.txt"),
            dict(spec("first"), verify_cmd="test -f src/first.txt"),
            dict(spec("second"), verify_cmd="test -f src/second.txt"),
        ).tickets
        self.job(prior.lease_id)
        self.assertEqual(self.wait(prior.lease_id)["state"], "ABSORBED")
        self.assertTrue(self.job(first.lease_id)["ok"])
        self.assertTrue(self.job(second.lease_id)["ok"])
        other, = self.submit("advance-two", dict(spec("other"), verify_cmd="test -f src/other.txt")).tickets
        self.job(other.lease_id)
        self.assertEqual(self.wait(other.lease_id)["state"], "ABSORBED")
        tip = _git.head(self.child)
        checkout = _verify._checkout
        injected = []

        def fail_first_prefix_checkout(repo, oid, target):
            names = set(_git.output(repo, "ls-tree", "-r", "--name-only", oid, "src").decode().splitlines())
            if "src/first.txt" in names and "src/other.txt" in names and "src/second.txt" not in names and not injected:
                injected.append(oid)
                raise OSError("transient first-prefix checkout failure")
            return checkout(repo, oid, target)

        with patch.object(_verify, "_checkout", side_effect=fail_first_prefix_checkout), \
                patch.object(_git, "advance", side_effect=AssertionError("baseline is failing")):
            self.check_error("BASELINE_VERIFY_FAILED", self.wait, first.lease_id)
        self.assertEqual(len(injected), 1)
        self.assertEqual(_git.head(self.child), tip)
        self.assertFalse((self.child / "src/first.txt").exists())
        self.assertFalse((self.child / "src/second.txt").exists())
        run = self.repo_state.run(first.run_id)
        for sid in ("first", "second"):
            item = run["slices"][sid]
            self.assertEqual(item["lease"]["state"], "SUBMITTED")
            self.assertFalse(item.get("reported"))
            self.assertNotIn("failure_attribution", item["rounds"][-1])
            self.assertNotIn("join_verify", item["rounds"][-1])
        open_states = {(lease.lease_id, lease.state) for lease in self.engine.open_leases(self.repo, "delivery")}
        self.assertEqual(open_states, {(first.lease_id, "SUBMITTED"), (second.lease_id, "SUBMITTED")})
        (self.child / "src/other.txt").unlink()
        commit_paths(self.child, "Restore prior obligation", "src/other.txt")
        self.assertEqual(self.wait(first.lease_id)["state"], "ABSORBED")
        self.assertEqual(self.wait(second.lease_id)["state"], "ABSORBED")
        self.assertTrue((self.child / "src/first.txt").exists())
        self.assertTrue((self.child / "src/second.txt").exists())

    def assert_baseline_recovery(self):
        prior, innocent = self.submit(
            "original", dict(spec("prior"), verify_cmd="test ! -f src/other.txt"),
            dict(spec("innocent"), verify_cmd="test -f src/innocent.txt"),
        ).tickets
        self.job(prior.lease_id)
        self.assertEqual(self.wait(prior.lease_id)["state"], "ABSORBED")
        self.job(innocent.lease_id)
        other, = self.submit("advance", dict(spec("other"), verify_cmd="test -f src/other.txt")).tickets
        self.job(other.lease_id)
        self.assertEqual(self.wait(other.lease_id)["state"], "ABSORBED")
        tip = _git.head(self.child)
        with patch.object(_git, "advance", side_effect=AssertionError("baseline is failing")):
            self.check_error("BASELINE_VERIFY_FAILED", self.wait, innocent.lease_id)
        self.assertEqual(_git.head(self.child), tip)
        self.assertFalse((self.child / "src/innocent.txt").exists())
        item = self.repo_state.run(innocent.run_id)["slices"]["innocent"]
        self.assertEqual(item["lease"]["state"], "SUBMITTED")
        self.assertFalse(item.get("reported"))
        self.assertNotIn("failure_attribution", item["rounds"][-1])
        self.assertNotIn("join_verify", item["rounds"][-1])
        open_lease, = self.engine.open_leases(self.repo, "delivery")
        self.assertEqual((open_lease.lease_id, open_lease.state), (innocent.lease_id, "SUBMITTED"))
        (self.child / "src/other.txt").unlink()
        commit_paths(self.child, "Restore prior obligation", "src/other.txt")
        self.assertEqual(self.wait(innocent.lease_id)["state"], "ABSORBED")

    def test_local_candidate_and_nondeterministic_failure_attributions(self):
        bad, = self.submit("local-fail", {**spec("one"), "verify_cmd": "false"}).tickets
        bad_job = self.job(bad.lease_id)
        local_receipt = self.wait(bad.lease_id)
        self.assertEqual(local_receipt["state"], "ESCALATED")
        self.assertEqual(local_receipt["failure_attribution"], {
            "failure_class": "local_candidate_failure",
            "tree_oid": bad_job["pinned_oid"],
            "failed_cmd": "false",
            "contributing_slices": ["one"],
        })

        flaky, = self.submit("flaky", spec("two")).tickets
        job = self.job(flaky.lease_id)
        with self.verifier(return_value=1):
            flaky_receipt = self.wait(flaky.lease_id)
        self.assertEqual(flaky_receipt["state"], "ESCALATED")
        self.assertEqual(flaky_receipt["failure_attribution"], {
            "failure_class": "nondeterministic_command",
            "tree_oid": job["pinned_oid"],
            "failed_cmd": flaky_receipt["local_verify"]["command"],
            "contributing_slices": ["two"],
        })

    def test_multi_candidate_interaction_bisects_and_publishes_healthy_prefix(self):
        cmd_one = "test -f src/one.txt && test ! -f src/two.txt"
        cmd_two = "test -f src/two.txt"
        cmd_three = "test -f src/three.txt"
        t1, t2, t3 = self.submit(
            "interact",
            {**spec("one"), "verify_cmd": cmd_one},
            {**spec("two"), "verify_cmd": cmd_two},
            {**spec("three"), "verify_cmd": cmd_three},
        ).tickets
        for ticket in (t1, t2, t3):
            self.job(ticket.lease_id)
        first = self.wait(t1.lease_id)
        self.assertEqual(first["state"], "ABSORBED")
        self.assertTrue((self.child / "src/one.txt").exists())
        self.assertFalse((self.child / "src/two.txt").exists())
        self.assertFalse((self.child / "src/three.txt").exists())
        second = self.wait(t2.lease_id)
        self.assertEqual(second["state"], "ESCALATED")
        self.assertEqual(second["failure_attribution"]["failure_class"], "multi_candidate_interaction")
        self.assertEqual(second["failure_attribution"]["failed_cmd"], cmd_one)
        self.assertEqual(second["failure_attribution"]["contributing_slices"], ["one", "two"])
        third = self.wait(t3.lease_id)
        self.assertEqual(third["state"], "ABSORBED")
        self.assertTrue((self.child / "src/three.txt").exists())

    def test_prefix_regression_with_prior_probe_failure_reports_prefix_owner(self):
        prior_cmd = "test ! -f src/two.txt || test -f src/one.txt"
        prefix_cmd = "test -f src/one.txt && test ! -f src/two.txt"
        prior, one, two = self.submit(
            "prefix-regression",
            dict(spec("prior"), verify_cmd=prior_cmd),
            dict(spec("one"), verify_cmd=prefix_cmd),
            dict(spec("two"), verify_cmd="test -f src/two.txt"),
        ).tickets
        self.job(prior.lease_id)
        self.assertEqual(self.wait(prior.lease_id)["state"], "ABSORBED")
        for ticket in (one, two):
            self.assertTrue(self.job(ticket.lease_id)["ok"])
        failed = self.wait(two.lease_id)
        self.assertEqual(failed["state"], "ESCALATED")
        self.assertEqual(failed["join_verify"]["command"], prefix_cmd)
        self.assertFalse(failed["join_verify"]["ok"])
        attribution = failed["failure_attribution"]
        self.assertEqual(attribution["failure_class"], "regression_obligation")
        self.assertEqual(attribution["failed_cmd"], prefix_cmd)
        self.assertEqual(attribution["contributing_slices"], ["one", "two"])
        self.assertEqual(self.wait(one.lease_id)["state"], "ABSORBED")
        self.assertTrue((self.child / "src/one.txt").exists())
        self.assertFalse((self.child / "src/two.txt").exists())

    def test_crossed_group_and_probe_failures_preserve_both_results(self):
        prior_cmd = "test ! -f src/two.txt || test -f src/one.txt"
        own_cmd = "test ! -f src/one.txt"
        prior, one, two = self.submit(
            "crossed-failures",
            {**spec("prior"), "verify_cmd": prior_cmd},
            {**spec("one"), "verify_cmd": "test -f src/one.txt"},
            {**spec("two"), "verify_cmd": own_cmd},
        ).tickets
        self.assertTrue(self.job(prior.lease_id)["ok"])
        self.assertEqual(self.wait(prior.lease_id)["state"], "ABSORBED")
        for ticket in (one, two):
            self.assertTrue(self.job(ticket.lease_id)["ok"])
        failed = self.wait(two.lease_id)
        self.assertEqual(failed["state"], "ESCALATED")
        self.assertTrue((self.child / "src/one.txt").exists())
        self.assertFalse((self.child / "src/two.txt").exists())
        self.assertEqual(self.wait(one.lease_id)["state"], "ABSORBED")
        attribution = failed["failure_attribution"]
        self.assertEqual(attribution["failure_class"], "inconclusive_attribution")
        self.assertEqual(attribution["contributing_slices"], ["prior", "one", "two"])
        self.assertEqual(attribution["failed_cmd"], own_cmd)
        self.assertEqual(failed["join_verify"]["command"], own_cmd)
        self.assertFalse(failed["join_verify"]["ok"])
        probe = attribution["probe_failure"]
        self.assertEqual(set(probe), {"tree_oid", "failed_cmd", "verify"})
        self.assertNotEqual(probe["tree_oid"], attribution["tree_oid"])
        self.assertEqual(probe["failed_cmd"], prior_cmd)
        self.assertEqual(probe["verify"]["command"], prior_cmd)
        self.assertFalse(probe["verify"]["ok"])
        self.assertEqual(set(probe["verify"]), set(failed["join_verify"]))
        self.assertEqual(self.wait(two.lease_id), failed)

    def test_interaction_failure_against_advanced_tip_preserves_healthy_prefix(self):
        cmd_two = "grep -q base base.txt && test -f src/two.txt"
        t1, t2 = self.submit(
            "tip-interact",
            {**spec("one"), "verify_cmd": "test -f src/one.txt"},
            {**spec("two"), "verify_cmd": cmd_two},
        ).tickets
        self.job(t1.lease_id)
        self.job(t2.lease_id)
        (self.child / "base.txt").write_text("changed\n")
        commit_paths(self.child, "Advance target tip", "base.txt")
        first = self.wait(t1.lease_id)
        self.assertEqual(first["state"], "ABSORBED")
        second = self.wait(t2.lease_id)
        self.assertEqual(second["state"], "ESCALATED")
        self.assertEqual(second["failure_attribution"]["failure_class"], "interaction_failure")
        self.assertEqual(second["failure_attribution"]["failed_cmd"], cmd_two)
        self.assertEqual(second["failure_attribution"]["contributing_slices"], ["two"])
