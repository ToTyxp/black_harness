"""Lease admission, detached host handoff and compare-and-swap publication."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
import os
from types import SimpleNamespace
from unittest.mock import Mock, patch

from assembly import bbx_job_host
from boxes.worktree_occ import WorktreeOccEngine, _state
from contracts.ports.ledger_contract import FactLedgerPort
from tests._support.lease import LeaseKernelBase, spec


class LeaseHostExam(LeaseKernelBase):
    def setUp(self):
        super().setUp()
        self.runtime = SimpleNamespace(config_dir=self.root, log_dir=self.root)

    def test_concurrent_replay_is_atomic_for_the_whole_batch(self):
        with ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(self.submit, "same", spec("one"), spec("two")) for _ in range(2)]
            a, b = [future.result(timeout=5) for future in futures]
        self.assertEqual({a.replayed, b.replayed}, {True, False})
        self.assertEqual(a, replace(b, replayed=a.replayed))
        with patch.object(bbx_job_host.subprocess, "Popen") as spawn:
            for receipt in (a, b):
                bbx_job_host.launch_jobs(self.runtime, self.repo, receipt)
        self.assertEqual(spawn.call_count, 2)
        self.assertEqual([call.args[0][-2:] for call in spawn.call_args_list],
                         [[ticket.lease_id, str(ticket.generation)] for ticket in a.tickets])
        self.assertTrue(self.wait()["timed_out"])
        self.check_error("REQUEST_CONFLICT", self.submit, "same", spec("one"))
        self.check_error("SCOPE_CONFLICT", self.submit, "bad", spec("x", "SRC/**"))
        self.check_error("SCOPE_CONFLICT", self.submit, "bad", spec("a", "lib/é/**"), spec("b", "LIB/é/new"))
        self.assertEqual(len(self.engine.open_leases(self.repo, "delivery")), 2)

    def test_index_failure_warns_without_reissuing_or_relaunching_tickets(self):
        write = _state.write_json

        def fail_index(path, data):
            if path.parent.name == "leases":
                raise PermissionError("private index path")
            write(path, data)

        with patch.object(_state, "write_json", side_effect=fail_index):
            first = self.submit("readonly", spec("one"))
            replay = self.submit("readonly", spec("one"))
        self.assertTrue(first.ok)
        self.assertIs(first.replayed, False)
        self.assertEqual(first.lease_index_warning, "PermissionError")
        self.assertEqual(replay, replace(first, replayed=True))
        [ticket] = first.tickets
        self.assertEqual(ticket.state, "ACTIVE")
        saved = self.repo_state.run(first.run_id)["request"]["receipt"]
        self.assertEqual(saved["tickets"], [asdict(ticket)])
        self.assertNotIn("lease_index_warning", saved)
        self.check_error("SCOPE_CONFLICT", self.submit, "overlap", spec("one"))
        recovered = self.submit("readonly", spec("one"))
        self.assertEqual(recovered, replace(replay, lease_index_warning=None))
        with patch.object(bbx_job_host.subprocess, "Popen") as spawn:
            for receipt in (first, replay, recovered):
                bbx_job_host.launch_jobs(self.runtime, self.repo, receipt)
        spawn.assert_called_once()

    def test_failed_launch_keeps_complete_tickets_and_blocks_unconfirmed_retry(self):
        result = self.submit("lost", spec("one"), spec("two"))
        self.assertEqual(len(self.engine.open_leases(self.repo, "delivery")), 2)
        with patch.object(bbx_job_host.subprocess, "Popen", side_effect=OSError("no host")):
            self.check_error("JOB_HOST_START_FAILED", bbx_job_host.launch_jobs, self.runtime, self.repo, result)
        self.engine = WorktreeOccEngine(self.unexpected_worker)
        self.assertEqual(replace(result, replayed=True), self.submit("lost", spec("one"), spec("two")))
        with patch.object(os, "kill", side_effect=ProcessLookupError):
            self.assertEqual([row.state for row in self.engine.open_leases(self.repo, "delivery")], ["UNKNOWN"] * 2)
            self.assertEqual(self.wait()["state"], "UNKNOWN")
        self.check_error("SCOPE_CONFLICT", self.submit, "retry", spec("one"))

    def test_launch_interrupted_after_registration_never_restarts_batch(self):
        result = self.submit("crash", spec("one"), spec("two"))
        with (patch.object(bbx_job_host.subprocess, "Popen", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            bbx_job_host.launch_jobs(self.runtime, self.repo, result)
        self.engine = WorktreeOccEngine(self.unexpected_worker)
        replay = self.submit("crash", spec("one"), spec("two"))
        self.assertIs(replay.replayed, True)
        with patch.object(bbx_job_host.subprocess, "Popen") as spawn:
            bbx_job_host.launch_jobs(self.runtime, self.repo, replay)
            spawn.assert_not_called()
        self.assertEqual(len(replay.tickets), 2)
        with patch.object(os, "kill", side_effect=ProcessLookupError):
            self.assertEqual([row.state for row in self.engine.open_leases(self.repo, "delivery")], ["UNKNOWN"] * 2)

    def test_dead_submitter_cannot_change_scope_and_only_ticket_generation_can_claim(self):
        ticket, = self.submit("handoff", spec("one", "src/**")).tickets
        key = ticket.lease_id
        for generation in (True, 0, -1, "1", ticket.generation + 1):
            self.check_error("LEASE_MISMATCH", self.job, key, generation)
        with patch.object(os, "kill", side_effect=ProcessLookupError):
            self.assertEqual(self.wait(key)["state"], "UNKNOWN")
            self.check_error("LEASE_REQUIRED", self.engine.update_spec, self.repo, ticket.run_id, "one",
                             patch={"scope": {"allowed": ["other/**"]}})
            lease, = self.engine.open_leases(self.repo, "delivery")
            self.assertEqual((lease.state, lease.write_scope), ("UNKNOWN", ("src/**",)))
            self.check_error("SCOPE_CONFLICT", self.submit, "other", spec("other"))
        self.runtime.occ = self.engine
        self.runtime.ledger = Mock(spec=FactLedgerPort)
        with patch.object(bbx_job_host, "build_runtime", return_value=self.runtime):
            self.assertEqual(bbx_job_host.main([str(self.repo), key, str(ticket.generation)]), 0)
        self.runtime.ledger.append_event.assert_not_called()
        self.check_error("LEASE_MISMATCH", self.job, key)
        self.assertEqual(self.wait(key)["state"], "ABSORBED")
