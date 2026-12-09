"""Batch work, race validation, and failure telemetry through the runtime snapshot."""

from __future__ import annotations

import json

from boxes.fact_ledger import FactLedger
from tests.assembly import _assembly_test_base
from tests.assembly.fixtures import git


class AssemblyBatchSmokeTests(_assembly_test_base.AssemblyTestBase):
    def test_slices_file_merges_protect_and_rejects_disallowed_verify_commands(self) -> None:
        repo = self.tmp / "file-batch"
        self.init_repo(repo)
        slices_file = self.tmp / "slices.json"
        flat = {"intent": "SLICE_TARGET=one.txt", "scope": {"allowed": ["one.txt"], "protected": ["one.md"]}}
        nested = {"intent": "SLICE_TARGET=two.txt", "scope": {"allowed": ["two.txt"], "protected": ["two.md"]}}
        slices = [{"slice_id": "one", **flat}, {"slice_id": "two", "spec": nested}]
        slices_file.write_text(json.dumps(slices), encoding="utf-8")
        code, work = self._run_bbx(
            "work", str(repo), "--branch", "feat/file", "--slices-file", str(slices_file),
            "--protect", "README.md,one.md,README.md", "--verify-cmd", "true", "--head-start-sec", "0",
        )
        self.assertEqual(code, 0, work)
        code, status = self._run_bbx("status", str(repo), work["run_id"])
        self.assertEqual(code, 0, status)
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
                code, receipt = self._run_bbx("work", str(repo), "--branch", "feat/denied", *mode)
                self.assertEqual((code, receipt["code"]), (2, "VERIFY_CMD_DISALLOWED"), receipt)
        _, status = self._run_bbx("status", str(repo))
        self.assertEqual([run["run_id"] for run in status["runs"]], [work["run_id"]])
        self.assertNotEqual(git(repo, "show-ref", "--verify", "refs/heads/feat/denied", check=False).returncode, 0)

    def test_work_race_with_protected_path_and_shared_validation(self) -> None:
        repo = self.tmp / "race"
        self.init_repo(repo)
        code, work = self._run_bbx(
            "work", str(repo), "--branch", "feat/race", "--intent", "SLICE_TARGET=winner.txt RACE_WORKERS=2",
            "--verify-cmd", "test -s winner.txt", "--allow", "winner.txt,README.md",
            "--protect", '["README.md"]', "--race", "2",
        )
        self.assertEqual(code, 0, work)
        self.assertEqual(work["changed_files"], ["winner.txt"])
        [result] = work["results"]
        self.assertEqual(result["race_winner"], 1)
        self.assertEqual(len(result["race_candidates"]), 2)
        _, status = self._run_bbx("status", str(repo), work["run_id"], "s1")
        self.assertEqual(status["run"]["slices"]["s1"]["spec"]["scope"]["protected"], ["README.md"])

        slices = [{"slice_id": sid, "intent": "Write", "scope": {"allowed": ["winner.txt"]}}
                  for sid in ("a", "b")]
        for args, detail in (
            (("work", str(repo), "--branch", "feat/multi", "--slices", json.dumps(slices), "--race", "2"),
             "--race conflicts"),
            (("work", str(repo), "--branch", "feat/no-verifier", "--intent", "Write"), "requires --verify-cmd"),
            (("run", str(repo), "batch", "s1", "--race", "2", "--continue"), "conflicts with --continue"),
            (("update-spec", str(repo), "batch", "s1", "--patch", '{"scope":{"allowed":[]}}'),
             "requires both allowed and protected"),
        ):
            with self.subTest(args=args):
                code, failed = self._run_bbx(*args)
                self.assertEqual((code, failed["code"]), (2, "INVALID_ARGUMENTS"))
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
                code, invalid = self._run_bbx(*args)
                self.assertEqual((code, invalid["phase"], invalid["code"]), (2, "cli", "INVALID_ARGUMENTS"))

        slices = [{
            "slice_id": "one", "intent": "SLICE_TARGET=src/file.txt HEAL_VERIFY",
            "scope": {"allowed": ["src/**"]}, "verify_cmd": "grep -qx 'delivered src/file.txt' src/file.txt",
        }]
        code, batch = self._run_bbx(
            "work", str(repo), "--branch", "feat/failure", "--goal", "Fail verification",
            "--run-id", "batch", "--slices", json.dumps(slices), "--max-attempts", "1",
        )
        self.assertEqual(code, 1, batch)
        first = batch["results"][0]
        self.assertEqual(first["reason"], "VERIFY_NONZERO_EXIT")
        rows, _ = FactLedger(self.log_dir).read_outbound_allowlist_batch()
        event = next(row for row in rows if row["event_id"] == batch["preflight_event_id"])
        self.assertEqual((event["exit_code"], event["anomaly_type"]), (1, "VERIFY_CMD_FAILED"))
        code, fresh = self._run_bbx("run", str(repo), "batch", "one", "--continue", "--fresh-session", "--auto-stage")
        self.assertEqual(code, 0, fresh)
        self.assertTrue(fresh["staged"])
        self.assertIsNone(fresh["session_id"])
        self.assertNotEqual(fresh["turn"]["session_id"], first["turn"]["session_id"])
