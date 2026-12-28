"""Lease admission, detached host handoff and compare-and-swap publication."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from assembly import bbx_job_host
from assembly.container import build_runtime
from boxes.codex_runner import _stops
from boxes.codex_runner.daemon import Pool
from boxes.codex_runner.transport import LAUNCH_LOCK, LOCK
from boxes.codex_runner.turn import Turn
from boxes.codex_runner.wire import MESSAGE_LIMIT
from boxes.worktree_occ import WorktreeOccEngine, _state
from contracts.ports.runner_contract import (
    JOB_HOST_GO_TIMEOUT_SEC, AttemptIdentity, BudgetEnvelope, TurnResult, runner_authority_for,
)
from contracts.primitives.atomic_io import file_lock
from contracts.primitives.batch_edits import ContextRead
from tests._support.lease import LeaseKernelBase, crash_before_connect, spec
from tests.contracts._codex_runner_test_base import InProcessAppServer, LiveRunnerTestBase
from vocab import BbxError


class LeaseHostExam(LeaseKernelBase):
    def setUp(self):
        super().setUp()
        self.runtime = SimpleNamespace(config_dir=self.root, log_dir=self.root, occ=self.engine)

    def test_go_timeout_exits_without_dispatch(self):
        with (patch.object(bbx_job_host.sys, "stdin") as stdin,
              patch.object(bbx_job_host.select, "select", return_value=([], [], [])) as wait):
            self.assertFalse(bbx_job_host._await_go())
        wait.assert_called_once_with([stdin.fileno.return_value], [], [], JOB_HOST_GO_TIMEOUT_SEC)

    def test_preconnect_host_exit_requires_all_three_offline_locks_for_refund(self):
        runtime = build_runtime(config_dir=self.root / "cfg", log_dir=self.root / "logs")
        ticket = crash_before_connect(Path(__file__).resolve().parents[2], self.repo, "delivery",
                                       runtime.config_dir, runtime.log_dir)
        key = ticket["lease_id"]
        identity = AttemptIdentity(ticket["request_id"], ticket["attempt_id"], key, ticket["generation"])

        def item():
            return self.repo_state.run(ticket["run_id"])["slices"]["worker"]

        attempt = item()["rounds"][-1]
        self.assertEqual(attempt["runner_authority"], runner_authority_for(runtime.config_dir))
        self.assertEqual(attempt["attempt_states"], {identity.attempt_id: "authorized"})
        self.assertEqual(attempt["owner_pid"], item()["lease"]["job_pid"])
        self.assertEqual(self.wait(key)["state"], "UNKNOWN")
        runtime.config_dir.mkdir(mode=0o700, exist_ok=True)
        for name in (LAUNCH_LOCK, LOCK, "app-hold.lock"):
            with self.subTest(lock=name), file_lock(runtime.config_dir / name):
                self.assertEqual(self.abort(key, runtime.confirm_stopped)["state"], "UNKNOWN")
                self.assertEqual(item()["attempts_used"], 1)
                self.assertFalse(runtime.confirm_stopped(item()["lease"]).confirmed)
        self.assertEqual(self.abort(key, runtime.confirm_stopped)["state"], "ABORTED")
        self.assertTrue(runtime.confirm_stopped(item()["lease"]).proves_unstarted(identity))
        self.assertEqual(item()["attempts_used"], 0)
        self.assertEqual(item()["rounds"][-1]["attempt_states"], {identity.attempt_id: "unused"})

    def test_offline_context_fence_after_host_exit_keeps_parent_charge(self):
        runtime = build_runtime(config_dir=self.root / "cfg", log_dir=self.root / "logs")
        ticket = crash_before_connect(Path(__file__).resolve().parents[2], self.repo, "delivery",
                                      runtime.config_dir, runtime.log_dir, context_path="base.txt")
        key, parent = ticket["lease_id"], ticket["attempt_id"]
        self.assertEqual(self.wait(key)["state"], "UNKNOWN")
        with file_lock(runtime.config_dir / LAUNCH_LOCK):
            self.assertEqual(runtime.occ.abort_lease(self.repo, branch="delivery", lease_id=key,
                             confirm_stopped=runtime.confirm_stopped)["state"], "UNKNOWN")
        result = runtime.occ.abort_lease(self.repo, branch="delivery", lease_id=key,
                                         confirm_stopped=runtime.confirm_stopped)
        self.assertEqual((result["state"], result["pool_instance_id"]), ("ABORTED", "parent-pool"))
        item = self.repo_state.run(ticket["run_id"])["slices"]["worker"]
        self.assertEqual(item["attempts_used"], 1)
        self.assertEqual(item["rounds"][-1]["attempt_states"], {parent: "started"})
        self.assertEqual(item["rounds"][-1]["context_attempt_states"], {parent + ":ctx1": "unused"})

    def test_killed_camp_parks_all_twelve_tickets_in_one_scan(self):
        receipt = self.submit("batch", *(spec(f"s{i}") for i in range(12)))
        # Keep the host alive after GO without dispatching a real model turn.
        script = "import sys, time; assert sys.stdin.readline() == 'GO\\n'; time.sleep(30)"
        with (subprocess.Popen([sys.executable, "-B", "-c", script], stdin=subprocess.PIPE) as child,
              patch.object(bbx_job_host, "subprocess") as module):
            module.Popen.return_value = child
            bbx_job_host.launch_jobs(self.runtime, self.repo, receipt)
            module.Popen.assert_called_once()
            leases = self.engine.open_leases(self.repo, "delivery")
            self.assertEqual(len(leases), 12)
            self.assertEqual({row.job_pid for row in leases}, {child.pid})
            child.kill()
            child.wait(timeout=5)
        self.assertEqual(self.wait(receipt.tickets[0].lease_id)["state"], "UNKNOWN")
        items = self.repo_state.run(receipt.run_id)["slices"]
        self.assertEqual([item["lease"]["state"] for item in items.values()], ["UNKNOWN"] * 12)

    def test_concurrent_replay_is_atomic_for_the_whole_batch(self):
        with ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(self.submit, "same", spec("one"), spec("two")) for _ in range(2)]
            a, b = [future.result(timeout=5) for future in futures]
        self.assertEqual({a.replayed, b.replayed}, {True, False})
        self.assertEqual(a, replace(b, replayed=a.replayed))
        with patch.object(bbx_job_host, "subprocess") as module:
            spawn = module.Popen
            spawn.return_value.pid = os.getpid()
            for receipt in (a, b):
                bbx_job_host.launch_jobs(self.runtime, self.repo, receipt)
        spawn.assert_called_once()
        spawn.return_value.stdin.write.assert_called_once_with(b"GO\n")
        self.assertEqual({row.job_pid for row in self.engine.open_leases(self.repo, "delivery")}, {os.getpid()})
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
        with patch.object(bbx_job_host, "subprocess") as module:
            spawn = module.Popen
            spawn.return_value.pid = os.getpid()
            for receipt in (first, replay, recovered):
                bbx_job_host.launch_jobs(self.runtime, self.repo, receipt)
        spawn.assert_called_once()

    def test_failed_launch_preserves_virtual_tickets(self):
        result = self.submit("lost", spec("one"), spec("two"))
        self.assertEqual(len(self.engine.open_leases(self.repo, "delivery")), 2)
        with patch.object(bbx_job_host, "subprocess") as module:
            module.Popen.side_effect = OSError("no host")
            self.check_error("JOB_HOST_START_FAILED", bbx_job_host.launch_jobs, self.runtime, self.repo, result)
        self.engine = WorktreeOccEngine(self.unexpected_worker)
        self.assertEqual(replace(result, replayed=True), self.submit("lost", spec("one"), spec("two")))
        for item in self.repo_state.run(result.run_id)["slices"].values():
            self.assertEqual((item["lease"]["state"], item["lease"]["detail"], item["ready"]),
                             ("ESCALATED", "JOB_HOST_START_FAILED", True))

    def test_launch_interrupted_after_registration_never_restarts_batch(self):
        result = self.submit("crash", spec("one"), spec("two"))
        with (patch.object(bbx_job_host.subprocess, "Popen", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            bbx_job_host.launch_jobs(self.runtime, self.repo, result)
        self.engine = WorktreeOccEngine(self.unexpected_worker)
        replay = self.submit("crash", spec("one"), spec("two"))
        self.assertIs(replay.replayed, True)
        with patch.object(bbx_job_host, "subprocess") as module:
            spawn = module.Popen
            spawn.return_value.pid = os.getpid()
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
        self.job(key)
        self.check_error("LEASE_MISMATCH", self.job, key)
        self.assertEqual(self.wait(key)["state"], "ABSORBED")


class LeasePoolExam(LiveRunnerTestBase, LeaseKernelBase):
    subprocess_app_server = False

    def setUp(self):
        super().setUp()
        LeaseKernelBase.setUp(self)
        with patch("assembly.container.CodexRunner", return_value=self.runner):
            self.runtime = build_runtime(config_dir=self.config, log_dir=self.root / "logs")
        self.engine = self.runtime.occ
        self.receipt = self.submit("camp", spec("worker"))
        self.ticket, = self.receipt.tickets

    def item(self):
        return self.repo_state.run(self.ticket.run_id)["slices"]["worker"]

    def test_oversized_start_survives_pool_exit_during_slow_detach_without_refund(self):
        self._check_oversized_start()

    def test_exit_proof_survives_failed_start_write_without_refund(self):
        self._check_oversized_start(failure="before_replace")

    def test_exit_proof_survives_start_directory_sync_error_without_refund(self):
        self._check_oversized_start(failure="after_replace")

    def _check_oversized_start(self, failure=None):
        send = InProcessAppServer.send
        write = _stops.write_private

        def oversized(app, message):
            if message.get("method") != "turn/start":
                return send(app, message)
            app.fake.unconfirmed.add("real")
            app.stdout.feed_data(b'{"id":%d,"result":{"turn":{"id":"real"},"body":"' % message["id"])
            app.stdout.feed_data(b"x" * MESSAGE_LIMIT)
            app.stdout.feed_data(b'"}}\n')

        def persist(path, data):
            if path.parent.name == "turn-stops":
                raise OSError("no stop receipt")
            promote = json.loads(data)["turn_id"] == "real"
            if promote and failure == "before_replace":
                raise OSError("start write failed")
            write(path, data)
            if promote and failure == "after_replace":
                raise OSError("directory sync failed")

        key = self.ticket.lease_id
        with (patch.object(InProcessAppServer, "send", oversized),
              patch("boxes.codex_runner._supervisor.DETACH_TIMEOUT_SEC", 0.1),
              patch.object(_stops, "write_private", persist), self.assertLogs(level="ERROR")):
            self.job(key)
            self.assertTrue(self.runner.drain_pool(5))
        item = self.item()
        row = item["lease"]
        self.assertEqual((row["state"], row["turn_id"]), ("UNKNOWN", None if failure else "real"))
        self.assertTrue(item["rounds"][-1]["turn"]["stop_unconfirmed"])
        self.assertEqual([entry["turnId"] for entry in self.log("turn/interrupt")], ["real"])
        path, = (self.config / "turn-starts").glob("*.json")
        start = json.loads(path.read_bytes())
        for field in ("request_id", "attempt_id", "lease_id", "generation", "pool_instance_id", "thread_id"):
            self.assertEqual(start[field], row[field], field)
        if failure == "before_replace":
            self.assertTrue(start["turn_id"].startswith("pending-"))
        else:
            self.assertEqual(start["turn_id"], "real")
        self.assertFalse(list((self.config / "turn-stops").glob("*.json")))
        # The in-process pool shares both PIDs with this test. Only their exit is simulated.
        self.assertFalse(self.runtime.confirm_stopped(row).confirmed)
        with patch("boxes.codex_runner._stops._exited", return_value=True):
            proof = self.runtime.confirm_stopped(row)
            self.assertEqual((proof.confirmed, proof.reason, proof.turn_id), (True, "pool_exited", start["turn_id"]))
            self.assertEqual(self.abort(key, self.runtime.confirm_stopped)["state"], "ABORTED")
        self.assertEqual(self.item()["attempts_used"], 1)
        self.assertEqual(self.item()["rounds"][-1]["attempt_states"], {self.ticket.attempt_id: "started"})

    def test_abort_between_context_authorization_and_dispatch(self):
        self._interrupt_context(rotate=False)

    def test_rotated_pool_rejects_resume_before_start_and_can_fence_child(self):
        self._interrupt_context(rotate=True)

    def test_rotated_pool_fences_settled_child_after_result_save(self):
        self._interrupt_context(rotate=True, settled=True)

    def _interrupt_context(self, *, rotate, settled=False):
        dispatch = self.runner.run_turn
        responses = []

        def interrupt(request, *, request_id):
            if not request.session_id:
                result = dispatch(replace(request, prompt="Request context"), request_id=request_id)
                responses.append(result)
                return replace(result, reads=(ContextRead("base.txt", 1, 1),))
            self.assertEqual(request.expected_pool_instance_id, responses[0].pool_instance_id)
            if rotate:
                self.assertTrue(self.runner.drain_pool(5))
                responses.append(dispatch(request, request_id=request_id))
                if settled:
                    return responses[-1]
            raise KeyboardInterrupt

        save = self.engine._rounds._save

        def interrupt_finish(*args, finished, **kwargs):
            if finished:
                raise KeyboardInterrupt
            save(*args, finished=finished, **kwargs)

        key = self.ticket.lease_id
        with (patch.object(self.runner, "run_turn", interrupt),
              patch.object(self.engine._rounds, "_save", interrupt_finish), self.assertRaises(KeyboardInterrupt)):
            self.job(key)
        if rotate:
            self.assertEqual(responses[-1].reason, "POOL_BINDING_MISMATCH")
            self.assertFalse(responses[-1].start_unknown)
        self.assertFalse(self.log("thread/resume"))
        self.assertEqual(len(self.log("turn/start")), 1)
        if settled:
            item = self.item()
            attempt, = item["rounds"]
            child = self.ticket.attempt_id + ":ctx1"
            self.assertEqual(item["lease"]["state"], "UNKNOWN")
            self.assertEqual(attempt["turn"]["reason"], "POOL_BINDING_MISMATCH")
            self.assertEqual(attempt["context_attempt_states"][child], "unused")
            self.assertEqual(item["attempts_used"], 1)

            def incomplete(binding):
                if binding["attempt_id"] == child:
                    return self.runtime.confirm_stopped(binding)
                return None

            def mismatched(binding):
                proof = self.runtime.confirm_stopped(binding)
                if binding["attempt_id"] == child:
                    return replace(proof, unstarted=replace(proof.unstarted, generation=self.ticket.generation + 1))
                return proof

            self.assertEqual(self.abort(key, incomplete)["state"], "UNKNOWN")
            self.assertEqual(self.abort(key, mismatched)["state"], "UNKNOWN")
            self.assertEqual(self.item()["attempts_used"], 1)
            self.engine.settle_context_leases(self.runtime.confirm_stopped)
            self.assertEqual(self.item()["lease"]["state"], "ABORTED")
        row = self.abort(key, self.runtime.confirm_stopped)
        self.assertEqual(row["state"], "ABORTED", row)
        self.assertEqual(row["pool_instance_id"], responses[0].pool_instance_id)
        self.assertEqual(self.item()["attempts_used"], 1)
        attempt = self.item()["rounds"][-1]
        self.assertEqual(attempt["attempt_states"], {self.ticket.attempt_id: "started"})
        self.assertEqual(attempt["context_attempt_states"], {self.ticket.attempt_id + ":ctx1": "unused"})

    def test_late_camp_cannot_dispatch_after_online_absence_fence(self):
        pool = self.runner.run_turn(self.request)
        self.assertTrue(pool.ok, pool)
        dispatch = self.runner.run_turn
        late = []

        def after_abort(request, *, request_id):
            aborted = self.abort(request.lease_id, self.runtime.confirm_stopped)
            self.assertEqual(aborted["state"], "ABORTED")
            self.assertEqual(aborted["pool_instance_id"], pool.pool_instance_id)
            late.append(dispatch(request, request_id=request_id))
            return late[-1]

        self.engine.handoff_camp(self.repo, self.receipt, job_pid=os.getpid())
        with patch.object(self.runner, "run_turn", after_abort), self.assertRaises(BbxError) as caught:
            self.engine.run_camp(self.repo, self.receipt)
        self.assertEqual(caught.exception.code, "ROUND_CONFLICT")
        result, = late
        self.assertEqual((result.reason, result.started_attempt_ids), ("lease_busy", ()))
        ticket = self.ticket
        identity = AttemptIdentity(ticket.request_id, ticket.attempt_id, ticket.lease_id, ticket.generation)
        proof, = (self.config / "turn-stops").glob("*.json")
        self.assertEqual(json.loads(proof.read_bytes()), {
            **asdict(identity), "pool_instance_id": pool.pool_instance_id, "not_started": True,
        })
        self.assertEqual(self.item()["attempts_used"], 0)
        self.assertEqual(len(self.log("thread/start")), 1)
        self.assertEqual(len(self.log("turn/start")), 1)

    def test_slow_detach_after_open_refunds_first_round(self):
        self._check_slow_detach(resume=False)

    def test_slow_detach_after_resume_refunds_only_second_round(self):
        self._check_slow_detach(resume=True)

    def _finish_first_round(self):
        previous = TurnResult(False, 1, session_id="prior", started_attempt_ids=(self.ticket.attempt_id,))
        with patch.object(self.runner, "run_turn", return_value=previous):
            self.job(self.ticket.lease_id)

    def test_resume_timeout_then_daemon_exit_during_inspection_refunds_only_second_round(self):
        self._finish_first_round()
        send = InProcessAppServer.send
        stalled = []

        def stall(app, message):
            method = message.get("method")
            if method in ("thread/resume", "thread/turns/list"):
                stalled.append((method, message["params"]["threadId"]))
                return
            return send(app, message)

        with (patch.object(InProcessAppServer, "send", stall),
              patch("boxes.codex_runner.turn.APP_RPC_TIMEOUT_SEC", 0.05),
              patch("boxes.codex_runner._supervisor.DETACH_TIMEOUT_SEC", 0.05),
              patch("boxes.codex_runner._admission.DETACH_TIMEOUT_SEC", 0.05)):
            self.engine.run_slice(self.repo, self.ticket.run_id, "worker", continue_turn=True, expect_round=1)
            item = self.item()
            row = item["lease"]
            turn = item["rounds"][-1]["turn"]
            self.assertEqual(stalled, [("thread/resume", "prior"), ("thread/turns/list", "prior")])
            self.assertEqual((turn["reason"], turn["stop_unconfirmed"]), ("turn_timeout", True))
            self.assertEqual((row["state"], row["thread_id"], row["turn_id"]), ("UNKNOWN", None, None))
            self.assertTrue(row["pool_instance_id"])
            identity = AttemptIdentity(row["request_id"], row["attempt_id"], row["lease_id"], row["generation"])
            path, = (self.config / "turn-starts").glob("*.json")
            self.assertEqual(json.loads(path.read_bytes()), {
                **asdict(identity), "pool_instance_id": row["pool_instance_id"], "not_started": True,
                "pool_pid": os.getpid(), "app_pid": os.getpid(),
            })
            self.assertEqual(self.abort(row["lease_id"], self.runtime.confirm_stopped)["state"], "UNKNOWN")
            self.assertEqual(self.item()["attempts_used"], 2)
            # Stop the in-process daemon without running supervisor settlement.
            self.transport.pools[self.config].cancel()
            self.assertTrue(self.runner.drain_pool(5))
        self.assertFalse(list((self.config / "turn-stops").glob("*.json")))
        self.assertFalse(self.runtime.confirm_stopped(row).confirmed)
        with patch.object(_stops, "_exited", return_value=True):
            self.assertTrue(self.runtime.confirm_stopped(row).proves_unstarted(identity))
            self.assertEqual(self.abort(row["lease_id"], self.runtime.confirm_stopped)["state"], "ABORTED")
        item = self.item()
        self.assertEqual(item["attempts_used"], 1)
        self.assertEqual(item["rounds"][0]["attempt_states"], {self.ticket.attempt_id: "started"})
        self.assertEqual(item["rounds"][1]["attempt_states"], {identity.attempt_id: "unused"})

    def test_slow_detach_write_failure_retains_original_pool_until_refund(self):
        self._check_slow_detach(resume=False, fail_write=True)
        receipt, = (self.config / "turn-stops").glob("*.json")
        row = self.item()["lease"]
        identity = AttemptIdentity(row["request_id"], row["attempt_id"], row["lease_id"], row["generation"])
        self.assertEqual(json.loads(receipt.read_bytes()), {
            **asdict(identity), "pool_instance_id": row["pool_instance_id"], "not_started": True,
        })

    def _check_failed_abort(self, row):
        replacement = Event()
        start = Pool._start_app

        async def observe(pool):
            await start(pool)
            replacement.set()

        with (patch.object(Pool, "_start_app", observe),
              patch("boxes.codex_runner._stops.write_private", side_effect=OSError("receipt unavailable")),
              self.assertLogs(level="ERROR")):
            self.assertEqual(self.abort(row["lease_id"], self.runtime.confirm_stopped)["state"], "UNKNOWN")
            self.assertTrue(replacement.wait(5))
            current = self.runner.read_pool_live_status().pool_instance_id
            self.assertNotEqual(current, row["pool_instance_id"])
            self.assertEqual(self.abort(row["lease_id"], self.runtime.confirm_stopped)["state"], "UNKNOWN")
            self.assertEqual(self.item()["attempts_used"], 1)
            provisional, = (self.config / "turn-starts").glob("*.json")
            self.assertEqual(json.loads(provisional.read_bytes())["pool_instance_id"], row["pool_instance_id"])
            self.assertFalse(list((self.config / "turn-stops").glob("*.json")))
        for key, wrong in (("pool_instance_id", current), ("attempt_id", "wrong"), ("request_id", "wrong"),
                           ("generation", True), ("thread_id", "wrong"), ("turn_id", "wrong")):
            self.assertFalse(self.runtime.confirm_stopped({**row, key: wrong}).confirmed, key)
        replay = replace(self.request, lease_id=row["lease_id"], generation=row["generation"],
                         budget=BudgetEnvelope(attempt_id=row["attempt_id"]))
        self.assertEqual(self.runner.run_turn(replay, request_id=row["request_id"]).reason, "lease_busy")
        self.assertFalse(self.log("turn/start"))

    def _check_slow_detach(self, *, resume, fail_write=False):
        ticket = self.ticket
        if resume:
            self._finish_first_round()
        release = asyncio.Event()
        detach = Pool._detach_turn
        control = Pool._turn_control

        async def delay(pool, turn):
            await release.wait()
            return await detach(pool, turn)

        async def interrupt(pool, request):
            # The abort must wait for settlement after the client has received its result.
            release.set()
            return await control(pool, request)

        with (patch.object(Turn, "_start_and_run_turn", side_effect=TimeoutError),
              patch.object(Pool, "_detach_turn", delay),
              patch.object(Pool, "_turn_control", interrupt),
              patch("boxes.codex_runner._supervisor.DETACH_TIMEOUT_SEC", 0.05)):
            try:
                if resume:
                    self.engine.run_slice(self.repo, ticket.run_id, "worker", continue_turn=True, expect_round=1)
                else:
                    self.job(ticket.lease_id)
                item = self.item()
                row = item["lease"]
                turn = item["rounds"][-1]["turn"]
                self.assertTrue(turn["stop_unconfirmed"])
                self.assertTrue(turn["session_id"])
                self.assertEqual(len(self.log("thread/resume" if resume else "thread/start")), 1)
                self.assertFalse(self.log("turn/start"))
                self.assertEqual((row["state"], row["thread_id"], row["turn_id"]), ("UNKNOWN", None, None))
                self.assertTrue(row["pool_instance_id"])
                self.assertEqual(row["pool_instance_id"], turn["pool_instance_id"])
                self.assertEqual(item["attempts_used"], 2 if resume else 1)
                self.assertFalse(release.is_set())
                if fail_write:
                    self._check_failed_abort(row)
                self.assertEqual(self.abort(row["lease_id"], self.runtime.confirm_stopped)["state"], "ABORTED")
                self.assertTrue(release.is_set())
            finally:
                self.socket_loop.loop.call_soon_threadsafe(release.set)
        item = self.item()
        self.assertFalse(list((self.config / "turn-starts").glob("*.json")))
        self.assertEqual(item["attempts_used"], 1 if resume else 0)
        self.assertEqual(item["rounds"][-1]["attempt_states"], {row["attempt_id"]: "unused"})
        if resume:
            self.assertEqual(item["rounds"][0]["attempt_states"], {ticket.attempt_id: "started"})
