"""Exercise workspace isolation, manifest delivery and reviewed merges through the CLI."""

import json
import os
from pathlib import Path
from unittest.mock import patch

from contracts.ports.runner_contract import TurnRequest, TurnResult
from contracts.primitives.batch_edits import BatchEdit
from tests.assembly._assembly_test_base import ALIGNED_ISSUES, PASS, RuntimeTestBase
from tests.assembly.fixtures import commit, git


class OccScenarios(RuntimeTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home)))
        self.repo = self.tmp / "project"

    def cli(self, command: str, *args: str, expected_code: int = 0) -> dict:
        return self._local_bbx(self.runtime, command, str(self.repo), *args, expected_code=expected_code)

    def test_repeated_slice_uses_updated_base_and_preserves_first_candidate(self) -> None:
        base = self.init_repo(self.repo, {"value": "initial\n"})
        previous = "initial"
        candidates = []

        def worker(request: TurnRequest, *, request_id: str | None = None) -> TurnResult:
            self.assertEqual((request.role, request.sandbox), ("worker", "readonly"))
            self.assertFalse(list(Path(request.cwd).iterdir()))
            prompt = json.loads(request.prompt)
            self.assertEqual((prompt["run_id"], prompt["slice_id"], prompt["base_sha"]), (run_id, "s1", base))
            self.assertEqual(prompt["context"][0]["text"], f"1: {previous}\n")
            edit = BatchEdit("edit", "value", old=previous, new=run_id)
            return TurnResult(True, 0, worker_state="completed", edits=(edit,))

        with patch.object(self.runtime.runner, "run_turn", side_effect=worker):
            for run_id in ("first", "second"):
                waited = self._submit_wait(str(self.repo), "--branch", "feat/check", "--run-id", run_id,
                                           "--request-id", run_id, "--intent", "Update value", "--allow", "value",
                                           "--context-refs", "value:1-1", "--verify-cmd", f"grep -qx {run_id} value")
                run = self.cli("status", run_id)["run"]
                self.assertEqual(run["base_sha"], base)
                self.assertNotEqual(waited["landed_oid"], base)
                self.assertEqual(git(self.repo, "rev-parse", "feat/check").stdout.strip(), waited["landed_oid"])
                self.assertFalse(Path(run["slices"]["s1"]["wt_real"]).exists())
                candidates.append(waited["candidate_oid"])
                base, previous = waited["landed_oid"], run_id
        self.assertEqual([git(self.repo, "show", f"{oid}:value").stdout for oid in candidates], ["first\n", "second\n"])
        self.assertFalse((self.repo / ".jj").exists())

    def test_stage_and_land_only_manifest_operations(self) -> None:
        base = self.init_repo(self.repo, {
            "src/edit": "original\n", "src/delete": "obsolete\n", "src/old": "move me\n",
            "src/protected": "frozen\n",
        })
        edits = (BatchEdit("create", "src/new", new="draft new\n"),
                 BatchEdit("edit", "src/edit", old="original", new="draft edit"),
                 BatchEdit("delete", "src/delete"), BatchEdit("rename", "src/moved", from_path="src/old"))
        run = self.runtime.occ.batch_init(
            self.repo, branch="feat/files", run_id="files", slices=[{"slice_id": "s1", "spec": {
                "intent": "Update files", "scope": {"allowed": ["src/**"], "protected": ["src/protected"]},
                "verify_cmd": "test ! -e src/debug_junk.py && grep -qx frozen src/protected && test -s src/new",
            }}],
        )["run"]
        turn = TurnResult(True, 0, worker_state="completed", edits=edits)
        with patch.object(self.runtime.runner, "run_turn", return_value=turn):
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
        self.assertFalse(Path(run["slices"]["s1"]["wt_real"]).exists())

    def test_missing_protected_and_blocked_manifests_publish_nothing(self) -> None:
        base = self.init_repo(self.repo, {"src/protected": "frozen\n"})
        protected = BatchEdit("edit", "src/protected", old="frozen", new="draft")

        def worker(request: TurnRequest, *, request_id: str | None = None) -> TurnResult:
            return TurnResult(True, 0, worker_state=state, edits=edits)

        for run_id, state, edits, reason in (
            ("missing", "completed", (), "DELIVERABLES_MISSING"),
            ("protected", "completed", (BatchEdit("create", "src/new", new="draft"), protected), "PROTECTED_PATH"),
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

    def test_both_merges_require_registration_and_only_main_requires_fresh_aligned_review(self) -> None:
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
        child = "feat/parent--child"
        checkout = self.branch(child, "test -s result", "--base", "feat/parent")
        missing = self.add_file(checkout, "extra")
        denied = self.cli("merge-branch", child, missing, expected_code=1)
        self.assertEqual(denied["code"], "CHILD_GATE_FAILED")
        self.assertEqual(git(self.repo, "rev-parse", "feat/parent").stdout.strip(), base)
        head = self.add_file(checkout, "result")
        self.assertEqual(self.cli("merge-branch", child, missing, expected_code=1)["code"], "CHILD_SHA_MISMATCH")
        merged = self.cli("merge-branch", child, head)
        self.assertEqual(merged["merged_child"]["changed_files"], ["extra", "result"])

        branch = "feat/direct"
        checkout = self.branch(branch, "test -s result")
        head = self.add_file(checkout, "result")

        def reject(sha: str, code: str = "DELIVERY_REVIEW_REQUIRED") -> None:
            denied = self.cli("merge-main", branch, sha, expected_code=1)
            self.assertEqual(denied["code"], code)
            self.assertEqual(git(self.repo, "rev-parse", "main").stdout.strip(), base)

        reject(head)
        with patch.object(self.runtime.runner, "run_turn", return_value=ALIGNED_ISSUES):
            blocked = self.cli("review", "--branch", branch)
        self.assertEqual((blocked["verdict"], blocked["intent_aligned"], blocked["reviewed_sha"]),
                         ("ISSUES_FOUND", True, head))
        reject(head)

        invalid = TurnResult(True, 0, raw_text=json.dumps({**json.loads(PASS.raw_text), "intent_aligned": False}))
        with patch.object(self.runtime.runner, "run_turn", return_value=invalid):
            denied = self.cli("review", "--branch", branch, expected_code=1)
        self.assertEqual(denied["code"], "INVALID_REVIEW_REPORT")
        reject(head)

        with patch.object(self.runtime.runner, "run_turn", return_value=PASS):
            review = self.cli("review", "--branch", branch)
        self.assertEqual((review["verdict"], review["intent_aligned"], review["reviewed_sha"]),
                         ("PASS", True, head))
        self.assertEqual(review["round"], blocked["round"] + 1)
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

    def test_parallel_children_merge_without_review_then_single_trunk_gate_and_review(self) -> None:
        base = self.init_repo(self.repo)
        self.enterContext(patch("tempfile.tempdir", str(self.tmp)))
        trunk, left, right = "feat/tree", "feat/tree--left", "feat/tree--right"
        gate = "test -s left && test -s right"
        parent = self.branch(trunk, gate)
        first = self.branch(left, "test -s left", "--base", trunk)
        second = self.branch(right, "test -s right", "--base", trunk)
        heads = {left: self.add_file(first, "left"), right: self.add_file(second, "right")}
        with patch.object(self.runtime.runner, "run_turn", return_value=PASS) as model, patch.object(
            self.runtime.occ, "verify_checkout", wraps=self.runtime.occ.verify_checkout,
        ) as verify:
            merged = self.cli("merge-branch", left, heads[left])
            self.assertEqual(merged["merged_child"]["changed_files"], ["left"])
            self.assertEqual(git(parent, "rev-parse", "HEAD").stdout.strip(), heads[left])
            merged = self.cli("merge-branch", right, heads[right])
            tip = merged["main_after"]
            self.assertEqual(merged["verified_sha"], heads[right])
            self.assertEqual(merged["merged_child"]["merge_parents"], [heads[left], heads[right]])
            self.assertEqual(merged["merged_child"]["changed_files"], ["right"])
            self.assertEqual(git(parent, "rev-parse", "HEAD").stdout.strip(), tip)
            self.assertEqual(git(self.repo, "rev-parse", "HEAD").stdout.strip(), base)
            model.assert_not_called()
            aggregate = self.cli("review", "--branch", trunk)
            model.assert_called_once()
            request = model.call_args.args[0]
            self.assertTrue(request.multi_agent)
            prompt = json.loads(request.prompt)
            self.assertEqual(prompt["scope"]["merged_children"], [
                {"child_ref": "refs/heads/" + left, "verified_sha": heads[left], "parent_before": base,
                 "parent_after": heads[left], "changed_files": ["left"]},
                {"child_ref": "refs/heads/" + right, "verified_sha": heads[right], "parent_before": heads[left],
                 "parent_after": tip, "changed_files": ["right"]},
            ])
            self.assertEqual(prompt["scope"]["changed_files"], ["left", "right"])
            self.assertEqual(aggregate["review_mode"], "trunk_final")
            self.assertEqual((aggregate["verdict"], aggregate["reviewed_sha"]), ("PASS", tip))
            with patch("assembly.bbx_cli.confirm_merge") as confirm:
                final = self.cli("merge-main", trunk, tip)
                confirm.assert_not_called()
            self.assertEqual([call.args[1] for call in verify.call_args_list], [gate])
            model.assert_called_once()
        self.assertEqual(final["verified_sha"], tip)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD").stdout.strip(), tip)
