"""Submit, exec, review, and hook receipts through the exported MCP bridge."""

from contextlib import chdir
import fcntl
import json
import os
from stat import S_IMODE
import textwrap
import time
from unittest.mock import patch

from assembly.build_release import validate_release_snapshot
from assembly.container import OCC_WRITERS_LOCK
from contracts.cli.cli_contract import CLI_CONTRACT_VERSION, MCP_HOST_TIMEOUT_SEC
from contracts.cli.receipt_contract import MCP_OUTPUT_LIMIT_BYTES, encode_cli_receipt
from tests.assembly import _assembly_test_base
from tests.assembly.fixtures import ledger_rows, mcp_session


class ExportedMcpTests(_assembly_test_base.AssemblyTestBase):
    def test_snapshot_requires_host_even_for_v10_rollback(self):
        self._use_local_snapshot()
        runtime = self.snap_a / "bbx-runtime"
        host = runtime / "assembly/bbx_job_host.py"
        self.assertEqual(S_IMODE(host.stat().st_mode), 0o444)
        host.parent.chmod(0o755)
        host.unlink()
        host.parent.chmod(0o555)
        with self.assertRaisesRegex(ValueError, "bbx_job_host"):
            validate_release_snapshot(self.snap_a, rollback=True)
        contract = runtime / "contracts/cli/cli_contract.py"
        contract.chmod(0o644)
        contract.write_text('CLI_CONTRACT_VERSION = "10.6"\n')
        contract.chmod(0o444)
        with self.assertRaisesRegex(ValueError, "bbx_job_host"):
            validate_release_snapshot(self.snap_a, rollback=True)
        with self.assertRaisesRegex(ValueError, "bbx_job_host"):
            validate_release_snapshot(self.snap_a)

    def test_detached_snapshot_host_survives_bridge_eof(self):
        self._use_local_snapshot()
        runtime = self.snap_a / "bbx-runtime"
        # Replace the OCC constructor in this private fixture for both independent interpreters.
        container = runtime / "assembly/container.py"
        container.chmod(0o644)
        with container.open("a") as stream:
            stream.write(textwrap.dedent("""
                class WorktreeOccEngine:
                    def __init__(self, **callbacks):
                        pass

                    def submit(self, repo, **options):
                        from contracts.ports.worktree_contract import LeaseTicket, SubmitResult, TicketBinding

                        assert "BBX_OUTPUT_PROFILE" not in os.environ
                        (repo / "registered").write_text(options["request_id"])
                        identity = dict(request_id=options["request_id"], lease_id="lease", generation=2,
                                        instance_id="instance", run_id="run", slice_id="s1", attempt_id="attempt")
                        ticket = LeaseTicket(**identity, branch=options["branch"], state="ACTIVE",
                                             binding=TicketBinding(**identity))
                        return SubmitResult(request_id=ticket.request_id, run_id=ticket.run_id,
                                            tickets=(ticket,), replayed=False)

                    def handoff_camp(self, repo, receipt, *, job_pid):
                        (repo / "host").write_text(str(job_pid))

                    def run_camp(self, repo, receipt):
                        assert int((repo / "host").read_text()) == os.getpid()
                        ticket, = receipt.tickets
                        lease_id, generation = ticket.lease_id, ticket.generation
                        assert (receipt.request_id, receipt.run_id, receipt.replayed) == ("req", "run", False)
                        assert (ticket.branch, ticket.instance_id) == ("feat/jobs", "instance")
                        binding = ticket.binding
                        assert (binding.request_id, binding.run_id, binding.slice_id) == ("req", "run", "s1")
                        assert (binding.lease_id, binding.generation) == (lease_id, generation)
                        assert (binding.instance_id, binding.attempt_id) == ("instance", "attempt")
                        assert (repo / "registered").read_text() == "req"
                        assert os.getsid(0) == os.getpid()
                        deadline = time.monotonic() + 10
                        while not (repo / "disconnected").exists() and time.monotonic() < deadline:
                            time.sleep(0.02)
                        (repo / "result").write_text(f"{lease_id}:{generation}")
                        (repo / "result").rename(repo / "finished")
            """))
        container.chmod(0o444)
        repo = self.tmp / "repo"
        repo.mkdir()
        env = self._env()
        env.pop("BBX_RUNTIME_BIN", None)
        with mcp_session(runtime / "bin/bbx-mcp", env) as session:
            session.call("bbx_submit", repo=str(repo), branch="feat/jobs", request_id="req", verify_cmd="true",
                         allow=["result"])
            result = session.receive()["result"]
            self.assertFalse(result["isError"], result)
            receipt = json.loads(result["content"][0]["text"])
            self.assertIs(receipt["ok"], True)
            self.assertEqual((receipt["request_id"], receipt["run_id"]), ("req", "run"))
            self.assertTrue(receipt["preflight_event_id"])
            self.assertNotIn("ticket_defaults", receipt)
            self.assertNotIn("replayed", receipt)
            self.assertEqual(receipt["tickets"], [{
                "lease_id": "lease", "slice_id": "s1", "branch": "feat/jobs",
                "instance_id": "instance", "state": "ACTIVE",
            }])
        with (self.cfg_dir / OCC_WRITERS_LOCK).open() as lock:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        (repo / "disconnected").touch()
        finished = repo / "finished"
        deadline = time.monotonic() + 10
        while not finished.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(finished.read_text(), "lease:2")

    def test_exported_consult_uses_host_workspace_for_omitted_and_dot_repo(self):
        self._use_local_snapshot()
        runtime = self.plugins_dir / "bbx-runtime"
        # Echo the actual turn directory without launching a pool or opening a proxy socket.
        container = runtime / "assembly/container.py"
        container.chmod(0o644)
        with container.open("a") as stream:
            stream.write(textwrap.dedent("""
                class CodexRunner(CodexRunner):
                    def run_turn(self, req, **kwargs):
                        assert req.repo == req.cwd and req.sandbox == "readonly"
                        return TurnResult(True, 0, raw_text=req.cwd)
            """))
        container.chmod(0o444)
        server = json.loads((runtime / "mcp_config.json").read_bytes())["mcpServers"]["bbx"]
        self.assertNotIn("cwd", server)
        entry = server["args"][-1].replace("${PLUGIN_ROOT}", str(runtime))
        repo = self.tmp / "host workspace"
        head = self.init_repo(repo)
        transcript = self.home / ".gemini/antigravity/brain/research/.system_generated/logs/transcript.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text(json.dumps({
            "type": "SYSTEM_MESSAGE", "content": "<SYSTEM_MESSAGE>[Message] sender=parent content=Inspect",
        }) + "\n")
        with chdir(repo):
            session = self.enterContext(mcp_session(entry, os.environ.copy()))
        self.enterContext(patch.object(self, "_env", os.environ.copy))
        host = {"workspacePaths": [str(repo)], "cwd": str(self.tmp),
                "conversationId": "research", "transcriptPath": str(transcript)}
        for index, operand in enumerate(({}, {"repo": "."}), 1):
            with self.subTest(operand=operand):
                args = {"prompt_text": "Inspect", **operand}
                payload = {**host, "toolCall": {"name": "bbx_consult", "args": args}}
                code, out = self._run_hook("PreToolUse", json.dumps(payload))
                self.assertEqual((code, json.loads(out)), (0, {"decision": "allow"}))
                session.call("bbx_consult", index, **args)
                result = session.receive()["result"]
                receipt = json.loads(result["content"][0]["text"])
                self.assertFalse(result["isError"], receipt)
                self.assertEqual(receipt["repo_head_sha"], head)
                self.assertEqual(receipt["raw_text"], str(repo))
                payload["toolResult"] = result
                self.assertEqual(self._run_hook("PostToolUse", json.dumps(payload)), (0, ""))
        rows = ledger_rows(self.log_dir)
        self.assertEqual(sum(row["action"] == "turn_complete" for row in rows), 2)
        self.assertTrue(any(row["component"] == "runtime_hook" for row in rows))
        self.assertEqual({row["local_only"]["repo"] for row in rows}, {str(repo)})

        protected = {**host, "cwd": str(repo), "workspacePaths": [str(self.home / ".agents/skills")],
                     "toolCall": {"name": "call_mcp_tool", "args": {
                         "ServerName": "bbx", "ToolName": "bbx_consult", "Arguments": {"prompt_text": "Inspect"},
                     }}}
        code, out = self._run_hook("PreToolUse", json.dumps(protected))
        self.assertEqual((code, json.loads(out)["decision"]), (0, "deny"))
        self.assertIn("protected path", json.loads(out)["reason"])

    def test_exported_mcp_calls_submit_exec_and_review(self) -> None:
        runtime = self.snap_a / "bbx-runtime"
        entry = self.plugins_dir / "bbx-runtime" / "bin" / "bbx-mcp"
        config = json.loads((runtime / "mcp_config.json").read_text(encoding="utf-8"))
        self.assertEqual(config["mcpServers"]["bbx"], {
            "command": "python3", "args": ["-B", "-u", "${PLUGIN_ROOT}/bin/bbx-mcp"],
            "timeoutSeconds": MCP_HOST_TIMEOUT_SEC,
        })
        self.assertEqual(S_IMODE(entry.stat().st_mode), 0o555)
        self.assertEqual(CLI_CONTRACT_VERSION, "16.0")
        self.assertTrue((runtime / "assembly" / "bbx_mcp.py").is_file())
        self.assertTrue((runtime / "assembly" / "egress.py").is_file())
        self.assertFalse(os.path.lexists(self.snap_a / "bbx-steward"))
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
            session.call("bbx_branch", repo=str(repo), branch="feat/mcp", goal="Inspect batch", gate="true")
            result = session.receive()["result"]
            self.assertFalse(result["isError"], result)
            branch = json.loads(result["content"][0]["text"])
            self.assertEqual(branch["branch"], "feat/mcp")
            self.assertEqual(branch["contract"]["goal"], "Inspect batch")
            self.assertNotIn("reviews", branch)
            self.assertNotIn("merged_children", branch)
            for call_id, options in ((6, {}), (7, {"history": True})):
                with self.subTest(options=options):
                    session.call("bbx_status", call_id, repo=str(repo), branch="feat/mcp", **options)
                    result = session.receive()["result"]
                    self.assertFalse(result["isError"], result)
                    status = json.loads(result["content"][0]["text"])
                    active, = status["branches"]
                    self.assertEqual(active["instance_id"], branch["instance_id"])
                    for key in ("runs", "total_runs", "merges", "total_merges"):
                        self.assertEqual(key in status, bool(options), key)
            # Exercise large stdin, slice validation and the exported guard before OCC dispatch.
            session.call("bbx_submit", 5, repo=str(repo), branch="feat/mcp", request_id="mcp-1",
                         slices=slices, run_id="mcp-batch", verify_cmd="git push", protect=["README.md"])
            result = session.receive()["result"]
            receipt = json.loads(result["content"][0]["text"])
            self.assertTrue(result["isError"], receipt)
            self.assertEqual(receipt["code"], "VERIFY_CMD_DISALLOWED")
            self.assertIs(receipt["ok"], False)
            self.assertEqual(receipt["exit_code"], 2)
            self.assertNotIn("details", receipt)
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
            review = json.loads(result["content"][0]["text"])
            self.assertTrue(result["isError"], review)
            self.assertEqual(review["reason"], "receipt_invalid", review)
            self.assertNotIn("out_path", review)
            self.assertNotIn("main_base_sha", review)

            session.call("bbx_merge_main", 4, repo=str(repo), branch="feat/mcp", verified_sha="f" * 40)
            result = session.receive()["result"]
            self.assertTrue(result["isError"])
            self.assertNotEqual(json.loads(result["content"][0]["text"])["exit_code"], 0)

    def test_exec_inline_summary_and_saved_body(self) -> None:
        for summary in ("", "answer", "short"):
            with self.subTest(summary=summary):
                payload = {"ok": True, "raw_text": "answer", "summary": summary}
                inline = json.loads(encode_cli_receipt(payload, "mcp", command="exec"))
                self.assertEqual(inline["raw_text"], "answer")
                if summary == "answer":
                    self.assertNotIn("summary", inline)
                else:
                    self.assertEqual(inline["summary"], summary)
                saved = {**payload, "out": str(self.tmp / "answer.txt")}
                self.assertEqual(json.loads(encode_cli_receipt(saved, "mcp", command="exec")),
                                 {"ok": True, "out": saved["out"]})

    def test_wait_failure_preserves_nested_verification(self) -> None:
        verify = {"ok": False, "exit_code": 1, "vacuous": False, "output_tail": "failed",
                  "matched_repo_paths": ["one.txt"]}
        payload = {"ok": False, "state": "ESCALATED", "lease_id": "lease", "verify": verify,
                   "join_verify": verify, "failure_attribution": {"probe_failure": {"verify": verify}}}
        receipt = json.loads(encode_cli_receipt(payload, "mcp", command="wait"))
        self.assertNotIn("verify", receipt)
        self.assertEqual(receipt["join_verify"], verify)
        self.assertEqual(receipt["failure_attribution"]["probe_failure"]["verify"], verify)

    def test_post_tool_deduplicates_projected_mcp_submit_receipt(self) -> None:
        repo = self.tmp / "large-submit"
        self.init_repo(repo)
        target = self.tmp / "large_submit_cli.py"
        target.write_text(textwrap.dedent(f'''\
            import json
            import os
            import sys

            if sys.argv[1:] == ["status", "--probe"]:
                print(json.dumps({{"contract_version": {CLI_CONTRACT_VERSION!r}}}))
                sys.exit(0)
            sys.path.insert(0, {str(self.snap_a / "bbx-runtime")!r})
            from assembly.egress import emit_cli_receipt
            from boxes.fact_ledger import FactLedger
            from contracts.ports.ledger_contract import FactEventInput

            event = FactLedger(os.environ["BBX_LOG_DIR"]).append_event(FactEventInput(
                component="worktree_occ", action="submit", exit_code=0, repo=sys.argv[-1],
            ))
            receipt = {{
                "details": {{"preflight_event_id": "nested", "ok": False,
                             "notes": ('中' + chr(34) + chr(92) + '}}],:') * 250_000}},
                "preflight_event_id": event, "ok": True, "exit_code": 0,
                "request_id": "large-1", "run_id": "a" * 32, "branch": "feat/large-submit",
                "tickets": [{{"lease_id": "lease-1", "slice_id": "s1", "branch": "feat/large-submit",
                             "instance_id": "instance", "state": "ACTIVE", "generation": 2,
                             "binding": {{"request_id": "large-1"}}}}],
            }}
            emit_cli_receipt(receipt, os.environ["BBX_OUTPUT_PROFILE"], command="submit")
            '''), encoding="utf-8")
        entry = self.plugins_dir / "bbx-runtime" / "bin" / "bbx-mcp"
        arguments = {
            "repo": str(repo), "branch": "feat/large-submit", "intent": "SLICE_TARGET=large.txt",
            "verify_cmd": "test -s large.txt", "request_id": "large-1", "allow": ["large.txt"],
        }
        with mcp_session(entry, self._env({"BBX_RUNTIME_BIN": str(target)})) as session:
            session.call("bbx_submit", **arguments)
            result = session.receive(timeout=40)["result"]
        self.assertFalse(result["isError"], result)
        output = result["content"][0]["text"]
        self.assertLessEqual(len(output.encode("utf-8")), MCP_OUTPUT_LIMIT_BYTES)
        receipt = json.loads(output)
        self.assertIs(receipt["ok"], True)
        self.assertNotIn("exit_code", receipt)
        self.assertNotIn("truncated", receipt)
        self.assertNotIn("details", receipt)
        self.assertNotIn("branch", receipt)
        self.assertEqual(receipt["tickets"], [{
            "lease_id": "lease-1", "slice_id": "s1", "branch": "feat/large-submit",
            "instance_id": "instance", "state": "ACTIVE",
        }])
        self.assertEqual(receipt["run_id"], "a" * 32)
        self.assertEqual(receipt["request_id"], "large-1")
        rows = ledger_rows(self.log_dir)
        event = next(row for row in rows if row["event_id"] == receipt["preflight_event_id"])
        self.assertEqual(event["action"], "submit")

        payload = json.dumps({
            "cwd": str(repo), "toolCall": {"name": "bbx_submit", "args": arguments}, "toolResult": result,
        })
        self.assertEqual(self._run_hook("PostToolUse", payload), (0, ""))
        self.assertEqual(ledger_rows(self.log_dir), rows)
        self.assertEqual(self._local_hook(self.runtime, "PostToolUse", payload), (0, ""))
        self.assertEqual(ledger_rows(self.log_dir), rows)

        lead_transcript = self.home / ".gemini/antigravity/brain/lead-01/.system_generated/logs/transcript.jsonl"
        lead_payload = json.dumps({
            "cwd": str(repo),
            "conversationId": "lead-01",
            "transcriptPath": str(lead_transcript),
            "toolCall": {"name": "bbx-runtime_bbx_bbx_submit", "args": arguments},
            "toolResult": result,
        })
        self.assertEqual(self._local_hook(self.runtime, "PostToolUse", lead_payload), (0, ""))
        after_pointer = ledger_rows(self.log_dir)
        self.assertEqual(len(after_pointer), len(rows) + 1)
        self.assertEqual(self._local_hook(self.runtime, "PostToolUse", lead_payload), (0, ""))
        self.assertEqual(ledger_rows(self.log_dir), after_pointer)
        pointer, = [row for row in after_pointer if row not in rows]
        self.assertTrue(pointer["idempotency_key"].startswith("sess_ptr_lead-01_"))
        self.assertNotIn("preflight_event_id", pointer)

        # A projected ticket collection can exceed the budget even after private fields are gone.
        oversized = {**receipt, "tickets": receipt["tickets"] * 12_000}
        frame = encode_cli_receipt(oversized, "mcp", command="submit")
        self.assertLessEqual(len(frame), MCP_OUTPUT_LIMIT_BYTES)
        incomplete = json.loads(frame)
        self.assertIs(incomplete["ok"], False)
        self.assertIs(incomplete["truncated"], True)
        self.assertIs(incomplete["evidence_incomplete"], True)
        self.assertEqual(incomplete["preflight_event_id"], event["event_id"])
        failed_payload = json.dumps({
            "cwd": str(repo),
            "toolCall": {"name": "call_mcp_tool", "args": {
                "ServerName": "bbx-runtime_bbx", "ToolName": "bbx_submit", "Arguments": arguments,
            }},
            "toolResult": {"isError": True, "content": [{"type": "text", "text": frame.decode("utf-8")}]},
        })
        self.assertEqual(self._run_hook("PostToolUse", failed_payload), (0, ""))
        after_failure = ledger_rows(self.log_dir)
        self.assertEqual(len(after_failure), len(after_pointer) + 1)
        failure, = [row for row in after_failure if row not in after_pointer]
        self.assertEqual(failure["idempotency_key"], "post_error_" + event["event_id"])
        self.assertEqual(failure["anomaly_type"], "TOOL_EXEC_ERROR")
        self.assertNotEqual(failure["exit_code"], 0)
        self.assertNotIn("preflight_event_id", failure)
        self.assertEqual(self._local_hook(self.runtime, "PostToolUse", failed_payload), (0, ""))
        self.assertEqual(ledger_rows(self.log_dir), after_failure)
