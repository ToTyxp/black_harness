"""Batch work, argument validation, and receipt telemetry."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

from contracts.runner_contract import TurnRequest, TurnResult
from contracts.worktree_contract import BranchContract
from tests.assembly import _assembly_test_base
from tests.assembly.fixtures import git, ledger_rows
from tests.contracts import test_occ_stage_recovery
from tests.contracts._occ_test_base import complete


class AssemblyBatchSmokeTests(_assembly_test_base.AssemblyTestBase):
    # Reuse the contract exam's interruption at staged-ref publication.
    interrupt_at_staged_ref = test_occ_stage_recovery.OccStageRecoveryExam.interrupt_at_staged_ref
    interrupt_reverify_stage = test_occ_stage_recovery.OccStageRecoveryExam.interrupt_reverify_stage

    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home)}))

    @staticmethod
    def _deliver_file(request: TurnRequest, filename: str, content: str, *,
                      session_id: str | None = None) -> TurnResult:
        target = Path(request.cwd) / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return complete(request, filename, session_id=session_id)

    def test_runner_rejects_incomplete_worker_receipt_before_export(self) -> None:
        repo = self.tmp / "invalid-receipt"
        self.init_repo(repo)
        runner = self.runtime.runner
        response = {"status": 0, "final": '{"state":"completed"}'}
        with patch.dict(os.environ, self._env()), patch.object(runner, "_ensure_pool"), patch.object(
            runner, "_run", return_value=response,
        ) as send:
            batch = self._local_bbx(
                self.runtime, "work", str(repo), "--branch", "feat/receipt", "--intent", "Add ready.txt",
                "--verify-cmd", "test -s ready.txt", expected_code=1,
            )
        send.assert_called_once()
        [result] = batch["results"]
        self.assertEqual((result["turn"]["phase"], result["reason"]), ("receipt", "receipt_invalid"))
        self.assertNotIn("pinned_oid", result)
        self.assertFalse(result["staged"])

    def test_review_receipt_exposes_turn_metrics(self) -> None:
        repo = self.tmp / "review-metrics"
        self.init_repo(repo)
        args = (str(repo), "--branch", "feat/review-metrics")
        self.enterContext(patch("tempfile.tempdir", str(self.tmp)))
        self._local_bbx(self.runtime, "branch", *args, "--goal", "Review metrics", "--gate", "true")
        metrics = {"subagent_spawns": 1, "step_count": 2}
        turns = (
            TurnResult(False, 124, reason="turn_timeout", metrics=metrics),
            TurnResult(True, 0, raw_text='{"verdict":"PASS","intent_aligned":true}', metrics=metrics),
        )
        for turn in turns:
            with self.subTest(ok=turn.ok), patch.object(self.runtime.runner, "run_turn", return_value=turn):
                receipt = self._local_bbx(self.runtime, "review", *args, "--multi-agent", expected_code=turn.exit_code)
                self.assertEqual(receipt["metrics"], metrics)

    def test_slices_file_merges_protect_and_rejects_disallowed_verify_commands(self) -> None:
        repo = self.tmp / "file-batch"
        self.init_repo(repo)
        slices_file = self.tmp / "slices.json"
        flat = {"intent": "Deliver one.txt", "scope": {"allowed": ["one.txt"], "protected": ["one.md"]}}
        nested = {"intent": "Deliver two.txt", "scope": {"allowed": ["two.txt"], "protected": ["two.md"]}}
        slices = [{"slice_id": "one", **flat}, {"slice_id": "two", "spec": nested}]
        slices_file.write_text(json.dumps(slices), encoding="utf-8")

        def worker(request: TurnRequest) -> TurnResult:
            return self._deliver_file(request, json.loads(request.prompt)["slice_id"] + ".txt", "delivered\n")

        with patch.object(self.runtime.runner, "run_turn", side_effect=worker):
            work = self._local_bbx(
                self.runtime, "work", str(repo), "--branch", "feat/file", "--slices-file", str(slices_file),
                "--protect", "README.md,one.md,README.md", "--verify-cmd", "true",
            )
        status = self._local_bbx(self.runtime, "status", str(repo), work["run_id"])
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
            ("--intent", "Deliver one.txt", "--verify-cmd", denied),
        ):
            with self.subTest(mode=mode[0]):
                receipt = self._local_bbx(self.runtime, "work", str(repo), "--branch", "feat/denied", *mode, expected_code=2)
                self.assertEqual(receipt["code"], "VERIFY_CMD_DISALLOWED", receipt)
        status = self._local_bbx(self.runtime, "status", str(repo))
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
                failed = self._local_bbx(self.runtime, *args, expected_code=2)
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
        ):
            with self.subTest(args=args):
                invalid = self._local_bbx(self.runtime, *args, expected_code=2)
                self.assertEqual((invalid["phase"], invalid["code"]), ("cli", "INVALID_ARGUMENTS"))

        slices = [{
            "slice_id": "one", "intent": "Deliver src/file.txt",
            "scope": {"allowed": ["src/**"]}, "verify_cmd": "grep -qx 'delivered src/file.txt' src/file.txt",
        }]

        def worker(request: TurnRequest) -> TurnResult:
            first = json.loads(request.prompt)["round_id"] == "r1"
            content = "unverified\n" if first else "delivered src/file.txt\n"
            return self._deliver_file(request, "src/file.txt", content, session_id="first" if first else "fresh")

        with patch.object(self.runtime.runner, "run_turn", side_effect=worker):
            batch = self._local_bbx(
                self.runtime, "work", str(repo), "--branch", "feat/failure",
                "--run-id", "batch", "--slices", json.dumps(slices), "--max-attempts", "1", expected_code=1,
            )
        first = batch["results"][0]
        self.assertEqual(first["reason"], "VERIFY_NONZERO_EXIT")
        rows = ledger_rows(self.log_dir)
        event = next(row for row in rows if row["event_id"] == batch["preflight_event_id"])
        self.assertEqual((event["exit_code"], event["anomaly_type"]), (1, "VERIFY_CMD_FAILED"))
        with patch.object(self.runtime.runner, "run_turn", side_effect=worker) as run:
            fresh = self._local_bbx(
                self.runtime, "run", str(repo), "batch", "one", "--continue", "--fresh-session", "--auto-stage",
            )
            self.assertIsNone(run.call_args.args[0].session_id)
        self.assertTrue(fresh["staged"])
        self.assertIsNone(fresh["session_id"])
        self.assertNotEqual(fresh["turn"]["session_id"], first["turn"]["session_id"])

    def test_work_retries_batches_created_with_an_explicit_goal(self) -> None:
        repo = self.tmp / "legacy-goal"
        self.init_repo(repo)
        rt = self.runtime
        requested_goal = "Deliver the legacy batch"
        contract = BranchContract(goal="Frozen branch goal")

        def worker(request: TurnRequest) -> TurnResult:
            return self._deliver_file(request, "ready.txt", "delivered\n")

        for run_id, objective, intent_args in (
            ("with-intent", {"intent": "Deliver ready.txt"}, ("--intent", "Deliver ready.txt")),
            ("goal-only", {"goal": requested_goal}, ()),
        ):
            with self.subTest(run_id=run_id), patch.object(rt.runner, "run_turn", side_effect=worker) as run_turn:
                branch = f"feat/{run_id}"
                rt.occ.branch_configure(repo, branch, contract)
                # Persist the requested goal and slice defaults produced by work --goal.
                rt.occ.batch_init(repo, branch=branch, goal=requested_goal, run_id=run_id, slices=[{
                    "slice_id": "s1", **objective, "verify_cmd": "test -s ready.txt",
                    "scope": {"allowed": ["ready.txt"]},
                }])
                args = ("work", str(repo), "--run-id", run_id, "--verify-cmd", "test -s ready.txt", *intent_args)
                for target, allowed in (("feat/other", "ready.txt"), (branch, "other.txt")):
                    conflict = self._local_bbx(rt, *args, "--branch", target, "--allow", allowed, expected_code=1)
                    self.assertEqual(conflict["code"], "RUN_MANIFEST_CONFLICT")
                run_turn.assert_not_called()

                retry_args = (*args, "--branch", branch, "--allow", "ready.txt")
                recovered = self._local_bbx(rt, *retry_args)
                self.assertEqual(recovered["run_id"], run_id)
                self.assertTrue(recovered["results"][0]["staged"])
                status = self._local_bbx(rt, "status", str(repo), run_id)["run"]
                self.assertEqual((status["requested_goal"], status["goal"]), (requested_goal, contract.goal))
                run_turn.assert_called_once()

    def test_work_retry_reuses_staged_delivery_and_reverify_resumes_pending_stage(self) -> None:
        repo = self.repo = self.tmp / "recover"
        self.init_repo(repo)
        rt = self.runtime
        branch = "feat/dirty"
        rt.occ.branch_configure(repo, branch, BranchContract())
        child = rt.occ.resolve_child_worktree(repo, branch).child_wt
        dirty = child / "untracked.txt"
        dirty.touch()
        args = (
            "work", str(repo), "--branch", branch, "--run-id", "dirty",
            "--intent", "Deliver ready.txt", "--verify-cmd", "test -s ready.txt",
        )

        def worker(request: TurnRequest) -> TurnResult:
            return self._deliver_file(request, "ready.txt", "delivered\n")

        with patch.object(rt.runner, "run_turn", side_effect=worker) as run:
            failed = self._local_bbx(rt, *args, expected_code=1)
            self.assertEqual((failed["code"], failed["run_id"], failed["child_wt"]),
                             ("DIRTY_WORKTREE", "dirty", str(child)))
            self.assertTrue(failed["results"][0]["staged"])
            dirty.unlink()
            recovered = self._local_bbx(rt, *args)
            self.assertTrue(recovered["results"][0]["reused_staged"])
            run.assert_called_once()

            rt.occ.batch_init(
                repo, branch="feat/reverify", goal="Reverify delivery", run_id="batch",
                slices=[{"slice_id": "one", "intent": "Deliver ready.txt", "verify_cmd": "test -s ready.txt",
                         "scope": {"allowed": ["ready.txt"]}}],
            )
            attempt = self._local_bbx(rt, "run", str(repo), "batch", "one")

        staged_ref = self.interrupt_reverify_stage(rt.occ, "one")
        reverify = ("reverify", str(repo), "batch", "one", "--auto-stage", "--expect-round")
        stale = self._local_bbx(rt, *reverify, "1", expected_code=1)
        self.assertEqual((stale["phase"], stale["code"]), ("round", "ROUND_CONFLICT"))
        result = self._local_bbx(rt, *reverify, "2")
        self.assertTrue(result["resumed_pending_stage"])
        self.assertTrue(result["staged"])
        self.assertEqual((result["staged_oid"], result["staged_ref"], result["round_id"]),
                         (attempt["head_sha"], staged_ref, "r2"))
