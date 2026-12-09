"""Assembly smoke tests for branch snapshots, delivery, and review."""

from __future__ import annotations

import json
import os
from pathlib import Path
from stat import S_IMODE
import subprocess
from threading import Barrier
from unittest.mock import patch

from assembly.container import build_runtime
from boxes.worktree_occ import _git
from contracts.runner_contract import TurnRequest, TurnResult
from tests.assembly import _assembly_test_base
from tests.assembly.fake_codex_server import commit_file
from tests.assembly.fixtures import git, init_repo


class AssemblyBranchDeliveryTests(_assembly_test_base.AssemblyTestBase):
    def test_work_single_intent_and_agy_session(self) -> None:
        repo = self.tmp / "single"
        start = init_repo(repo)
        session = self.home / ".gemini/antigravity/brain/Plan_1"
        session.mkdir(parents=True)
        intent = "-SLICE_TARGET=README.md with 'single' and \"double\" quotes\nsecond line"
        code, work = self._run_bbx(
            "work", str(repo), "--branch", "feat/readme", f"--intent={intent}",
            "--verify-cmd", "test -s README.md", "--context-refs", "README.md, AGENTS.md",
            "--agy-session", session.name,
        )
        self.assertEqual(code, 0, work)
        self.assertEqual(work["base_sha"], start)
        self.assertEqual(work["changed_files"], ["README.md"])
        self.assertIn("README.md", work["diff_stat"])
        self.assertEqual(git(repo, "rev-parse", "HEAD").stdout.strip(), start)
        _, status = self._run_bbx("status", str(repo), work["run_id"], "s1")
        run = status["run"]
        spec = run["slices"]["s1"]["spec"]
        self.assertEqual((run["goal"], spec["intent"]), (intent, intent))
        self.assertEqual(spec["scope"], {"allowed": ["**"], "protected": []})
        self.assertEqual(spec["context_refs"], ["README.md", "AGENTS.md"])
        self.assertEqual(spec["agy_session_dir"], str(session))

        instructions = self.tmp / "instructions.txt"
        instructions.write_text("Keep the original instructions.", encoding="utf-8")
        code, executed = self._run_bbx(
            "exec", str(repo), "--prompt-text", "ECHO_INSTRUCTIONS",
            "--instructions", str(instructions), "--agy-session", str(session),
        )
        self.assertEqual(code, 0, executed)
        guidance, previous = executed["raw_text"].splitlines()
        for part in (str(session), "scratch/", "primary-source plan artifacts", "never modify"):
            self.assertIn(part, guidance)
        self.assertEqual(previous, instructions.read_text(encoding="utf-8"))

        alias = session.with_name("linked")
        alias.symlink_to(session, target_is_directory=True)
        for rejected in ("missing", alias.name, str(self.tmp), f"{session}/../{session.name}"):
            with self.subTest(rejected=rejected):
                code, result = self._run_bbx(
                    "exec", str(repo), "--prompt-text", "Read", "--agy-session", rejected,
                )
                self.assertEqual((code, result["code"]), (2, "AGY_SESSION_NOT_FOUND"))

    def test_work_race_with_protected_path_and_shared_validation(self) -> None:
        repo = self.tmp / "race"
        init_repo(repo)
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

    def test_branch_plan_work_review_repair_sync_and_cleanup(self) -> None:
        repo = self.tmp / "delivery"
        base = init_repo(repo, {"README.md": "original\n", "frozen.txt": "reserved\n"})
        session = self.home / ".gemini/antigravity/brain/delivery"
        session.mkdir(parents=True)
        plan = session / "plan.md"
        plan.write_text("Deliver feature.txt with a checked result.\n", encoding="utf-8")
        rt = build_runtime(config_dir=self.cfg_dir, log_dir=self.log_dir)
        args = (str(repo), "--branch", "feat/delivery")
        gate = "test -s feature.txt"
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home)}))
        branch = self._local_bbx(rt, "branch", *args, "--plan", str(plan), "--gate", gate,
                                 "--protect", '["README.md"]')
        child = Path(branch["child_wt"])
        self.assertEqual(branch["contract"]["agy_session_dir"], str(session))
        self.assertEqual(branch["contract"]["plan"], str(plan))
        payloads = []

        def turn(request: TurnRequest) -> TurnResult:
            envelope = json.loads(request.prompt)
            cwd = Path(request.cwd)
            payloads.append(envelope)
            self.assertEqual(envelope["plan"], str(plan))
            self.assertNotIn("goal", envelope)
            if request.sandbox == "worktree":
                self.assertNotIn("gate", envelope)
                self.assertEqual(envelope["verify_cmd"], gate)
                prior = envelope.get("prior_review")
                text = "fixed" if prior else "draft"
                if prior:
                    self.assertEqual(json.loads(Path(prior).read_bytes())["verdict"], "ISSUES_FOUND")
                (cwd / "feature.txt").write_text(text + "\n", encoding="utf-8")
                commit_file(cwd, "feature.txt")
                return TurnResult(True, 0, worker_state="completed")
            self.assertEqual(request.sandbox, "cow")
            self.assertNotEqual(cwd, child)
            self.assertEqual(git(cwd, "rev-parse", "HEAD").stdout.strip(), envelope["head_sha"])
            self.assertEqual(git(cwd, "rev-parse", "refs/heads/main").stdout.strip(), envelope["main_base_sha"])
            self.assertIn("1 file changed", envelope["diff_stat"])
            self.assertEqual(envelope["gate"], gate)
            self.assertIn("strictly read-only", request.instructions)
            self.assertIn("verdict", request.output_schema["required"])
            subprocess.run(["sh", "-c", envelope["gate"]], cwd=cwd, check=True)
            verdict = "PASS" if (cwd / "feature.txt").read_text().strip() == "fixed" else "ISSUES_FOUND"
            return TurnResult(True, 0, raw_text=json.dumps({"verdict": verdict, "intent_aligned": True}))

        with patch.object(rt.runner, "run_turn", side_effect=turn):
            initial = self._local_bbx(rt, "work", *args, "--verify-cmd", gate)
            first = self._local_bbx(rt, "review", *args)
            self.assertEqual((first["verdict"], first["round"], first["repo_head_sha"], first["main_base_sha"]),
                             ("ISSUES_FOUND", 1, initial["head_sha"], base))
            report = session / "scratch" / "bbx-reviews" / branch["instance_id"] / "r1.json"
            self.assertEqual(first["out"], str(report))
            self.assertEqual(S_IMODE(report.stat().st_mode), 0o400)
            fixed = self._local_bbx(rt, "work", *args, "--verify-cmd", gate)
            second = self._local_bbx(rt, "review", *args)
            self.assertEqual((second["verdict"], second["round"], second["repo_head_sha"]), ("PASS", 2, fixed["head_sha"]))
            self.assertEqual(payloads[2]["prior_review"], str(report))
            self.assertEqual(payloads[3]["prior_review"], str(report))

            (repo / "upstream.txt").write_text("upstream\n", encoding="utf-8")
            git(repo, "add", "upstream.txt")
            git(repo, "commit", "-m", "Advance main")
            main = _git.head(repo)
            [status] = self._local_bbx(rt, "status", str(repo))["branches"]
            self.assertEqual(status["review_status"], "MAIN_DRIFTED")
            git(child, "merge", "--no-edit", "main")
            third = self._local_bbx(rt, "review", *args)
            self.assertEqual((third["verdict"], third["round"], third["main_base_sha"]), ("PASS", 3, main))
            self.assertEqual(third["repo_head_sha"], _git.head(child))
            self.assertEqual(payloads[-1]["prior_review"], second["out"])

        merged = self._local_bbx(rt, "merge-main", str(repo), "feat/delivery", third["repo_head_sha"], "--cleanup")
        self.assertTrue(merged["ok"])
        self.assertEqual(_git.head(repo), third["repo_head_sha"])
        self.assertFalse(child.exists())
        self.assertEqual(self._local_bbx(rt, "status", str(repo))["branches"], [])
        self.assertEqual(sorted(path.name for path in report.parent.glob("r*.json")), ["r1.json", "r2.json", "r3.json"])

    def test_goal_only_batch_review_and_upsert_enforce_latest_protection(self) -> None:
        repo = self.tmp / "goal-only"
        init_repo(repo, {"README.md": "original\n", "frozen.txt": "reserved\n"})
        rt = build_runtime(config_dir=self.cfg_dir, log_dir=self.log_dir)
        branch = "feat/batch-goal"
        args = (str(repo), "--branch", branch)
        goal = "Deliver the two batch outputs"
        gate = "test -s one.txt && test -s two.txt"
        self.enterContext(patch("tempfile.tempdir", str(self.tmp)))
        initial = self._local_bbx(rt, "branch", *args, "--goal", goal, "--gate", gate, "--protect", "README.md")
        slices = [{"slice_id": sid, "scope": {"allowed": [f"{sid}.txt"]}} for sid in ("one", "two")]
        envelopes = []
        workers_ready = Barrier(len(slices))

        def turn(request: TurnRequest) -> TurnResult:
            envelope = json.loads(request.prompt)
            envelopes.append(envelope)
            self.assertEqual(envelope["goal"], goal)
            self.assertNotIn("plan", envelope)
            cwd = Path(request.cwd)
            if request.sandbox == "worktree":
                workers_ready.wait(timeout=10)
                self.assertNotIn("intent", envelope)
                self.assertEqual(envelope["verify_cmd"], "true")
                self.assertEqual(envelope["scope"]["protected"], ["README.md"])
                filename = envelope["slice_id"] + ".txt"
                (cwd / filename).write_text(filename + "\n", encoding="utf-8")
                commit_file(cwd, filename)
                return TurnResult(True, 0, worker_state="completed")
            subprocess.run(["sh", "-c", envelope["gate"]], cwd=cwd, check=True)
            return TurnResult(True, 0, raw_text='{"verdict":"PASS","intent_aligned":true}')

        with patch.object(rt.runner, "run_turn", side_effect=turn):
            work = self._local_bbx(rt, "work", *args, "--slices", json.dumps(slices), "--verify-cmd", "true")
            first = self._local_bbx(rt, "review", *args)
            self.assertEqual(first["verdict"], "PASS")
            updated = self._local_bbx(rt, "branch", *args, "--goal", goal, "--gate", gate,
                                      "--protect", "README.md,frozen.txt")
            self.assertEqual(updated["instance_id"], initial["instance_id"])
            self.assertEqual(updated["contract_version"], initial["contract_version"] + 1)
            result = self._local_bbx(rt, "review", *args)
            self.assertEqual(result["round"], 2)
            self.assertEqual(envelopes[-1]["protect"], ["README.md", "frozen.txt"])
        self.assertEqual(sorted(envelope["slice_id"] for envelope in envelopes if "slice_id" in envelope), ["one", "two"])
        self.assertEqual(envelopes[-1]["prior_review"], first["out"])

        leader = f"[SUBAGENT_LOCK role=squad_lead branch={branch} repo={repo} protect=README.md,hold.txt]"
        for tool, operands, expected in (
            ("edit_file", {"path": "frozen.txt"}, "deny"),
            ("run_command", {"commandLine": "git add frozen.txt"}, "deny"),
            ("bbx_work", {"repo": str(repo), "branch": branch, "verify_cmd": "true"}, "deny"),
            ("bbx_work", {"repo": str(repo), "branch": branch, "verify_cmd": "true", "protect": ["hold.txt"]}, "allow"),
            ("bbx_update_spec", {"repo": str(repo), "run_id": work["run_id"], "slice_id": "one", "patch": {
                "scope": {"allowed": ["one.txt"], "protected": ["README.md", "hold.txt"]},
            }}, "deny"),
        ):
            with self.subTest(tool=tool, operands=operands):
                code, out = self._run_hook("PreToolUse", json.dumps({
                    "cwd": updated["child_wt"], "lastUserInput": leader, "toolCall": {"name": tool, "args": operands},
                }))
                self.assertEqual(code, 0, out)
                self.assertEqual(json.loads(out)["decision"], expected, out)

    def test_standalone_work_review_export_and_invalid_review_receipt(self) -> None:
        repo = self.tmp / "standalone"
        init_repo(repo)
        plan = self.tmp / "plan.md"
        plan.write_text("Deliver standalone.txt.\n", encoding="utf-8")
        rt = build_runtime(config_dir=self.cfg_dir, log_dir=self.log_dir)
        args = (str(repo), "--branch", "feat/standalone")
        gate = "test -s standalone.txt"
        self.enterContext(patch("tempfile.tempdir", str(self.tmp)))
        code, work = self._run_bbx("work", *args, "--intent", "SLICE_TARGET=standalone.txt", "--plan", str(plan),
                                   "--protect", "README.md", "--verify-cmd", gate)
        self.assertEqual(code, 0, work)
        child = Path(work["child_wt"])
        self.assertEqual(self._local_bbx(rt, "review", *args, "--gate", gate, "--focus", "Review standalone",
                                        "--out", str(child / "review.json"), expected_code=2)["code"],
                         "HOST_PATH_DISALLOWED")
        self.assertFalse((child / "review.json").exists())
        template = child / "README.md"
        self.assertEqual(self._local_bbx(rt, "exec", str(child), "--prompt-text", "Inspect",
                                        "--instructions", str(template), expected_code=2)["code"],
                         "HOST_PATH_DISALLOWED")
        self.assertEqual(self._local_bbx(rt, "update-spec", str(repo), work["run_id"], "s1",
                                        "--patch", '{"verify_cmd":"cat ~/.netrc"}', expected_code=2)["code"],
                         "VERIFY_CMD_DISALLOWED")
        export = self.tmp / "out" / "review.json"
        review_args = ("review", *args, "--gate", gate, "--protect", "README.md", "--out", str(export))
        with patch.object(rt.runner, "run_turn", return_value=TurnResult(True, 0, raw_text='{"intent_aligned":true}')):
            denied = self._local_bbx(rt, *review_args, "--focus", "Review standalone", expected_code=1)
        self.assertEqual(denied["code"], "INVALID_REVIEW_REPORT")
        self.assertFalse(export.exists())
        [status] = self._local_bbx(rt, "status", str(repo))["branches"]
        self.assertFalse(status["configured"])
        self.assertEqual(status["review_status"], "UNREVIEWED")
        self.assertIsNone(status["latest_review"])

        def turn(request: TurnRequest) -> TurnResult:
            envelope = json.loads(request.prompt)
            self.assertEqual(envelope["plan"], str(plan))
            self.assertEqual(envelope["gate"], gate)
            self.assertEqual(envelope["protect"], ["README.md"])
            self.assertNotIn("goal", envelope)
            self.assertNotIn("prior_review", envelope)
            return TurnResult(True, 0, raw_text='{"verdict":"PASS","intent_aligned":true}')

        with patch.object(rt.runner, "run_turn", side_effect=turn):
            accepted = self._local_bbx(rt, *review_args, "--plan", str(plan))
        self.assertEqual((accepted["round"], accepted["verdict"], accepted["out"]), (1, "PASS", str(export)))
        self.assertEqual(Path(accepted["out_path"]).read_bytes(), export.read_bytes())

    def test_old_batches_land_by_actual_changes_after_protection_upsert(self) -> None:
        repo = self.tmp / "upsert"
        init_repo(repo, {"README.md": "locked\n", "held.txt": "held\n", "frozen.txt": "reserved\n"})
        rt = build_runtime(config_dir=self.cfg_dir, log_dir=self.log_dir)
        branch = "feat/upsert"
        branch_args = ("branch", str(repo), "--branch", branch, "--goal", "Deliver", "--gate", "true")
        self._local_bbx(rt, *branch_args, "--protect", "held.txt")

        def batch(run_id, *paths):
            return rt.occ.batch_init(repo, branch=branch, run_id=run_id, slices=[
                {"slice_id": sid, "verify_cmd": "true", "scope": {"allowed": [name], "protected": ["README.md"]}}
                for sid, name in paths
            ])

        def worker(request):
            payload = json.loads(request.prompt)
            filename, = payload["scope"]["allowed"]
            cwd = Path(request.cwd)
            (cwd / filename).write_text("delivered\n", encoding="utf-8")
            commit_file(cwd, filename)
            return TurnResult(True, 0, worker_state="completed")

        batch("safe", ("one", "safe.txt"))
        batch("blocked", ("one", "frozen.txt"))
        batch("repair", ("one", "repair.txt"), ("two", "other.txt"))
        with patch.object(rt.runner, "run_turn", side_effect=worker):
            for run_id in ("safe", "blocked"):
                self.assertTrue(rt.occ.run_slice(repo, run_id, "one", auto_stage=True)["staged"])
        updated = self._local_bbx(rt, *branch_args, "--protect", "held.txt,frozen.txt")
        child = Path(updated["child_wt"])
        login = f"[SUBAGENT_LOCK role=squad_lead branch={branch} repo={repo} protect=README.md]"

        def decision(tool, **args):
            code, out = self._run_hook("PreToolUse", json.dumps({
                "cwd": str(child), "lastUserInput": login,
                "toolCall": {"name": tool, "args": {"repo": str(repo), **args}},
            }))
            self.assertEqual(code, 0, out)
            return json.loads(out)["decision"]

        for run_id in ("safe", "blocked"):
            self.assertEqual(decision("bbx_status", run_id=run_id), "allow")
            self.assertEqual(decision("bbx_land_batch", run_id=run_id), "allow")
        self.assertEqual(decision("bbx_status", run_id="unknown"), "deny")
        self.assertTrue(self._local_bbx(rt, "land-batch", str(repo), "safe")["advanced"])
        blocked = self._local_bbx(rt, "land-batch", str(repo), "blocked", expected_code=1)
        self.assertEqual(blocked["code"], "GIT_FENCE_DENY")
        self.assertEqual((child / "frozen.txt").read_text(encoding="utf-8"), "reserved\n")

        update = {"run_id": "repair", "slice_id": "one"}
        self.assertEqual(decision("bbx_update_spec", **update, patch={"verify_cmd": "true"}), "deny")
        patch_scope = {"scope": {"allowed": ["repair.txt"], "protected": ["README.md", "frozen.txt"]}}
        self.assertEqual(decision("bbx_update_spec", **update, patch=patch_scope), "allow")
        self._local_bbx(rt, "update-spec", str(repo), "repair", "one", "--patch", json.dumps(patch_scope))
        self.assertEqual(decision("bbx_update_spec", **update, patch={"verify_cmd": "true"}), "allow")
        self.assertEqual(decision("bbx_update_spec", run_id="repair", slice_id="two",
                                  patch={"verify_cmd": "true"}), "deny")

    def test_exec_and_review_exports_cannot_replace_an_archived_report(self) -> None:
        repo = self.tmp / "archive"
        init_repo(repo)
        rt = build_runtime(config_dir=self.cfg_dir, log_dir=self.log_dir)
        branch_args = (str(repo), "--branch", "feat/archive")
        self._local_bbx(rt, "branch", *branch_args, "--goal", "Deliver", "--gate", "true")
        self.enterContext(patch("tempfile.tempdir", str(self.tmp)))
        with patch.object(rt.runner, "run_turn", return_value=TurnResult(
            True, 0, raw_text='{"verdict":"PASS","intent_aligned":true}',
        )) as run:
            record = self._local_bbx(rt, "review", *branch_args)
            archive = Path(record["out_path"])
            report = archive.read_bytes()
            alias = self.tmp / "reports"
            alias.symlink_to(archive.parent.parent, target_is_directory=True)
            for output in (archive, alias / archive.parent.name / archive.name):
                with self.subTest(output=output):
                    for args in (("exec", str(repo), "--prompt-text", "Export"), ("review", *branch_args)):
                        result = self._local_bbx(rt, *args, "--out", str(output), expected_code=2)
                        self.assertEqual(result["code"], "HOST_PATH_DISALLOWED")
            run.assert_called_once()
            self.assertEqual(archive.read_bytes(), report)

    def test_slices_file_merges_protect_and_rejects_disallowed_verify_commands(self) -> None:
        repo = self.tmp / "file-batch"
        init_repo(repo)
        slices_file = self.tmp / "slices.json"
        flat = {"intent": "SLICE_TARGET=one.txt", "scope": {"allowed": ["one.txt"], "protected": ["one.md"]}}
        nested = {"intent": "SLICE_TARGET=two.txt", "scope": {"allowed": ["two.txt"], "protected": ["two.md"]}}
        slices = [{"slice_id": "one", **flat}, {"slice_id": "two", "spec": nested}]
        slices_file.write_text(json.dumps(slices), encoding="utf-8")
        code, work = self._run_bbx(
            "work", str(repo), "--branch", "feat/file", "--slices-file", str(slices_file),
            "--protect", "README.md,one.md,README.md", "--verify-cmd", "true",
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
