"""Blocked slice recovery through guarded snapshot commands."""

from __future__ import annotations

import json
from pathlib import Path
from shlex import join
from unittest.mock import patch

from tests.assembly import _assembly_test_base
from tests.assembly.fixtures import git, ledger_rows
from tests.assembly.test_assembly_branch_review import review_for_merge


class AssemblyBlockedRecoveryTests(_assembly_test_base.AssemblyTestBase):
    def test_snapshot_blocked_slice_recovery_and_pre_tool_guard(self) -> None:
        self.enterContext(patch.dict("os.environ", self._env()))
        rt = self.runtime
        repo = self.tmp / "blocked"
        start = self.init_repo(repo, {".gitignore": "node_modules/\ndist/\n"})
        branch, run_id, slice_id = "feat/blocked", "blocked", "s1"
        target = "ready.txt"
        verify_cmd = f"grep -qx 'delivered {target}' {target}"
        self._local_bbx(rt, "branch", str(repo), "--branch", branch,
                        "--goal", f"Deliver {target}", "--gate", verify_cmd)
        waited = self._submit_wait(
            str(repo), "--branch", branch, "--run-id", run_id, "--request-id", run_id,
            "--intent", f"SLICE_TARGET={target} BLOCK_WITH_IGNORED_ARTIFACTS",
            "--allow", target, "--verify-cmd", "./missing-verifier", expected_code=1,
        )
        self.assertEqual((waited["state"], waited["slice_id"]), ("ESCALATED", slice_id))
        status = self._local_bbx(rt, "status", str(repo), run_id, slice_id)
        [blocked] = status["run"]["slices"][slice_id]["rounds"]
        self.assertEqual((blocked["round_id"], blocked["turn"]["worker_state"]), ("r1", "blocked"))
        self.assertTrue(blocked["fence_ok"], blocked)
        self.assertFalse(blocked["staged"], blocked)
        pinned = blocked["pinned_oid"]
        self.assertEqual(blocked["delta_commits"], [pinned])
        self.assertEqual(blocked["touched_paths"], [target])
        self.assertEqual(git(repo, "rev-parse", "HEAD").stdout.strip(), start)

        wt = Path(status["run"]["slices"][slice_id]["wt_real"])
        child_wt = Path(status["run"]["child_wt"])
        self.assertEqual(child_wt.parent.name, "children")
        artifacts = ["node_modules/pkg/a.js", "node_modules/pkg/.gitignore", "packages/a/dist/out.js"]
        self.assertTrue(all((wt / path).is_file() for path in artifacts))
        self.assertEqual(git(wt, "check-ignore", "--", *artifacts).stdout.splitlines(), artifacts)

        before = ledger_rows(self.log_dir)
        worker = [row for row in before if row["component"] == "codex_runner"]
        self.assertEqual([row["action"] for row in worker], ["turn_preflight", "turn_complete"])
        self.assertTrue(worker[0]["correlation_id"])
        self.assertEqual(worker[0]["correlation_id"], worker[1]["correlation_id"])

        reverify_args = ("reverify", str(repo), run_id, slice_id, "--auto-stage")
        coordinator = "Recover the blocked slice"
        squad_lead = f"[SUBAGENT_LOCK role=squad_lead branch={branch} repo={repo}]"
        cli = ["python3", "-B", str(self.bbx_bin)]
        for user_input, tool, args, expected in (
            (coordinator, "run_command", {"commandLine": join(["rm", "-rf", str(wt / ".task-tmp")])}, "deny"),
            (coordinator, "run_command", {"commandLine": join([
                *cli, "exec", str(repo), "--prompt-text", "Inspect", "--out", str(wt / "out.md"),
            ])}, "deny"),
            (coordinator, "edit_file", {"path": str(child_wt / target)}, "allow"),
            (squad_lead, "run_command", {"commandLine": join([*cli, *reverify_args])}, "allow"),
        ):
            with self.subTest(tool=tool, args=args):
                decision = self._pre_tool_decision(rt, {
                    "cwd": str(repo),
                    "workspace": str(repo),
                    "lastUserInput": user_input,
                    "toolCall": {"name": tool, "args": args},
                })
                self.assertEqual(decision["decision"], expected, decision)
                if expected == "deny":
                    self.assertIn("slice worktrees are read-only", decision["reason"])

        updated = self._local_bbx(
            rt, "update-spec", str(repo), run_id, slice_id, "--patch", json.dumps({"verify_cmd": verify_cmd}),
        )
        self.assertEqual(updated["spec_version"], blocked["spec_version"] + 1)
        self.assertEqual(updated["spec"], {**status["run"]["slices"][slice_id]["spec"], "verify_cmd": verify_cmd})
        recovered = self._local_bbx(rt, *reverify_args)
        self.assertEqual((recovered["round_id"], recovered["dispatch_kind"]), ("r2", "reverify"))
        self.assertTrue(recovered["clean"] and recovered["verify"]["ok"], recovered)
        self.assertTrue(recovered["staged"], recovered)
        self.assertEqual(recovered["staged_oid"], pinned)
        self.assertTrue(all((wt / path).is_file() for path in artifacts))

        landed = self._local_bbx(rt, "land-batch", str(repo), run_id, "--handoff")
        self.assertTrue(landed["advanced"], landed)
        self.assertFalse(landed["partial"], landed)
        self.assertEqual(landed["mode"], "handoff")
        landed_oid = landed["landed_oid"]
        review = review_for_merge(self, repo, branch, landed_oid)
        self._local_bbx(rt, "merge-main", str(repo), branch, landed_oid)
        self.assertEqual(git(repo, "symbolic-ref", "--short", "HEAD").stdout.strip(), "main")
        self.assertEqual(git(repo, "rev-parse", "HEAD").stdout.strip(), landed_oid)
        self.assertEqual(git(repo, "diff", "--name-only", start, landed_oid).stdout.splitlines(), [target])
        self.assertEqual((repo / target).read_text(encoding="utf-8"), f"delivered {target}\n")
        self.assertEqual(git(repo, "status", "--porcelain").stdout, "")
        self.assertFalse(any((repo / path).exists() for path in artifacts))

        rows = ledger_rows(self.log_dir)[len(before):]
        self.assertEqual([row["event_id"] for row in rows if row["component"] == "codex_runner"],
                         [review["preflight_event_id"]])
