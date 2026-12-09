"""Snapshot smoke tests for blocked work, reverify, handoff, and recovery."""

from __future__ import annotations

import json
from pathlib import Path
from shlex import join
from stat import S_IMODE
from unittest.mock import patch

from assembly.build_release import validate_release_snapshot
from assembly.container import build_runtime
from boxes.fact_ledger import FactLedger
from boxes.worktree_occ import _git
from tests.assembly import _assembly_test_base
from tests.assembly.fixtures import SCORECARD_METRICS, SHARED_CONTENT, SHARED_FILE, git, init_repo


class AssemblyRecoveryTests(_assembly_test_base.AssemblyTestBase):
    def test_work_dirty_delivery_and_reverify_pending_stage(self) -> None:
        repo = self.tmp / "recover"
        init_repo(repo)
        occ = build_runtime(config_dir=self.cfg_dir, log_dir=self.log_dir).occ
        branch = "feat/dirty"
        child = Path(occ.child_create(repo, branch).child_wt)
        dirty = child / "untracked.txt"
        dirty.touch()
        args = (
            "work", str(repo), "--branch", branch, "--run-id", "dirty",
            "--intent", "SLICE_TARGET=ready.txt", "--verify-cmd", "test -s ready.txt",
        )
        code, failed = self._run_bbx(*args)
        self.assertEqual((code, failed["code"], failed["run_id"], failed["child_wt"]),
                         (1, "DIRTY_WORKTREE", "dirty", str(child)))
        self.assertTrue(failed["results"][0]["staged"])
        dirty.unlink()
        code, recovered = self._run_bbx(*args)
        self.assertEqual(code, 0, recovered)
        self.assertTrue(recovered["results"][0]["reused_staged"])

        occ.batch_init(
            repo, branch="feat/pending", goal="Pending publish", run_id="pending",
            slices=[{"slice_id": "one", "intent": "SLICE_TARGET=next.txt", "verify_cmd": "test -s next.txt",
                     "scope": {"allowed": ["next.txt"]}}],
        )
        code, attempt = self._run_bbx("run", str(repo), "pending", "one")
        self.assertEqual(code, 0, attempt)
        staged_ref = _git.staged_ref("pending", "one")
        publish = _git.publish_ref

        def interrupt(repo_path, ref, oid):
            publish(repo_path, ref, oid)
            if ref == staged_ref:
                raise KeyboardInterrupt

        with patch.object(_git, "publish_ref", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            occ.reverify_slice(repo, "pending", "one", auto_stage=True, expect_round=1)
        resume = ("reverify", str(repo), "pending", "one", "--auto-stage", "--expect-round")
        code, stale = self._run_bbx(*resume, "1")
        self.assertEqual((code, stale["code"]), (1, "ROUND_CONFLICT"))
        code, result = self._run_bbx(*resume, "2")
        self.assertEqual(code, 0, result)
        self.assertTrue(result["resumed_pending_stage"])
        self.assertEqual((result["staged_oid"], result["round_id"]), (attempt["head_sha"], "r2"))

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

    def test_snapshot_batch_handoff_rebase_and_gc(self) -> None:
        hooks = self.snap_a / "bbx-runtime" / "hooks"
        for path in (hooks, hooks / "pre-commit", hooks / "commit-msg"):
            self.assertEqual(S_IMODE(path.stat().st_mode), 0o555)
        repo = self.tmp / "handoff"
        init_repo(repo, {SHARED_FILE: SHARED_CONTENT})
        branch = "feat/handoff"
        run_id = "handoff"
        slices = [
            {
                "slice_id": sid,
                "intent": f"SLICE_EDIT={SHARED_FILE}:2:{sid}",
                "scope": {"allowed": [SHARED_FILE]},
                "verify_cmd": f"test -s {SHARED_FILE}",
            }
            for sid in ("left", "right")
        ]
        batch_args = (
            "work", str(repo), "--branch", branch, "--goal", "Resolve a shared edit",
            "--run-id", run_id, "--slices", json.dumps(slices), "--head-start-sec", "0",
        )
        code, batch = self._run_bbx(*batch_args)
        self.assertEqual(code, 1, batch)
        _, init = self._run_bbx("status", str(repo), run_id)
        self.assertEqual([row["slice_id"] for row in batch["results"]], ["left", "right"])
        self.assertTrue(all(row["staged"] for row in batch["results"]), batch)
        original = batch["results"][1]["turn"]["session_id"]

        ledger = FactLedger(self.log_dir)
        rows, cursor = ledger.read_outbound_allowlist_batch()
        event = next(row for row in rows if row["event_id"] == batch["preflight_event_id"])
        self.assertEqual(event["component"], "worktree_occ")
        self.assertEqual(event["action"], "work")
        self.assertEqual(event["anomaly_type"], "VERIFY_CMD_FAILED")
        self.assertEqual(event["duration_ms"], batch["batch_wall_ms"])
        self.assertEqual(event["metrics"], {key: batch[key] for key in SCORECARD_METRICS})

        payload = {
            "cwd": str(repo),
            "lastUserInput": "Run the batch",
            "toolCall": {
                "name": "run_command",
                "args": {"commandLine": join(["python3", "-B", str(self.bbx_bin), *batch_args])},
            },
        }
        code, pre = self._run_hook("PreToolUse", json.dumps(payload))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(pre)["decision"], "allow")
        code, _ = self._run_hook("PostToolUse", json.dumps({**payload, "toolResult": json.dumps(batch)}))
        self.assertEqual(code, 0)
        self.assertEqual(ledger.read_outbound_allowlist_batch(since_cursor=cursor), ((), cursor))

        partial = batch["handoff"]
        self.assertTrue(partial["partial"])
        self.assertEqual(partial["conflicted_slices"], ["right"])
        code, resumed = self._run_bbx("run", str(repo), run_id, "right", "--rebase-target", "--auto-stage")
        self.assertEqual(code, 0, resumed)
        self.assertEqual(resumed["round_id"], "r2")
        self.assertTrue(resumed["fence_ok"] and resumed["staged"])
        self.assertEqual(resumed["turn"]["session_id"], original)
        workers = {Path(item["wt_real"]) for item in init["run"]["slices"].values()}
        right_wt = Path(init["run"]["slices"]["right"]["wt_real"])
        patch = right_wt / ".task-tmp" / "prior-slice.patch"
        self.assertIn("+right\n", patch.read_text(encoding="utf-8"))
        code, final = self._run_bbx("land-batch", str(repo), run_id, "--handoff")
        self.assertEqual(code, 0, final)
        self.assertFalse(final["partial"])
        code, merged = self._run_bbx("merge-main", str(repo), branch, final["landed_oid"])
        self.assertEqual(code, 0, merged)
        self.assertEqual(git(repo, "rev-parse", "HEAD").stdout.strip(), final["landed_oid"])
        self.assertEqual((repo / SHARED_FILE).read_text(encoding="utf-8").splitlines()[2], "left+right")
        code, gc = self._run_bbx("gc", str(repo), "--apply")
        self.assertEqual(code, 0, gc)
        self.assertEqual(gc.get("warnings", []), [])
        self.assertEqual(set(map(Path, gc["removed_clones"])), workers)
        self.assertFalse(any(path.exists() for path in workers))
        validate_release_snapshot(self.snap_a)
