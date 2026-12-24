"""Detached host launch, lease routing and raw CLI decoding at the OCC boundary."""

from contextlib import redirect_stderr
from dataclasses import asdict, replace
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock, create_autospec, patch

from assembly import bbx_job_host
from contracts.cli.cli_contract import MCP_CALL_TIMEOUT_SEC
from contracts.ports.runner_contract import PoolLiveSnapshot, StopConfirmation
from contracts.ports.worktree_contract import (
    DEFAULT_WAIT_TIMEOUT_SEC, VERIFY_TIMEOUT_SEC, LeaseTicket, SubmitResult, TicketBinding, WorktreeOccPort,
)
from tests._support.runtime import RuntimeTestBase
from tests._support.fixtures import ledger_rows
from vocab import BbxError


class JobHostTests(RuntimeTestBase):
    def setUp(self):
        super().setUp()
        self.occ = create_autospec(WorktreeOccPort, instance=True)
        self.rt = replace(self.runtime, occ=self.occ)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.common = (str(self.repo), "--branch=feat/jobs")
        self.submit = ("submit", *self.common, "--request-id=req")
        self.tickets = tuple(
            LeaseTicket(key, "req", "feat/jobs", "inst", "run", sid, generation, "ACTIVE", sid,
                        TicketBinding("req", key, generation, "inst", "run", sid, sid))
            for key, generation, sid in (("l1", 2, "one"), ("l2", 1, "two"))
        )

    def test_fresh_batch_launches_detached_once_and_replay_returns_tickets(self):
        slices = [
            {"slice_id": "one", "scope": {"allowed": ["src/**"], "protected": ["docs/**"]},
             "read_pins": ["contracts/api.py"]},
            {"slice_id": "two", "scope": {"allowed": ["lib/**"]}},
        ]
        args = (*self.submit, "--verify-cmd=true", "--slices", json.dumps(slices), "--protect=README.md")
        self.occ.submit.side_effect = [
            SubmitResult("req", "run", self.tickets, replayed) for replayed in (False, True)
        ]
        with patch.object(bbx_job_host.subprocess, "Popen") as spawn:
            for _ in range(2):
                result = self._local_bbx(self.rt, *args)
                self.assertEqual(result["tickets"], [asdict(t) for t in self.tickets])
                self.assertEqual(spawn.call_count, 2)
            spawn.return_value.wait.assert_not_called()
        sent = self.occ.submit.call_args.kwargs
        self.assertEqual(sent["request_id"], "req")
        self.assertEqual(sent["slices"][0]["scope"]["protected"], ["docs/**", "README.md"])
        self.assertEqual(sent["slices"][0]["read_pins"], ["contracts/api.py"])
        for call, ticket in zip(spawn.call_args_list, self.tickets):
            self.assertEqual(call.args[0], [
                sys.executable, "-B", str(Path(bbx_job_host.__file__).resolve()), "--",
                str(self.repo), ticket.lease_id, str(ticket.generation),
            ])
            self.assertTrue(call.kwargs["start_new_session"])
            self.assertTrue(call.kwargs["close_fds"])
            for stream in ("stdin", "stdout"):
                self.assertEqual(call.kwargs[stream], subprocess.DEVNULL)
            stderr = call.kwargs["stderr"]
            self.assertEqual(Path(stderr.name), self.log_dir / "job-host.stderr.log")
            self.assertTrue(stderr.closed)
            self.assertEqual(call.kwargs["env"]["BBX_CONFIG_DIR"], str(self.cfg_dir))
            self.assertEqual(call.kwargs["env"]["BBX_LOG_DIR"], str(self.log_dir))
        self.assertFalse(hasattr(self.occ, "work"))
        self.occ.wait_any.assert_not_called()

    def test_readonly_diag_log_warns_without_relaunch_or_lost_ticket(self):
        log = self.log_dir / "job-host.stderr.log"
        log.touch()
        log.chmod(0o444)
        ticket = self.tickets[0]
        self.occ.submit.side_effect = [
            SubmitResult("req", "run", (ticket,), replayed) for replayed in (False, True)
        ]
        self.occ.wait_any.return_value = {"ready": True, "state": "ABSORBED"}
        args = (*self.submit, "--verify-cmd=true", "--allow=src/**")
        with patch.object(bbx_job_host.subprocess, "Popen") as spawn:
            first = self._local_bbx(self.rt, *args)
            self.assertTrue(first["ok"])
            self.assertFalse(first["replayed"])
            self.assertEqual(first["tickets"], [asdict(ticket)])
            self.assertEqual(first["job_host_diag_warning"], "JOB_HOST_DIAG_UNAVAILABLE")
            spawn.assert_called_once()
            self.assertEqual(spawn.call_args.kwargs["stderr"], subprocess.DEVNULL)
            event = ledger_rows(self.log_dir)[-1]
            self.assertEqual(event["event_id"], first["preflight_event_id"])
            self.assertTrue(event["is_anomaly"])
            self.assertEqual(event["exit_code"], 0)
            self.assertEqual(event["local_only"]["raw_diag"], first["job_host_diag_warning"])
            replay = self._local_bbx(self.rt, *args)
            self.assertTrue(replay["replayed"])
            self.assertEqual(replay["tickets"], first["tickets"])
            result = self._local_bbx(self.rt, "wait", *self.common, "--lease-ids=l1")
            self.assertEqual(result["state"], "ABSORBED")
            spawn.assert_called_once()

    def test_single_submit_requires_explicit_write_scope_before_registration(self):
        args = (*self.submit, "--verify-cmd=true")
        for flags in ((), ("--allow=[]",)):
            with self.subTest(flags=flags):
                error = self._local_bbx(self.rt, *args, *flags, expected_code=2)
                self.assertEqual(error["code"], "INVALID_ARGUMENTS")
                self.assertIn("--allow", error["error"])
        self.occ.submit.assert_not_called()
        self.occ.submit.return_value = SubmitResult("req", "run", self.tickets[:1], True)
        self._local_bbx(self.rt, *args, "--allow=**")
        self.assertEqual(self.occ.submit.call_args.kwargs["slices"][0]["scope"]["allowed"], ["**"])

    def test_launch_failure_retains_wal_tickets_without_abort(self):
        self.occ.submit.return_value = SubmitResult("req", "run", self.tickets[:1], False)
        with patch.object(bbx_job_host.subprocess, "Popen", side_effect=OSError("spawn failed")) as spawn:
            error = self._local_bbx(self.rt, *self.submit, "--verify-cmd=true", "--allow=src/**",
                                    "--read-pins=a,b", "--max-attempts=2", expected_code=1)
        spawn.assert_called_once()
        self.assertEqual(error["code"], "JOB_HOST_START_FAILED")
        self.assertEqual(error["tickets"], [asdict(self.tickets[0])])
        self.occ.abort_lease.assert_not_called()
        sent = self.occ.submit.call_args.kwargs
        self.assertEqual(sent["slices"][0]["read_pins"], ["a", "b"])
        self.assertEqual(sent["max_attempts"], 2)

    def test_ambiguous_launch_authority_rejects_the_entire_batch(self):
        with patch.object(bbx_job_host.subprocess, "Popen") as spawn:
            for replayed, tickets in ((None, self.tickets), (False, self.tickets * 2),
                                      (False, (*self.tickets, {"lease_id": "bad"}))):
                with self.subTest(tickets=tickets), self.assertRaises(BbxError):
                    receipt = SubmitResult("req", "run", tickets, replayed)
                    bbx_job_host.launch_jobs(self.rt, self.repo, receipt)
            spawn.assert_not_called()

    def test_host_claims_one_generation_and_never_publishes(self):
        occ = Mock()
        with patch.object(bbx_job_host, "build_runtime", return_value=replace(self.rt, occ=occ)):
            self.assertEqual(bbx_job_host.main([str(self.repo), "l1", "2"]), 0)
            occ.run_job.assert_called_once_with(self.repo, lease_id="l1", generation=2)
        occ.wait_any.assert_not_called()
        occ.land_batch.assert_not_called()

    def test_only_worker_audit_denials_are_bound_to_the_lease(self):
        failure = {"phase": "audit", "code": "GIT_FENCE_DENY", "error": "private path"}
        result = dict(ok=False, dispatch_kind="worker", lease_id="l1", reason=failure["code"],
                      turn={"ok": True, "session_id": "session"}, failure=failure)
        with patch.object(bbx_job_host, "build_runtime", return_value=self.rt):
            for changes in ({"dispatch_kind": "reverify"}, {"turn": {"ok": False}}, {"lease_id": None},
                            {"lease_id": "other"}, {"failure": {**failure, "phase": "merge"}}, {}):
                self.occ.run_job.return_value = {**result, **changes}
                self.assertEqual(bbx_job_host.main([str(self.repo), "l1", "2"]), 0)
        self.occ.merge_branch.side_effect = BbxError("merge", "GIT_FENCE_DENY", "private path")
        self._local_bbx(self.rt, "merge-branch", str(self.repo), "feat/jobs--child", "a" * 40, expected_code=1)
        self.occ.merge_branch.assert_called_once()
        event, = ledger_rows(self.log_dir)
        self.assertEqual((event["action"], event["anomaly_type"]), ("verify_failed", "GIT_FENCE_DENY"))
        self.assertEqual(event["correlation_id"], "l1")
        self.assertEqual(event["metrics"], {"lease_id": "l1", "session_id": "session"})
        self.assertNotIn("private path", json.dumps(event))
        self.occ.status.return_value = {"run": {"branch_contract": {}}}
        self.occ.run_slice.return_value = {**result, "lease_id": "manual"}
        self._local_bbx(self.rt, "run", str(self.repo), "run", "one", expected_code=1)
        self.assertEqual(ledger_rows(self.log_dir)[-1]["correlation_id"], "manual")

    def test_claim_failures_append_only_code_and_lease_to_host_log(self):
        self.occ.run_job.side_effect = [
            BbxError("job", "STALE_GENERATION", str(self.repo), exit_code=3, details={"secret": "token"}),
            RuntimeError("private worker input"),
        ]
        exits = []

        def run_host(command, *, stderr, **kwargs):
            with redirect_stderr(stderr):
                exits.append(bbx_job_host.main(command[3:]))

        with (patch.object(bbx_job_host, "build_runtime", return_value=self.rt),
              patch.object(bbx_job_host.subprocess, "Popen", side_effect=run_host)):
            bbx_job_host.launch_jobs(self.rt, self.repo, SubmitResult("req", "run", self.tickets, False))
        self.assertEqual(exits, [3, 1])
        log = self.log_dir / "job-host.stderr.log"
        self.assertEqual(log.stat().st_mode & 0o077, 0)
        self.assertEqual([json.loads(line) for line in log.read_text().splitlines()], [
            {"code": "STALE_GENERATION", "lease_id": "l1"},
            {"code": "INTERNAL_ERROR", "lease_id": "l2"},
        ])

    def test_startup_error_redacts_malformed_diagnostic_fields(self):
        failure = BbxError("job", "BAD\nprivate", exit_code=0)
        with (patch.object(bbx_job_host, "build_runtime", side_effect=failure),
              redirect_stderr(StringIO()) as stderr):
            self.assertEqual(bbx_job_host.main([str(self.repo), "/private/path", "1"]), 1)
        self.assertEqual(json.loads(stderr.getvalue()), {"code": "INTERNAL_ERROR", "lease_id": "REDACTED"})

    def test_wait_is_bounded_and_abort_requires_bound_pool_evidence(self):
        self.occ.wait_any.return_value = {"ready": False}
        self._local_bbx(self.rt, "wait", *self.common)
        self.occ.wait_any.assert_called_once_with(
            self.repo, branch="feat/jobs", lease_ids=(), timeout_sec=DEFAULT_WAIT_TIMEOUT_SEC,
        )
        self._local_bbx(self.rt, "wait", *self.common, "--lease-ids=l1,l2", "--timeout-sec=0")
        self.occ.wait_any.assert_called_with(self.repo, branch="feat/jobs", lease_ids=("l1", "l2"), timeout_sec=0)
        for bad in ("-1", "NaN", "inf", str(MCP_CALL_TIMEOUT_SEC - VERIFY_TIMEOUT_SEC), "no"):
            self._local_bbx(self.rt, "wait", *self.common, "--timeout-sec=" + bad, expected_code=2)
        self.assertEqual(self.occ.wait_any.call_count, 2)
        self.occ.abort_lease.return_value = {"ok": False, "state": "UNKNOWN"}
        result = self._local_bbx(self.rt, "abort", *self.common, "--lease-id=l1", "--reason=stop", expected_code=1)
        self.assertEqual(result["state"], "UNKNOWN")
        args = self.occ.abort_lease.call_args.kwargs
        self.assertEqual((args["branch"], args["lease_id"], args["reason"]), ("feat/jobs", "l1", "stop"))
        confirm = args["confirm_stopped"]
        binding = dict(pool_instance_id="pool", thread_id="thread", turn_id="turn", lease_id="l1",
                       generation=2, request_id="req", attempt_id="a")
        with patch.object(self.rt.runner, "interrupt_turn", return_value=StopConfirmation(False)) as interrupt:
            self.assertFalse(confirm({"lease_id": "l1"}).confirmed)
            interrupt.assert_not_called()
            self.assertFalse(confirm(binding).confirmed)
            interrupt.assert_called_once_with(**binding)
        self.assertEqual([row["action"] for row in ledger_rows(self.log_dir) if row["component"] == "worktree_occ"],
                         ["wait", "wait", "abort"])

    def test_abort_during_execution_resolves_only_the_same_live_generation(self):
        live = {"pool_instance_id": "p", "session_id": "thread", "turn_id": "turn",
                "lease_id": "l1", "generation": 2}
        snapshot = PoolLiveSnapshot(True, live_turns=(live,))
        identity = dict(request_id="req", attempt_id="a", lease_id="l1")
        evidence = StopConfirmation(True, "stopped", "p", "thread", "turn")
        with (patch.object(self.rt.runner, "read_pool_live_status", return_value=snapshot),
              patch.object(self.rt.runner, "interrupt_turn", return_value=evidence) as interrupt):
            self.assertFalse(self.rt.confirm_stopped({**identity, "generation": 1}).confirmed)
            interrupt.assert_not_called()
            self.assertEqual(self.rt.confirm_stopped({**identity, "generation": 2}), evidence)
            interrupt.assert_called_once_with(pool_instance_id="p", thread_id="thread", turn_id="turn",
                                              lease_id="l1", generation=2, request_id="req", attempt_id="a")

    def test_strict_first_decode_for_inline_stdin_and_files(self):
        path = self.repo / "slices.json"
        for raw, code in (('[{"scope":{"allowed":[],"allowed":["**"]}}]', "DUPLICATE_KEY"),
                          ('[{"value":1e999}]', "INVALID_JSON"), ('[{"value":NaN}]', "INVALID_JSON")):
            path.write_text(raw)
            for flags in (("--slices", raw), ("--slices", "-"), ("--slices-file", str(path))):
                with self.subTest(raw=raw, flags=flags), patch("sys.stdin", StringIO(raw)):
                    result = self._local_bbx(self.rt, *self.submit, *flags, expected_code=2)
                    self.assertEqual(result["code"], code)
        self.occ.submit.assert_not_called()
        self.assertEqual([row["action"] for row in ledger_rows(self.log_dir)], ["cli_rejected"] * 9)
