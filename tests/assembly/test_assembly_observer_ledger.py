"""Ledger queries and runtime configuration."""

from __future__ import annotations

from hashlib import sha256
import json
import os
from shlex import quote
import tomllib
from unittest.mock import patch

from boxes.fact_ledger import to_outbound_allowlist_record
from contracts.ports.ledger_contract import FactEventInput
from tests.assembly import _assembly_test_base
from tests.assembly.fixtures import ledger_rows


class AssemblyLedgerTests(_assembly_test_base.AssemblyTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.dict(os.environ, self._env()))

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
    def test_branch_and_delegate_register_only_the_local_repo(self) -> None:
        repo = self.tmp / "discovery"
        self.init_repo(repo)
        common = (str(repo), "--branch", "feat/plan", "--goal", "private-goal", "--gate", "true")
        self._local_bbx(self.runtime, "branch", *common)
        self.assertEqual(len(ledger_rows(self.log_dir)), 1)
        receipt = self._local_bbx(self.runtime, "delegate", *common, "--action", "open",
                                  "--deputy-id", "one", "--allow", "private-scope/**")
        branch, registration, delegation = ledger_rows(self.log_dir)
        for row in (branch, registration):
            self.assertEqual(row["local_only"]["repo"], str(repo))
            self.assertNotIn(str(repo), json.dumps(to_outbound_allowlist_record(row)))
        self.assertEqual(delegation["action"], "delegate_open")
        self.assertEqual(delegation["event_id"], receipt["preflight_event_id"])
        self.assertEqual(set(delegation["local_only"]), {"workspace_hash"})
        journal = json.dumps([branch, registration, delegation])
        for private in ("private-scope", "private-goal", "SUBAGENT_LOCK", receipt["delegation_id"]):
            self.assertNotIn(private, journal)
        with patch.object(self.runtime.ledger, "append_event", side_effect=OSError("full")):
            self._local_bbx(self.runtime, "branch", *common)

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
