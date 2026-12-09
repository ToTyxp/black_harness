"""Batch work, argument validation, and receipt telemetry."""

from __future__ import annotations

import json
import os
from unittest.mock import patch

from assembly.container import build_runtime
from boxes.fact_ledger import FactLedger
from contracts.runner_contract import TurnResult
from tests.assembly import _assembly_test_base
from tests.assembly.fixtures import git


class AssemblyBatchSmokeTests(_assembly_test_base.AssemblyTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.dict(os.environ, self._env()))
        self.rt = build_runtime(config_dir=self.cfg_dir, log_dir=self.log_dir)

    def test_review_receipt_exposes_turn_metrics(self) -> None:
        repo = self.tmp / "review-metrics"
        self.init_repo(repo)
        args = (str(repo), "--branch", "feat/review-metrics")
        self.enterContext(patch("tempfile.tempdir", str(self.tmp)))
        self._local_bbx(self.rt, "branch", *args, "--goal", "Review metrics", "--gate", "true")
        metrics = {"subagent_spawns": 1, "step_count": 2}
        turns = (
            TurnResult(False, 124, reason="turn_timeout", metrics=metrics),
            TurnResult(True, 0, raw_text='{"verdict":"PASS","intent_aligned":true}', metrics=metrics),
        )
        for turn in turns:
            with self.subTest(ok=turn.ok), patch.object(self.rt.runner, "run_turn", return_value=turn):
                receipt = self._local_bbx(self.rt, "review", *args, "--multi-agent", expected_code=turn.exit_code)
                self.assertEqual(receipt["metrics"], metrics)

    def test_slices_file_merges_protect_and_rejects_disallowed_verify_commands(self) -> None:
        repo = self.tmp / "file-batch"
        self.init_repo(repo)
        slices_file = self.tmp / "slices.json"
        flat = {"intent": "SLICE_TARGET=one.txt", "scope": {"allowed": ["one.txt"], "protected": ["one.md"]}}
        nested = {"intent": "SLICE_TARGET=two.txt", "scope": {"allowed": ["two.txt"], "protected": ["two.md"]}}
        slices = [{"slice_id": "one", **flat}, {"slice_id": "two", "spec": nested}]
        slices_file.write_text(json.dumps(slices), encoding="utf-8")
        work = self._local_bbx(
            self.rt, "work", str(repo), "--branch", "feat/file", "--slices-file", str(slices_file),
            "--protect", "README.md,one.md,README.md", "--verify-cmd", "true", "--head-start-sec", "0",
        )
        status = self._local_bbx(self.rt, "status", str(repo), work["run_id"])
        self.assertEqual(
            [item["spec"]["scope"]["protected"] for item in status["run"]["slices"].values()],
            [["one.md", "README.md"], ["two.md", "README.md", "one.md"]],
        )

        denied = "git push"
        nested["verify_cmd"] = denied
        slices_file.write_text(json.dumps(slices), encoding="utf-8")
        for mode in (
            ("--slices-file", str(slices_file), "--verify-cmd", "true"),
            ("--slices", json.dumps([{**slices[0], "verify_cmd": " "}]), "--verify-cmd", denied),
            ("--intent", "SLICE_TARGET=one.txt", "--verify-cmd", denied),
        ):
            with self.subTest(mode=mode[0]):
                receipt = self._local_bbx(self.rt, "work", str(repo), "--branch", "feat/denied", *mode, expected_code=2)
                self.assertEqual(receipt["code"], "VERIFY_CMD_DISALLOWED", receipt)
        status = self._local_bbx(self.rt, "status", str(repo))
        self.assertEqual([run["run_id"] for run in status["runs"]], [work["run_id"]])
        self.assertNotEqual(git(repo, "show-ref", "--verify", "refs/heads/feat/denied", check=False).returncode, 0)

    def test_invalid_work_and_spec_options(self) -> None:
        repo = self.tmp / "invalid-options"
        self.init_repo(repo)
        for args, detail in (
            (("work", str(repo), "--branch", "feat/no-verifier", "--intent", "Write"), "requires --verify-cmd"),
            (("update-spec", str(repo), "batch", "s1", "--patch", '{"scope":{"allowed":[]}}'),
             "requires both allowed and protected"),
        ):
            with self.subTest(args=args):
                failed = self._local_bbx(self.rt, *args, expected_code=2)
                self.assertEqual(failed["code"], "INVALID_ARGUMENTS")
                self.assertIn(detail, failed["error"])
        code, failed = self._run_bbx(
            "update-spec", str(repo), "batch", "s1", "--patch", "-", stdin='{"scope":{"allowed":[]}}',
        )
        self.assertEqual((code, failed["code"]), (2, "INVALID_ARGUMENTS"))

    def test_snapshot_numeric_options_and_failed_batch_telemetry(self) -> None:
        repo = self.tmp / "invalid-and-failed"
        self.init_repo(repo)
        work = ("work", str(repo), "--branch", "feat/invalid", "--intent", "one", "--verify-cmd", "true")
        for args in (
            ("run", str(repo), "batch", "one", "--max-attempts", "0"),
            (*work, "--max-attempts", "-1"),
            (*work, "--max-attempts", "1.5"),
            (*work, "--head-start-sec", "-0.5"),
            (*work, "--head-start-sec", "nan"),
            (*work, "--head-start-sec", "inf"),
        ):
            with self.subTest(args=args):
                invalid = self._local_bbx(self.rt, *args, expected_code=2)
                self.assertEqual((invalid["phase"], invalid["code"]), ("cli", "INVALID_ARGUMENTS"))

        slices = [{
            "slice_id": "one", "intent": "SLICE_TARGET=src/file.txt HEAL_VERIFY",
            "scope": {"allowed": ["src/**"]}, "verify_cmd": "grep -qx 'delivered src/file.txt' src/file.txt",
        }]
        batch = self._local_bbx(
            self.rt, "work", str(repo), "--branch", "feat/failure", "--goal", "Fail verification",
            "--run-id", "batch", "--slices", json.dumps(slices), "--max-attempts", "1", expected_code=1,
        )
        first = batch["results"][0]
        self.assertEqual(first["reason"], "VERIFY_NONZERO_EXIT")
        rows, _ = FactLedger(self.log_dir).read_outbound_allowlist_batch()
        event = next(row for row in rows if row["event_id"] == batch["preflight_event_id"])
        self.assertEqual((event["exit_code"], event["anomaly_type"]), (1, "VERIFY_CMD_FAILED"))
        fresh = self._local_bbx(self.rt, "run", str(repo), "batch", "one", "--continue", "--fresh-session", "--auto-stage")
        self.assertTrue(fresh["staged"])
        self.assertIsNone(fresh["session_id"])
        self.assertNotEqual(fresh["turn"]["session_id"], first["turn"]["session_id"])
