"""Exercise workspace isolation, manifest delivery and reviewed merges through the CLI."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
from threading import Barrier
from unittest.mock import patch

from assembly.bbx_cli import main as bbx_main
from contracts.runner_contract import DeliverableItem, TurnRequest, TurnResult
from tests.assembly._assembly_test_base import RuntimeTestBase
from tests.assembly.fixtures import commit, git


class OccScenarios(RuntimeTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home)))
        self.repo = self.tmp / "project"

    def cli(self, command: str, *args: str, expected_code: int = 0) -> dict:
        return self._local_bbx(self.runtime, command, str(self.repo), *args, expected_code=expected_code)

    def test_dispatch_requires_supported_jj_before_creating_workspaces(self) -> None:
        self.init_repo(self.repo)
        tools = self.tmp / "bin"
        tools.mkdir()
        (tools / "git").symlink_to(shutil.which("git"))
        with patch.dict(os.environ, PATH=str(tools)), patch.object(self.runtime.runner, "run_turn") as worker:
            for case in ("missing", "old"):
                with self.subTest(case=case):
                    if case == "old":
                        jj = tools / "jj"
                        jj.write_text("#!/bin/sh\necho 'jj 0.47.9'\n")
                        jj.chmod(0o755)
                    denied = self.cli("submit", "--request-id", case, "--allow", "result", "--branch", "feat/check",
                                      "--intent", "Add result", "--verify-cmd", "test -s result", expected_code=1)
                    self.assertEqual((denied["phase"], denied["code"]), ("worktree", "JJ_VERSION_UNSUPPORTED"))
                    worker.assert_not_called()
                    self.assertEqual(git(self.repo, "branch", "--list", "feat/check").stdout, "")
        self.assertFalse((self.repo / ".jj").exists())

    def test_repeated_slice_lands_on_new_base_while_retaining_first_draft(self) -> None:
        base = self.init_repo(self.repo, {
            "value": "initial\n",
            "Makefile": "check-fast:\n\ttest -f .git && test -d .jj\n\tgit diff --check\n\tgrep -qx $(VALUE) value\n",
        })
        drafts = []

        def worker(request: TurnRequest, *, request_id: str | None = None) -> TurnResult:
            draft = Path(request.cwd)
            drafts.append(draft)
            prompt = json.loads(request.prompt)
            self.assertEqual((prompt["run_id"], prompt["slice_id"], prompt["base_sha"]), (run_id, "s1", base))
            self.assertEqual(git(draft, "rev-parse", "HEAD").stdout.strip(), base)
            self.assertEqual((draft / "value").read_text(), previous + "\n")
            self.assertFalse((draft / "notes").exists())
            (draft / "notes").write_text(run_id)
            (draft / "value").write_text(run_id + "\n")
            check = subprocess.run(["make", "check-fast", f"VALUE={run_id}"], cwd=draft,
                                   capture_output=True, text=True, timeout=10)
            self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
            return TurnResult(True, 0, worker_state="completed", deliverables=(DeliverableItem("value", "modify"),))

        previous = "initial"
        with patch.object(self.runtime.runner, "run_turn", side_effect=worker):
            for run_id in ("first", "second"):
                waited = self._submit_wait(str(self.repo), "--branch", "feat/check", "--run-id", run_id,
                                           "--request-id", run_id, "--intent", "Update value", "--allow", "value",
                                           "--verify-cmd", f"grep -qx {run_id} value")
                run = self.cli("status", run_id)["run"]
                self.assertEqual(run["base_sha"], base)
                self.assertNotEqual(waited["landed_oid"], base)
                self.assertEqual(git(self.repo, "rev-parse", "feat/check").stdout.strip(), waited["landed_oid"])
                self.assertFalse((Path(run["child_wt"]) / ".jj").exists())
                timing = run["slices"]["s1"]["workspace_timing"]
                self.assertGreaterEqual(timing["lock_wait_ms"], 0)
                self.assertGreater(timing["workspace_add_ms"], 0)
                self.assertGreaterEqual(timing["worker_ready_ms"], timing["workspace_add_ms"])
                if run_id == "first":
                    self.assertGreater(timing["cold_init_ms"], 0)
                else:
                    self.assertEqual(timing["cold_init_ms"], 0)
                base, previous = waited["landed_oid"], run_id

        first, second = drafts
        self.assertNotEqual(first, second)
        self.assertEqual((first / "notes").read_text(), "first")
        self.assertEqual((first / "value").read_text(), "first\n")
        for name, draft in (("first", first), ("second", second)):
            root = subprocess.check_output(
                ["jj", "--ignore-working-copy", "workspace", "root", "--name", f"{name}__s1__g1"],
                cwd=second, text=True, timeout=10,
            )
            self.assertEqual(Path(root.strip()), draft)
        self.assertFalse((self.repo / ".jj").exists())

    def test_stage_and_land_only_manifest_operations(self) -> None:
        base = self.init_repo(self.repo, {
            "src/edit": "original\n", "src/delete": "obsolete\n", "src/old": "move me\n",
            "src/protected": "frozen\n",
        })
        manifest = (DeliverableItem("src/new", "add"), DeliverableItem("src/edit", "modify"),
                    DeliverableItem("src/delete", "delete"), DeliverableItem("src/moved", "rename", "src/old"))
        run = self.runtime.occ.batch_init(
            self.repo, branch="feat/files", run_id="files", slices=[{"slice_id": "s1", "spec": {
                "intent": "Update files", "scope": {"allowed": ["src/**"], "protected": ["src/protected"]},
                "verify_cmd": "test ! -e src/debug_junk.py && grep -qx frozen src/protected && test -s src/new",
            }}],
        )["run"]
        draft = Path(run["slices"]["s1"]["wt_real"]) / "src"

        def worker(request: TurnRequest, *, request_id: str | None = None) -> TurnResult:
            self.assertEqual(Path(request.cwd) / "src", draft)
            for path in ("edit", "new", "debug_junk.py", "protected"):
                (draft / path).write_text(f"draft {path}\n")
            (draft / "delete").unlink()
            (draft / "old").rename(draft / "moved")
            return TurnResult(True, 0, worker_state="completed", deliverables=manifest)

        with patch.object(self.runtime.runner, "run_turn", side_effect=worker):
            result = self.cli("run", "files", "s1", "--auto-stage")
        self.assertTrue(result["staged"] and result["verify"]["ok"])
        oid = result["staged_oid"]
        self.assertEqual(result["pinned_oid"], oid)
        self.assertEqual(git(self.repo, "rev-parse", result["staged_ref"]).stdout.strip(), oid)
        self.assertEqual(git(self.repo, "rev-list", "-1", "--parents", oid).stdout.split(), [oid, base])
        self.assertEqual(git(self.repo, "diff", "--no-renames", "--name-only", base, oid).stdout.splitlines(),
                         ["src/delete", "src/edit", "src/moved", "src/new", "src/old"])
        landed = self.cli("land-batch", "files")
        self.assertTrue(landed["advanced"])
        self.assertEqual(landed["landed_oid"], oid)
        child = Path(run["child_wt"])
        self.assertEqual(git(child, "rev-parse", "HEAD").stdout.strip(), oid)
        self.assertEqual({p.name: p.read_text() for p in (child / "src").iterdir()}, {
            "edit": "draft edit\n", "new": "draft new\n", "moved": "move me\n", "protected": "frozen\n",
        })
        self.assertEqual((draft / "debug_junk.py").read_text(), "draft debug_junk.py\n")
        self.assertEqual((draft / "protected").read_text(), "draft protected\n")
        self.assertEqual(git(draft, "check-ignore", "debug_junk.py", check=False).returncode, 1)

    def test_missing_protected_and_blocked_manifests_publish_nothing(self) -> None:
        base = self.init_repo(self.repo, {"src/protected": "frozen\n"})
        protected = DeliverableItem("src/protected", "modify")

        def worker(request: TurnRequest, *, request_id: str | None = None) -> TurnResult:
            (Path(request.cwd) / "src/new").write_text("draft\n")
            (Path(request.cwd) / protected.path).write_text("draft\n")
            return TurnResult(True, 0, worker_state=state, deliverables=manifest)

        for run_id, state, manifest, reason in (
            ("missing", "completed", (), "DELIVERABLES_MISSING"),
            ("protected", "completed", (DeliverableItem("src/new", "add"), protected), "PROTECTED_PATH"),
            ("blocked", "blocked", (), "WORKER_NOT_COMPLETED"),
        ):
            with self.subTest(run_id=run_id), patch.object(self.runtime.runner, "run_turn", side_effect=worker) as model:
                waited = self._submit_wait(
                    str(self.repo), "--branch", "feat/files", "--run-id", run_id, "--request-id", run_id,
                    "--max-attempts", "1", "--intent", "Update files", "--allow", "src/**", "--protect", protected.path,
                    "--verify-cmd", "test -s src/protected", expected_code=1,
                )
                self.assertEqual((waited["state"], waited["detail"]), ("ESCALATED", reason))
                [result] = self.cli("status", run_id)["run"]["slices"]["s1"]["rounds"]
                self.assertEqual(result["reason"], reason)
                self.assertNotIn("pinned_oid", result)
                self.assertFalse(result["staged"])
                if state == "blocked":
                    self.cli("update-spec", run_id, "s1", "--patch", json.dumps({"verify_cmd": "test -d src"}))
                    denied = self.cli("reverify", run_id, "s1", "--auto-stage", expected_code=1)
                    self.assertEqual(denied["code"], "NO_COMPLETED_CANDIDATE")
                model.assert_called_once()
                refs = git(self.repo, "for-each-ref", "refs/bbx/v10/imported", "refs/bbx/v10/staged")
                self.assertEqual(refs.stdout, "")
                self.assertEqual(git(self.repo, "rev-parse", "feat/files").stdout.strip(), base)

    def branch(self, name: str, gate: str, *options: str) -> Path:
        result = self.cli("branch", "--branch", name, "--goal", f"Deliver {name}", "--gate", gate, *options)
        self.assertEqual(result["coordinator"], "agy")
        return Path(result["child_wt"])

    @staticmethod
    def add_file(checkout: Path, name: str) -> str:
        (checkout / name).write_text(name + "\n")
        git(checkout, "add", name)
        return commit(checkout, "-m", f"Add {name}")

    def test_both_merges_require_registered_aligned_review_of_current_tip(self) -> None:
        base = self.init_repo(self.repo)
        self.enterContext(patch("tempfile.tempdir", str(self.tmp)))
        manual = self.tmp / "manual"
        git(self.repo, "worktree", "add", "-b", "feat/manual", str(manual))
        unregistered = self.add_file(manual, "manual")
        for command, error in (("merge-main", "CHILD_WORKTREE_REQUIRED"), ("merge-branch", "NOT_A_SUBBRANCH")):
            with self.subTest(command=command, case="unregistered"):
                denied = self.cli(command, "feat/manual", unregistered, expected_code=1)
                self.assertEqual(denied["code"], error)
                self.assertEqual(git(self.repo, "rev-parse", "main").stdout.strip(), base)

        self.branch("feat/parent", "test -s result")
        for command, dest, branch in (("merge-main", "main", "feat/direct"),
                                      ("merge-branch", "feat/parent", "feat/parent--child")):
            checkout = self.branch(branch, "test -s result", "--base", dest)
            head = self.add_file(checkout, "result")

            def reject(sha: str, code: str = "DELIVERY_REVIEW_REQUIRED") -> None:
                denied = self.cli(command, branch, sha, expected_code=1)
                self.assertEqual(denied["code"], code)
                self.assertEqual(git(self.repo, "rev-parse", dest).stdout.strip(), base)

            with self.subTest(command=command, case="unreviewed"):
                reject(head)
            for verdict, aligned in (("ISSUES_FOUND", True), ("PASS", False), ("PASS", True)):
                report = json.dumps({"verdict": verdict, "intent_aligned": aligned})
                with self.subTest(command=command, verdict=verdict, aligned=aligned):
                    turn = TurnResult(True, 0, raw_text=report)
                    with patch.object(self.runtime.runner, "run_turn", return_value=turn):
                        review = self.cli("review", "--branch", branch)
                    self.assertEqual((review["verdict"], review["intent_aligned"], review["reviewed_sha"]),
                                     (verdict, aligned, head))
                    if verdict != "PASS" or not aligned:
                        reject(head)
            with self.subTest(command=command, case="advanced"):
                advanced = self.add_file(checkout, "extra")
                reject(head, "CHILD_SHA_MISMATCH")
                reject(advanced)

    def test_agy_pre_tool_confirmation_only_for_main(self) -> None:
        base = self.init_repo(self.repo)
        for tool, branch, expected in (("bbx_merge_main", "feat/tree", "force_ask"),
                                       ("bbx_merge_branch", "feat/tree--left", "allow")):
            with self.subTest(tool=tool):
                decision = self._pre_tool_decision(self.runtime, {
                    "cwd": str(self.repo), "lastUserInput": "Proceed",
                    "toolCall": {"name": tool, "args": {
                        "repo": str(self.repo), "branch": branch, "verified_sha": base,
                    }},
                })
                self.assertEqual(decision["decision"], expected, decision)

    def test_parallel_child_reviews_parent_sync_and_single_trunk_gate(self) -> None:
        base = self.init_repo(self.repo)
        self.enterContext(patch("tempfile.tempdir", str(self.tmp)))
        trunk, left, right = "feat/tree", "feat/tree--left", "feat/tree--right"
        gate = "test -s left && test -s right"
        parent = self.branch(trunk, gate)
        first = self.branch(left, "test -s left", "--base", trunk)
        second = self.branch(right, "test -s right", "--base", trunk)
        heads = {left: self.add_file(first, "left"), right: self.add_file(second, "right")}
        ready = Barrier(2)

        def reviewer(request: TurnRequest) -> TurnResult:
            prompt = json.loads(request.prompt)
            self.assertTrue(prompt["gate_verified"]["ok"])
            self.assertEqual(prompt["base_sha"], base)
            self.assertEqual(prompt["head_sha"], heads[prompt["branch"]])
            ready.wait(timeout=5)
            return TurnResult(True, 0, raw_text='{"verdict":"PASS","intent_aligned":true}')

        def review(branch: str) -> int:
            return bbx_main(("review", str(self.repo), "--branch", branch), container=self.runtime)

        # Concurrent CLI calls share stdout. Capture their receipts before serialization.
        with patch.object(self.runtime.runner, "run_turn", side_effect=reviewer), patch("assembly.bbx_cli._emit") as emit:
            with ThreadPoolExecutor(max_workers=2) as pool:
                codes = list(pool.map(review, heads))
        reviews = [call.args[0] for call in emit.call_args_list]
        self.assertEqual(codes, [0, 0], reviews)
        self.assertEqual({row["reviewed_sha"] for row in reviews}, set(heads.values()))

        merged = self.cli("merge-branch", left, heads[left])
        self.assertTrue(merged["merged_child"]["review_passed"])
        self.assertEqual(git(parent, "rev-parse", "HEAD").stdout.strip(), heads[left])
        divergent = self.cli("merge-branch", right, heads[right], expected_code=1)
        self.assertEqual(divergent["code"], "NON_FAST_FORWARD")
        git(second, "merge", "--no-edit", trunk)
        tip = git(second, "rev-parse", "HEAD").stdout.strip()
        stale = self.cli("merge-branch", right, tip, expected_code=1)
        self.assertEqual(stale["code"], "DELIVERY_REVIEW_REQUIRED")

        with patch.object(self.runtime.runner, "run_turn") as model, patch.object(
            self.runtime.occ, "verify_checkout", wraps=self.runtime.occ.verify_checkout,
        ) as verify:
            refreshed = self.cli("review", "--branch", right)
            self.assertTrue(refreshed["gate_only_refresh"])
            self.assertEqual((refreshed["base_sha"], refreshed["reviewed_sha"]), (heads[left], tip))
            merged = self.cli("merge-branch", right, tip)
            self.assertTrue(merged["merged_child"]["review_passed"])
            self.assertEqual(git(parent, "rev-parse", "HEAD").stdout.strip(), tip)
            self.assertEqual(git(self.repo, "rev-parse", "HEAD").stdout.strip(), base)
            aggregate = self.cli("review", "--branch", trunk)
            self.assertTrue(aggregate["gate_only_refresh"])
            self.assertEqual((aggregate["verdict"], aggregate["reviewed_sha"]), ("PASS", tip))
            with patch("assembly.bbx_cli.confirm_merge") as confirm:
                final = self.cli("merge-main", trunk, tip)
                confirm.assert_not_called()
            self.assertEqual([call.args[1] for call in verify.call_args_list], ["test -s right", gate])
            model.assert_not_called()
        self.assertEqual(final["verified_sha"], tip)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD").stdout.strip(), tip)
