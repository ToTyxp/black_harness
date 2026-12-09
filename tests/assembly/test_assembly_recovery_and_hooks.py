"""Assembly smoke tests for recovery, hooks, and read-only observation."""

from __future__ import annotations

import json
import os
from pathlib import Path
from shlex import join
from stat import S_IMODE
import subprocess
import sys
import textwrap
from unittest.mock import patch

from assembly.build_release import validate_release_snapshot
from assembly.container import build_runtime
from boxes.fact_ledger import FactLedger
from boxes.worktree_occ import _git
from contracts.cli_contract import CLI_CONTRACT_VERSION
from tests.assembly import _assembly_test_base
from tests.assembly.fixtures import SCORECARD_METRICS, SHARED_CONTENT, SHARED_FILE, git, init_repo, mcp_session


class AssemblyRecoveryAndHooksTests(_assembly_test_base.AssemblyTestBase):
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

    def test_post_tool_merge_requires_success_evidence(self) -> None:
        repo = self.tmp / "post"
        init_repo(repo)
        code, work = self._run_bbx(
            "work", str(repo), "--branch", "feat/probe", "--intent", "SLICE_TARGET=done.txt",
            "--verify-cmd", "test -s done.txt",
        )
        self.assertEqual(code, 0, work)
        sha = work["head_sha"]
        code, merged = self._run_bbx("merge-main", str(repo), "probe", sha)
        self.assertEqual(code, 0, merged)
        git(repo, "branch", "feat/another", sha)
        code, failed = self._run_bbx("merge-main", str(repo), "feat/another", sha)
        self.assertNotEqual(code, 0, failed)
        self.assertEqual(failed["code"], "MERGE_RECORD_CONFLICT")
        arguments = {"repo": str(repo), "branch": "feat/probe", "verified_sha": sha}
        lazy = {"name": "call_mcp_tool", "args": {
            "ServerName": "bbx", "ToolName": "bbx_merge_main", "Arguments": json.dumps(arguments),
        }}
        eager = {"name": "bbx-runtime_bbx_bbx_merge_main", "args": arguments}
        output = {"content": [{"type": "text", "text": json.dumps(merged)}], "isError": False}
        ledger = FactLedger(self.log_dir)
        for conversation, call, fields, marked in (
            ("host-error", lazy, {"error": "command failed", "toolResult": output}, False),
            ("error-with-receipt", eager, {"error": True}, False),
            ("mcp-error", eager, {"toolResult": {**output, "isError": True}}, False),
            ("unknown", {**eager, "args": {**arguments, "verified_sha": "f" * 40}}, {}, False),
            ("failed-merge", {**eager, "args": {**arguments, "branch": "feat/another"}}, {}, False),
            ("failed-cli-merge", {"name": "run_command", "args": {"commandLine": join([
                str(self.bbx_bin), "merge-main", str(repo), "feat/another", sha,
            ])}}, {}, False),
            ("lazy-success", lazy, {"toolResult": output}, True),
            ("eager-receipt", eager, {}, True),
            ("cli-receipt", {"name": "run_command", "args": {"commandLine": join([
                str(self.bbx_bin), "merge-main", str(repo), "refs/heads/feat/probe", sha,
            ])}}, {}, True),
        ):
            with self.subTest(conversation=conversation):
                payload = json.dumps({"conversationId": conversation, "cwd": str(repo), "toolCall": call, **fields})
                self.assertEqual(self._run_hook("PostToolUse", payload), (0, ""))
                self.assertEqual(ledger.has_preflight_event(f"merge_sess_{conversation}_{sha[:12]}"), marked)
                if marked:
                    cursor = ledger.current_tail_cursor()
                    self._run_hook("PostToolUse", payload)
                    self.assertEqual(ledger.current_tail_cursor(), cursor)

        pointers, _ = ledger.read_local_session_pointers()
        self.assertEqual({pointer.conversation_id for pointer in pointers},
                         {"lazy-success", "eager-receipt", "cli-receipt"})

    def test_post_tool_deduplicates_truncated_mcp_work_receipt(self) -> None:
        repo = self.tmp / "large-work"
        init_repo(repo)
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

    def test_snapshot_numeric_options_and_failed_batch_telemetry(self) -> None:
        repo = self.tmp / "invalid-and-failed"
        init_repo(repo)
        work = ("work", str(repo), "--branch", "feat/invalid", "--intent", "one", "--verify-cmd", "true")
        for args in (
            ("run", str(repo), "batch", "one", "--max-attempts", "0"),
            (*work, "--max-attempts", "-1"),
            (*work, "--max-attempts", "1.5"),
            (*work, "--head-start-sec", "-0.5"),
            (*work, "--head-start-sec", "nan"),
            (*work, "--head-start-sec", "inf"),
        ):
            with self.subTest(args=args):
                code, invalid = self._run_bbx(*args)
                self.assertEqual((code, invalid["phase"], invalid["code"]), (2, "cli", "INVALID_ARGUMENTS"))

        slices = [{
            "slice_id": "one", "intent": "SLICE_TARGET=src/file.txt HEAL_VERIFY",
            "scope": {"allowed": ["src/**"]}, "verify_cmd": "grep -qx 'delivered src/file.txt' src/file.txt",
        }]
        code, batch = self._run_bbx(
            "work", str(repo), "--branch", "feat/failure", "--goal", "Fail verification",
            "--run-id", "batch", "--slices", json.dumps(slices), "--max-attempts", "1",
        )
        self.assertEqual(code, 1, batch)
        first = batch["results"][0]
        self.assertEqual(first["reason"], "VERIFY_NONZERO_EXIT")
        rows, _ = FactLedger(self.log_dir).read_outbound_allowlist_batch()
        event = next(row for row in rows if row["event_id"] == batch["preflight_event_id"])
        self.assertEqual((event["exit_code"], event["anomaly_type"]), (1, "VERIFY_CMD_FAILED"))
        code, fresh = self._run_bbx("run", str(repo), "batch", "one", "--continue", "--fresh-session", "--auto-stage")
        self.assertEqual(code, 0, fresh)
        self.assertTrue(fresh["staged"])
        self.assertIsNone(fresh["session_id"])
        self.assertNotEqual(fresh["turn"]["session_id"], first["turn"]["session_id"])

    def test_2_five_slot_guard_and_fail_closed_hook_truth_table(self) -> None:
        # 1. Corrupt / empty PreToolUse stdin -> Fail-Closed deny; Stop -> exits 0
        code, empty_out = self._run_hook("PreToolUse", "")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(empty_out)["decision"], "deny")
        self.assertIn("HOOK_FAIL_CLOSED", json.loads(empty_out)["reason"])

        stop_code, stop_out = self._run_hook("Stop", "{corrupt-json")
        self.assertEqual(stop_code, 0)
        self.assertEqual(stop_out, "")

        # 2. Untrusted session (missing transcript & user input) -> deny edit_file & run_command
        for tool_name, args in (
            ("edit_file", {"path": str(self.tmp / "a.txt")}),
            ("run_command", {"commandLine": "ls -la"}),
        ):
            _, out = self._run_hook(
                "PreToolUse",
                json.dumps({"cwd": str(self.tmp), "toolCall": {"name": tool_name, "args": args}}),
            )
            self.assertEqual(json.loads(out)["decision"], "deny")

        # 3. Coordinator touching CODEX_SENSITIVE_PATHS (~/.codex/.env) -> unconditional deny
        _, sens_out = self._run_hook(
            "PreToolUse",
            json.dumps({
                "cwd": str(self.tmp),
                "lastUserInput": "Read env",
                "toolCall": {"name": "read_file", "args": {"path": str(self.home / ".codex" / ".env")}},
            }),
        )
        self.assertEqual(json.loads(sens_out)["decision"], "deny")

        # 4. Coordinator work is allowed and merge-main requires host confirmation.
        repo = self.tmp / "work-repo"
        repo.mkdir()
        _, batch_allow_out = self._run_hook(
            "PreToolUse",
            json.dumps({
                "cwd": str(repo),
                "lastUserInput": "Proceed",
                "toolCall": {
                    "name": "run_command",
                    "args": {
                        "commandLine": f"python3 -B {self.bbx_bin} work {repo} --branch feat/x --goal g --slices '[]'"
                    },
                },
            }),
        )
        self.assertEqual(json.loads(batch_allow_out)["decision"], "allow")

        ledger = FactLedger(self.log_dir)
        cursor = ledger.current_tail_cursor()
        verified_sha = "b" * 40
        merge_args = {"repo": str(repo), "branch": "feat/x", "verified_sha": verified_sha}
        tools = [
            ("bbx-runtime_bbx_bbx_merge_main", merge_args, "force_ask", "pre_tool_force_ask"),
            ("call_mcp_tool", {
                "ServerName": "bbx", "ToolName": "bbx_merge_main", "Arguments": json.dumps(merge_args),
            }, "force_ask", "pre_tool_force_ask"),
        ]
        for command, decision, action in (
            (join(["python3", "-B", str(self.bbx_bin), "merge-main", str(repo), "feat/x", verified_sha]),
             "force_ask", "pre_tool_force_ask"),
            (join(["python3", "-B", str(self.bbx_bin), "update-spec", str(repo), "run", "s1",
                   "--patch", '{"verify_cmd":"true"}']), "ask", "pre_tool_ask"),
            ("git push", "force_ask", "pre_tool_force_ask"),
            ("git merge feat/x", "force_ask", "pre_tool_force_ask"),
            ("git reset --hard", "force_ask", "pre_tool_force_ask"),
            ("git commit --am", "force_ask", "pre_tool_force_ask"),
            ("git commit -m --amend", "allow", None),
        ):
            tools.append(("run_command", {"commandLine": command}, decision, action))

        for tool_name, args, decision, action in tools:
            with self.subTest(tool=tool_name, args=args):
                code, out = self._run_hook("PreToolUse", json.dumps({
                    "cwd": str(repo),
                    "lastUserInput": "Proceed",
                    "toolCall": {"name": tool_name, "args": args},
                }))
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(out)["decision"], decision)
                rows, cursor = ledger.read_outbound_allowlist_batch(since_cursor=cursor)
                self.assertEqual([row["action"] for row in rows], [action] if action else [])

    def test_3_headless_exec_wrapper_stripping_zero_event_polling_and_observer(self) -> None:
        repo = self.tmp / "exec-repo"
        init_repo(repo)
        prompt_text = "COW_MUTATE_PROBE please inspect."
        session = self.home / ".gemini/antigravity/brain/exec-test"
        session.mkdir(parents=True)
        out_file = self.tmp / "review_out.md"

        # CoW exec mutates inside CoW copy while leaving source repo untouched!
        code, exec_res = self._run_bbx(
            "exec",
            str(repo),
            "--sandbox",
            "cow",
            "--prompt-text", "-", "--agy-session", str(session),
            "--out",
            str(out_file),
            stdin=prompt_text,
        )
        self.assertEqual(code, 0, exec_res)
        self.assertFalse((repo / "cow_probe.txt").exists())
        self.assertEqual(out_file.read_text(encoding="utf-8"), "COW_OK")
        self.assertTrue(exec_res["preflight_event_id"])

        def _events_bytes() -> int:
            ev_dir = self.log_dir / "events"
            if not ev_dir.exists():
                return 0
            return sum(p.stat().st_size for p in ev_dir.glob("*.jsonl"))

        bytes_after_exec = _events_bytes()
        self.assertGreater(bytes_after_exec, 0)

        # Feed Antigravity-wrapped run_command output into PostToolUse -> preflight_event_id deduplicates (0 new bytes)!
        wrapped = textwrap.dedent(f"""\
            Created At: 2026-12-01T18:00:00+08:00
            Completed At: 2026-12-01T18:00:02+08:00
            Command exited with code 0.

            Command output:
            {json.dumps(exec_res)}
        """)
        self._run_hook(
            "PostToolUse",
            json.dumps({
                "cwd": str(repo),
                "workspace": str(repo),
                "toolCall": {
                    "name": "run_command",
                    "args": {"commandLine": f"ENV_TAG=1 python3 -B {self.bbx_bin} exec {repo} --prompt-text=- --agy-session {session}"},
                },
                "toolResult": wrapped,
            }),
        )
        self.assertEqual(_events_bytes(), bytes_after_exec)

        # Poll `bbx status --pool` 3 times -> returns live running pool AND 0 bytes added to events/*.jsonl!
        for _ in range(3):
            s_code, s_res = self._run_bbx("status", "--pool")
            self.assertEqual(s_code, 0)
            self.assertTrue(s_res["pool"]["running"])
        self.assertEqual(_events_bytes(), bytes_after_exec)
        code, probe = self._run_bbx("status", "--probe", "--stats")
        self.assertEqual(code, 0, probe)
        self.assertEqual(probe["contract_version"], CLI_CONTRACT_VERSION)
        self.assertTrue(probe["proxy_ok"] and probe["codex_bin"] and probe["pool"]["running"])
        self.assertGreater(probe["ledger_stats"]["total_events"], 0)
        code, failed_probe = self._run_bbx("status", "--stats", extra_env={"BBX_PROXY_HOST": "not-an-ip"})
        self.assertEqual((code, failed_probe["ok"], failed_probe["proxy_ok"]), (1, False, False))
        self.assertIn("ledger_stats", failed_probe)

        # Trigger one anomaly and verify pure 3-bundle snapshot + observer ro_query!
        self._run_hook("PreToolUse", "")
        self.assertGreater(_events_bytes(), bytes_after_exec)

        ro_query = self.snap_a / "bbx-observer/sidecars/bbx_observer/ro_query.py"
        ro_repo_proc = subprocess.run(
            [sys.executable, "-B", str(ro_query), "--repo", str(repo)],
            env=self._env(),
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(len(json.loads(ro_repo_proc.stdout)["events"]), 1)

        ro_global_proc = subprocess.run(
            [sys.executable, "-B", str(ro_query)],
            env=self._env(),
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertGreaterEqual(len(json.loads(ro_global_proc.stdout)["events"]), 2)

    def test_readonly_observer_ledger_end_to_end(self) -> None:
        repo = self.tmp / "observer-ledger"
        init_repo(repo)
        run_id, branch = "observer-run", "feat/observer"
        code, work = self._run_bbx(
            "work", str(repo), "--branch", branch, "--run-id", run_id,
            "--intent", "SLICE_TARGET=done.txt", "--verify-cmd", "test -s done.txt",
        )
        self.assertEqual(code, 0, work)
        verified_sha = work["head_sha"]
        code, merged = self._run_bbx("merge-main", str(repo), branch, verified_sha)
        self.assertEqual(code, 0, merged)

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
            [(row["verified_sha"], row["main_after"]) for row in out["merges"]],
            [(verified_sha, verified_sha)],
        )
        self.assertIn(
            (merged["preflight_event_id"], "worktree_occ", "merge_main", 0),
            [(row["event_id"], row["component"], row["action"], row["exit_code"]) for row in out["events"]],
        )
