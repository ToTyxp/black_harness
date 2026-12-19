"""Batch submission, argument validation, and receipt telemetry."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

from contracts.ports.runner_contract import TurnRequest, TurnResult
from contracts.ports.worktree_contract import BranchContract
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
        response = {"status": 0, "start_unknown": False, "final": '{"state":"completed"}'}
        with patch.dict(os.environ, self._env()), patch.object(runner, "_ensure_pool"), patch.object(
            runner, "_run", return_value=response,
        ) as send:
            waited = self._submit_wait(
                str(repo), "--branch", "feat/receipt", "--request-id", "batch", "--intent", "Add ready.txt",
                "--allow", "ready.txt", "--verify-cmd", "test -s ready.txt", expected_code=1,
            )
        send.assert_called_once()
        self.assertEqual(waited["state"], "ESCALATED")
        [result] = self.runtime.occ.status(repo, waited["run_id"])["run"]["slices"]["s1"]["rounds"]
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
        report = json.dumps({
            "verdict": "PASS", "intent_aligned": True, "problem_summary": "Aligned review.",
            "issues": [], "assumptions": [], "open_items": [],
        })
        turns = (
            TurnResult(False, 124, reason="turn_timeout", metrics=metrics),
            TurnResult(True, 0, raw_text=report, metrics=metrics),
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

        def worker(request: TurnRequest, *, request_id: str | None = None) -> TurnResult:
            return self._deliver_file(request, json.loads(request.prompt)["slice_id"] + ".txt", "delivered\n")

        with patch.object(self.runtime.runner, "run_turn", side_effect=worker):
            waited = self._submit_wait(
                str(repo), "--branch", "feat/file", "--request-id", "batch", "--slices-file", str(slices_file),
                "--protect", "README.md,one.md,README.md", "--verify-cmd", "true",
            )
        status = self._local_bbx(self.runtime, "status", str(repo), waited["run_id"])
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
            ("--intent", "Deliver one.txt", "--allow", "one.txt", "--verify-cmd", denied),
        ):
            with self.subTest(mode=mode[0]):
                receipt = self._local_bbx(self.runtime, "submit", str(repo), "--branch", "feat/denied",
                                          "--request-id", "denied", *mode, expected_code=2)
                self.assertEqual(receipt["code"], "VERIFY_CMD_DISALLOWED", receipt)
        status = self._local_bbx(self.runtime, "status", str(repo))
        self.assertEqual([run["run_id"] for run in status["runs"]], [waited["run_id"]])
        self.assertNotEqual(git(repo, "show-ref", "--verify", "refs/heads/feat/denied", check=False).returncode, 0)

    def test_invalid_submit_and_spec_options(self) -> None:
        repo = self.tmp / "invalid-options"
        self.init_repo(repo)
        for args, detail in (
            (("submit", str(repo), "--branch", "feat/no-verifier", "--request-id", "batch", "--intent", "Write"),
             "requires --verify-cmd"),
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
        submit_args = ("submit", str(repo), "--branch", "feat/invalid", "--request-id", "batch",
                       "--intent", "one", "--allow", "one.txt", "--verify-cmd", "true")
        for args in (
            ("run", str(repo), "batch", "one", "--max-attempts", "0"),
            (*submit_args, "--max-attempts", "-1"),
            (*submit_args, "--max-attempts", "1.5"),
        ):
            with self.subTest(args=args):
                invalid = self._local_bbx(self.runtime, *args, expected_code=2)
                self.assertEqual((invalid["phase"], invalid["code"]), ("cli", "INVALID_ARGUMENTS"))

        slices = [{
            "slice_id": "one", "intent": "Deliver src/file.txt",
            "scope": {"allowed": ["src/**"]}, "verify_cmd": "grep -qx 'delivered src/file.txt' src/file.txt",
        }]

        def worker(request: TurnRequest, *, request_id: str | None = None) -> TurnResult:
            first = json.loads(request.prompt)["round_id"] == "r1"
            content = "unverified\n" if first else "delivered src/file.txt\n"
            return self._deliver_file(request, "src/file.txt", content, session_id="first" if first else "fresh")

        with patch.object(self.runtime.runner, "run_turn", side_effect=worker):
            waited = self._submit_wait(
                str(repo), "--branch", "feat/failure", "--request-id", "batch",
                "--run-id", "batch", "--slices", json.dumps(slices), "--max-attempts", "1", expected_code=1,
            )
        first = self.runtime.occ.status(repo, "batch")["run"]["slices"]["one"]["rounds"][0]
        self.assertEqual((waited["state"], waited["reason"]), ("ESCALATED", "VERIFY_NONZERO_EXIT"))
        self.assertFalse(waited["verify"]["ok"])
        rows = ledger_rows(self.log_dir)
        event = next(row for row in rows if row["event_id"] == waited["preflight_event_id"])
        self.assertEqual((event["action"], event["exit_code"], event["anomaly_type"]), ("wait", 1, "TOOL_EXEC_ERROR"))
        with patch.object(self.runtime.runner, "run_turn", side_effect=worker) as run:
            fresh = self._local_bbx(
                self.runtime, "run", str(repo), "batch", "one", "--continue", "--fresh-session", "--auto-stage",
            )
            self.assertIsNone(run.call_args.args[0].session_id)
        self.assertTrue(fresh["staged"])
        self.assertIsNone(fresh["session_id"])
        self.assertNotEqual(fresh["turn"]["session_id"], first["turn"]["session_id"])

    def test_submit_replay_preserves_branch_goal_and_rejects_changed_manifest(self) -> None:
        repo = self.tmp / "replay"
        self.init_repo(repo)
        rt = self.runtime
        contract = BranchContract(goal="Frozen branch goal")
        branch = "feat/replay"
        rt.occ.branch_configure(repo, branch, contract)
        for expected_id, intent in (("with-intent", ("--intent", "Deliver ready.txt")), ("goal-only", ())):
            args = ("submit", str(repo), "--request-id", expected_id, "--verify-cmd", "test -s ready.txt", *intent)
            original = (*args, "--branch", branch, "--allow", "ready.txt")
            with self.subTest(request_id=expected_id), patch("assembly.bbx_cli.launch_jobs"):
                submitted = self._local_bbx(rt, *original)
                for target, allowed in (("feat/other", "ready.txt"), (branch, "other.txt")):
                    conflict = self._local_bbx(rt, *args, "--branch", target, "--allow", allowed, expected_code=1)
                    self.assertEqual(conflict["code"], "REQUEST_CONFLICT")
                replay = self._local_bbx(rt, *original)
                self.assertTrue(replay["replayed"])
                self.assertEqual(replay["tickets"], submitted["tickets"])
                run = rt.occ.status(repo, replay["run_id"])["run"]
                self.assertEqual(run["goal"], contract.goal)

                def worker(request, *, request_id):
                    self.assertEqual(request_id, expected_id)
                    return self._deliver_file(request, "ready.txt", request_id)

                with patch.object(rt.runner, "run_turn", side_effect=worker):
                    self._run_ticket(repo, replay["tickets"][0])
                waited = self._local_bbx(rt, "wait", str(repo), "--branch", branch, "--timeout-sec", "0")
                self.assertEqual(waited["state"], "ABSORBED")

    def test_wait_reuses_candidate_and_reverify_resumes_pending_stage(self) -> None:
        repo = self.repo = self.tmp / "recover"
        self.init_repo(repo)
        rt = self.runtime
        branch = "feat/dirty"
        rt.occ.branch_configure(repo, branch, BranchContract())
        child = rt.occ.resolve_child_worktree(repo, branch).child_wt
        dirty = child / "untracked.txt"

        def worker(request: TurnRequest, *, request_id: str | None = None) -> TurnResult:
            return self._deliver_file(request, "ready.txt", "delivered\n")

        with patch.object(rt.runner, "run_turn", side_effect=worker) as run, patch("assembly.bbx_cli.launch_jobs"):
            submitted = self._local_bbx(rt, "submit", str(repo), "--branch", branch, "--request-id", "dirty",
                                        "--allow", "ready.txt", "--intent", "Deliver ready.txt",
                                        "--verify-cmd", "test -s ready.txt")
            [ticket] = submitted["tickets"]
            attempt = self._run_ticket(repo, ticket)
            dirty.touch()
            args = ("wait", str(repo), "--branch", branch, "--lease-ids", ticket["lease_id"], "--timeout-sec", "0")
            failed = self._local_bbx(rt, *args, expected_code=1)
            self.assertEqual(failed["code"], "DIRTY_WORKTREE")
            dirty.unlink()
            recovered = self._local_bbx(rt, *args)
            self.assertEqual(recovered["candidate_oid"], attempt["pinned_oid"])
            self.assertEqual(recovered["state"], "ABSORBED")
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
