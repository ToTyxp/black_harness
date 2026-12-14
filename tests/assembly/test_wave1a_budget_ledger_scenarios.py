"""Branch ceilings, worker reservations and read-only ledger statistics."""

import errno
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from assembly.bbx_mcp import _Bridge
from boxes.codex_runner.transport import LineReader
from contracts.runner_contract import ProbeSnapshot, TurnResult
from tests.assembly._assembly_test_base import RuntimeTestBase
from tests.assembly.fixtures import ledger_rows


class BudgetLedgerTests(RuntimeTestBase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, self._env()))
        self.repo = self.tmp / "repo"
        self.init_repo(self.repo)

    def branch(self, limit, effort="high"):
        name = f"feat/budget-{limit}"
        result = self._local_bbx(
            self.runtime, "branch", str(self.repo), "--branch", name, "--gate", "true", "--goal", "test",
            "--frozen-model", f"fixed-{limit}", "--max-effort", effort, "--max-attempts", str(limit),
            "--max-parallel", "1", "--deadline-ts", "4102444800.5",
        )
        self.assertEqual(result["contract"]["deadline_ts"], 4102444800.5)
        return ("work", str(self.repo), "--branch", name, "--verify-cmd", "test -f missing.txt")

    def test_rejections_before_dispatch(self):
        work = self.branch(1)
        with patch.object(self.runtime.runner, "run_turn") as runner:
            for flag, value in (("--max-attempts", "2"), ("--model", "other"), ("--max-attempts", "0")):
                self._local_bbx(self.runtime, *work, "--intent", "test", flag, value, expected_code=2)
            response = _Bridge()._call({"name": "bbx_work", "arguments": []}, Event())
            self.assertTrue(response["isError"])
            runner.assert_not_called()
        self.assertEqual([r["action"] for r in ledger_rows(self.log_dir)],
                         ["budget_rejected", "budget_rejected", "cli_rejected", "cli_rejected"])

    def test_batch_init_rejections(self):
        work = ("work", str(self.repo), "--branch", "feat/invalid", "--verify-cmd", "true")
        item = {"slice_id": "dup", "intent": "test"}
        with patch.object(self.runtime.runner, "run_turn") as runner:
            for slices, code in (([], "INVALID_SLICES"), ([item, item], "DUPLICATE_SLICE")):
                result = self._local_bbx(self.runtime, *work, "--slices", json.dumps(slices), expected_code=1)
                self.assertEqual((result["phase"], result["code"]), ("batch-init", code))
            runner.assert_not_called()
        rows = ledger_rows(self.log_dir)
        self.assertEqual([(r["action"], r["exit_code"], r["local_only"]["raw_diag"]) for r in rows],
                         [("cli_rejected", 1, "INVALID_SLICES"), ("cli_rejected", 1, "DUPLICATE_SLICE")])

    def test_identifier_rejections_before_dispatch(self):
        repo = str(self.repo)
        work = ("work", repo, "--verify-cmd", "true", "--intent", "test")
        branch = ("branch", repo, "--branch", "feat/test", "--gate", "true", "--goal", "test")
        cases = (
            ((*branch, "--base", "dev"), "child", "BAD_BASE_BRANCH"),
            ((*branch, "--protect", "../outside"), "child", "BAD_BRANCH_CONTRACT"),
            (("merge-main", repo, "feat/test", "invalid"), "merge", "BAD_COMMIT_OID"),
            ((*work, "--branch", "feat/test", "--run-id", "children"), "status", "BAD_RUN_ID"),
            ((*work, "--branch", "main"), "child", "MAIN_BRANCH_DENY"),
            ((*work, "--branch", "feat/test", "--slices", '[{"slice_id":"../x"}]'), "batch-init", "BAD_SLICE_ID"),
            (("reverify", repo, "batch", "bad.lock"), "worktree", "BAD_SLICE_ID"),
        )
        with patch.object(self.runtime.runner, "run_turn") as runner:
            for args, phase, code in cases:
                with self.subTest(args=args):
                    result = self._local_bbx(self.runtime, *args, expected_code=1)
                    self.assertEqual((result["phase"], result["code"]), (phase, code))
            runner.assert_not_called()
        self.assertEqual([(r["action"], r["exit_code"], r["local_only"]["raw_diag"])
                          for r in ledger_rows(self.log_dir)], [("cli_rejected", 1, code) for _, _, code in cases])

    def test_work_records_each_rejection_before_dispatch(self):
        work = self.branch(1, "medium")
        slices = [
            {"slice_id": "high", "effort": "high", "scope": {"allowed": ["high.txt"]}},
            {"slice_id": "incomplete"},
        ]
        with patch.object(self.runtime.runner, "run_turn") as runner:
            result = self._local_bbx(self.runtime, *work, "--slices", json.dumps(slices), expected_code=1)
            runner.assert_not_called()
        self.assertEqual([row["code"] for row in result["results"]], ["BUDGET_EFFORT_EXCEEDED", "SPEC_INCOMPLETE"])
        rows = ledger_rows(self.log_dir)
        self.assertEqual([(r["action"], r["exit_code"], r["local_only"]["raw_diag"]) for r in rows[:-1]], [
            ("budget_rejected", 1, "BUDGET_EFFORT_EXCEEDED"),
            ("cli_rejected", 1, "SPEC_INCOMPLETE"),
        ])
        self.assertEqual(rows[-1]["event_id"], result["preflight_event_id"])
        self.assertEqual(rows[-1]["anomaly_type"], "BUDGET_REJECTED")

    def test_work_queues_two_slices_on_one_slot(self):
        work = self.branch(1)
        slices = [
            {"slice_id": sid, "intent": f"SLICE_TARGET={sid}.txt", "scope": {"allowed": [f"{sid}.txt"]},
             "verify_cmd": f"test -f {sid}.txt"}
            for sid in ("one", "two")
        ]
        result = self._local_bbx(self.runtime, *work, "--slices", json.dumps(slices))
        self.assertTrue(result["ok"], result)
        for sid in ("one", "two"):
            self.assertTrue((Path(result["child_wt"]) / f"{sid}.txt").is_file())
        rows = ledger_rows(self.log_dir)
        self.assertEqual([r["action"] for r in rows], ["turn_preflight", "turn_complete"] * 2 + ["work"])
        self.assertEqual([r["correlation_id"] for r in rows[:-1]],
                         [row["budget"]["attempt_id"] for row in result["results"] for _ in range(2)])

    def test_failed_connection_before_dispatch_does_not_charge_attempt(self):
        work = self.branch(1)
        with patch("boxes.codex_runner.runner.exchange", side_effect=ConnectionRefusedError):
            result = self._local_bbx(self.runtime, *work, "--intent", "SLICE_TARGET=result.txt", expected_code=1)
        rid = result["run_id"]
        item = self.runtime.occ.status(self.repo, rid)["run"]["slices"]["s1"]
        metrics = item["rounds"][0]["turn"]["metrics"]
        self.assertEqual(len(metrics["authorized_attempt_ids"]), 1)
        self.assertEqual((metrics["started_attempt_ids"], metrics["unknown_attempt_ids"]), ([], []))
        retry = self._local_bbx(self.runtime, "run", str(self.repo), rid, "s1", "--expect-round", "1",
                                expected_code=1)
        self.assertEqual(retry["reason"], "VERIFY_NONZERO_EXIT", retry)

    def test_disconnect_charges_authorized_attempt_even_without_confirmation(self):
        work = self.branch(1)
        read = LineReader.read
        for confirmed in (False, True):
            def disconnect(stream, *args, **kwargs):
                message = read(stream, *args, **kwargs)
                if "started_attempt_id" in message or "started_attempt_ids" in message:
                    if confirmed and "started_attempt_id" in message:
                        return message
                    raise ConnectionResetError("lost pool reply")
                return message

            with self.subTest(confirmed=confirmed), patch.object(LineReader, "read", disconnect):
                result = self._local_bbx(
                    self.runtime, *work, "--intent", "TRACE_START SLICE_TARGET=result.txt", expected_code=1,
                )
            rid = result["run_id"]
            item = self.runtime.occ.status(self.repo, rid)["run"]["slices"]["s1"]
            metrics = item["rounds"][0]["turn"]["metrics"]
            self.assertEqual(result["results"][0]["reason"], "pool_unavailable")
            [attempt] = metrics["authorized_attempt_ids"]
            self.assertEqual(metrics["started_attempt_ids"], [attempt] if confirmed else [])
            self.assertEqual(metrics["unknown_attempt_ids"], [] if confirmed else [attempt])
            with patch.object(self.runtime.runner, "run_turn") as runner:
                retry = self._local_bbx(self.runtime, "run", str(self.repo), rid, "s1",
                                        "--expect-round", "1", expected_code=1)
                runner.assert_not_called()
            self.assertEqual(retry["code"], "BUDGET_ATTEMPTS_EXHAUSTED")

    def test_interrupted_retry_persists_both_authorizations_before_return(self):
        work = self.branch(2)
        evidence = []

        def interrupt(req):
            first = req.budget.attempt_id
            req.confirm_start(first)
            second = req.reserve_attempt(first)
            run = self.runtime.occ.status(self.repo, "interrupted")["run"]
            item = run["slices"]["s1"]
            evidence.append((item["attempts_used"], item["rounds"][-1]["attempt_states"],
                             {first: "started", second: "authorized"}))
            raise ConnectionResetError("no final turn report")

        with patch.object(self.runtime.runner, "run_turn", side_effect=interrupt):
            result = self._local_bbx(self.runtime, *work, "--run-id", "interrupted", "--intent", "test",
                                     expected_code=1)
        self.assertEqual(result["results"][0]["reason"], "TURN_INTERRUPTED")
        [(used, saved, expected)] = evidence
        self.assertEqual(used, 2)
        self.assertEqual(saved, expected)
        with patch.object(self.runtime.runner, "run_turn") as runner:
            retry = self._local_bbx(self.runtime, "run", str(self.repo), "interrupted", "s1",
                                    "--expect-round", "1", expected_code=1)
            runner.assert_not_called()
        self.assertEqual(retry["code"], "BUDGET_ATTEMPTS_EXHAUSTED")

    def test_branch_slot_shared_across_cli_processes_and_released(self):
        work = self.branch(1)
        run_turn = self.runtime.runner.run_turn
        peers = []

        def competing_dispatch(req):
            child = subprocess.run(
                [sys.executable, "-B", "-m", "assembly.bbx_cli", *work, "--intent", "SLICE_TARGET=result.txt",
                 "--run-id", "peer"], capture_output=True, text=True, timeout=8,
            )
            peers.append(child)
            return run_turn(req)

        with patch.object(self.runtime.runner, "run_turn", side_effect=competing_dispatch):
            result = self._local_bbx(self.runtime, *work, "--intent", "SLICE_TARGET=result.txt", expected_code=1)
        self.assertEqual(result["results"][0]["reason"], "VERIFY_NONZERO_EXIT", result)
        [peer] = peers
        self.assertEqual(peer.returncode, 1, peer.stderr)
        denied = json.loads(peer.stdout)
        self.assertEqual(denied["results"][0]["reason"], "BUDGET_PARALLEL_EXCEEDED")
        rows = ledger_rows(self.log_dir)
        self.assertEqual([r["component"] for r in rows if r["action"] == "budget_rejected"], ["codex_runner"])
        self.assertEqual(sum(r["action"] == "turn_preflight" for r in rows), 1)
        event = next(r for r in rows if r["event_id"] == denied["preflight_event_id"])
        self.assertEqual(event["anomaly_type"], "BUDGET_REJECTED")
        retry = self._local_bbx(self.runtime, "run", str(self.repo), "peer", "s1",
                                "--expect-round", "1", expected_code=1)
        self.assertEqual(retry["reason"], "VERIFY_NONZERO_EXIT", retry)

    def test_retry_starts(self):
        for limit in (1, 2):
            work = self.branch(limit)
            for scenario in ("TIER_RETRY", "VERIFY_RETRY"):
                with self.subTest(limit=limit, scenario=scenario):
                    before = len(ledger_rows(self.log_dir))
                    result = self._local_bbx(
                        self.runtime, *work, "--intent", f"TRACE_START {scenario} SLICE_TARGET=result.txt", expected_code=1,
                    )
                    run = self.runtime.occ.status(self.repo, result["run_id"])["run"]
                    self.assertEqual(run["slices"]["s1"]["attempts_used"], limit)
                    trace = Path(run["slices"]["s1"]["wt_real"]) / ".task-tmp/starts"
                    self.assertTrue(trace.exists(), result)
                    starts = trace.read_text().splitlines()
                    self.assertEqual(len(starts), limit, (starts, result))
                    rows = ledger_rows(self.log_dir)[before:]
                    reservations = [r["correlation_id"] for r in rows if r["action"] == "turn_preflight"]
                    self.assertEqual(len(set(reservations)), limit)
                    self.assertEqual(len(reservations), limit)
                    self.assertEqual([r["correlation_id"] for r in rows
                                      if r.get("idempotency_key", "").endswith(":finish")], reservations)
                    if scenario == "TIER_RETRY":
                        self.assertIn("ultrafast", starts[0])
                        if limit == 2:
                            self.assertEqual(starts[1], "medium fast")

    def test_run_reuses_frozen_attempt_count(self):
        work = self.branch(1)
        args = (*work, "--intent", "TRACE_START SLICE_TARGET=result.txt")
        result = self._local_bbx(self.runtime, *args, expected_code=1)
        with patch.object(self.runtime.runner, "run_turn") as runner:
            batch = self._local_bbx(self.runtime, *args, "--run-id", result["run_id"], expected_code=1)
            retry = self._local_bbx(
                self.runtime, "run", str(self.repo), result["run_id"], "s1", "--expect-round", "1", expected_code=1,
            )
            runner.assert_not_called()
        self.assertEqual(batch["results"][0]["code"], "BUDGET_ATTEMPTS_EXHAUSTED")
        self.assertEqual(retry["code"], "BUDGET_ATTEMPTS_EXHAUSTED")
        rows = ledger_rows(self.log_dir)
        self.assertEqual(sum(r["action"] == "turn_preflight" for r in rows), 1)
        self.assertEqual([r["local_only"]["raw_diag"] for r in rows if r["action"] == "budget_rejected"],
                         ["BUDGET_ATTEMPTS_EXHAUSTED"] * 2)
        self.assertEqual([r["anomaly_type"] for r in rows if r["action"] == "work"],
                         ["VERIFY_CMD_FAILED", "BUDGET_REJECTED"])

    def test_verify_retry_does_not_exceed_effort_ceiling(self):
        work = self.branch(2, "medium")
        result = self._local_bbx(self.runtime, *work, "--intent", "TRACE_START SLICE_TARGET=result.txt", expected_code=1)
        run = self.runtime.occ.status(self.repo, result["run_id"])["run"]
        item = run["slices"]["s1"]
        self.assertEqual([row["reason"] for row in item["rounds"]], ["VERIFY_NONZERO_EXIT"] * 2)
        self.assertEqual((Path(item["wt_real"]) / ".task-tmp/starts").read_text().splitlines(), ["medium ultrafast"] * 2)
        self.assertEqual(sum(r["action"] == "turn_preflight" for r in ledger_rows(self.log_dir)), 2)

    def test_retry_reservation_failure_stops_second_start(self):
        work = self.branch(2)
        append = self.runtime.ledger.append_event
        reservations = []

        def fail_second(event):
            if event.action == "turn_preflight":
                reservations.append(event.correlation_id)
                if len(reservations) == 2:
                    raise OSError(errno.ENOSPC, "disk full")
            return append(event)

        with patch.object(self.runtime.ledger, "append_event", side_effect=fail_second):
            result = self._local_bbx(
                self.runtime, *work, "--intent", "TRACE_START TIER_RETRY SLICE_TARGET=result.txt", expected_code=1,
            )
        self.assertEqual(len(reservations), 2)
        self.assertEqual(result["results"][0]["reason"], "LEDGER_WRITE_FAILED")
        item = self.runtime.occ.status(self.repo, result["run_id"])["run"]["slices"]["s1"]
        self.assertEqual((Path(item["wt_real"]) / ".task-tmp/starts").read_text().splitlines(), ["medium ultrafast"])
        self.assertEqual(item["rounds"][0]["turn"]["metrics"]["started_attempt_ids"], reservations[:1])

    def test_directory_fsync_failure_revokes_unsent_authorization(self):
        for limit in (1, 2):
            with self.subTest(limit=limit):
                self._fail_authorization_sync(limit)

    def _fail_authorization_sync(self, limit):
        work = self.branch(limit)
        rid = f"sync{limit}"
        snapshot = self.repo / f".git/bbx/runs/{rid}.json"
        fsync = os.fsync
        failed = []

        def fail_after_replace(fd):
            if (not failed and snapshot.exists()
                    and os.path.samestat(os.fstat(fd), snapshot.parent.stat())):
                item = json.loads(snapshot.read_bytes())["slices"]["s1"]
                if item["attempts_used"] == limit:
                    states = item["rounds"][-1]["attempt_states"]
                    failed.extend(key for key, value in states.items() if value == "authorized")
                    raise OSError(errno.EIO, "directory sync failed")
            fsync(fd)

        grants = []

        def start_first(req):
            req.confirm_start(req.budget.attempt_id)
            grants.append(req.reserve_attempt(req.budget.attempt_id))
            return TurnResult(True, 0, worker_state="blocked")

        with patch("os.fsync", side_effect=fail_after_replace), patch.object(
            self.runtime.runner, "run_turn", side_effect=start_first,
        ) as worker:
            result = self._local_bbx(self.runtime, *work, "--run-id", rid, "--intent", "test", expected_code=1)
            self.assertEqual(worker.call_count, limit - 1)
        self.assertEqual(grants, [])
        self.assertEqual(result["results"][0]["reason"], "BUDGET_WRITE_FAILED")
        [attempt_id] = failed
        item = self.runtime.occ.status(self.repo, rid)["run"]["slices"]["s1"]
        row = item["rounds"][0]
        expected = {row["budget"]["attempt_id"]: "started"} if limit == 2 else {}
        self.assertEqual(row["attempt_states"], {**expected, attempt_id: "unused"})
        self.assertEqual(item["attempts_used"], limit - 1)
        blocked = TurnResult(True, 0, worker_state="blocked")
        with patch.object(self.runtime.runner, "run_turn", return_value=blocked) as worker:
            retry = self._local_bbx(self.runtime, "run", str(self.repo), rid, "s1", expected_code=1)
            worker.assert_called_once()
        self.assertNotEqual(retry["budget"]["attempt_id"], attempt_id)
        self.assertEqual(retry["attempt_state"], "consumed")
        self.assertEqual(self.runtime.occ.status(self.repo, rid)["run"]["slices"]["s1"]["attempts_used"], limit)

    def test_reservation_errors_block_runner(self):
        work = self.branch(1)
        with patch.object(self.runtime.runner, "run_turn") as runner:
            storage_os = SimpleNamespace(**vars(os))
            storage_os.fsync = Mock(side_effect=OSError(errno.EIO, "sync failed"))
            for code in (errno.EACCES, errno.ENOSPC, errno.EIO):
                failure = (patch("boxes.fact_ledger.storage.os", storage_os) if code == errno.EIO else
                           patch("boxes.fact_ledger.ledger.append_record", side_effect=OSError(code, "write failed")))
                with self.subTest(code=code), failure:
                    result = self._local_bbx(self.runtime, *work, "--intent", "test", expected_code=1)
                    self.assertEqual(result["results"][0]["reason"], "LEDGER_WRITE_FAILED")
            storage_os.fsync.assert_called()
            runner.assert_not_called()

    def test_stats_preserves_modes_and_entries(self):
        self._local_bbx(self.runtime, "unknown", expected_code=2)
        events = self.log_dir / "events"
        (self.log_dir / ".events.lock").unlink(missing_ok=True)
        self.log_dir.chmod(0o755)
        events.chmod(0o755)
        for path in events.iterdir():
            path.chmod(0o644)

        def snapshot():
            return {path: path.stat().st_mode for path in (self.log_dir, *self.log_dir.rglob("*"))}

        before = snapshot()
        with patch.object(self.runtime.runner, "probe", return_value=ProbeSnapshot(True, True)):
            result = self._local_bbx(self.runtime, "status", "--stats")
        self.assertEqual(result["ledger_stats"]["total_events"], 1)
        self.assertEqual(snapshot(), before)
