"""Exercise branch BBX command authorization through the public guard contract."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

from contracts.cli.cli_contract import mcp_args_to_cli_argv, mcp_tool_name
from contracts.ports.guard_contract import BranchWorktreeStatus, HostToolRequest
from tests.contracts._security_guard_test_base import _SecurityGuardTestCase


class BranchBbxTests(_SecurityGuardTestCase):
    def test_inline_edits_require_owned_unprotected_endpoints(self):
        self.binding.resolve_child_worktree.return_value = BranchWorktreeStatus(self.child, True, ("src/frozen",))
        submit = {"repo": str(self.repo), "request_id": "req", "branch": "feat/topic",
                  "protect": ["src/batch"]}
        update = {"repo": str(self.repo), "run_id": "run-1", "slice_id": "one"}
        scope = {"allowed": ["src/**"], "protected": ["src/[ß].txt"]}
        for source, target, expected in (
            ("src/old", "src/new", "allow"),
            ("other/old", "src/new", "deny"), ("src/old", "other/new", "deny"),
            ("src/ẞ.txt", "src/new", "deny"), ("src/old", "src/ß.txt", "deny"),
            ("src/FROZEN", "src/new", "deny"), ("src/old", "src/frozen", "deny"),
        ):
            with self.subTest(source=source, target=target):
                edit = {"op": "rename", "from_path": source, "path": target}
                spec = {"scope": scope, "edits": [edit]}
                slices = [{"slice_id": "one", **spec}, {"slice_id": "two", "scope": {"allowed": ["other/**"]}}]
                self.assert_bbx(expected, "submit", {**submit, "slices": slices}, login=self.lock)
                self.assert_bbx(expected, "update-spec", {**update, "patch": spec}, login=self.lock)
        create = {"op": "create", "path": "src/batch", "new": "text"}
        item = {"slice_id": "one", "scope": scope, "edits": [create]}
        self.assert_bbx("deny", "submit", {**submit, "slices": [item]})
        self.assert_bbx("deny", "update-spec", {**update, "patch": {"edits": [create]}})

    def test_nested_submit_accepts_outer_read_pins_but_rejects_duplicate_write_fields(self):
        spec = {"scope": {"allowed": ["src/**"]}, "edits": [{"op": "create", "path": "src/new", "new": "ok"}]}
        item = {"slice_id": "one", "read_pins": ["api.py"], "spec": spec}
        for outer in ({}, {"scope": spec["scope"]}, {"edits": spec["edits"]}):
            with self.subTest(outer=outer):
                args = {"slices": [{**item, **outer}]}
                reason = self.guard.validate_bbx_paths("submit", args, str(self.repo))
                self.assertEqual(reason is None, not outer, reason)

    def test_decoded_inline_edits_use_batch_contract_and_slice_scope(self):
        scope = {"allowed": ["src/**"], "protected": ["src/private/**"]}
        create = {"op": "create", "path": "src/new", "new": ""}
        for edits, valid in (
            ([create], True), (None, False), ([], False), ([create, create], False),
            ([{"op": "edit", "path": "src/a", "old": "", "new": "text"}], False),
            ([create, {"op": "delete", "path": "src/private/a"}], False),
            ([{"op": "rename", "path": "src/b", "from_path": "other/a"}], False),
            ([{"op": "delete", "path": "src/.git/config"}], False),
        ):
            spec = {"scope": scope, "edits": edits}
            for command, args in (
                ("submit", {"slices": [{"slice_id": "one", "spec": spec}]}),
                ("update-spec", {"patch": spec}),
            ):
                with self.subTest(command=command, edits=edits):
                    reason = self.guard.validate_bbx_paths(command, args, str(self.repo))
                    self.assertEqual(reason is None, valid, reason)

    def test_symlink_home_bounds_exec_to_current_session_scratch(self):
        alias = self.use_symlink_home()
        scratch = self.brain / "scratch"
        scratch.mkdir()
        request = {"repo": str(self.repo), "prompt_text": "Inspect"}

        def check(action, directory):
            for home in (alias, self.home):
                out = home / directory.relative_to(self.home) / "out.json"
                with self.subTest(out=out, action=action):
                    self.assert_bbx(action, "exec", {**request, "out": str(out)}, login=self.lock)

        check("allow", scratch)
        check("deny", self.brain.parent / "other/scratch")
        scratch.rename(self.brain / "reports")
        scratch.symlink_to("reports", target_is_directory=True)
        check("deny", scratch)
        scratch.unlink()
        scratch.mkdir()
        self.brain.rename(self.brain.parent / "other")
        self.brain.symlink_to("other", target_is_directory=True)
        check("deny", scratch)

    def test_symlink_home_matches_transcript_and_output_across_home_spellings(self):
        alias = self.use_symlink_home()
        (self.brain / "scratch").mkdir()
        (self.brain / "events.jsonl").write_text(json.dumps({"type": "USER_INPUT", "content": self.lock}))
        linked = alias / self.brain.relative_to(self.home)
        for source, target in ((linked, self.brain), (self.brain, linked)):
            with self.subTest(source=source):
                args = {"repo": str(self.repo), "prompt_text": "Inspect", "out": str(target / "scratch/out.json")}
                request = HostToolRequest(
                    mcp_tool_name("exec"), args, cwd=str(self.child), transcript_path=str(source / "events.jsonl"),
                )
                self.assertEqual(self.guard.evaluate_host_tool(request, branch_binding=self.binding).action, "allow")

    def test_lease_commands_require_bound_repo_branch_and_protection(self):
        for command, options in (
            ("submit", {"request_id": "req-1", "intent": "Test", "read_pins": ["api.py"], "verify_cmd": "true"}),
            ("wait", {"lease_ids": ["lease-1"], "timeout_sec": 5}),
            ("abort", {"lease_id": "lease-1", "reason": "cancel"}),
        ):
            args = {"repo": str(self.repo), "branch": "topic", **options}
            with self.subTest(command=command):
                self.assert_bbx("allow", command, args)
                self.assert_bbx("deny", command, args, login="")
                self.assert_bbx("deny", command, args, login=self.lock, binding=None)
                self.assert_bbx("deny", command, {**args, "repo": str(self.outside)}, login=self.lock)
                self.assert_bbx("deny", command, {**args, "branch": "feat/other"}, login=self.lock)
                self.binding.resolve_child_worktree.return_value = BranchWorktreeStatus(self.child, True)
                self.assert_bbx("allow", command, args, login=self.lock)
                self.assert_bbx("deny" if command == "submit" else "allow", command, args, login=self.protected_lock)
                self.binding.resolve_child_worktree.return_value = BranchWorktreeStatus(
                    self.child, True, ("docs/**", "café?.md"),
                )
                self.assert_bbx("allow", command, args, login=self.protected_lock)

    def test_squad_lead_requires_positive_branch_binding(self):
        run = {"repo": str(self.repo), "run_id": "run-1"}
        sliced = {**run, "slice_id": "other-slice"}
        for subcommand, args in (
            ("run", sliced), ("reverify", sliced), ("land-batch", run),
            ("status", run), ("update-spec", {**sliced, "patch": {"intent": "updated"}}),
        ):
            with self.subTest(subcommand=subcommand):
                self.assert_bbx("allow", subcommand, args, login=self.protected_lock)
                self.binding.resolve_child_worktree.assert_called_with(self.repo, "feat/topic")
                required = () if subcommand == "status" else ("docs/**", "cafe\u0301?.md")
                lookup = (self.repo, "run-1", "feat/topic", required)
                if subcommand == "update-spec":
                    self.binding.run_matches_branch.assert_called_with(
                        *lookup, slice_patch=("other-slice", args["patch"]),
                    )
                else:
                    self.binding.run_matches_branch.assert_called_with(*lookup)
                self.assert_bbx("deny", subcommand, args, login=self.protected_lock, binding=None)
                self.binding.run_matches_branch.return_value = False
                self.assert_bbx("deny", subcommand, args, login=self.protected_lock)
                self.binding.run_matches_branch.return_value = True
                self.assert_bbx("deny", subcommand, {**args, "repo": str(self.outside)}, login=self.protected_lock)
                self.assert_bbx("deny", subcommand, {**args, "run_id": "children"}, login=self.protected_lock)
        self.binding.run_matches_branch.side_effect = RuntimeError
        self.assert_bbx("deny", "run", sliced, login=self.protected_lock)
        self.assert_bbx("allow", "status", {}, login=self.protected_lock)
        self.assert_bbx("allow", "status", {"repo": str(self.repo)}, login=self.protected_lock)
        for words, expect in (
            (("--help",), "allow"), (("gc", str(self.repo)), "allow"),
            (("gc", str(self.repo), "--apply"), "deny"), (("gc", str(self.outside)), "deny"),
        ):
            self.assertEqual(self.host(command=self.bbx(*words), login=self.lock).action, expect)
        merge = {"repo": str(self.repo), "branch": "feat/topic", "verified_sha": "a" * 40}
        self.assert_bbx("deny", "merge-main", merge, login=self.protected_lock)
        self.binding.resolve_child_worktree.return_value = None
        self.assert_bbx("deny", "status", {}, login=self.protected_lock)

    def test_branch_submit_and_scope_patches_preserve_protection(self):
        base = {"repo": str(self.repo), "request_id": "req-1", "branch": "refs/heads/feat/topic"}
        full = ["Docs/", "CAFE\u0301?.MD"]
        partial = full[:1]
        intent = {**base, "intent": "Test", "verify_cmd": "python3 -B -m unittest"}
        complete = {"scope": {"allowed": ["**"], "protected": full}}
        incomplete = {"scope": {"allowed": ["**"], "protected": partial}}
        def batch(second):
            return [
                {"slice_id": "one", "scope": {**complete["scope"], "allowed": ["one/**"]}},
                {"slice_id": "two", **second, "scope": {**second["scope"], "allowed": ["two/**"]}},
            ]

        for payload, action in (
            (intent, "deny"),
            ({**intent, "protect": partial}, "deny"),
            ({**intent, "protect": full}, "allow"),
            ({**intent, "branch": "topic", "protect": full}, "allow"),
            ({**intent, "branch": "feat/other", "protect": full}, "deny"),
            ({**intent, "protect": full, "verify_cmd": "git push"}, "deny"),
            ({**base, "slices": batch(complete)}, "allow"),
            ({**base, "slices": batch(incomplete)}, "deny"),
            ({**base, "slices": batch(incomplete), "protect": full}, "allow"),
            ({**base, "slices": batch({**complete, "verify_cmd": "cat ~/.netrc"})}, "deny"),
        ):
            with self.subTest(payload=payload):
                self.assert_bbx(action, "submit", payload, login=self.protected_lock)
        self.assert_bbx("allow", "submit", intent, login=self.lock)
        files = (
            "submit", str(self.repo), "--request-id", "req-1", "--branch", "feat/topic",
            "--slices-file", str(self.brain / "batch.json"),
        )
        for tail, action in (((), "deny"), (("--protect", ",".join(partial)), "deny"),
                             (("--protect", ",".join(full)), "allow")):
            self.assertEqual(self.host(command=self.bbx(*files, *tail), login=self.protected_lock).action, action)
        self.binding.resolve_child_worktree.return_value = BranchWorktreeStatus(self.child, False)
        self.assert_bbx("allow", "submit", {**intent, "protect": full}, login=self.protected_lock)

        run = {"repo": str(self.repo), "run_id": "run-1", "slice_id": "security"}
        for patch, action in (
            ({"intent": "continue"}, "allow"), (complete, "allow"), (incomplete, "deny"),
            ({"verify_cmd": "git -C ~/.ssh status"}, "deny"),
        ):
            with self.subTest(patch=patch):
                self.binding.run_matches_branch.return_value = patch != incomplete
                self.assert_bbx(action, "update-spec", {**run, "patch": patch}, login=self.protected_lock)
        repo = str(self.repo)
        for words in (
            ("submit", repo, "--request-id", "req-1", "--branch", "feat/topic", "--slices=-", "--protect", ",".join(full)),
            ("update-spec", repo, "run-1", "security", "--patch=-"),
        ):
            self.assertEqual(self.host(command=self.bbx(*words), login=self.protected_lock).action, "deny")
        # MCP may transport a large inline payload via stdin after checking the raw objects.
        large = {**base, "slices": [{"slice_id": "one", **complete, "intent": "x" * 70000}]}
        _, stdin = mcp_args_to_cli_argv("submit", large)
        self.assertIsNotNone(stdin)
        tool, payload = self.mcp_calls("submit", large)[2]
        self.assertEqual(self.host(tool, args=payload, login=self.protected_lock).action, "allow")

    def test_snapshot_protection_applies_to_every_branch_lead_write_path(self):
        self.binding.resolve_child_worktree.return_value = BranchWorktreeStatus(self.child, True, ("frozen.txt",))
        base = {"repo": str(self.repo), "branch": "feat/topic"}
        submit = {**base, "request_id": "req-1", "verify_cmd": "true"}
        self.assert_bbx("allow", "submit", submit, login=self.lock)
        self.assert_bbx("deny", "submit", {**submit, "protect": ["docs/**"]}, login=self.protected_lock)
        self.assert_bbx("allow", "submit", {**submit, "protect": ["docs/**", "Café?.md"]}, login=self.protected_lock)
        self.assert_bbx("allow", "review", base, login=self.lock)
        self.assert_bbx("deny", "review", {**base, "out": str(self.child / "review.json")}, login=self.lock)
        self.assert_bbx("deny", "exec", {
            "repo": str(self.child), "prompt_text": "Inspect", "out": str(self.child / "frozen.txt"),
        }, login=self.lock)
        (self.child / "frozen.txt").touch()
        for tool in ("edit_file", "write_file"):
            self.assertEqual(self.host(tool, login=self.lock, args={"path": "frozen.txt"}).action, "deny")
        for command in ("touch frozen.txt", "git add frozen.txt"):
            self.assertEqual(self.host(command=command, login=self.lock).action, "deny")

        run = {"repo": str(self.repo), "run_id": "run-1", "slice_id": "security"}
        patch = {"scope": {
            "allowed": ["**"], "protected": ["docs/**", "Café?.md"],
        }}
        self.binding.run_matches_branch.return_value = False
        self.assert_bbx("deny", "update-spec", {**run, "patch": patch}, login=self.protected_lock)
        self.binding.run_matches_branch.assert_called_with(
            self.repo, "run-1", "feat/topic", ("docs/**", "cafe\u0301?.md", "frozen.txt"),
            slice_patch=("security", patch),
        )

    def test_bbx_exports_reserve_the_review_archive_directory(self):
        archive_dir = self.brain / "scratch/bbx-reviews"
        archive_dir.mkdir(parents=True)
        alias = self.brain / "scratch/reports"
        alias.symlink_to(archive_dir, target_is_directory=True)
        for out in (archive_dir / "instance/r1.json", alias / "instance/r1.json"):
            for subcommand, args in (
                ("exec", {"repo": str(self.repo), "prompt_text": "Inspect", "out": str(out)}),
                ("review", {"repo": str(self.repo), "branch": "feat/topic", "out": str(out)}),
            ):
                with self.subTest(subcommand=subcommand, out=out):
                    self.assert_bbx("deny", subcommand, args, login=self.lock)
                    for tool, operands in self.mcp_calls(subcommand, args):
                        self.assertEqual(self.host(tool, args=operands).action, "deny")

    def test_branch_is_coordinator_only_and_review_templates_are_outside_worktrees(self):
        base = {"repo": str(self.repo), "branch": "feat/topic"}
        branch = {**base, "goal": "Test delivery", "gate": "true"}
        self.assert_bbx("deny", "branch", branch, login=self.lock)
        self.assert_bbx("allow", "branch", branch)

        alias = self.root / "template.md"
        alias.symlink_to(self.child / "template.md")
        for command, payload in (
            ("branch", {**branch, "plan": str(alias)}),
            ("review", {**base, "out": str(self.child / "report.json")}),
            ("review", {**base, "prior_review": str(alias)}),
            ("review", {**base, "gate": "cat ~/.netrc"}),
            ("exec", {"repo": str(self.repo), "prompt_text": "Inspect", "instructions": str(alias)}),
            ("exec", {"repo": str(self.repo), "prompt_text": "Inspect", "schema": str(alias)}),
        ):
            with self.subTest(command=command):
                self.assert_bbx("deny", command, payload)

    def test_branch_exec_bounds_repo_and_output_for_cli_and_mcp(self):
        self.enterContext(patch.dict(os.environ, {"TMPDIR": str(self.root / "temp")}))
        scratch = self.brain / "scratch"
        scratch.mkdir()
        sibling = self.child.parent / "sibling"
        sibling.mkdir()
        (self.child / "report.partial").symlink_to(self.child / "docs/report")
        (self.child / "linked-docs").symlink_to(self.child / "docs")
        (self.child / "root-alias").symlink_to(self.child, target_is_directory=True)
        (self.root / "temp").mkdir()
        (self.root / "temp/linked-sibling").symlink_to(sibling, target_is_directory=True)
        request = {"repo": str(self.repo), "prompt_text": "Review the checkout"}
        self.assert_bbx("allow", "exec", request, login=self.protected_lock)
        for out, action in (
            (self.child, "deny"),
            (self.child / "root-alias", "deny"),
            (self.child / "report", "deny"),
            (self.child / "root-alias/out.json", "allow"),
            (self.child / "out.json", "allow"),
            (self.root / "temp/out.json", "allow"),
            (Path("/tmp/bbx-branch-guard-test.json"), "allow"),
            (Path("/private/tmp/bbx-branch-guard-test.json"), "allow"),
            (scratch / "out.json", "allow"),
            (self.brain / "out.json", "deny"),
            (self.brain.parent / "other/scratch/out.json", "deny"),
            (self.repo / "out.json", "deny"),
            (sibling / "out.json", "deny"),
            (self.root / "temp/linked-sibling/out.json", "deny"),
            (self.slice / "out.json", "deny"),
            (self.child / "wt-other/out.json", "deny"),
            (self.child / "docs/out.json", "deny"),
            (self.child / "linked-docs/out.json", "deny"),
        ):
            with self.subTest(out=out):
                self.assert_bbx(action, "exec", {**request, "out": str(out)}, login=self.protected_lock)
        self.assert_bbx("allow", "exec", {**request, "repo": str(self.child)}, login=self.protected_lock)
        self.assert_bbx("deny", "exec", {**request, "repo": str(sibling)}, login=self.protected_lock)
        self.binding.resolve_child_worktree.return_value = BranchWorktreeStatus(self.child, False)
        self.assert_bbx("deny", "exec", {**request, "repo": str(self.child)}, login=self.protected_lock)
        self.assert_bbx("deny", "exec", {**request, "out": str(self.child / "out.json")}, login=self.protected_lock)
        self.assert_bbx("allow", "exec", {**request, "out": str(scratch / "out.json")}, login=self.protected_lock)
        self.assertEqual(self.host(command=self.bbx("exec", str(self.repo), "--prompt-text", "Test", "--out", ""),
                                   login=self.lock).action, "deny")
