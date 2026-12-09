"""Work, review, and hook receipts through the exported MCP bridge."""

import json
import os
from stat import S_IMODE
import textwrap

from assembly.build_release import validate_release_snapshot
from boxes.fact_ledger import FactLedger
from contracts.cli_contract import CLI_CONTRACT_VERSION
from tests.assembly import _assembly_test_base
from tests.assembly.fixtures import mcp_session


class ExportedMcpTests(_assembly_test_base.AssemblyTestBase):
    def test_exported_mcp_calls_work_and_cow_exec(self) -> None:
        self._use_local_snapshot()
        runtime = self.snap_a / "bbx-runtime"
        entry = self.plugins_dir / "bbx-runtime" / "bin" / "bbx-mcp"
        config = json.loads((runtime / "mcp_config.json").read_text(encoding="utf-8"))
        self.assertEqual(config["mcpServers"]["bbx"], {
            "command": "python3", "args": ["-B", "-u", "${PLUGIN_ROOT}/bin/bbx-mcp"],
            "cwd": "${PLUGIN_ROOT}", "timeoutSeconds": 960,
        })
        self.assertEqual(S_IMODE(entry.stat().st_mode), 0o555)
        self.assertTrue((runtime / "assembly" / "bbx_mcp.py").is_file())
        repo = self.tmp / "mcp repo"
        init_sha = self.init_repo(repo)
        env = self._env()
        env.pop("BBX_RUNTIME_BIN", None)
        with mcp_session(entry, env) as session:
            slices = [
                {"slice_id": "one", "intent": "-SLICE_TARGET=one.txt 'quoted'\n" + "中" * 23_000,
                 "scope": {"allowed": ["one.txt"]}},
                {"slice_id": "two", "intent": "SLICE_TARGET=two.txt", "scope": {"allowed": ["two.txt"]}},
            ]
            session.call("bbx_work", repo=str(repo), branch="feat/mcp", slices=slices,
                         verify_cmd="test -s one.txt || test -s two.txt", protect=["README.md"])
            result = session.receive(timeout=40)["result"]
            receipt = json.loads(result["content"][0]["text"])
            self.assertFalse(result["isError"], receipt.get("failed_slices") or receipt.get("error"))
            self.assertEqual(receipt["changed_files"], ["one.txt", "two.txt"])
            _, status = self._run_bbx("status", str(repo), receipt["run_id"])
            self.assertEqual([item["spec"]["scope"]["protected"] for item in status["run"]["slices"].values()],
                             [["README.md"], ["README.md"]])
            session.call("bbx_exec", 2, repo=str(repo), sandbox="cow",
                         prompt_text="-COW_MUTATE_PROBE 'quoted'\n" + "中" * 23_000)
            result = session.receive(timeout=40)["result"]
            receipt = json.loads(result["content"][0]["text"])
            self.assertFalse(result["isError"], receipt)
            self.assertEqual(receipt["raw_text"], "COW_OK")
            self.assertEqual(receipt["repo_head_sha"], init_sha)
            self.assertFalse((repo / "cow_probe.txt").exists())
            session.call("bbx_review", 3, repo=str(repo), branch="feat/mcp", gate="true", focus="Inspect batch")
            result = session.receive(timeout=40)["result"]
            self.assertTrue(result["isError"])
            review = json.loads(result["content"][0]["text"])
            self.assertEqual(review.get("reason"), "receipt_invalid", review)
            session.call("bbx_merge_main", 4, repo=str(repo), branch="feat/mcp", verified_sha="f" * 40)
            result = session.receive()["result"]
            self.assertTrue(result["isError"])
            self.assertNotEqual(json.loads(result["content"][0]["text"])["exit_code"], 0)

        validate_release_snapshot(self.snap_a)
        self.assertFalse(os.path.lexists(self.snap_a / "bbx-steward"))
        runtime.chmod(0o755)
        (runtime / "mcp_config.json").unlink()
        runtime.chmod(0o555)
        for allow_legacy_rollback in (False, True):
            with self.subTest(allow_legacy_rollback=allow_legacy_rollback):
                with self.assertRaisesRegex(ValueError, "mcp_config.json"):
                    validate_release_snapshot(self.snap_a, allow_legacy_rollback=allow_legacy_rollback)

    def test_post_tool_deduplicates_truncated_mcp_work_receipt(self) -> None:
        repo = self.tmp / "large-work"
        self.init_repo(repo)
        target = self.tmp / "large_work_cli.py"
        target.write_text(textwrap.dedent(f'''\
            import json
            import subprocess
            import sys

            if sys.argv[1:] == ["status", "--probe"]:
                print(json.dumps({{"contract_version": {CLI_CONTRACT_VERSION!r}}}))
                sys.exit(0)
            proc = subprocess.run([sys.executable, "-B", {str(self.bbx_bin)!r}, *sys.argv[1:]],
                                  check=True, stdout=subprocess.PIPE)
            receipt = json.loads(proc.stdout)
            prefix = {{"details": {{"preflight_event_id": "nested", "ok": False,
                                   "notes": ('中' + chr(34) + chr(92) + '}}],:') * 250_000}}}}
            print(json.dumps({{**prefix, **receipt, "exit_code": proc.returncode}}, ensure_ascii=False))
            '''), encoding="utf-8")
        entry = self.plugins_dir / "bbx-runtime" / "bin" / "bbx-mcp"
        arguments = {
            "repo": str(repo), "branch": "feat/large-work", "intent": "SLICE_TARGET=large.txt",
            "verify_cmd": "test -s large.txt",
        }
        with mcp_session(entry, self._env({"BBX_RUNTIME_BIN": str(target)})) as session:
            session.call("bbx_work", **arguments)
            result = session.receive(timeout=40)["result"]
        self.assertFalse(result["isError"], result)
        output = result["content"][0]["text"]
        self.assertLessEqual(len(output.encode("utf-8")), 1_048_576)
        receipt = json.loads(output)
        self.assertIs(receipt["ok"], True)
        self.assertEqual(receipt["exit_code"], 0)
        self.assertIs(receipt["truncated"], True)
        self.assertTrue(receipt["raw_preview"])
        self.assertRegex(receipt["run_id"], r"^[0-9a-f]{32}$")
        self.assertEqual(receipt["branch"], "feat/large-work")
        ledger = FactLedger(self.log_dir)
        rows, cursor = ledger.read_outbound_allowlist_batch()
        event = next(row for row in rows if row["event_id"] == receipt["preflight_event_id"])
        self.assertEqual(event["action"], "work")

        payload = json.dumps({
            "cwd": str(repo), "toolCall": {"name": "bbx_work", "args": arguments}, "toolResult": result,
        })
        for _ in range(2):
            self.assertEqual(self._run_hook("PostToolUse", payload), (0, ""))
            self.assertEqual(ledger.current_tail_cursor(), cursor)

        lead_transcript = self.home / ".gemini/antigravity/brain/lead-01/.system_generated/logs/transcript.jsonl"
        lead_payload = json.dumps({
            "cwd": str(repo),
            "conversationId": "lead-01",
            "transcriptPath": str(lead_transcript),
            "toolCall": {"name": "bbx_work", "args": arguments},
            "toolResult": result,
        })
        self.assertEqual(self._run_hook("PostToolUse", lead_payload), (0, ""))
        after_first_ptr = ledger.current_tail_cursor()
        self.assertNotEqual(after_first_ptr, cursor)
        self.assertEqual(self._run_hook("PostToolUse", lead_payload), (0, ""))
        self.assertEqual(ledger.current_tail_cursor(), after_first_ptr)
