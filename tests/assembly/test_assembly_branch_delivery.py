"""Branch and Plan tree delivery, review repair, merge cleanup, and exec receipts."""

from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from stat import S_IMODE
from threading import Barrier
from unittest.mock import patch

from assembly.bbx_cli import main as bbx_main
from contracts.ports.runner_contract import TurnRequest, TurnResult
from tests.assembly import _assembly_test_base
from tests.assembly.fixtures import commit, git, ledger_rows
from tests.assembly.test_assembly_branch_review import ISSUES, PASS
from tests.contracts._occ_test_base import complete


class AssemblyBranchDeliveryTests(_assembly_test_base.RuntimeTestBase):
    def test_branch_plan_submit_review_repair_sync_and_cleanup(self) -> None:
        repo = self.tmp / "delivery"
        base = self.init_repo(repo, {"README.md": "original\n", "frozen.txt": "reserved\n"})
        session = self.home / ".gemini/antigravity/brain/delivery"
        session.mkdir(parents=True)
        plan = session / "plan.md"
        plan.write_text("Deliver feature.txt with a checked result.\n", encoding="utf-8")
        rt = self.runtime
        args = (str(repo), "--branch", "feat/delivery")
        gate = "test -s feature.txt"
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home)}))
        branch = self._local_bbx(rt, "branch", *args, "--plan", str(plan), "--gate", gate,
                                 "--protect", '["README.md"]')
        child = Path(branch["child_wt"])
        self.assertEqual(branch["contract"]["agy_session_dir"], str(session))
        self.assertEqual(branch["contract"]["plan"], str(plan))
        payloads = []

        def turn(request: TurnRequest, *, request_id: str | None = None) -> TurnResult:
            envelope = json.loads(request.prompt)
            cwd = Path(request.cwd)
            payloads.append(envelope)
            if request.sandbox == "worktree":
                self.assertEqual(envelope["plan"], str(plan))
                self.assertNotIn("goal", envelope)
                self.assertNotIn("gate", envelope)
                self.assertEqual(envelope["verify_cmd"], gate)
                prior = envelope.get("prior_review")
                text = "fixed" if prior else "draft"
                if prior:
                    self.assertEqual(json.loads(Path(prior).read_bytes())["verdict"], "ISSUES_FOUND")
                (cwd / "feature.txt").write_text(text + "\n", encoding="utf-8")
                return complete(request, "feature.txt")
            self.assertEqual(request.sandbox, "cow")
            self.assertNotEqual(cwd, child)
            self.assertEqual(git(cwd, "rev-parse", "HEAD").stdout.strip(), envelope["head_sha"])
            self.assertEqual(git(cwd, "rev-parse", "refs/heads/main").stdout.strip(), envelope["main_base_sha"])
            self.assertIn("1 file changed", envelope["diff_stat"])
            self.assertEqual(envelope["objective"]["plan"], str(plan))
            self.assertEqual(envelope["preflight_checks"]["gate_verified"]["command"], gate)
            self.assertIn("strictly read-only", request.instructions)
            self.assertIn("verdict", request.output_schema["required"])
            return PASS if (cwd / "feature.txt").read_text().strip() == "fixed" else ISSUES

        with patch.object(rt.runner, "run_turn", side_effect=turn):
            initial = self._submit_wait(*args, "--request-id", "initial", "--allow", "feature.txt", "--verify-cmd", gate)
            first = self._local_bbx(rt, "review", *args)
            self.assertEqual((first["verdict"], first["round"], first["repo_head_sha"], first["main_base_sha"]),
                             ("ISSUES_FOUND", 1, initial["landed_oid"], base))
            report = session / "scratch" / "bbx-reviews" / branch["instance_id"] / "r1.json"
            self.assertEqual(first["out"], str(report))
            self.assertEqual(S_IMODE(report.stat().st_mode), 0o400)
            fixed = self._submit_wait(*args, "--request-id", "fixed", "--allow", "feature.txt", "--verify-cmd", gate)
            second = self._local_bbx(rt, "review", *args)
            self.assertEqual((second["verdict"], second["round"], second["repo_head_sha"]), ("PASS", 2, fixed["landed_oid"]))
            self.assertEqual(payloads[2]["prior_review"], str(report))
            self.assertEqual(payloads[3]["scope"]["prior_review"], str(report))
            self.assertEqual(second["review_mode"], "incremental")
            self.assertEqual(second["prior_reviewed_sha"], first["reviewed_sha"])
            self.assertEqual(payloads[3]["scope"]["diff_range"], f"{first['reviewed_sha']}..{fixed['landed_oid']}")

            (repo / "upstream.txt").write_text("upstream\n", encoding="utf-8")
            git(repo, "add", "upstream.txt")
            main = commit(repo, "-m", "Advance main")
            [status] = self._local_bbx(rt, "status", str(repo))["branches"]
            self.assertEqual(status["review_status"], "MAIN_DRIFTED")
            git(child, "merge", "--no-edit", "main")
            third = self._local_bbx(rt, "review", *args)
            self.assertEqual((third["verdict"], third["round"], third["main_base_sha"]), ("PASS", 3, main))
            self.assertEqual(third["repo_head_sha"], git(child, "rev-parse", "HEAD").stdout.strip())
            self.assertTrue(third["skipped_llm"])
            self.assertTrue(third["gate_only_refresh"])
            self.assertEqual(len(payloads), 4)

        merged = self._local_bbx(rt, "merge-main", str(repo), "feat/delivery", third["repo_head_sha"], "--cleanup")
        self.assertTrue(merged["ok"])
        self.assertEqual(git(repo, "rev-parse", "HEAD").stdout.strip(), third["repo_head_sha"])
        self.assertFalse(child.exists())
        self.assertEqual(self._local_bbx(rt, "status", str(repo))["branches"], [])
        self.assertEqual(sorted(path.name for path in report.parent.glob("r*.json")), ["r1.json", "r2.json", "r3.json"])

    def test_exec_and_review_exports_cannot_replace_an_archived_report(self) -> None:
        repo = self.tmp / "archive"
        self.init_repo(repo)
        rt = self.runtime
        branch_args = (str(repo), "--branch", "feat/archive")
        self._local_bbx(rt, "branch", *branch_args, "--goal", "Deliver", "--gate", "true")
        self.enterContext(patch("tempfile.tempdir", str(self.tmp)))
        with patch.object(rt.runner, "run_turn", return_value=PASS) as run:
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


class AssemblyPlanTreeTests(_assembly_test_base.RuntimeTestBase):
    def cli(self, *args: str, expected_code: int = 0) -> dict:
        return self._local_bbx(self.runtime, *args, expected_code=expected_code)

    def parallel_cli(self, command: str, arguments: list[tuple[str, ...]]) -> list[dict]:
        # The CLI normally writes to shared stdout. Capture its receipts independently of output order.
        with patch("assembly.bbx_cli._emit") as emit, ThreadPoolExecutor(max_workers=2) as executor:
            codes = list(executor.map(lambda args: bbx_main((command, *args), container=self.runtime), arguments))
        receipts = [call.args[0] for call in emit.call_args_list]
        self.assertEqual(codes, [0, 0], receipts)
        return receipts

    def test_parallel_children_review_sync_merge_and_gc(self) -> None:
        repo = self.tmp / "plan-tree"
        main_sha = self.init_repo(repo)
        self.enterContext(patch("tempfile.tempdir", str(self.tmp)))
        trunk = "feat/plan"
        trunk_ref = f"refs/heads/{trunk}"
        trunk_args = (str(repo), "--branch", trunk)
        gate = "test -s left.txt && test -s right.txt"
        trunk_wt = Path(self.cli("branch", *trunk_args, "--goal", "Integrate both outputs", "--gate", gate)["child_wt"])

        names = {side: f"{trunk}--{side}" for side in ("left", "right")}
        checkouts = {}
        branch_args = {}
        for side, branch in names.items():
            args = branch_args[side] = (str(repo), "--branch", branch)
            registration = ("--goal", f"Deliver {side}.txt", "--gate", f"test -s {side}.txt")
            child = self.cli("branch", *args, *registration, "--base", trunk)
            self.assertEqual(child["contract"]["base_ref"], trunk_ref)
            checkouts[side] = Path(child["child_wt"])
            unchanged = self.cli("branch", *args, *registration)
            self.assertEqual(unchanged["instance_id"], child["instance_id"])
            self.assertEqual(unchanged["contract"]["base_ref"], trunk_ref)
        rejected = self.cli("branch", *branch_args["left"], "--goal", "Deliver left.txt",
                            "--gate", "true", "--base", "main", expected_code=1)
        self.assertEqual(rejected["code"], "BASE_BRANCH_IMMUTABLE")

        workers_ready = Barrier(2)

        def deliver(request: TurnRequest, *, request_id: str | None = None) -> TurnResult:
            prompt = json.loads(request.prompt)
            [filename] = prompt["scope"]["allowed"]
            cwd = Path(request.cwd)
            workers_ready.wait(timeout=5)
            (cwd / filename).write_text("delivered\n", encoding="utf-8")
            return complete(request, filename)

        with patch.object(self.runtime.runner, "run_turn", side_effect=deliver):
            with patch("assembly.bbx_cli.launch_jobs"):
                results = self.parallel_cli("submit", [
                    (*args, "--request-id", side, "--verify-cmd", f"test -s {side}.txt", "--allow", f"{side}.txt")
                    for side, args in branch_args.items()
                ])
            with ThreadPoolExecutor(max_workers=2) as pool:
                jobs = [pool.submit(self._run_ticket, repo, result["tickets"][0]) for result in results]
                for job in jobs:
                    job.result()
        heads = {branch: self.cli("wait", *branch_args[side], "--timeout-sec", "0")["landed_oid"]
                 for side, branch in names.items()}
        workers = set()
        graphs = set()
        journals = set()
        for submitted in results:
            run = self.cli("status", str(repo), submitted["run_id"])["run"]
            worker = Path(run["slices"]["s1"]["wt_real"])
            workers.add(worker)
            store = git(worker, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
            graphs.add(Path(store).parent)
            journals.add(repo / ".git/bbx/jj" / f"{run['instance_id']}.json")
        self.assertEqual(len(graphs), 2)

        def review_child(request: TurnRequest) -> TurnResult:
            prompt = json.loads(request.prompt)
            self.assertEqual(prompt["base_ref"], trunk_ref)
            self.assertEqual(prompt["base_sha"], main_sha)
            self.assertEqual(prompt["main_base_sha"], main_sha)
            self.assertEqual(prompt["head_sha"], heads[prompt["branch"]])
            self.assertEqual(git(Path(request.cwd), "rev-parse", trunk_ref).stdout.strip(), main_sha)
            self.assertTrue(prompt["preflight_checks"]["gate_verified"]["ok"])
            self.assertEqual(prompt["review_mode"], "subbranch")
            return PASS

        with patch.object(self.runtime.runner, "run_turn", side_effect=review_child) as model:
            reviews = self.parallel_cli("review", list(branch_args.values()))
        self.assertEqual(model.call_count, 2)
        self.assertEqual({review["reviewed_sha"] for review in reviews}, set(heads.values()))

        left_head, right_head = (heads[names[side]] for side in ("left", "right"))
        child_merge_call = {"name": "bbx_merge_branch", "args": {
            "repo": str(repo), "branch": names["left"], "verified_sha": left_head, "cleanup": True,
        }}
        for cwd, login, decision in (
            (repo, "Proceed", "allow"),
            (checkouts["left"], f'[SUBAGENT_LOCK role=squad_lead branch={names["left"]} repo="{repo}"]', "deny"),
        ):
            reply = self._pre_tool_decision(self.runtime, {
                "cwd": str(cwd), "lastUserInput": login, "toolCall": child_merge_call,
            })
            self.assertEqual(reply["decision"], decision, reply)

        for command, branch, head, error in (
            ("merge-main", names["left"], left_head, "SUBBRANCH_USE_MERGE_BRANCH"),
            ("merge-branch", trunk, main_sha, "NOT_A_SUBBRANCH"),
            ("merge-branch", names["left"], main_sha, "CHILD_SHA_MISMATCH"),
        ):
            with self.subTest(command=command, branch=branch, error=error):
                self.assertEqual(self.cli(command, str(repo), branch, head, expected_code=1)["code"], error)

        left_merge = self.cli("merge-branch", str(repo), names["left"], left_head, "--cleanup")
        self.assertEqual(left_merge["dest_ref"], trunk_ref)
        self.assertTrue(left_merge["merged_child"]["review_passed"])
        self.assertFalse(checkouts["left"].exists())
        self.assertEqual(git(trunk_wt, "rev-parse", "HEAD").stdout.strip(), left_head)
        self.assertEqual(git(repo, "rev-parse", "HEAD").stdout.strip(), main_sha)
        before_post = ledger_rows(self.log_dir)
        self.assertEqual(self._local_hook(self.runtime, "PostToolUse", json.dumps({
            "conversationId": "plan-tree", "cwd": str(repo), "toolCall": child_merge_call,
            "toolResult": {"isError": False, "content": [{"type": "text", "text": json.dumps(left_merge)}]},
        })), (0, ""))
        self.assertEqual(ledger_rows(self.log_dir), before_post)

        right_login = f'[SUBAGENT_LOCK role=squad_lead branch={names["right"]} repo="{repo}"]'
        sync_decision = self._pre_tool_decision(self.runtime, {
            "cwd": str(checkouts["right"]), "lastUserInput": right_login,
            "toolCall": {"name": "run_command", "args": {"commandLine": f"git merge --no-edit {trunk}"}},
        })
        self.assertEqual(sync_decision["decision"], "allow", sync_decision)
        with patch.object(self.runtime.runner, "run_turn") as model:
            failed = self.cli("review", *trunk_args, "--gate", "true", expected_code=1)
            self.assertEqual(failed["reason"], "REVIEW_GATE_FAILED")
            self.assertNotIn("out_path", failed)
            model.assert_not_called()
        git(checkouts["right"], "merge", "--no-edit", trunk)
        with patch.object(self.runtime.runner, "run_turn", return_value=PASS) as model:
            synced = self.cli("review", *branch_args["right"])
            model.assert_called_once()
        self.assertEqual(synced["review_mode"], "incremental")
        self.assertFalse(synced["gate_only_refresh"])
        self.assertEqual((synced["base_ref"], synced["base_sha"]), (trunk_ref, left_head))

        final_head = synced["reviewed_sha"]
        right_merge = self.cli("merge-branch", str(repo), names["right"], final_head, "--cleanup")
        self.assertTrue(right_merge["merged_child"]["review_passed"])
        self.assertFalse(checkouts["right"].exists())
        self.assertEqual(git(trunk_wt, "rev-parse", "HEAD").stdout.strip(), final_head)
        self.assertEqual(self.cli("gc", str(repo), "--apply")["removed_clones"], [])
        self.assertTrue(all((graph / ".git/objects").is_dir() for graph in graphs))
        self.assertTrue(all(journal.is_file() for journal in journals))

        with patch.object(self.runtime.runner, "run_turn", return_value=PASS) as model:
            aggregate = self.cli("review", *trunk_args)
            model.assert_called_once()
        prompt = json.loads(model.call_args.args[0].prompt)
        self.assertEqual(aggregate["review_mode"], "trunk_seam")
        self.assertFalse(aggregate["gate_only_refresh"])
        self.assertEqual((aggregate["base_ref"], aggregate["base_sha"]), ("refs/heads/main", main_sha))
        self.assertEqual((aggregate["verdict"], aggregate["reviewed_sha"]), ("PASS", final_head))
        self.assertEqual(prompt["objective"]["branch_goal"], "Integrate both outputs")
        self.assertEqual(prompt["scope"]["changed_files"], [])
        self.assertEqual(len(prompt["scope"]["merged_children"]), 2)
        self.assertEqual(prompt["preflight_checks"]["gate_verified"]["command"], gate)

        for options in (("--focus", "Review integration"), ("--protect", "README.md")):
            with self.subTest(options=options), patch.object(self.runtime.runner, "run_turn", return_value=PASS) as model:
                full = self.cli("review", *trunk_args, *options)
                model.assert_called_once()
                self.assertFalse(full["gate_only_refresh"])

        new_goal = "Integrate both outputs and verify the revised objective"
        updated = self.cli("branch", *trunk_args, "--goal", new_goal, "--gate", gate)
        self.assertEqual(updated["contract_version"], aggregate["contract_version"] + 1)
        with patch.object(self.runtime.runner, "run_turn", return_value=PASS) as model:
            revised = self.cli("review", *trunk_args)
            model.assert_called_once()
            self.assertEqual(json.loads(model.call_args.args[0].prompt)["objective"]["branch_goal"], new_goal)
        self.assertFalse(revised["gate_only_refresh"])
        self.assertEqual(revised["contract_version"], updated["contract_version"])

        approval = self._pre_tool_decision(self.runtime, {
            "cwd": str(repo), "lastUserInput": "Proceed",
            "toolCall": {"name": "bbx_merge_main", "args": {
                "repo": str(repo), "branch": trunk, "verified_sha": final_head, "cleanup": True,
            }},
        })
        self.assertEqual(approval["decision"], "force_ask")
        merged = self.cli("merge-main", str(repo), trunk, final_head, "--cleanup")
        self.assertEqual(merged["dest_ref"], "refs/heads/main")
        self.assertFalse(trunk_wt.exists())
        self.assertEqual(git(repo, "rev-parse", "HEAD").stdout.strip(), final_head)
        self.assertEqual(self.cli("status", str(repo))["branches"], [])
        collected = self.cli("gc", str(repo), "--apply")
        self.assertEqual(set(map(Path, collected["removed_clones"])), workers)
        self.assertEqual(set(map(Path, collected["removed_graphs"])), graphs)
        self.assertFalse(any(path.exists() for path in workers | graphs | journals))
        actions = [row["action"] for row in ledger_rows(self.log_dir) if row["action"].startswith("merge_")]
        self.assertEqual(actions, ["merge_branch", "merge_branch", "merge_main"])

    def test_merge_blocks_reviewed_child_changes_to_trunk_protected_path(self) -> None:
        repo = self.tmp / "protected-tree"
        self.init_repo(repo)
        self.enterContext(patch("tempfile.tempdir", str(self.tmp)))
        trunk_args = (str(repo), "--branch", "feat/tree")
        child_args = (str(repo), "--branch", "feat/tree--child")
        self.cli("branch", *trunk_args, "--goal", "Integrate", "--gate", "true", "--protect", "README.*")
        child = Path(self.cli("branch", *child_args, "--base", "feat/tree",
                              "--goal", "Update README", "--gate", "true")["child_wt"])
        (child / "README.md").write_text("Updated by child\n", encoding="utf-8")
        git(child, "add", "README.md")
        child_head = commit(child, "-m", "Update README")
        with patch.object(self.runtime.runner, "run_turn", return_value=PASS):
            self.cli("review", *child_args)
        with patch.object(self.runtime.runner, "run_turn") as model:
            denied = self.cli("merge-branch", str(repo), "feat/tree--child", child_head, expected_code=1)
            self.assertEqual(denied["code"], "GIT_FENCE_DENY")
            self.assertEqual(git(repo, "rev-parse", "feat/tree").stdout, git(repo, "rev-parse", "main").stdout)
            model.assert_not_called()

    def test_tree_review_covers_unreviewed_children_direct_changes_and_blockers(self) -> None:
        cases = ("unreviewed child", "alternate child plan", "direct trunk commit", "blocking trunk report")
        alternate_plan = self.tmp / "alternate.md"
        alternate_plan.write_text("Review a different objective.\n", encoding="utf-8")
        for case in cases:
            self.init_repo(self.tmp / case)
        self.enterContext(patch("tempfile.tempdir", str(self.tmp)))
        for case in cases:
            with self.subTest(case=case):
                repo = self.tmp / case
                trunk_args = (str(repo), "--branch", "feat/tree")
                child_args = (str(repo), "--branch", "feat/tree--child")
                trunk = Path(self.cli("branch", *trunk_args, "--goal", "Integrate", "--gate", "true")["child_wt"])
                child = Path(self.cli("branch", *child_args, "--base", "feat/tree",
                                      "--goal", "Deliver", "--gate", "true")["child_wt"])
                (child / "feature.txt").write_text("result\n", encoding="utf-8")
                git(child, "add", "feature.txt")
                child_head = commit(child, "-m", "Child change")
                if case == "alternate child plan":
                    with patch.object(self.runtime.runner, "run_turn", return_value=PASS):
                        alternate = self.cli("review", *child_args, "--plan", str(alternate_plan))
                    self.assertEqual(alternate["verdict"], "PASS")
                    self.assertFalse(alternate["frozen_objective_reviewed"])
                credited = case not in ("unreviewed child", "alternate child plan")
                if credited:
                    with patch.object(self.runtime.runner, "run_turn", return_value=PASS):
                        reviewed = self.cli("review", *child_args)
                    self.assertTrue(reviewed["frozen_objective_reviewed"])
                    self.assertEqual((reviewed["verdict"], reviewed["reviewed_sha"]), ("PASS", child_head))
                merged = self.cli("merge-branch", str(repo), "feat/tree--child", child_head)
                self.assertIs(merged["merged_child"]["review_passed"], credited)
                self.assertEqual(git(trunk, "rev-parse", "HEAD").stdout.strip(), child_head)
                if case == "direct trunk commit":
                    (trunk / "direct.txt").write_text("unreviewed\n", encoding="utf-8")
                    git(trunk, "add", "direct.txt")
                    git(trunk, "commit", "-m", "Direct trunk change")
                if case == "blocking trunk report":
                    with patch.object(self.runtime.runner, "run_turn", return_value=ISSUES):
                        blocked = self.cli("review", *trunk_args, "--focus", "Inspect integration")
                    self.assertEqual(blocked["verdict"], "ISSUES_FOUND")
                    with patch.object(self.runtime.runner, "run_turn", return_value=PASS) as model:
                        alternate = self.cli("review", *trunk_args, "--plan", str(alternate_plan))
                        model.assert_called_once()
                    self.assertEqual(alternate["reviewed_sha"], blocked["reviewed_sha"])
                    self.assertEqual(alternate["verdict"], "PASS")
                    self.assertFalse(alternate["frozen_objective_reviewed"])
                with patch.object(self.runtime.runner, "run_turn", return_value=PASS) as model:
                    full = self.cli("review", *trunk_args)
                    model.assert_called_once()
                self.assertFalse(full["gate_only_refresh"])
                scope = json.loads(model.call_args.args[0].prompt)["scope"]
                if not credited:
                    self.assertEqual(full["review_mode"], "trunk_final")
                    self.assertEqual(scope["unreviewed_children"], ["refs/heads/feat/tree--child"])
                    self.assertEqual(scope["changed_files"], ["feature.txt"])
                if case == "direct trunk commit":
                    self.assertEqual(full["review_mode"], "trunk_seam")
                    self.assertEqual(scope["changed_files"], ["direct.txt"])
                if case == "blocking trunk report":
                    self.assertTrue(full["frozen_objective_reviewed"])
                    with patch.object(self.runtime.runner, "run_turn", return_value=PASS) as model:
                        followup = self.cli("review", *trunk_args)
                        model.assert_called_once()
                    self.assertEqual(followup["review_mode"], "incremental")
                    self.assertEqual(followup["prior_reviewed_sha"], full["reviewed_sha"])


class AssemblyExecTests(_assembly_test_base.RuntimeTestBase):
    def test_exec_limits_session_guidance_to_explicit_references(self) -> None:
        repo = self.tmp / "audit"
        self.init_repo(repo)
        session = self.home / ".gemini/antigravity/brain/audit"
        session.mkdir(parents=True)
        instructions = self.tmp / "instructions.txt"
        instructions.write_text("Check the plan.", encoding="utf-8")
        rt = self.runtime
        with patch.dict(os.environ, {"HOME": str(self.home)}), patch.object(
            rt.runner, "run_turn", return_value=TurnResult(True, 0, raw_text="Reviewed"),
        ) as model:
            self._local_bbx(
                rt, "exec", str(repo), "--prompt-text", "Review", "--agy-session", session.name,
                "--instructions", str(instructions),
            )
        guidance, original = model.call_args.args[0].instructions.split("\n", 1)
        self.assertIn(f"plan artifacts and scratch/ reports explicitly referenced under {session.resolve()}", guidance)
        self.assertIn("strictly read-only; never modify them or read .system_generated/logs/", guidance)
        self.assertNotIn("AGY session context is in", guidance)
        self.assertEqual(original, "Check the plan.")

    def test_exec_receipt_anchors_the_checkout_and_writes_output_safely(self) -> None:
        repo = self.tmp / "audit"
        main_sha = self.init_repo(repo)
        child = self.tmp / "audit-child"
        git(repo, "worktree", "add", "-b", "feat/audit", str(child))
        expected = commit(child, "--allow-empty", "-m", "feat: audit target")
        self.assertNotEqual(expected, main_sha)
        out = self.tmp / "reports" / "audit.txt"
        rt = self.runtime
        for sandbox in ("readonly", "cow"):
            turn = TurnResult(True, 0, raw_text=f"Review from {sandbox}")
            with self.subTest(sandbox=sandbox), patch.object(rt.runner, "run_turn", return_value=turn):
                receipt = self._local_bbx(
                    rt, "exec", str(child), "--prompt-text", "Review", "--sandbox", sandbox, "--out", str(out),
                )
                self.assertEqual(receipt["repo_head_sha"], expected)
                self.assertEqual(receipt["out"], str(out))
                self.assertEqual(receipt["raw_text"], turn.raw_text)
                self.assertTrue(out.is_file())
                self.assertEqual(out.read_text(encoding="utf-8"), turn.raw_text)
                self.assertEqual(list(out.parent.iterdir()), [out])

        target = self.tmp / "untouched.txt"
        target.write_text("original", encoding="utf-8")
        out.unlink()
        out.symlink_to(target)
        with patch.object(rt.runner, "run_turn", return_value=TurnResult(True, 0, raw_text="Review")):
            receipt = self._local_bbx(
                rt, "exec", str(child), "--prompt-text", "Review", "--out", str(out), expected_code=1,
            )
        self.assertEqual(receipt["code"], "OUTPUT_WRITE_FAILED", receipt)
        self.assertTrue(out.is_symlink())
        self.assertEqual(target.read_text(encoding="utf-8"), "original")

    def test_exec_receipt_flags_readonly_head_drift_and_keeps_cow_pinned(self) -> None:
        repo = self.tmp / "drift"
        self.init_repo(repo)
        rt = self.runtime

        def advance_during_turn(request: TurnRequest) -> TurnResult:
            git(repo, "commit", "--allow-empty", "-m", "Concurrent change")
            return TurnResult(True, 0, raw_text=git(Path(request.cwd), "rev-parse", "HEAD").stdout.strip())

        for sandbox in ("readonly", "cow"):
            with self.subTest(sandbox=sandbox):
                before = git(repo, "rev-parse", "HEAD").stdout.strip()
                with patch.object(rt.runner, "run_turn", side_effect=advance_during_turn):
                    receipt = self._local_bbx(rt, "exec", str(repo), "--prompt-text", "Review", "--sandbox", sandbox)
                after = git(repo, "rev-parse", "HEAD").stdout.strip()
                self.assertNotEqual(after, before)
                if sandbox == "readonly":
                    self.assertEqual(receipt["raw_text"], after)
                    self.assertIsNone(receipt["repo_head_sha"])
                    self.assertIs(receipt["head_drifted"], True)
                else:
                    self.assertEqual(receipt["raw_text"], before)
                    self.assertEqual(receipt["repo_head_sha"], before)
                    self.assertFalse(receipt.get("head_drifted"))
