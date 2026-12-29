"""Detached host launch, lease routing and raw CLI decoding at the OCC boundary."""

from contextlib import chdir, redirect_stderr, redirect_stdout
from dataclasses import asdict, replace
from io import StringIO
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from threading import Event
from unittest.mock import create_autospec, patch

from assembly import bbx_cli, bbx_job_host, container
from contracts.cli.receipt_contract import compact_submit_result, restore_submit_result
from contracts.cli.cli_contract import CONSULT_INLINE_TEXT_BYTES, MCP_CALL_TIMEOUT_SEC
from contracts.policies.model_policy import resolve_role_turn_policy
from contracts.ports.guard_contract import RpcApprovalDecision
from contracts.ports.runner_contract import PoolLiveSnapshot, StopConfirmation, TurnResult
from contracts.ports.worktree_contract import (
    CONSULT_ARCHIVE_DIR, DEFAULT_WAIT_TIMEOUT_SEC, VERIFY_TIMEOUT_SEC, LeaseTicket, SubmitResult, TicketBinding, WorktreeOccPort,
)
from tests._support.fixtures import init_repo, ledger_rows
from tests._support.lease import LeaseKernelBase, spec
from tests._support.runtime import RuntimeTestBase
from tests.contracts._codex_runner_test_base import LiveRunnerTestBase
from vocab import BbxError


class ExecCancellationTests(LiveRunnerTestBase):
    subprocess_app_server = False

    def test_exec_cancel_after_body_writes_partial(self):
        init_repo(self.repo)
        release = Event()

        def cancel_after_body(request):
            # The fake requests approval only after streaming the draft.
            os.kill(os.getpid(), signal.SIGTERM)
            release.wait(5)
            return RpcApprovalDecision(False)

        runner = self.make_runner(cancel_after_body, self.config)
        runtime = replace(container.build_runtime(config_dir=self.config, log_dir=self.path / "logs"), runner=runner)
        out = self.path / "answer"
        out.write_text("previous")
        args = ["exec", str(self.repo), "--prompt-text", "Hold approval", "--out", str(out)]
        try:
            with redirect_stdout(StringIO()) as stdout:
                code = bbx_cli.main(args, container=runtime)
        finally:
            release.set()
        receipt = json.loads(stdout.getvalue())
        self.assertEqual(code, 130, receipt)
        self.assertEqual(receipt["reason"], "turn_cancelled")
        self.assertTrue(receipt["session_id"])
        self.assertIsNone(receipt["out"])
        self.assertEqual(receipt["partial_out"], str(out) + ".partial")
        self.assertEqual(Path(receipt["partial_out"]).read_text(), "draft")
        self.assertEqual(receipt["partial_output_bytes"], 5)
        self.assertGreaterEqual(receipt["idle_for_sec"], 0)
        self.assertEqual(out.read_text(), "previous")


class CampHandoffTests(LeaseKernelBase):
    def test_invalid_pid_preserves_ticket_for_valid_handoff(self):
        receipt = self.submit("handoff", spec("one"))
        ticket, = receipt.tickets
        before = self.engine.status(self.repo, receipt.run_id)["run"]
        for pid in (True, 0, -1, 2**31, 10**400):
            with self.subTest(pid=pid):
                self.check_error("INVALID_JOB_RECEIPT", self.engine.handoff_camp,
                                 self.repo, receipt, job_pid=pid)
                self.assertEqual(self.engine.status(self.repo, receipt.run_id)["run"], before)
        self.engine.handoff_camp(self.repo, receipt, job_pid=os.getpid())
        self.engine.run_camp(self.repo, receipt)
        self.assertEqual(self.wait(ticket.lease_id)["state"], "ABSORBED")

    def test_historical_out_of_range_pid_projects_unknown(self):
        receipt = self.submit("historical-pid", spec("one"))
        state = self.repo_state
        run = state.run(receipt.run_id)
        run["slices"]["one"]["lease"]["job_pid"] = 2**31
        state.save_run(run)
        lease, = self.engine.open_leases(self.repo, "delivery")
        self.assertEqual(lease.lease_id, receipt.tickets[0].lease_id)
        self.assertEqual((lease.state, lease.detail), ("UNKNOWN", "JOB_HOST_LOST"))
        self.assertEqual(state.run(receipt.run_id), run)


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

    def test_consult_pins_exec_policy_and_archives_each_answer(self):
        self.init_repo(self.repo)
        self.enterContext(chdir(self.repo))
        args = ("consult", str(self.repo), "--prompt-text", "check", "--multi-agent")
        short = "x" * CONSULT_INLINE_TEXT_BYTES
        long = "头" + short + "尾"
        turns = [TurnResult(True, 0, raw_text=text) for text in (short, long)]
        turns.append(TurnResult(False, 124, raw_text="稿", metrics={"idle_for_sec": 4}))
        with patch.object(self.rt.runner, "run_turn", side_effect=turns) as run:
            first = self._local_bbx(self.rt, *args)
            second = self._local_bbx(self.rt, *args)
            partial = self._local_bbx(self.rt, *args, expected_code=124)
        req = run.call_args.args[0]
        policy = resolve_role_turn_policy("exec")
        self.assertEqual((req.sandbox, req.role, req.model, req.effort, req.multi_agent),
                         ("readonly", "exec", policy.model, policy.effort, True))
        self.assertEqual((req.instructions, req.output_schema, req.session_id), (None, None, None))
        self.assertEqual(first["raw_text"], short)
        self.assertFalse(first["raw_text_truncated"])
        self.assertTrue(second["raw_text_truncated"])
        self.assertRegex(second["raw_text"], r"(?s)^头.*elided.*尾$")
        self.assertLessEqual(len(second["raw_text"].encode()), CONSULT_INLINE_TEXT_BYTES)
        self.assertNotEqual(first["out"], second["out"])
        path = Path(second["out"])
        self.assertEqual(path.parent, self.home / ".cache" / CONSULT_ARCHIVE_DIR)
        self.assertRegex(path.name, r"^consult_\d{8}_[0-9a-f]+\.md$")
        self.assertEqual(path.read_text(), long)
        self.assertTrue(partial["partial_out"].endswith(".md.partial"))
        self.assertEqual(Path(partial["partial_out"]).read_text(), "稿")
        self.assertEqual((partial["partial_output_bytes"], partial["idle_for_sec"]), (3, 4))

    def test_bad_prompt_encoding_is_an_audited_input_error(self):
        self.enterContext(chdir(self.repo))
        prompt = self.tmp / "prompt"
        prompt.write_bytes(b"\xff")
        for command in ("exec", "consult"):
            receipt = self._local_bbx(self.rt, command, str(self.repo), "--prompt", str(prompt), expected_code=2)
            self.assertIn("UTF-8", receipt["error"])
            self.assertTrue(receipt["preflight_event_id"])

    def test_diag_fifo_cannot_block_launch(self):
        os.mkfifo(self.log_dir / "job-host.stderr.log")
        with bbx_job_host._open_diag_stderr(self.log_dir) as (stream, warning):
            self.assertEqual((stream, warning), (subprocess.DEVNULL, "JOB_HOST_DIAG_UNAVAILABLE"))

    def test_exec_failure_preserves_final_and_success_retires_partial(self):
        self.init_repo(self.repo)
        out = self.tmp / "result"
        partial = self.tmp / "result.partial"
        out.write_text("previous")
        args = ("exec", str(self.repo), "--prompt-text", "inspect", "--out", str(out))
        metrics = {"partial_output_bytes": 3, "idle_for_sec": 6.5}
        turns = [
            TurnResult(False, 124, session_id="resume", raw_text="稿", reason="turn_timeout", metrics=metrics),
            TurnResult(True, 0, raw_text="final"),
        ]
        with patch.object(self.rt.runner, "run_turn", side_effect=turns):
            failed = self._local_bbx(self.rt, *args, expected_code=124)
            self.assertIsNone(failed["out"])
            self.assertEqual(failed["partial_out"], str(partial))
            self.assertEqual(failed["session_id"], "resume")
            for key, value in metrics.items():
                self.assertEqual(failed[key], value)
            self.assertEqual(partial.read_text(), "稿")
            self.assertEqual(out.read_text(), "previous")
            self.assertEqual(self._local_bbx(self.rt, *args)["out"], str(out))
            self.assertEqual(out.read_text(), "final")
            self.assertFalse(partial.exists())

    def test_nested_references_are_guarded_before_submit_or_update(self):
        denied = str(self.home / ".netrc")
        slices = [{"slice_id": "one", "plan": denied, "spec": {"scope": {"allowed": ["src/**"]}}}]
        for args in (
            (*self.submit, "--verify-cmd=true", "--slices", json.dumps(slices)),
            ("update-spec", str(self.repo), "run", "one", "--patch", json.dumps({"prior_review": denied})),
        ):
            with self.subTest(command=args[0]):
                receipt = self._local_bbx(self.rt, *args, expected_code=2)
                self.assertEqual(receipt["code"], "HOST_PATH_DISALLOWED")
        self.occ.submit.assert_not_called()
        self.occ.update_spec.assert_not_called()

    def test_broken_pipe_redirects_stdout_without_reemitting_error(self):
        with patch.object(sys, "stdout") as stream, patch.object(os, "dup2") as redirect:
            stream.flush.side_effect = BrokenPipeError
            stream.fileno.return_value = 1
            self.assertEqual(bbx_cli.main(["invalid"], container=self.rt), 141)
            stream.write.assert_called_once()
            redirect.assert_called_once()
            self.assertEqual(redirect.call_args.args[1], 1)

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
                spawn.assert_called_once()
            spawn.return_value.wait.assert_not_called()
        sent = self.occ.submit.call_args.kwargs
        self.assertEqual(sent["request_id"], "req")
        self.assertEqual(sent["slices"][0]["scope"]["protected"], ["docs/**", "README.md"])
        self.assertEqual(sent["slices"][0]["read_pins"], ["contracts/api.py"])
        call = spawn.call_args
        receipt = SubmitResult("req", "run", self.tickets, False)
        self.assertEqual(call.args[0][:-1], [
            sys.executable, "-B", str(Path(bbx_job_host.__file__).resolve()), "--", str(self.repo),
        ])
        self.assertEqual(restore_submit_result(json.loads(call.args[0][-1])), receipt)
        self.occ.handoff_camp.assert_called_once_with(self.repo, receipt, job_pid=spawn.return_value.pid)
        spawn.return_value.stdin.write.assert_called_once_with(b"GO\n")
        self.assertEqual(call.kwargs["stdin"], subprocess.PIPE)
        self.assertEqual(call.kwargs["stdout"], subprocess.DEVNULL)
        self.assertTrue(call.kwargs["start_new_session"])
        self.assertTrue(call.kwargs["close_fds"])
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

    def test_pipe_eof_partial_frame_and_timeout_do_not_authorize_work(self):
        for frame in (b"", b"GO", b"NO\n", b"GO\n"):
            read_fd, write_fd = os.pipe()
            with os.fdopen(read_fd, "rb") as reader, patch("sys.stdin", reader):
                with os.fdopen(write_fd, "wb") as writer:
                    writer.write(frame)
                self.assertEqual(bbx_job_host._await_go(), frame == b"GO\n")
        with (patch("sys.stdin") as stdin, patch.object(bbx_job_host.select, "select", return_value=([], [], []))):
            stdin.fileno.return_value = 0
            self.assertFalse(bbx_job_host._await_go())

    def test_host_waits_for_go_before_building_runtime(self):
        receipt = SubmitResult("req", "run", self.tickets, False)
        args = [str(self.repo), json.dumps(compact_submit_result(receipt))]
        with (patch.object(bbx_job_host, "build_runtime", return_value=self.rt) as build,
              patch.object(bbx_job_host, "_await_go", side_effect=[False, True])):
            self.assertEqual(bbx_job_host.main(args), 1)
            build.assert_not_called()
            self.assertEqual(bbx_job_host.main(args), 0)
            self.occ.run_camp.assert_called_once_with(self.repo, receipt)
        self.occ.wait_any.assert_not_called()
        self.occ.land_batch.assert_not_called()

    def test_handoff_failure_closes_pipe_without_go(self):
        receipt = SubmitResult("req", "run", self.tickets, False)
        self.occ.handoff_camp.side_effect = [BbxError("lease", "LEASE_MISMATCH"), None]
        with patch.object(bbx_job_host.subprocess, "Popen") as spawn, self.assertRaises(BbxError):
            bbx_job_host.launch_jobs(self.rt, self.repo, receipt)
        spawn.return_value.stdin.write.assert_not_called()
        spawn.return_value.stdin.__exit__.assert_called_once()
        self.occ.handoff_camp.assert_called_with(self.repo, receipt, failure="JOB_HOST_START_FAILED")

    def test_only_worker_audit_denials_are_bound_to_the_lease(self):
        failure = {"phase": "audit", "code": "GIT_FENCE_DENY", "error": "private path"}
        result = dict(ok=False, dispatch_kind="worker", lease_id="l1", reason=failure["code"],
                      turn={"ok": True, "session_id": "session"}, failure=failure)
        for changes in ({"dispatch_kind": "reverify"}, {"turn": {"ok": False}}, {"lease_id": None},
                        {"failure": {**failure, "phase": "merge"}}, {}):
            container.record_worker_audit(self.rt.ledger, self.repo, {**result, **changes})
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
        log = self.log_dir / "job-host.stderr.log"
        log.write_bytes(b"x" * (1 << 20))
        self.occ.run_camp.side_effect = [
            BbxError("job", "STALE_GENERATION", str(self.repo), exit_code=3),
            RuntimeError("private worker input"), BbxError("job", "BAD\nprivate", exit_code=0),
        ]
        with (bbx_job_host._open_diag_stderr(self.log_dir) as (stream, warning),
              patch.object(bbx_job_host, "build_runtime", return_value=self.rt),
              patch.object(bbx_job_host, "_await_go", return_value=True), redirect_stderr(stream)):
            self.assertIsNone(warning)
            for ticket, code in zip(self.tickets + self.tickets[:1], (3, 1, 1)):
                receipt = SubmitResult("req", "run", (ticket,), False)
                self.assertEqual(bbx_job_host.main([str(self.repo), json.dumps(compact_submit_result(receipt))]), code)
        self.assertEqual(log.with_suffix(".log.1").stat().st_size, 1 << 20)
        self.assertEqual(log.stat().st_mode & 0o077, 0)
        self.assertEqual([json.loads(line) for line in log.read_text().splitlines()], [
            {"code": "STALE_GENERATION", "lease_id": "l1"},
            {"code": "INTERNAL_ERROR", "lease_id": "l2"},
            {"code": "INTERNAL_ERROR", "lease_id": "l1"},
        ])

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
