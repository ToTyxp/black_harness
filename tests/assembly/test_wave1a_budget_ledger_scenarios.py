"""Branch ceilings, worker reservations and read-only ledger statistics."""

import errno
import os
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from assembly.bbx_mcp import _Bridge
from contracts.runner_contract import ProbeSnapshot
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
        return ("work", str(self.repo), "--branch", name, "--verify-cmd", "true")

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

    def test_retry_starts(self):
        for limit in (1, 2):
            work = self.branch(limit)
            for scenario in ("TIER_RETRY", "NO_COMMITS"):
                with self.subTest(limit=limit, scenario=scenario):
                    before = len(ledger_rows(self.log_dir))
                    result = self._local_bbx(
                        self.runtime, *work, "--intent", f"TRACE_START {scenario} NO_COMMITS", expected_code=1,
                    )
                    run = self.runtime.occ.status(self.repo, result["run_id"])["run"]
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
        result = self._local_bbx(self.runtime, *work, "--intent", "TRACE_START NO_COMMITS", expected_code=1)
        with patch.object(self.runtime.runner, "run_turn") as runner:
            retry = self._local_bbx(
                self.runtime, "run", str(self.repo), result["run_id"], "s1", "--expect-round", "1", expected_code=1,
            )
            runner.assert_not_called()
        self.assertEqual(retry["reason"], "budget_rejected")
        self.assertEqual(sum(r["action"] == "turn_preflight" for r in ledger_rows(self.log_dir)), 1)

    def test_no_commits_does_not_exceed_effort_ceiling(self):
        work = self.branch(2, "medium")
        result = self._local_bbx(self.runtime, *work, "--intent", "TRACE_START NO_COMMITS", expected_code=1)
        run = self.runtime.occ.status(self.repo, result["run_id"])["run"]
        item = run["slices"]["s1"]
        self.assertEqual([row["reason"] for row in item["rounds"]], ["NO_COMMITS", "budget_rejected"])
        self.assertEqual((Path(item["wt_real"]) / ".task-tmp/starts").read_text().splitlines(), ["medium ultrafast"])
        self.assertEqual(sum(r["action"] == "turn_preflight" for r in ledger_rows(self.log_dir)), 1)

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
                self.runtime, *work, "--intent", "TRACE_START TIER_RETRY NO_COMMITS", expected_code=1,
            )
        self.assertEqual(len(reservations), 2)
        self.assertEqual(result["results"][0]["reason"], "LEDGER_WRITE_FAILED")
        item = self.runtime.occ.status(self.repo, result["run_id"])["run"]["slices"]["s1"]
        self.assertEqual((Path(item["wt_real"]) / ".task-tmp/starts").read_text().splitlines(), ["medium ultrafast"])
        self.assertEqual(item["rounds"][0]["turn"]["metrics"]["started_attempt_ids"], reservations[:1])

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
