"""Exercise delegation identities, permissions and scope reservations."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import shlex
import sys
from unittest.mock import patch

from boxes.security_guard.policy import SLICE_WORKTREE_WRITE_DENY
from contracts.cli.cli_contract import BBX_SUBCOMMANDS, MCP_EXPOSED_SUBCOMMANDS, mcp_args_to_cli_argv, mcp_tool_name
from contracts.ports.guard_contract import BranchWorktreeStatus, HostToolRequest, SubagentLock
from contracts.ports.worktree_contract import BranchInstanceSnapshot
from tests.contracts._security_guard_test_base import _DelegationGuardBase
from vocab.ids import parse_branch_ref


class DelegationGuardTests(_DelegationGuardBase):
    def test_all_commands_across_host_identities_and_codex_permissions(self):
        repo = str(self.repo)
        parent = "feat/topic"
        child = self.branch
        self.binding.active_branch.side_effect = lambda root, branch: BranchInstanceSnapshot(
            parse_branch_ref(branch), "instance", coordinator="codex",
        )
        ok = ("allow", "")
        role = ("deny", "guard:host.bbx_role_denied")
        deputy_role = ("deny", "guard:deputy.bbx_role_denied")
        untrusted = ("deny", "guard:host.untrusted")
        ask = ("ask", "guard:host.confirm_command")
        force = ("force_ask", "guard:host.confirm_command")
        abstain = ("abstain", "")
        run = {"run_id": "job", "slice_id": "one"}
        # Each row specifies AGY coordinator, squad lead, deputy and Codex root decisions.
        cases = {
            "branch": (dict(branch=parent, goal="Test", gate="true", coordinator="codex"), ok, role, deputy_role, abstain),
            "delegate": (dict(branch=child, action="abort"), ok, ok, deputy_role, abstain),
            "lead": (["--branch", parent, "--tier", "flash"], ok, role, deputy_role, abstain),
            "submit": (dict(branch=parent, request_id="req", allow=["api/**"], verify_cmd="true"), ok, ok, ok, abstain),
            "wait": (dict(branch=parent, lease_ids=["s"]), ok, ok, ok, abstain),
            "abort": (dict(branch=parent, lease_id="s"), ok, ok, ok, abstain),
            "review": (dict(branch=parent), ok, ok, deputy_role, abstain),
            "consult": (dict(prompt_text="inspect"), role, role, deputy_role, role),
            "exec": (dict(prompt_text="inspect"), ok, ok, ok, abstain),
            "merge-main": (dict(branch=parent, verified_sha="a" * 40), force, role, deputy_role, abstain),
            "merge-branch": (dict(branch=child, verified_sha="a" * 40), ok, ok, deputy_role, abstain),
            "status": ({}, ok, ok, ok, abstain),
            "run": (run, ok, ok, deputy_role, abstain),
            "reverify": (run, ok, ok, deputy_role, abstain),
            "update-spec": ({**run, "patch": {"intent": "fix"}}, ask, ok, deputy_role, ask),
            "recast": (["job", "one"], ok, ok, deputy_role, abstain),
            "land-batch": (dict(run_id="job"), ok, ok, deputy_role, abstain),
            "gc": (["--apply"], force, role, deputy_role, force),
        }
        self.assertEqual(set(cases), set(BBX_SUBCOMMANDS))
        cli = (sys.executable, "-B", str(Path(__file__).resolve().parents[2] / "assembly/bbx_cli.py"))
        for command, (options, coordinator, lead, deputy, codex) in cases.items():
            for login, expected in (("Root", coordinator), (self.lock, lead), (self.deputy, deputy), ("", untrusted)):
                codex_root = codex
                if command in MCP_EXPOSED_SUBCOMMANDS:
                    args = {"repo": repo, **options}
                    if login == self.deputy and command in {"submit", "wait", "abort"}:
                        args["branch"] = child
                        if command == "submit":
                            args["allow"] = ["src/**"]
                        codex_root = ("deny", "guard:host.branch_protect")
                    argv, _ = mcp_args_to_cli_argv(command, args, stdin_threshold_bytes=sys.maxsize)
                    calls = [(mcp_tool_name(command), args)]
                else:
                    argv = [command, repo, *options]
                    calls = []
                calls.append(("run_command", {"command": shlex.join([*cli, *argv])}))
                for tool, payload in calls:
                    with self.subTest(command=command, login=login, tool=tool):
                        actual = self.host(tool, login=login, args=payload, cwd=self.repo)
                        self.assertEqual((actual.action, actual.rule), expected, actual)
                        name = "Bash" if tool == "run_command" else "mcp__bbx__" + tool
                        request = HostToolRequest(name, payload, cwd=repo, workspace=repo, last_user_input=login)
                        for subagent, result in ((False, codex_root), (True, abstain if command == "status" else role)):
                            actual = self.guard.inspect_codex_tool(request, subagent=subagent, branch_binding=self.binding)
                            self.assertEqual((actual.action, actual.rule), result, actual)
                            self.assertIsNone(actual.identity)

    def test_reservations_cover_absent_parents_and_worker_writes(self):
        self.parent = replace(self.parent, active_delegation_scopes=(("src/sub/ui.py",),),
                              active_worker_scopes=(("tests/test_*_a.py", "api/private/**"),))
        for target in ("src", "src/sub", "src/sub/ui.py", "tests", "tests/test_x_a.py", "api", "api/private"):
            with self.subTest(target=target):
                for tool in ("write_file", "delete_directory"):
                    result = self.host(tool, args={"path": target}, login=self.lock)
                    self.assertEqual((result.action, result.rule), ("deny", "guard:host.branch_protect"))
                for command in ("rm -rf", "mv other", "echo x >", "touch", "git add"):
                    result = self.host(command=f"{command} {target}", login=self.lock)
                    self.assertEqual((result.action, result.rule), ("deny", "guard:host.branch_protect"))
        (self.child / "src").mkdir()
        with patch("os.scandir", side_effect=AssertionError("Reservations must precede disk discovery")):
            for command in ("rm -rf src", "mv src backup", "mv other src/sub"):
                self.assertEqual(self.host(command=command, login=self.lock).rule, "guard:host.branch_protect")
            self.assertEqual(self.host("delete_directory", args={"path": "src"}, login=self.lock).rule,
                             "guard:host.branch_protect")
        for path in ("src/sub/api.py", "tests/test_x_b.py", "api/free"):
            self.assertEqual(self.host(command="touch " + path, login=self.lock).action, "allow")
        self.assert_bbx("deny", "exec", dict(repo=str(self.repo), prompt_text="test", out=str(self.child / "api")),
                        login=self.lock, rule="guard:host.branch_protect")
        self.status = replace(self.status, active_worker_scopes=(("src/busy",),))
        self.assertEqual(self.host(command="touch src/busy", cwd=self.dep, login=self.deputy).rule,
                         "guard:deputy.protect")

    def test_batch_conflicts_include_ancestors_even_when_protected(self):
        self.parent = replace(self.parent, active_delegation_scopes=())
        for login, branch in (("Root", "feat/topic"), (self.lock, "feat/topic"), (self.deputy, self.branch)):
            for left, right, action in (
                ("src/a", "src/a/file", "deny"), ("src/é", "src/E\u0301", "deny"),
                ("src/*_a.py", "src/test_*.py", "deny"), ("src/*_a.py", "src/*_b.py", "allow"),
            ):
                slices = [{"slice_id": "a", "scope": {"allowed": [left], "protected": [right]}},
                          {"slice_id": "b", "scope": {"allowed": [right]}}]
                args = {**self.submit, "branch": branch, "slices": slices}
                rule = "guard:deputy.protect" if login == self.deputy else "guard:host.branch_protect"
                self.assert_bbx(action, "submit", args, login=login, rule=rule if action == "deny" else "")

    def test_large_reservation_snapshots_allow_unrelated_writes_and_submissions(self):
        paths = tuple(f"src/{i}" for i in range(1200))
        args = {**self.submit, "branch": "feat/topic", "allow": ["src/free"]}
        for field in ("active_worker_scopes", "active_delegation_scopes"):
            with self.subTest(field=field):
                self.parent = BranchWorktreeStatus(self.child, True, **{field: (paths[:600], paths[600:])})
                for path, action in (("src/free", "allow"), ("src/1199", "deny"), ("src", "deny")):
                    self.assertEqual(self.host("edit_file", args={"path": path}, login=self.lock).action, action)
                self.assertEqual(self.host(command="touch src/free", login=self.lock).action, "allow")
                self.assert_bbx("allow", "submit", args, login=self.lock)
        self.assert_bbx("deny", "submit", {**args, "allow": ["src/1199"]}, login=self.lock)

    def test_multihop_links_and_class_members_preserve_intermediate_protection(self):
        self.parent = replace(self.parent, protect=("src/[ß].md", "src/[é].md", "hidden/**"),
                              active_delegation_scopes=())
        for name, action in (("ß", "deny"), ("é", "deny"), ("e", "allow"), ("s", "allow")):
            self.assertEqual(self.host(command=f"touch src/{name}.md", login=self.lock).action, action)
        (self.child / "hidden").mkdir()
        (self.child / "final").mkdir()
        for link, dest in (("start", "next"), ("next", "hidden/hop"), ("hidden/hop", "../safe"),
                           ("loop", "loop"), ("safe", "final")):
            (self.child / link).symlink_to(dest)
        for path, action in (("start/file", "deny"), ("loop", "deny"), ("safe/file", "allow")):
            self.assertEqual(self.host("write_file", args={"path": path}, login=self.lock).action, action)

    def test_delegation_directory_requires_a_specific_checkout_and_matching_binding(self):
        root = self.dep.parent
        for target in (root, root / "*", root / "dep*" / "src"):
            verdict = self.host(command=f"rm -rf {target}")
            self.assertEqual((verdict.action, verdict.reason), ("deny", SLICE_WORKTREE_WRITE_DENY))
        self.assertEqual(self.host(command="touch report", cwd=self.dep).action, "abstain")
        for login, target in ((self.lock, self.dep), (self.deputy, self.child), (self.deputy, root / "other")):
            edit = self.host("edit_file", login=login, args={"path": str(target / "src/ui.py")})
            self.assertEqual(edit.action, "deny")
        self.status = replace(self.status, child_wt=self.child)
        self.assertEqual(self.host("read_file", login=self.deputy).rule, "guard:deputy.binding_mismatch")
        for path in (root, self.dep):
            self.parent = replace(self.parent, child_wt=path)
            edit = self.host("write_file", login=self.lock, cwd=path, args={"path": str(self.dep / "file")})
            self.assertEqual(edit.action, "deny")

    def test_reserved_squad_lock_and_parent_are_untrusted_before_lookup(self):
        for parent in ("feat/plan--dep-update", "feat/plan--DEP-update"):
            login = self.lock.replace("feat/topic", parent)
            deputy = self.deputy.replace("feat/topic", parent)
            self.assertEqual(self.guard.authenticate(HostToolRequest("read_file", last_user_input=deputy)).kind,
                             "untrusted")
            for tool, args in (
                ("edit_file", {"path": "ui.py"}), ("manage_subagents", {"Action": "list"}),
                ("invoke_subagent", {**self.launch, "Prompt": deputy}),
            ):
                verdict = self.host(tool, args=args, login=login)
                self.assertEqual((verdict.action, verdict.rule), ("deny", "guard:host.untrusted"))
            self.assert_bbx("deny", "submit", {**self.submit, "branch": parent, "allow": ["ui.py"]},
                            login=login, rule="guard:host.untrusted")
            self.assert_bbx("deny", "wait", {**self.base, "branch": parent, "lease_ids": ["one"]},
                            login=login, rule="guard:host.untrusted")
        self.binding.resolve_child_worktree.assert_not_called()

    def test_deputy_lock_and_transcript_keep_the_restricted_identity(self):
        request = HostToolRequest("read_file", last_user_input=self.deputy)
        expected = SubagentLock(
            "deputy", repo=str(self.repo), branch=self.branch, protect=("src/locked.py",),
            delegation_id="lease-43", generation=2, parent_branch="feat/topic",
        )
        self.assertEqual(self.guard.authenticate(request).lock, expected)
        transcript = self.root / "transcript.jsonl"
        transcript.write_text(json.dumps({"type": "USER_INPUT", "content": "start"}) + "\n" + json.dumps({
            "type": "SYSTEM_MESSAGE", "content": f"<SYSTEM_MESSAGE>[Message] sender=lead content={self.deputy}",
        }))
        continued = replace(request, transcript_path=str(transcript), last_user_input="continue")
        self.assertEqual(self.guard.authenticate(continued).lock, expected)
        transcript.write_text(json.dumps({"type": "USER_INPUT", "content": "root"}))
        self.assertEqual(self.guard.authenticate(replace(request, transcript_path=str(transcript))).lock, expected)
        for bad in (
            self.deputy.replace("gen=2", "gen=0"), self.deputy.replace("gen=2", "gen=-1"),
            self.deputy.replace("delegation=lease-43 ", ""), self.deputy.replace("parent=feat/topic", "parent=feat/x"),
            self.deputy.replace("role=deputy", "role=squad_lead"), self.lock.replace("feat/topic", self.branch),
        ):
            with self.subTest(bad=bad):
                self.assertEqual(self.guard.authenticate(replace(request, last_user_input=bad)).kind, "untrusted")

    def test_child_user_transcript_preserves_direct_deputy_lock_checks(self):
        transcript = self.root / "child.jsonl"
        transcript.write_text(json.dumps({"type": "USER_INPUT", "content": "start"}), encoding="utf-8")
        request = HostToolRequest(
            "edit_file", {"path": "docs/other.py"}, cwd=str(self.dep), workspace=str(self.dep),
            transcript_path=str(transcript), last_user_input=self.deputy, subagent=True,
        )
        expected = self.guard.authenticate(replace(request, transcript_path=""))
        self.assertEqual(expected.kind, "locked")
        self.assertEqual(self.guard.authenticate(request), expected)
        verdict = self.guard.evaluate_host_tool(request, branch_binding=self.binding)
        self.assertEqual((verdict.action, verdict.rule), ("deny", "guard:deputy.outside_allow"))

        bad = replace(request, last_user_input=self.deputy.replace("gen=2", "gen=0"))
        self.assertEqual(self.guard.authenticate(bad).kind, "untrusted")
        verdict = self.guard.evaluate_host_tool(bad, branch_binding=self.binding)
        self.assertEqual((verdict.action, verdict.rule), ("deny", "guard:host.untrusted"))

        self.status = replace(self.status, delegation_state="ABORTED")
        verdict = self.guard.evaluate_host_tool(request, branch_binding=self.binding)
        self.assertEqual((verdict.action, verdict.rule), ("deny", "guard:deputy.revoked"))

    def test_child_system_envelope_and_malformed_transcript_precede_direct_lock(self):
        transcript = self.root / "child.jsonl"
        request = HostToolRequest(
            "read_file", transcript_path=str(transcript), last_user_input=self.deputy, subagent=True,
        )
        ordinary = json.dumps({"type": "USER_INPUT", "content": "start"})
        envelope = json.dumps({
            "type": "SYSTEM_MESSAGE", "content": "<SYSTEM_MESSAGE>[Message] sender=lead content=inspect</SYSTEM_MESSAGE>",
        })
        for records, kind in (
            ((ordinary, envelope), "subagent"), ((envelope, ordinary), "subagent"),
            ((ordinary, "{"), "untrusted"), ((ordinary, envelope, "{"), "untrusted"),
        ):
            with self.subTest(records=records):
                transcript.write_text("\n".join(records), encoding="utf-8")
                identity = self.guard.authenticate(request)
                self.assertEqual((identity.kind, identity.lock), (kind, None))

    def test_poisoned_deputy_transcript_cannot_fall_back_to_squad_lock(self):
        request = HostToolRequest("manage_subagents", {"Action": "list"}, last_user_input=self.lock)
        self.assertEqual(self.guard.evaluate_host_tool(request, branch_binding=self.binding).action, "allow")

        transcript = self.root / "deputy.jsonl"
        request = replace(request, transcript_path=str(transcript))
        record = json.dumps({"type": "USER_INPUT", "content": self.deputy})
        transcript.write_text(record + "\n", encoding="utf-8")
        verdict = self.guard.evaluate_host_tool(request, branch_binding=self.binding)
        self.assertEqual((verdict.action, verdict.rule), ("deny", "guard:deputy.spawn_denied"))

        for field in ('"x":1,"x":2', '"x":NaN', '"x":1e999'):
            with self.subTest(field=field):
                transcript.write_text(record[:-1] + "," + field + "}\n", encoding="utf-8")
                identity = self.guard.authenticate(request)
                verdict = self.guard.evaluate_host_tool(request, branch_binding=self.binding)
                self.assertEqual((identity.kind, identity.lock), ("untrusted", None))
                self.assertEqual(verdict.identity, identity)
                self.assertEqual((verdict.action, verdict.rule), ("deny", "guard:host.untrusted"))

    def test_every_tool_requires_a_live_delegation_before_dispatch(self):
        active = self.status
        for changes, rule in (
            ({"registered": False}, "binding_mismatch"), ({"delegation_id": "other"}, "binding_mismatch"),
            ({"delegation_parent_ref": "refs/heads/feat/other"}, "binding_mismatch"),
            ({"delegation_generation": 3}, "revoked"),
            *(({"delegation_state": state}, "revoked") for state in ("ESCALATED", "ABORTED", "ABSORBED")),
        ):
            self.status = replace(active, **changes)
            for tool in ("read_file", "send_message", "run_command", "invoke_subagent", "bbx_status", "unknown"):
                with self.subTest(changes=changes, tool=tool):
                    verdict = self.host(tool, login=self.deputy, args={})
                    self.assertEqual((verdict.action, verdict.rule), ("deny", "guard:deputy." + rule))
        self.assertEqual(self.host("read_file", login=self.deputy, binding=None).rule, "guard:deputy.binding_mismatch")
        transcript = self.root / "deputy.jsonl"
        transcript.write_text(json.dumps({"type": "USER_INPUT", "content": self.deputy}))
        relay = HostToolRequest("send_message", transcript_path=str(transcript), last_user_input='{"bbx_relay":"sync"}')
        self.assertEqual(self.guard.evaluate_host_tool(relay, branch_binding=self.binding).rule, "guard:deputy.revoked")

    def assert_locked_session_reads(self, login, cwd):
        for name in ("implementation_plan.md", "scratch/r1.json", ".system_generated/steps/1/output.txt"):
            path = str(self.brain / name)
            self.assertEqual(self.host("read_file", args={"Path": path}, login=login, cwd=cwd).action, "allow")
            self.assertEqual(self.host(command=shlex.join(["cat", path]), login=login, cwd=cwd).action, "allow")
        for session in (self.brain, self.brain.parent / "other"):
            path = str(session / ".system_generated/logs/transcript.jsonl")
            self.assertEqual(self.host("read_file", args={"Path": path}, login=login, cwd=cwd).action, "deny")
            self.assertEqual(self.host(command=shlex.join(["cat", path]), login=login, cwd=cwd).action, "deny")

    def test_squad_lead_session_files_and_workflow(self):
        self.assert_locked_session_reads(self.lock, self.child)
        verdict = self.host("run_workflow", login=self.lock, args={})
        self.assertEqual((verdict.action, verdict.rule), ("deny", "guard:host.subagent_role_denied"))

    def test_deputy_session_files_and_workflow(self):
        self.assert_locked_session_reads(self.deputy, self.dep)
        verdict = self.host("run_workflow", login=self.deputy, args={})
        self.assertEqual((verdict.action, verdict.rule), ("deny", "guard:deputy.spawn_denied"))

    def test_deputy_tools_and_bbx_are_closed_by_default(self):
        for tool in ("invoke_subagent", "manage_subagents", "define_subagent", "unknown", "call_mcp_tool"):
            verdict = self.host(tool, args={}, login=self.deputy)
            rule = "tool_denied" if tool in ("unknown", "call_mcp_tool") else "spawn_denied"
            self.assertEqual((verdict.action, verdict.rule), ("deny", "guard:deputy." + rule))
        for tool in ("read_file", "manage_task", "send_message"):
            self.assertEqual(self.host(tool, args={}, login=self.deputy).action, "allow")
        merge = {**self.base, "verified_sha": "a" * 40}
        execute = {"repo": str(self.dep), "prompt_text": "Inspect UI"}
        for command, args in (
            ("review", self.base), ("merge-branch", merge), ("merge-main", merge),
            ("exec", {**execute, "sandbox": "cow"}),
            ("delegate", {**self.base, "action": "abort"}),
            ("delegate", {**self.base, "action": "takeover", "draft_sha": "b" * 40}),
            ("delegate", {**self.base, "action": "open", "branch": "feat/topic", "deputy_id": "ui",
                          "allow": ["src/**"], "goal": "UI", "gate": "true"}),
            ("delegate", {**self.base, "action": "escalate", "branch": "feat/topic--dep-other"}),
        ):
            self.assert_bbx("deny", command, args, login=self.deputy, rule="guard:deputy.bbx_role_denied")
        self.assert_bbx("allow", "exec", execute, login=self.deputy)
        self.assert_bbx("allow", "exec", {**execute, "out": str(self.dep / "src/report")}, login=self.deputy)
        self.assert_bbx("deny", "exec", {**execute, "out": str(self.dep / "other")}, login=self.deputy)
        self.assert_bbx("deny", "exec", {**execute, "out": str(self.root / "report")}, login=self.deputy)
        self.assert_bbx("allow", "status", {"repo": str(self.repo)}, login=self.deputy)
        for command, args in (
            ("delegate", {"action": "shrink", "allow": ["src/ui/**"]}), ("delegate", {"action": "escalate"}),
            ("wait", {"lease_ids": ["one"]}), ("abort", {"lease_id": "one"}),
            ("submit", {**self.submit, "allow": ["src/ui/**", "src/test_a.py"]}),
        ):
            self.assert_bbx("allow", command, {**self.base, **args}, login=self.deputy)
            self.assert_bbx("deny", command, {**self.base, **args, "branch": "feat/x--dep-ui"}, login=self.deputy)

    def test_subbranch_squad_lead_cannot_invoke_formal_review(self):
        review = {"repo": str(self.repo), "branch": "feat/topic"}
        self.assert_bbx("allow", "review", review, login=self.lock)
        self.parent = replace(self.parent, base_ref="refs/heads/feat/trunk")
        self.assert_bbx("deny", "review", review, login=self.lock, rule="guard:host.bbx_role_denied")
        self.assert_bbx("allow", "review", review, login="Root")
        self.parent = replace(self.parent, registered=False, base_ref="refs/heads/main")
        self.assert_bbx("deny", "review", review, login=self.lock, rule="guard:host.branch_protect")

    def test_deputy_submit_inspects_all_inline_scopes_and_protection(self):
        for source, rule in (("src/frozen.py", "protect"), ("src/locked.py", "protect"),
                             ("docs/old", "outside_allow")):
            edit = {"op": "rename", "from_path": source, "path": "src/new"}
            item = {"slice_id": "one", "scope": {"allowed": ["src/**"]}, "edits": [edit]}
            self.assert_bbx("deny", "submit", {**self.submit, "slices": [item]},
                            login=self.deputy, rule="guard:deputy." + rule)
        for allowed, rule in (
            (["src/ui.py", "src2/a"], "outside_allow"), (["**"], "outside_allow"),
            (["test_*.py"], "outside_allow"), ([], "outside_allow"),
            (["src/FROZEN.py"], "protect"), (["src/locked.py"], "protect"),
            (["src/[locale]/**"], None), (["src/ui/**"], None),
        ):
            batch = [
                {"slice_id": "one", "scope": {"allowed": ["src/ui.py"]}},
                {"slice_id": "two", "scope": {"allowed": allowed}},
            ]
            for options in ({"allow": allowed}, {"slices": batch}):
                self.assert_bbx("deny" if rule else "allow", "submit", {**self.submit, **options},
                                login=self.deputy, rule="guard:deputy." + rule if rule else None)
        for pattern in ("src/*.py", "src/**"):
            self.assert_bbx("allow", "submit", {**self.submit, "allow": [pattern]}, login=self.deputy)
        for option in ("--slices=-", "--slices-file=batch.json"):
            command = self.bbx("submit", str(self.repo), "--branch", self.branch, "--request-id", "req", option)
            self.assertEqual(self.host(command=command, login=self.deputy).action, "deny")
        self.status = replace(self.status, protect=("src/frozen.py",))
        args = {**self.submit, "allow": ["src/ui.py"]}
        self.assert_bbx("deny", "submit", args, login=self.deputy)
        self.assert_bbx("allow", "submit", {**args, "protect": ["src/locked.py"]}, login=self.deputy)

    def test_deputy_submit_and_file_writes_require_explicit_root_paths_or_double_star(self):
        for pattern, path, action in (
            ("test_?.py", "test_a.py", "deny"),
            ("**/*.py", "test_a.py", "deny"),
            ("TEST_A.py", "test_a.py", "allow"),
            ("**", "test_a.py", "allow"),
            ("src/test_?.py", "src/test_a.py", "allow"),
        ):
            with self.subTest(pattern=pattern, path=path):
                self.status = replace(self.status, allowed_scope=(pattern,))
                rule = "guard:deputy.outside_allow" if action == "deny" else None
                self.assert_bbx(action, "submit", {**self.submit, "allow": [path]}, login=self.deputy, rule=rule)
                for tool in ("edit_file", "write_file"):
                    verdict = self.host(tool, args={"TargetFile": str(self.dep / path)}, login=self.deputy)
                    self.assertEqual(verdict.action, action)
                    if rule:
                        self.assertEqual(verdict.rule, rule)

    def test_disjoint_lock_and_snapshot_still_enforce_union_budget(self):
        lock = self.deputy.replace("src/locked.py", ",".join(f"src/a{i}" for i in range(600)))
        self.status = replace(self.status, protect=tuple(f"src/b{i}" for i in range(600)))
        verdict = self.host("edit_file", args={"path": str(self.dep / "src/ui")}, login=lock)
        self.assertEqual(verdict.action, "deny")
