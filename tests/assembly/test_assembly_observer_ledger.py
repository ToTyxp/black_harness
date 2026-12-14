"""Read-only observer ledger queries and runtime configuration."""

from __future__ import annotations

from datetime import datetime, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
from shlex import quote
import subprocess
import sys
import tomllib
from unittest.mock import patch

from boxes.fact_ledger import to_outbound_allowlist_record
from contracts.ledger_contract import FactEventInput
from tests.assembly import _assembly_test_base
from tests.assembly.fixtures import commit, git, ledger_rows
from tests.assembly.test_assembly_branch_review import review_for_merge


class AssemblyObserverLedgerTests(_assembly_test_base.AssemblyTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.dict(os.environ, self._env()))

    def test_readonly_observer_ledger_end_to_end(self) -> None:
        repo = self.tmp / "observer-ledger"
        self.init_repo(repo)
        run_id, branch = "observer-run", "feat/observer"
        args = (str(repo), "--branch", branch)
        gate = "test -s done.txt"
        registered = self._local_bbx(self.runtime, "branch", *args, "--goal", "Deliver done.txt", "--gate", gate)
        child = Path(registered["child_wt"])
        (child / "done.txt").write_text("done\n")
        git(child, "add", "done.txt")
        verified_sha = commit(child, "-m", "Deliver done.txt")
        state = repo / ".git/bbx"
        (state / "runs").mkdir(exist_ok=True)
        (state / "runs" / f"{run_id}.json").write_text(json.dumps({
            "run_id": run_id, "target_ref": registered["target_ref"], "instance_id": registered["instance_id"],
            "planned_slices": ["one"], "pending_landing": None,
            "landed": {"landed_oid": verified_sha, "slice_heads": {"one": verified_sha}},
        }))
        review_for_merge(self, repo, branch, verified_sha)
        merged = self._local_bbx(self.runtime, "merge-main", str(repo), branch, verified_sha)
        self.assertEqual(merged["run_ids"], [run_id])

        (state / "leases").mkdir(exist_ok=True)
        (state / "leases/busy.json").write_text(json.dumps({
            "lease_id": "busy", "state": "UNKNOWN", "generation": 1,
        }))
        transcript = self.tmp / "transcript.jsonl"
        row = {"type": "PLANNER_RESPONSE", "step_index": 3, "created_at": "2026-12-14T01:19:37Z",
               "input_tokens": 21, "cache_read_tokens": 7, "output_tokens": 2, "content": "private planner text"}
        transcript.write_text(json.dumps(row) + "\n")
        original = transcript.stat().st_mtime_ns
        payload = json.dumps({"conversationId": "planner", "transcriptPath": str(transcript), "workspace": str(repo)})
        for _ in range(2):
            self.assertEqual(self._run_hook("Stop", payload), (0, ""))
        self.assertEqual(transcript.stat().st_mtime_ns, original)
        agy, = [event for event in ledger_rows(self.log_dir) if event.get("provider") == "agy"]
        self.assertEqual(agy["action"], "agy_response")
        self.assertNotIn(row["content"], json.dumps(agy))
        (local_merge,) = [
            row for row in ledger_rows(self.log_dir) if row["event_id"] == merged["preflight_event_id"]
        ]
        self.assertEqual(local_merge["merge_telemetry"]["branch"], branch)
        outbound = to_outbound_allowlist_record(local_merge)
        self.assertEqual(outbound["merge_telemetry"], {"verified_sha": verified_sha})
        self.assertNotIn(branch, json.dumps(outbound))
        self.assertNotIn(str(repo), json.dumps(outbound))

        def ledger_state() -> dict:
            return {
                path: (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
                for root in (repo / ".git/bbx", self.log_dir)
                for path in root.rglob("*")
            }

        before = ledger_state()
        ro_script = self.snap_a / "bbx-observer/sidecars/bbx_observer/ro_query.py"
        out = json.loads(subprocess.check_output(
            [sys.executable, "-B", str(ro_script), "--repo", str(repo)],
            cwd=self.tmp, env=self._env(), text=True, timeout=15,
        ))
        self.assertEqual(ledger_state(), before)
        self.assertEqual(set(out), {"runs", "merges", "events", "leases", "usage"})
        self.assertEqual(out["leases"], [{"lease_id": "busy", "state": "UNKNOWN", "generation": 1}])
        usage = {row["provider"]: row for row in out["usage"]}
        self.assertEqual(usage["codex"]["count"], 1)
        self.assertEqual(usage["agy"], {
            "provider": "agy", "count": 1, "input_tokens": 21, "cached_input_tokens": 7,
            "output_tokens": 2, "reasoning_tokens": None, "duration_ms": None,
        })
        self.assertEqual([row["run_id"] for row in out["runs"]], [run_id])
        self.assertEqual(out["runs"][0]["last_event"], "batch_landed")
        self.assertEqual(
            [(row["verified_sha"], row["main_after"], row["run_ids"]) for row in out["merges"]],
            [(verified_sha, verified_sha, [run_id])],
        )
        self.assertEqual(datetime.fromisoformat(out["runs"][0]["updated_at"]).utcoffset(), timedelta(0))
        self.assertEqual(datetime.fromisoformat(out["merges"][0]["merged_at"]).utcoffset(), timedelta(0))
        self.assertIn(
            (merged["preflight_event_id"], "worktree_occ", "merge_main", 0),
            [(row["event_id"], row["component"], row["action"], row["exit_code"]) for row in out["events"]],
        )

    def test_hook_identity_and_readonly_pool_config(self) -> None:
        # ISSUE-2 & ISSUE-12: Malformed non-string identity field fails closed; normal abstain tool returns 'allow'
        _, bad_id_out = self._local_hook(
            self.runtime, "PreToolUse",
            json.dumps({
                "cwd": str(self.tmp),
                "lastUserInput": {"unexpected": "dict"},
                "toolCall": {"name": "read_file", "args": {"path": str(self.tmp / "x.txt")}},
            }),
        )
        self.assertEqual(json.loads(bad_id_out)["decision"], "deny")
        self.assertIn("HOOK_FAIL_CLOSED", json.loads(bad_id_out)["reason"])

        _, abstain_out = self._local_hook(
            self.runtime, "PreToolUse",
            json.dumps({
                "cwd": str(self.tmp),
                "lastUserInput": "Hello coordinator",
                "toolCall": {"name": "ask_question", "args": {"questions": []}},
            }),
        )
        self.assertEqual(json.loads(abstain_out)["decision"], "allow")

        # ISSUE-1: Trigger warm pool via bbx exec and verify generated codex-home/config.toml denies ~/.ssh & ~/.aws!
        repo = self.tmp / "reg-repo"
        self.init_repo(repo)
        prompt_md = self.tmp / "p.md"
        prompt_md.write_text("Check config", encoding="utf-8")
        self._local_bbx(self.runtime, "exec", str(repo), "--sandbox", "readonly", "--prompt", str(prompt_md))
        cfg_toml = tomllib.loads((self.cfg_dir / "codex-home" / "config.toml").read_text(encoding="utf-8"))
        self.assertEqual(cfg_toml["default_permissions"], "bbx_readonly")
        self.assertIn("bbx_readonly", cfg_toml["permissions"])
        self.assertNotIn("bbx_workspace", cfg_toml["permissions"])
        fs_map = cfg_toml["permissions"]["bbx_readonly"]["filesystem"]
        self.assertEqual(fs_map.get(str(self.home / ".ssh")), "none")
        self.assertEqual(fs_map.get(str(self.home / ".aws")), "none")
        self.assertEqual(fs_map.get(str(self.home / ".codex" / "auth.json")), "none")
        self.assertEqual(fs_map.get(str(self.home / ".codex" / "config.toml")), "none")
        self.assertNotIn(str(self.home / ".codex"), fs_map)

    def test_run_preflight_event_distinguishes_proxy_and_verifier_failures(self) -> None:
        repo = self.tmp / "run-receipts"
        self.init_repo(repo)
        for turn_ok, reason in ((True, "VERIFY_NONZERO_EXIT"), (False, "proxy_preflight")):
            turn = {"ok": turn_ok, "preflight_event_id": "evt-turn"}
            outcome = {"ok": False, "reason": reason, "turn": turn}
            with (patch.object(self.runtime.occ, "status", return_value={"run": {"branch_contract": {}}}),
                  patch.object(self.runtime.occ, "run_slice", return_value=outcome)):
                failed = self._local_bbx(self.runtime, "run", str(repo), "vfail-run", "one", expected_code=1)
            self.assertEqual(failed["reason"], reason)
            self.assertEqual(failed.get("preflight_event_id"), None if turn_ok else "evt-turn")


class AssemblySessionPointerTests(_assembly_test_base.RuntimeTestBase):
    def test_stop_and_merge_main_hooks_emit_normalized_session_pointers(self) -> None:
        root = self.tmp
        real_repo = root / "real-repo"
        real_repo.mkdir()
        link_repo = root / "symlink-repo"
        link_repo.symlink_to(real_repo, target_is_directory=True)
        repo_hash = "repo_" + sha256(os.fsencode(real_repo)).hexdigest()[:12]
        brain_dir = root / "brain" / "conv-plan-01"
        logs_dir = brain_dir / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True)
        transcript = logs_dir / "transcript.jsonl"
        transcript.write_text('{"step_index":0,"type":"USER_INPUT","content":"hello"}\n', encoding="utf-8")

        runtime = self.runtime
        ledger = runtime.ledger

        def session_pointers():
            return [
                row for row in ledger_rows(self.log_dir)
                if row["action"] in {"stop_check", "merge_main"} and row["local_only"]["conversation_id"]
            ]

        stop_payload = {
            "conversationId": "conv-plan-01",
            "workspacePaths": [str(link_repo)],
            "transcriptPath": str(transcript),
        }
        (brain_dir / "task.md").write_text("# Task\n", encoding="utf-8")
        (brain_dir / "walkthrough.md").write_text("# Walkthrough\n", encoding="utf-8")
        result = self._local_hook(
            runtime, "Stop", json.dumps({
                **stop_payload, "artifactDirectoryPath": str(brain_dir), "lastUserInput": "fix typo",
            }),
        )
        self.assertEqual(result, (0, ""))
        self.assertEqual(session_pointers(), [])

        (brain_dir / "implementation_plan.md").write_text("# Plan\n", encoding="utf-8")
        for _ in range(2):
            result = self._local_hook(
                runtime, "Stop", json.dumps({**stop_payload, "lastUserInput": "looks good"}),
            )
            self.assertEqual(result, (0, ""))
        (stop_pointer,) = session_pointers()

        cli_event = ledger.append_event(
            FactEventInput("worktree_occ", "merge_main", 0, workspace=str(real_repo), repo=str(real_repo))
        )
        result = self._local_hook(
            runtime, "PostToolUse", json.dumps({
                **stop_payload,
                "conversationId": "conv-merge-02",
                "toolCall": {
                    "name": "run_command",
                    "args": {"CommandLine": f"bbx merge-main {quote(str(link_repo))} feat/x {'a' * 40}"},
                },
                "toolResult": {"output": json.dumps({"ok": True, "preflight_event_id": str(cli_event)})},
            }),
        )
        self.assertEqual(result, (0, ""))

        pointers = session_pointers()
        self.assertEqual(pointers[0], stop_pointer)
        self.assertEqual(
            [(row["action"], row["local_only"]["conversation_id"]) for row in pointers],
            [("stop_check", "conv-plan-01"), ("merge_main", "conv-merge-02")],
        )
        for pointer in pointers:
            self.assertEqual(pointer["repo_hash"], repo_hash)
            local = pointer["local_only"]
            self.assertEqual(local["repo"], str(real_repo))
            self.assertEqual(local["workspace"], str(real_repo))
            self.assertEqual(local["raw_diag"], str(brain_dir))
            self.assertEqual(local["transcript_path"], str(transcript))
        outbound = to_outbound_allowlist_record(pointers[1])
        self.assertEqual(outbound["merge_telemetry"], {"subcommand": "merge-main", "verified_sha": "a" * 40})
        self.assertNotIn("conv-merge-02", json.dumps(outbound))
        self.assertNotIn(str(transcript), json.dumps(outbound))
