"""Blocked slice recovery through guarded snapshot commands."""

from __future__ import annotations

import json
from pathlib import Path
from shlex import join

from assembly.build_release import validate_release_snapshot
from boxes.fact_ledger import FactLedger
from tests.assembly import _assembly_test_base
from tests.assembly.fixtures import git, init_repo


class AssemblyBlockedRecoveryTests(_assembly_test_base.AssemblyTestBase):
    def test_snapshot_blocked_slice_recovery_and_pre_tool_guard(self) -> None:
        repo = self.tmp / "blocked"
        start = init_repo(repo, {".gitignore": "node_modules/\ndist/\n"})
        branch, run_id, slice_id = "feat/blocked", "blocked", "s1"
        target = "ready.txt"
        code, work = self._run_bbx(
            "work", str(repo), "--branch", branch, "--run-id", run_id,
            "--intent", f"SLICE_TARGET={target} BLOCK_WITH_IGNORED_ARTIFACTS",
            "--allow", target, "--verify-cmd", "./missing-verifier",
        )
        self.assertEqual(code, 1, work)
        self.assertEqual(work["failed_slices"], [slice_id])
        [blocked] = work["results"]
        self.assertEqual((blocked["round_id"], blocked["worker_state"]), ("r1", "blocked"))
        self.assertNotIn("spec", blocked)
        self.assertTrue(blocked["fence_ok"], blocked)
        self.assertFalse(blocked["staged"], blocked)
        pinned = blocked["pinned_oid"]
        self.assertEqual(blocked["delta_commits"], [pinned])
        self.assertEqual(blocked["touched_paths"], [target])
        self.assertEqual(git(repo, "rev-parse", "HEAD").stdout.strip(), start)

        code, status = self._run_bbx("status", str(repo), run_id, slice_id)
        self.assertEqual(code, 0, status)
        wt = Path(status["run"]["slices"][slice_id]["wt_real"])
        child_wt = Path(work["child_wt"])
        self.assertEqual(child_wt.parent.name, "children")
        artifacts = ["node_modules/pkg/a.js", "node_modules/pkg/.gitignore", "packages/a/dist/out.js"]
        self.assertTrue(all((wt / path).is_file() for path in artifacts))
        self.assertEqual(git(wt, "check-ignore", "--", *artifacts).stdout.splitlines(), artifacts)

        ledger = FactLedger(self.log_dir)
        rows, cursor = ledger.read_outbound_allowlist_batch()
        self.assertEqual([row["action"] for row in rows if row["component"] == "codex_runner"],
                         ["turn_complete"])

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
                code, out = self._run_hook("PreToolUse", json.dumps({
                    "cwd": str(repo),
                    "workspace": str(repo),
                    "lastUserInput": user_input,
                    "toolCall": {"name": tool, "args": args},
                }))
                self.assertEqual(code, 0, out)
                decision = json.loads(out)
                self.assertEqual(decision["decision"], expected, decision)
                if expected == "deny":
                    self.assertIn("slice worktrees are read-only", decision["reason"])

        verify_cmd = f"grep -qx 'delivered {target}' {target}"
        code, updated = self._run_bbx(
            "update-spec", str(repo), run_id, slice_id, "--patch", json.dumps({"verify_cmd": verify_cmd}),
        )
        self.assertEqual(code, 0, updated)
        self.assertEqual(updated["spec_version"], blocked["spec_version"] + 1)
        self.assertEqual(updated["spec"], {**status["run"]["slices"][slice_id]["spec"], "verify_cmd": verify_cmd})
        code, recovered = self._run_bbx(*reverify_args)
        self.assertEqual(code, 0, recovered)
        self.assertEqual((recovered["round_id"], recovered["dispatch_kind"]), ("r2", "reverify"))
        self.assertTrue(recovered["clean"] and recovered["verify"]["ok"], recovered)
        self.assertTrue(recovered["staged"], recovered)
        self.assertEqual(recovered["staged_oid"], pinned)
        self.assertTrue(all((wt / path).is_file() for path in artifacts))

        code, landed = self._run_bbx("land-batch", str(repo), run_id, "--handoff")
        self.assertEqual(code, 0, landed)
        self.assertTrue(landed["advanced"], landed)
        self.assertFalse(landed["partial"], landed)
        self.assertEqual(landed["mode"], "handoff")
        landed_oid = landed["landed_oid"]
        code, merged = self._run_bbx("merge-main", str(repo), branch, landed_oid)
        self.assertEqual(code, 0, merged)
        self.assertEqual(git(repo, "symbolic-ref", "--short", "HEAD").stdout.strip(), "main")
        self.assertEqual(git(repo, "rev-parse", "HEAD").stdout.strip(), landed_oid)
        self.assertEqual(git(repo, "diff", "--name-only", start, landed_oid).stdout.splitlines(), [target])
        self.assertEqual((repo / target).read_text(encoding="utf-8"), f"delivered {target}\n")
        self.assertEqual(git(repo, "status", "--porcelain").stdout, "")
        self.assertFalse(any((repo / path).exists() for path in artifacts))

        rows, _ = ledger.read_outbound_allowlist_batch(since_cursor=cursor)
        self.assertEqual([row for row in rows if row["component"] == "codex_runner"], [])
        validate_release_snapshot(self.snap_a)
