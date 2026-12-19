"""Read-only observer ledger queries and runtime configuration."""

from __future__ import annotations

from dataclasses import fields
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
from contracts.cli.cli_contract import CLI_CONTRACT_VERSION
from contracts.ports.ledger_contract import FactEventInput, ObserverLedgerSnapshot
from contracts.ports.worktree_contract import ObserverWorktreeStatus
from tests.assembly import _assembly_test_base
from tests.assembly.fixtures import ledger_rows
from tests.assembly.test_assembly_branch_review import review_for_merge


class ObserverEventProjectionTests(_assembly_test_base.RuntimeTestBase):
    def test_observer_projects_sparse_events_without_dropping_zero_or_false(self) -> None:
        events = self.log_dir / "events"
        events.mkdir()
        (events / "2026-01-01.jsonl").write_bytes(
            b'{"repo_hash":"r","local_only":{"raw_diag":"private"}}\n'
            b'{"repo_hash":"r","action":"agy_response","provider":"agy"}\n'
            b'{"repo_hash":"r","exit_code":0,"is_anomaly":false,"action":null,"raw_diag":"private"}\n'
        )
        out = self._local_bbx(self.runtime, "status", "--observer")
        self.assertEqual(out["events"], [{"exit_code": 0, "is_anomaly": False}, {"action": "agy_response"}, {}])
        self.assertIsNone(out["usage"][0]["input_tokens"])


class AssemblyObserverLedgerTests(_assembly_test_base.AssemblyTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.dict(os.environ, self._env()))

    def test_readonly_observer_ledger_end_to_end(self) -> None:
        code, plain = self._run_bbx("status", str(self.tmp), "--observer")
        self.assertEqual(code, 0, plain)
        self.assertEqual(plain["repo_error"], "")
        repo = self.tmp / "observer-ledger"
        self.init_repo(repo)
        run_id, branch = "observer-run", "feat/observer"
        args = (str(repo), "--branch", branch)
        gate = "test -s done.txt"
        self._local_bbx(self.runtime, "branch", *args, "--goal", "Deliver done.txt", "--gate", gate)
        waited = self._submit_wait(*args, "--request-id", run_id, "--run-id", run_id, "--allow", "done.txt",
                                   "--intent", "SLICE_TARGET=done.txt", "--verify-cmd", gate)
        verified_sha = waited["landed_oid"]
        state = repo / ".git/bbx"
        review_for_merge(self, repo, branch, verified_sha)
        merged = self._local_bbx(self.runtime, "merge-main", str(repo), branch, verified_sha)
        self.assertEqual(merged["run_ids"], [run_id])

        with subprocess.Popen([sys.executable, "-B", "-c", "import time; time.sleep(60)"]) as host:
            host.kill()
            host.wait()
        busy = {"lease_id": "busy", "state": "ACTIVE", "generation": 1,
                "branch": branch, "run_id": run_id, "slice_id": "s1"}
        (state / "leases").mkdir(exist_ok=True)
        (state / "leases/busy.json").write_text(json.dumps(busy))
        run_path = state / "runs" / f"{run_id}.json"
        run = json.loads(run_path.read_text())
        run["publication_leases"] = [{**busy, "job_pid": host.pid, "instance_id": run["instance_id"]}]
        run_path.write_text(json.dumps(run))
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
        code, out = self._run_bbx("status", str(repo), "--observer")
        self.assertEqual(code, 0, out)
        self.assertTrue(out["ok"])
        self.assertEqual(ledger_state(), before)
        self.assertEqual(out["contract_version"], CLI_CONTRACT_VERSION)
        public = {field.name for model in (ObserverWorktreeStatus, ObserverLedgerSnapshot) for field in fields(model)}
        self.assertEqual(set(out), {"ok", "contract_version"} | public)
        for private in (row["content"], str(repo), str(transcript), run["instance_id"]):
            self.assertNotIn(private, json.dumps(out))
        self.assertEqual(out["repo_error"], "")
        self.assertEqual((out["corrupt_runs"], out["corrupt_merges"], out["corrupt_events"]), (0, 0, 0))
        self.assertEqual(out["leases"], [{**busy, "state": "UNKNOWN"}])
        usage = {row["provider"]: row for row in out["usage"]}
        self.assertEqual(usage["codex"]["count"], 2)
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
        slices = [{"slice_id": sid, "intent": f"SLICE_TARGET={sid}.txt", "verify_cmd": "test -f missing",
                   "scope": {"allowed": [f"{sid}.txt"]}} for sid in ("proxy", "verify")]
        waited = self._submit_wait(str(repo), "--branch", "feat/receipts", "--request-id", "receipts",
                                   "--run-id", "vfail-run", "--slices", json.dumps(slices), expected_code=1)
        self.assertEqual(waited["reason"], "VERIFY_NONZERO_EXIT")
        args = ("run", str(repo), "vfail-run")
        with patch.dict(os.environ, BBX_PROXY_PORT="0"):
            proxy = self._local_bbx(self.runtime, *args, "proxy", expected_code=1)
        self.assertEqual(proxy["reason"], "invalid_proxy_config")
        failed = self._local_bbx(self.runtime, *args, "verify", expected_code=1)
        self.assertEqual(failed["reason"], "VERIFY_NONZERO_EXIT")
        self.assertFalse(failed["verify"]["ok"])
        self.assertNotIn("preflight_event_id", failed)
        events = {row["event_id"]: row for row in ledger_rows(self.log_dir)}
        self.assertEqual(proxy["preflight_event_id"], proxy["turn"]["preflight_event_id"])
        self.assertEqual(events[proxy["preflight_event_id"]]["anomaly_type"], "PROXY_PREFLIGHT_FAIL")
        self.assertEqual(events[failed["turn"]["preflight_event_id"]]["action"], "turn_complete")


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

    def test_stop_hook_meters_transcript_full_jsonl_and_ignores_other_filenames(self) -> None:
        logs_dir = self.tmp / "brain" / "conv-full-01" / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True)
        row = {
            "type": "PLANNER_RESPONSE",
            "step_index": 4,
            "created_at": "2026-12-15T01:15:07Z",
            "input_tokens": 120,
            "cache_read_tokens": 30,
            "output_tokens": 15,
        }
        full_transcript = logs_dir / "transcript_full.jsonl"
        full_transcript.write_text(json.dumps(row) + "\n", encoding="utf-8")
        other_file = logs_dir / "notes.jsonl"
        other_file.write_text(json.dumps({**row, "step_index": 5}) + "\n", encoding="utf-8")

        for transcript in (full_transcript, full_transcript, other_file):
            payload = json.dumps({
                "conversationId": "conv-full-01",
                "workspace": str(self.tmp),
                "transcriptPath": str(transcript),
            })
            self.assertEqual(self._local_hook(self.runtime, "Stop", payload), (0, ""))

        agy_rows = [event for event in ledger_rows(self.log_dir) if event.get("provider") == "agy"]
        self.assertEqual(len(agy_rows), 1)
        self.assertEqual(agy_rows[0]["action"], "agy_response")
        self.assertEqual(agy_rows[0]["local_only"]["transcript_path"], str(full_transcript))
        self.assertEqual(agy_rows[0]["metrics"], {
            "created_at": "2026-12-15T01:15:07Z",
            "input_tokens": 120,
            "cached_input_tokens": 30,
            "output_tokens": 15,
            "reasoning_tokens": None,
            "response_duration_ms": None,
        })
