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
from contracts.runner_contract import TurnRequest, TurnResult
from tests.assembly import _assembly_test_base
from tests.assembly.fixtures import ledger_rows
from tests.assembly.test_assembly_branch_review import review_for_merge
from tests.contracts._occ_test_base import complete


class AssemblyObserverLedgerTests(_assembly_test_base.AssemblyTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.dict(os.environ, self._env()))

    @staticmethod
    def _seed_file(request: TurnRequest, filename: str) -> TurnResult:
        target = Path(request.cwd) / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("delivered\n", encoding="utf-8")
        return complete(request, filename)

    def test_readonly_observer_ledger_end_to_end(self) -> None:
        repo = self.tmp / "observer-ledger"
        self.init_repo(repo)
        run_id, branch = "observer-run", "feat/observer"
        args = (str(repo), "--branch", branch)
        gate = "test -s done.txt"
        self._local_bbx(self.runtime, "branch", *args, "--goal", "Deliver done.txt", "--gate", gate)
        with patch.object(self.runtime.runner, "run_turn", side_effect=lambda request: self._seed_file(request, "done.txt")):
            work = self._local_bbx(self.runtime, "work", *args, "--run-id", run_id, "--verify-cmd", gate)
        verified_sha = work["head_sha"]
        review_for_merge(self, repo, branch, verified_sha)
        merged = self._local_bbx(self.runtime, "merge-main", str(repo), branch, verified_sha)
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
        self.assertEqual(set(out), {"runs", "merges", "events"})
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
        self.runtime.occ.batch_init(
            repo, branch="feat/vfail", goal="Check run receipts", run_id="vfail-run",
            slices=[
                {"slice_id": "verify", "intent": "Deliver a/f.py",
                 "scope": {"allowed": ["a/**"]}, "verify_cmd": "false"},
                {"slice_id": "proxy", "intent": "Deliver b/f.py",
                 "scope": {"allowed": ["b/**"]}, "verify_cmd": "true"},
            ],
        )
        with patch.object(self.runtime.runner, "run_turn", side_effect=lambda request: self._seed_file(request, "a/f.py")):
            failed = self._local_bbx(
                self.runtime, "run", str(repo), "vfail-run", "verify", "--auto-stage", expected_code=1,
            )
        self.assertEqual(failed["reason"], "VERIFY_NONZERO_EXIT")
        self.assertNotIn("preflight_event_id", failed)

        code, failed_probe = self._run_bbx(
            "run", str(repo), "vfail-run", "proxy", extra_env={"BBX_PROXY_HOST": "not-an-ip"},
        )
        self.assertNotEqual(code, 0)
        self.assertTrue(failed_probe.get("preflight_event_id"))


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
