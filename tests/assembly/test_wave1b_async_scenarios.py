"""Exercise asynchronous delivery through exported entry points and a local app-server."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from unittest.mock import patch

from contracts.ports.worktree_contract import LeaseTicket, SubmitResult, TicketBinding
from tests.assembly._assembly_test_base import AssemblyTestBase, RuntimeTestBase
from tests.assembly.fixtures import commit, git, ledger_rows, mcp_session


class SubmitReceiptTests(RuntimeTestBase):
    def test_index_warning_on_submit_and_replay(self):
        repo = self.tmp / "repo"
        repo.mkdir()
        args = ("submit", str(repo), "--branch", "feat/jobs", "--request-id", "same",
                "--allow", "result", "--verify-cmd", "true", "--intent", "Deliver result")
        binding = TicketBinding("same", "busy", 1, "inst", "run", "s1", "attempt")
        ticket = LeaseTicket("busy", "same", "feat/jobs", "inst", "run", "s1", 1, "ACTIVE", "attempt", binding)
        with (patch.object(self.runtime.occ, "submit") as submit,
              patch.object(self.runtime.occ, "handoff_camp") as handoff,
              patch("assembly.bbx_job_host.subprocess.Popen") as spawn):
            for replayed in (False, True):
                submit.return_value = SubmitResult("same", "run", (ticket,), replayed, "PermissionError")
                receipt = self._local_bbx(self.runtime, *args)
                self.assertTrue(receipt["ok"])
                self.assertEqual(receipt["tickets"], [asdict(ticket)])
                self.assertIs(receipt["replayed"], replayed)
                self.assertEqual(receipt["lease_index_warning"], "PermissionError")
                event = ledger_rows(self.log_dir)[-1]
                self.assertEqual(event["event_id"], receipt["preflight_event_id"])
                self.assertEqual((event["action"], event["correlation_id"], event["exit_code"]), ("submit", "same", 0))
                self.assertTrue(event["is_anomaly"])
                self.assertEqual(event["anomaly_type"], "LEASE_INDEX_WARNING")
                self.assertEqual(event["local_only"]["raw_diag"], "PermissionError")
            spawn.assert_called_once()
            handoff.assert_called_once()


class AsyncScenarios(AssemblyTestBase):
    branch = "feat/jobs"
    pin = "contracts/sample.py"

    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, self._env()))
        os.environ.pop("BBX_RUNTIME_BIN", None)
        self.repo = self.tmp / "repo"
        self.init_repo(self.repo, {self.pin: "version = 1\n"})
        self.options = ("--branch", self.branch)
        self.release = self.tmp / "release"

    def tearDown(self):
        # Detached hosts can still persist their final state after the pool drains.
        try:
            hosts = {row.job_pid for row in self.leases() if row.turn_id and row.job_pid}
        finally:
            self.release.touch()
            super().tearDown()
        self.until(lambda: all(self.host_exited(pid) for pid in hosts))

    @staticmethod
    def host_exited(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False

    def bridge(self):
        return mcp_session(self.bbx_bin.with_name("bbx-mcp"), self._env())

    def call(self, session, name, *, error=False, **kwargs):
        session.call("bbx_" + name, repo=str(self.repo), **kwargs)
        result = session.receive(timeout=40)["result"]
        self.assertEqual(result["isError"], error, result)
        return json.loads(result["content"][0]["text"])

    def cli(self, name, *args, error=None):
        code, result = self._run_bbx(name, str(self.repo), *args)
        if error:
            self.assertNotEqual(code, 0, result)
            self.assertEqual(result.get("code"), error, result)
        else:
            self.assertEqual(code, 0, result)
        return result

    def configure(self):
        return Path(self.cli("branch", *self.options, "--goal", "Deliver files", "--gate", "true")["child_wt"])

    def submit(self, path, *args, request=None, extra="", error=None):
        return self.cli("submit", *self.options, "--request-id", request or path.replace("/", "-"),
                        "--allow", path, "--intent", f"METERED HOLD={self.tmp} SLICE_TARGET={path} {extra}",
                        "--verify-cmd", "true", *args, error=error)

    def wait(self, ticket, error=None):
        result = self.cli("wait", *self.options, "--lease-ids", ticket["lease_id"], "--timeout-sec", "20",
                          error=error)
        if not error:
            self.assertEqual(result["state"], "ABSORBED", result)
        return result

    def leases(self):
        return self.runtime.occ.open_leases(self.repo, self.branch)

    def until(self, predicate):
        deadline = time.monotonic() + 15
        while not predicate():
            if time.monotonic() >= deadline:
                self.fail(f"Timed out waiting for jobs: {self.leases()}")
            time.sleep(0.05)

    def ready(self, count):
        self.until(lambda: len(list(self.tmp.glob("ready-*"))) == count)

    def test_s1_parallel_submit_replay_and_controlled_verbs(self):
        child = self.configure()
        with ThreadPoolExecutor(2) as pool:
            first, second = pool.map(self.submit, ["one", "two"])
        self.ready(2)
        self.assertEqual({row.state for row in self.leases()}, {"ACTIVE"})
        replay = self.submit("one")
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["tickets"], first["tickets"])
        self.submit("one", extra="different", error="REQUEST_CONFLICT")
        rid = first["run_id"]
        self.cli("run", rid, "s1", error="SLICE_LOCK_BUSY")
        self.release.touch()
        for job in (first, second):
            self.wait(job["tickets"][0])
        self.assertEqual(len(list(self.tmp.glob("ready-*"))), 2)
        for path in ("one", "two"):
            self.assertEqual((child / path).read_text(), f"delivered {path}\n")

    def test_s1_concurrent_new_path_conflict(self):
        child = self.configure()
        with ThreadPoolExecutor(2) as pool:
            def submit(scope):
                return self._run_bbx("submit", str(self.repo), *self.options, "--request-id", scope,
                                     "--allow", scope, "--intent", "SLICE_TARGET=src/NEW.py", "--verify-cmd", "true")
            (ok, winner), (failed, loser) = sorted(pool.map(submit, ["src/**", "src/NEW.py"]))
        self.assertEqual((ok, failed, loser.get("code")), (0, 1, "SCOPE_CONFLICT"), loser)
        self.assertFalse((child / "src").exists())
        self.ready_for_wait(winner)
        self.wait(winner["tickets"][0])

    def ready_for_wait(self, job):
        self.until(lambda: any(row.run_id == job["run_id"] and row.state == "SUBMITTED" for row in self.leases()))

    def test_s1_strict_first_decode(self):
        with self.bridge() as session:
            for raw, expected in (('[{"intent":"a","intent":"b"}]', "DUPLICATE_KEY"),
                                  ('[{"intent":NaN}]', "INVALID_JSON")):
                session.proc.stdin.write('{"jsonrpc":"2.0","id":3,"method":"tools/call","params":'
                                         '{"name":"bbx_submit","arguments":{"slices":' + raw + '}}}\n')
                session.proc.stdin.flush()
                error = session.receive()["error"]
                self.assertEqual(error["code"], -32700)
                self.assertIn(expected, error["message"])
                source = self.tmp / "slices.json"
                source.write_text(raw)
                for option, value in (("--slices", raw), ("--slices", "-"), ("--slices-file", str(source))):
                    code, result = self._run_bbx("submit", str(self.repo), *self.options, "--request-id", "bad",
                                                 option, value, stdin=raw)
                    self.assertEqual((code, result.get("code")), (2, expected), result)

    def test_s1_unclaimed_jobs_cannot_bypass_leases(self):
        self.configure()
        with patch("assembly.bbx_cli.launch_jobs"):
            job = self._local_bbx(self.runtime, "submit", str(self.repo), *self.options, "--request-id", "wal",
                                  "--verify-cmd", "true", "--slices", json.dumps([
                                      {"slice_id": key, "scope": {"allowed": [key]}} for key in ("one", "two")
                                  ]))
        rid = job["run_id"]
        self.cli("run", rid, "one", error="LEASE_REQUIRED")
        self.cli("land-batch", rid, error="LEASE_REQUIRED")
        self.cli("update-spec", rid, "one", "--patch", '{"scope":{"allowed":["TWO"],"protected":[]}}',
                 error="SCOPE_CONFLICT")
        self.assertEqual({row.write_scope for row in self.leases()}, {("one",), ("two",)})

    def test_s2_dirty_and_drift_prevent_absorption(self):
        child = self.configure()
        ticket, = self.submit("result", "--read-pins", self.pin)["tickets"]
        self.ready(1)
        lease, = self.leases()
        self.assertEqual(lease.read_pins[0].blob_oid, git(child, "rev-parse", "HEAD:" + self.pin).stdout.strip())
        (child / self.pin).write_text("version = 2\n")
        self.release.touch()
        self.wait(ticket, "DIRTY_WORKTREE")
        tip = commit(child, "-am", "Change API")
        code, result = self._run_bbx("wait", str(self.repo), *self.options, "--lease-ids", ticket["lease_id"])
        self.assertEqual((code, result["state"], result["reason"]), (1, "ESCALATED", "API_PIN_DRIFT"))
        self.assertEqual(git(child, "rev-parse", "HEAD").stdout.strip(), tip)
        self.assertFalse((child / "result").exists())
        self.assertFalse(self.leases())

    def test_s2_parallel_wait_rechecks_tip_after_verification(self):
        child = self.configure()
        (child / "verify.py").write_text(f"""
from pathlib import Path
import os
import time
root = Path({str(self.tmp)!r})
if not (root / "joining").exists():
    raise SystemExit(0)
(root / f"verified-{{os.getpid()}}").touch()
deadline = time.monotonic() + 15
while not (root / "publish").exists():
    assert time.monotonic() < deadline
    time.sleep(0.05)
""")
        git(child, "add", "verify.py")
        commit(child, "-m", "Add verifier")
        jobs = [self.cli("submit", *self.options, "--request-id", path, "--allow", path,
                         "--intent", f"SLICE_TARGET={path}", "--verify-cmd", "python3 verify.py")
                for path in ("one", "two")]
        for job in jobs:
            self.ready_for_wait(job)
        tickets = [job["tickets"][0] for job in jobs]
        (self.tmp / "joining").touch()
        with ThreadPoolExecutor(2) as pool:
            waits = [pool.submit(self.wait, ticket, "BRANCH_CAS_FAILED") for ticket in tickets]
            self.until(lambda: len(list(self.tmp.glob("verified-*"))) == 2)
            (child / "peer").write_text("keep")
            git(child, "add", "peer")
            tip = commit(child, "-m", "Concurrent delivery")
            (self.tmp / "publish").touch()
            for future in waits:
                future.result()
        self.assertEqual(git(child, "rev-parse", "HEAD").stdout.strip(), tip)
        for ticket in tickets:
            self.wait(ticket)
        self.assertEqual((child / "peer").read_text(), "keep")
        self.assertTrue(all((child / path).exists() for path in ("one", "two")))

    def test_s3_bridge_kill_and_new_wait(self):
        child = self.configure()
        with self.bridge() as session:
            job = self.call(session, "submit", branch=self.branch, request_id="detach", allow=["result"],
                            intent=f"HOLD={self.tmp} SLICE_TARGET=result", verify_cmd="test -f result")
            session.proc.kill()
            session.proc.wait(timeout=5)
        self.ready(1)
        self.release.touch()
        with self.bridge() as session:
            result = self.call(session, "wait", branch=self.branch, lease_ids=[job["tickets"][0]["lease_id"]],
                               timeout_sec=20)
        self.assertEqual(result["state"], "ABSORBED", result)
        self.assertEqual((child / "result").read_text(), "delivered result\n")

    def test_s3_wal_without_host_is_not_relaunched(self):
        self.configure()
        args = ("submit", str(self.repo), *self.options, "--request-id", "lost", "--allow", "result",
                "--verify-cmd", "true", "--intent", "SLICE_TARGET=result")
        # Exit the submitting interpreter exactly between WAL persistence and host launch.
        script = """
import os
from assembly import bbx_cli
bbx_cli.launch_jobs = lambda *args: os._exit(75)
raise SystemExit(bbx_cli.main())
"""
        crashed = subprocess.run([sys.executable, "-B", "-c", script, *args], env=self._env(),
                                 cwd=self.snap_a / "bbx-runtime", timeout=15)
        self.assertEqual(crashed.returncode, 75)
        lease, = self.leases()
        self.assertEqual(lease.state, "UNKNOWN")
        code, result = self._run_bbx("wait", str(self.repo), *self.options, "--timeout-sec", "0")
        self.assertEqual((code, result["state"]), (1, "UNKNOWN"))
        replay = self.cli("submit", *args[2:])
        self.assertTrue(replay["replayed"])
        ticket, = replay["tickets"]
        self.assertEqual((ticket["lease_id"], ticket["attempt_id"]), (lease.lease_id, lease.attempt_id))
        self.submit("result", request="replacement", error="SCOPE_CONFLICT")
        result = self.cli("abort", *self.options, "--lease-id", lease.lease_id)
        self.assertEqual(result["state"], "ABORTED")
        self.assertFalse(self.leases())
        self.release.touch()
        self.wait(self.submit("result", request="replacement")["tickets"][0])

    def test_s3_cli_unseals_claimed_host_lost_before_worker(self):
        self.configure()
        script = """
import os
from assembly import bbx_cli
from boxes.worktree_occ import _worker
_worker.dispatch = lambda *args: os._exit(75)
def claim(rt, repo, receipt):
    rt.occ.handoff_camp(repo, receipt, job_pid=os.getpid())
    rt.occ.run_camp(repo, receipt)
bbx_cli.launch_jobs = claim
raise SystemExit(bbx_cli.main())
"""
        crashed = subprocess.run([sys.executable, "-B", "-c", script, "submit", str(self.repo), *self.options,
                                  "--request-id", "lost", "--allow", "result", "--verify-cmd", "true",
                                  "--intent", "SLICE_TARGET=result"], env=self._env(),
                                 cwd=self.snap_a / "bbx-runtime", timeout=15)
        self.assertEqual(crashed.returncode, 75)
        lease, = self.leases()
        self.assertEqual((lease.state, lease.pool_instance_id), ("UNKNOWN", None))
        self.submit("result", request="replacement", error="SCOPE_CONFLICT")
        result = self.cli("abort", *self.options, "--lease-id", lease.lease_id)
        self.assertEqual(result["state"], "ABORTED")
        self.assertFalse(self.leases())

    def test_s3_unreachable_live_pool_cannot_prove_exit(self):
        self.configure()
        ticket, = self.submit("result")["tickets"]
        self.ready(1)
        self.until(lambda: bool(self.leases()[0].turn_id))
        state = self.cfg_dir / "pool-state.json"
        saved = state.read_bytes()
        try:
            state.write_bytes(b"{}")
            pool = self.runtime.runner.read_pool_live_status()
            self.assertEqual((pool.running, pool.reachable, pool.error), (False, False, "pool_unreachable"))
            self.assert_parked(ticket)
        finally:
            state.write_bytes(saved)

    def assert_first_abort_parked(self, ticket, target="result"):
        key = ticket["lease_id"]
        code, result = self._run_bbx("abort", str(self.repo), *self.options, "--lease-id", key)
        self.assertEqual((code, result.get("state")), (1, "UNKNOWN"), result)
        self.submit(target, request=f"replacement-{target}", error="SCOPE_CONFLICT")

    def assert_parked(self, ticket):
        self.assert_first_abort_parked(ticket)
        key = ticket["lease_id"]
        with self.bridge() as session:
            retry = self.call(session, "abort", branch=self.branch, lease_id=key, error=True)
        self.assertEqual(retry["state"], "UNKNOWN")

    def test_s3_sigkill_requires_bound_stop_confirmation(self):
        self.configure()
        ticket, = self.submit("result")["tickets"]
        self.ready(1)
        self.until(lambda: bool(self.leases()[0].turn_id))
        lease, = self.leases()
        binding = {key: getattr(lease, key) for key in (
            "pool_instance_id", "thread_id", "turn_id", "lease_id", "generation")}
        confirm = self.runtime.runner.confirm_turn_stopped
        self.assertFalse(confirm(**binding).confirmed)
        self.assertEqual(lease.lease_id, ticket["lease_id"])
        self.assertEqual(os.getsid(lease.job_pid), lease.job_pid)
        os.kill(lease.job_pid, signal.SIGKILL)
        self.until(lambda: self.leases()[0].state == "UNKNOWN")
        self.submit("result", request="replacement", error="SCOPE_CONFLICT")
        result = self.cli("abort", *self.options, "--lease-id", lease.lease_id)
        self.assertEqual(result["state"], "ABORTED")
        self.assertTrue(confirm(**binding).confirmed)
        self.assertFalse(confirm(**{**binding, "generation": lease.generation + 1}).confirmed)
        self.assertFalse(self.leases())
        self.release.touch()
        self.wait(self.submit("result", request="replacement")["tickets"][0])

    def test_s3_mcp_unseals_after_confirmed_detach_and_pool_exit(self):
        self.configure()
        ticket, = self.submit("result")["tickets"]
        self.ready(1)
        self.until(lambda: bool(self.leases()[0].turn_id))
        lease, = self.leases()
        os.kill(lease.job_pid, signal.SIGKILL)
        self.until(lambda: self.leases()[0].state == "UNKNOWN")
        self.assertTrue(self.runtime.runner.drain_pool(10))
        self.assertFalse(self.runtime.runner.read_pool_live_status().running)
        binding = {key: getattr(lease, key) for key in ticket["binding"]}
        for key in ("request_id", "attempt_id", "lease_id", "generation", "pool_instance_id", "thread_id", "turn_id"):
            wrong = {**binding, key: lease.generation + 1 if key == "generation" else "wrong"}
            self.assertFalse(self.runtime.confirm_stopped(wrong).confirmed, key)
        receipt, = (self.cfg_dir / "turn-stops").glob("*.json")
        saved = receipt.read_bytes()
        damaged = json.loads(saved)
        del damaged["generation"]
        receipt.write_text(json.dumps(damaged))
        self.assert_parked(ticket)
        receipt.write_bytes(saved)
        with self.bridge() as session:
            result = self.call(session, "abort", branch=self.branch, lease_id=lease.lease_id)
        self.assertEqual(result["state"], "ABORTED")
        self.assertFalse(self.leases())

    def test_s3_cli_interrupts_bound_live_turn(self):
        self.configure()
        ticket, = self.submit("result")["tickets"]
        self.ready(1)
        self.until(lambda: bool(self.leases()[0].turn_id))
        result = self.cli("abort", *self.options, "--lease-id", ticket["lease_id"])
        self.assertEqual(result["state"], "ABORTED")
        self.assertFalse(self.leases())

    def test_s3_interrupt_rejection_and_timeout_preserve_scope(self):
        self.configure()
        cases = (("reject", "REJECT_INTERRUPT"), ("timeout", "TIMEOUT_INTERRUPT"))
        for count, (target, extra) in enumerate(cases, start=1):
            with self.subTest(target=target):
                ticket, = self.submit(target, extra=extra)["tickets"]
                self.ready(count)
                self.assert_first_abort_parked(ticket, target)

    def test_s3_shared_server_crash_parks_all_jobs(self):
        self.configure()
        first = self.submit("result")
        self.submit("peer")
        self.ready(2)
        self.until(lambda: all(row.turn_id for row in self.leases()))
        self.assertEqual(len({row.pool_instance_id for row in self.leases()}), 1)
        (self.tmp / "crash").touch()
        self.until(lambda: [row.state for row in self.leases()] == ["UNKNOWN", "UNKNOWN"])
        self.submit("peer", request="another", error="SCOPE_CONFLICT")
        self.assertTrue(self.runtime.runner.drain_pool(10))
        proofs = [json.loads(path.read_bytes()) for path in (self.cfg_dir / "turn-stops").glob("*.json")]
        self.assertCountEqual([row["lease_id"] for row in proofs], [row.lease_id for row in self.leases()])
        self.assertTrue(all(len(row) == 7 for row in proofs))
        self.assertFalse(list((self.cfg_dir / "turn-starts").glob("*.json")))
        key = first["tickets"][0]["lease_id"]
        self.assertEqual(self.cli("abort", *self.options, "--lease-id", key)["state"], "ABORTED")
        peer, = self.leases()
        (self.tmp / "crash").unlink()
        replacement, = self.submit("result", request="replacement")["tickets"]
        self.until(lambda: any(row.turn_id and row.pool_instance_id != peer.pool_instance_id
                               for row in self.leases()))
        self.assertEqual(self.cli("abort", *self.options, "--lease-id", peer.lease_id)["state"], "ABORTED")
        live, = self.leases()
        self.assertEqual(live.lease_id, replacement["lease_id"])
        self.release.touch()
        self.wait(replacement)

    def test_s4_agy_delivery_review_fence_and_provider_usage(self):
        with self.bridge() as session:
            branch = self.call(session, "branch", branch=self.branch, goal="METERED ALIGNED_REVIEW",
                               gate="test -f one && test -f two")
            self.assertEqual(branch["coordinator"], "agy")
            child = Path(branch["child_wt"])
            job = self.call(session, "submit", branch=self.branch, request_id="pair", verify_cmd="true",
                            slices=[{"slice_id": path, "scope": {"allowed": [path]},
                                     "intent": f"METERED HOLD={self.tmp} SLICE_TARGET={path}"}
                                    for path in ("one", "two")])
            self.assertCountEqual([ticket["slice_id"] for ticket in job["tickets"]], ["one", "two"])
            for ticket in job["tickets"]:
                self.assertEqual(set(ticket), {"lease_id", "slice_id", "branch", "instance_id", "state"})
                self.assertEqual((ticket["branch"], ticket["instance_id"]), (self.branch, branch["instance_id"]))
            self.ready(2)
            attempts = []

            def starts_confirmed():
                # Binding the turn and confirming its start are separate writes to the run.
                slices = self.runtime.occ.status(self.repo, job["run_id"])["run"]["slices"]
                confirmed = []
                for ticket in job["tickets"]:
                    item = slices[ticket["slice_id"]]
                    lease = item["lease"]
                    self.assertEqual(lease["lease_id"], ticket["lease_id"])
                    attempt_id = lease["attempt_id"]
                    if (not lease["turn_id"]
                            or item["rounds"][-1]["attempt_states"][attempt_id] != "started"):
                        return False
                    confirmed.append(attempt_id)
                attempts.extend(confirmed)
                return True

            self.until(starts_confirmed)

            def snapshot():
                return {path: (path.stat().st_mode, path.stat().st_mtime_ns)
                        for root in (self.repo / ".git/bbx", self.log_dir) for path in root.rglob("*")}

            before = snapshot()
            status = self.call(session, "status")
            self.assertEqual(snapshot(), before)
            leases = status["branches"][0]["open_leases"]
            self.assertCountEqual([row["lease_id"] for row in leases], [t["lease_id"] for t in job["tickets"]])
            self.assertEqual({row["state"] for row in leases}, {"ACTIVE"})
            denied = self.call(session, "review", branch=self.branch, error=True)
            self.assertEqual(denied["code"], "OPEN_LEASES")
            self.release.touch()
            for ticket in job["tickets"]:
                result = self.call(session, "wait", branch=self.branch, lease_ids=[ticket["lease_id"]], timeout_sec=20)
                self.assertEqual(result["state"], "ABSORBED", result)

            # Admit another job after the gate, before the reviewer can archive its PASS.
            review_dir = self.tmp / "review"
            review_dir.mkdir()
            with ThreadPoolExecutor(1) as pool:
                review = pool.submit(self.call, session, "review", branch=self.branch,
                                     focus=f"HOLD={review_dir}", error=True)
                self.until(lambda: any(review_dir.glob("ready-*")))
                late = self.submit("late")
                (review_dir / "release").touch()
                self.assertEqual(review.result()["code"], "OPEN_LEASES")
            self.assertNotIn("latest_review", self.call(session, "status")["branches"][0])
            self.ready_for_wait(late)
            self.wait(late["tickets"][0])
            self.assertFalse(self.leases())
            tip = git(child, "rev-parse", "HEAD").stdout.strip()
            review = self.call(session, "review", branch=self.branch)
            self.assertEqual((review["verdict"], review["intent_aligned"], review["reviewed_sha"]),
                             ("PASS", True, tip))
            args = {"repo": str(self.repo), "branch": self.branch, "verified_sha": tip}
            code, out = self._run_hook("PreToolUse", json.dumps({
                "cwd": str(self.repo), "lastUserInput": "Proceed", "toolCall": {"name": "bbx_merge_main", "args": args},
            }))
            self.assertEqual((code, json.loads(out)["decision"]), (0, "force_ask"), out)
            merged = self.call(session, "merge_main", branch=self.branch, verified_sha=tip)
            self.assertEqual(merged["verified_sha"], tip)
            self.assertEqual(git(self.repo, "rev-parse", "HEAD").stdout.strip(), tip)

        transcript = self.tmp / "transcript.jsonl"
        created = "2026-12-14T01:19:37Z"
        transcript.write_text(json.dumps({"type": "PLANNER_RESPONSE", "created_at": created, "step_index": 1,
                                          "input_tokens": 101, "cache_read_tokens": 73, "output_tokens": 9}) + "\n")
        payload = json.dumps({"conversationId": "session", "cwd": str(self.repo), "transcriptPath": str(transcript)})
        for _ in range(2):
            self.assertEqual(self._run_hook("Stop", payload)[0], 0)
        rows = ledger_rows(self.log_dir)
        agy, = [row for row in rows if row.get("provider") == "agy" and row["action"] == "agy_response"]
        self.assertEqual(agy["idempotency_key"], f"agy:session:{created}:1")
        self.assertEqual(agy["metrics"], {"input_tokens": 101, "cached_input_tokens": 73, "output_tokens": 9,
                                          "reasoning_tokens": None, "response_duration_ms": None, "created_at": created})
        turns = [row for row in rows if row.get("provider") == "codex" and row["action"] == "turn_complete"]
        attempts.extend(ticket["attempt_id"] for ticket in late["tickets"])
        self.assertCountEqual([row["correlation_id"] for row in rows if row["action"] == "turn_preflight"
                               and row.get("provider") == "codex"], attempts)
        self.assertCountEqual([row.get("correlation_id") for row in turns], [*attempts, None, None])
        for row in turns:
            self.assertEqual([row["metrics"][k] for k in ("input_tokens", "cached_input_tokens", "output_tokens")],
                             [100, 75, 20])
