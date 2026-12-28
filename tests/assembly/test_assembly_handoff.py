"""Snapshot handoff, conflict rebase, and worker cleanup."""

from __future__ import annotations

import json
from pathlib import Path
from shlex import join
from stat import S_IMODE
from unittest.mock import patch

from tests.assembly import _assembly_test_base
from tests.assembly.fixtures import SHARED_CONTENT, SHARED_FILE, git, ledger_rows
from tests.assembly._assembly_test_base import review_for_merge


class AssemblyHandoffTests(_assembly_test_base.AssemblyTestBase):
    def test_snapshot_batch_handoff_rebase_and_gc(self) -> None:
        self.enterContext(patch.dict("os.environ", self._env()))
        rt = self.runtime
        hooks = self.snap_a / "bbx-runtime" / "hooks"
        for path in (hooks, hooks / "pre-commit", hooks / "commit-msg"):
            self.assertEqual(S_IMODE(path.stat().st_mode), 0o555)
        repo = self.tmp / "handoff"
        self.init_repo(repo, {SHARED_FILE: SHARED_CONTENT})
        branch = "feat/handoff"
        run_id = "handoff"
        self._local_bbx(rt, "branch", str(repo), "--branch", branch,
                        "--goal", "Combine both edits", "--gate", f"grep -Fxq 'left+right' {SHARED_FILE}")
        slices = [
            {
                "slice_id": sid,
                "intent": f"SLICE_EDIT={SHARED_FILE}:3:{sid}",
                "scope": {"allowed": [SHARED_FILE]},
                "verify_cmd": f"test -s {SHARED_FILE}",
            }
            for sid in ("left", "right")
        ]
        args = (str(repo), "--branch", branch)
        code, denied = self._run_bbx("submit", *args, "--request-id", "both", "--slices", json.dumps(slices))
        self.assertEqual((code, denied["code"]), (1, "SCOPE_CONFLICT"))
        registration, = ledger_rows(self.log_dir)
        self.assertEqual((registration["component"], registration["action"], registration["local_only"]["repo"]),
                         ("bbx_cli", "other_tool", str(repo)))

        # The right edit needs the left change before it can pass verification.
        slices[1]["verify_cmd"] = f"grep -Fxq 'left+right' {SHARED_FILE}"
        code, submitted = self._run_bbx("submit", *args, "--request-id", "right", "--run-id", run_id,
                                        "--slices", json.dumps(slices[1:]))
        self.assertEqual(code, 0, submitted)
        batch_args = ("wait", *args, "--lease-ids", submitted["tickets"][0]["lease_id"], "--timeout-sec", "30")
        code, batch = self._run_bbx(*batch_args)
        self.assertEqual(code, 1, batch)
        self.assertEqual((batch["state"], batch["reason"]), ("ESCALATED", "VERIFY_NONZERO_EXIT"))
        init = self._local_bbx(rt, "status", str(repo), run_id)
        right = init["run"]["slices"]["right"]
        first, = right["rounds"]
        original = first["turn"]["session_id"]
        attempt = submitted["tickets"][0]["attempt_id"]
        self.assertEqual((right["attempts_used"], first["context_rounds"]), (1, 1))
        self.assertEqual(first["attempt_states"], {attempt: "started"})
        self.assertEqual(first["context_attempt_states"], {f"{attempt}:ctx1": "started"})
        self.assertNotEqual(first["prior_turn_ids"][attempt], first["turn"]["turn_id"])
        self.assertEqual(right["lease"]["read_pins"], [])
        self.assertEqual(first["dynamic_read_pins"], [{
            "path": SHARED_FILE, "blob_oid": git(repo, "rev-parse", f"{first['base_sha']}:{SHARED_FILE}").stdout.strip(),
        }])

        rows = ledger_rows(self.log_dir)
        event = next(row for row in rows if row["event_id"] == batch["preflight_event_id"])
        self.assertEqual(event["component"], "worktree_occ")
        self.assertEqual((event["action"], event["exit_code"]), ("wait", 1))
        self.assertEqual(event["anomaly_type"], "TOOL_EXEC_ERROR")
        self.assertGreaterEqual(event["duration_ms"], 0)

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
        self.assertEqual(ledger_rows(self.log_dir), rows)

        left = self._submit_wait(*args, "--request-id", "left", "--slices", json.dumps(slices[:1]))
        left_run = rt.occ.status(repo, left["run_id"])["run"]
        code, resumed = self._run_bbx("run", str(repo), run_id, "right", "--rebase-target", "--auto-stage")
        self.assertEqual(code, 0, resumed)
        self.assertEqual(resumed["round_id"], "r2")
        self.assertTrue(resumed["fence_ok"] and resumed["staged"])
        self.assertEqual(resumed["turn"]["session_id"], original)
        workers = {Path(item["wt_real"]) for item in init["run"]["slices"].values()}
        workers.add(Path(left_run["slices"]["left"]["wt_real"]))
        self.assertFalse(any(path.exists() for path in workers))
        final = self._local_bbx(rt, "land-batch", str(repo), run_id, "--handoff")
        self.assertFalse(final["partial"])
        review_for_merge(self, repo, branch, final["landed_oid"])
        self._local_bbx(rt, "merge-main", str(repo), branch, final["landed_oid"])
        self.assertEqual(git(repo, "rev-parse", "HEAD").stdout.strip(), final["landed_oid"])
        self.assertEqual((repo / SHARED_FILE).read_text(encoding="utf-8").splitlines()[2], "left+right")
        gc = self._local_bbx(rt, "gc", str(repo), "--apply")
        self.assertEqual(gc.get("warnings", []), [])
        self.assertEqual(gc["removed_clones"], [])
        self.assertFalse(any(path.exists() for path in workers))
