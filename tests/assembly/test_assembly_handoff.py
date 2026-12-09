"""Snapshot handoff, conflict rebase, and worker cleanup."""

from __future__ import annotations

import json
from pathlib import Path
from shlex import join
from stat import S_IMODE
from unittest.mock import patch

from assembly.build_release import validate_release_snapshot
from assembly.container import build_runtime
from boxes.fact_ledger import FactLedger
from tests.assembly import _assembly_test_base
from tests.assembly.fixtures import SCORECARD_METRICS, SHARED_CONTENT, SHARED_FILE, git, init_repo


class AssemblyHandoffTests(_assembly_test_base.AssemblyTestBase):
    def test_snapshot_batch_handoff_rebase_and_gc(self) -> None:
        self.enterContext(patch.dict("os.environ", self._env()))
        rt = build_runtime(config_dir=self.cfg_dir, log_dir=self.log_dir)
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
        # Start and resume the worker through separate snapshot CLI processes.
        code, batch = self._run_bbx(*batch_args)
        self.assertEqual(code, 1, batch)
        init = self._local_bbx(rt, "status", str(repo), run_id)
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
        code, pre = self._local_hook(rt, "PreToolUse", json.dumps(payload))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(pre)["decision"], "allow")
        code, _ = self._local_hook(rt, "PostToolUse", json.dumps({**payload, "toolResult": json.dumps(batch)}))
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
        prior_patch = right_wt / ".task-tmp" / "prior-slice.patch"
        self.assertIn("+right\n", prior_patch.read_text(encoding="utf-8"))
        final = self._local_bbx(rt, "land-batch", str(repo), run_id, "--handoff")
        self.assertFalse(final["partial"])
        self._local_bbx(rt, "merge-main", str(repo), branch, final["landed_oid"])
        self.assertEqual(git(repo, "rev-parse", "HEAD").stdout.strip(), final["landed_oid"])
        self.assertEqual((repo / SHARED_FILE).read_text(encoding="utf-8").splitlines()[2], "left+right")
        gc = self._local_bbx(rt, "gc", str(repo), "--apply")
        self.assertEqual(gc.get("warnings", []), [])
        self.assertEqual(set(map(Path, gc["removed_clones"])), workers)
        self.assertFalse(any(path.exists() for path in workers))
        validate_release_snapshot(self.snap_a)
