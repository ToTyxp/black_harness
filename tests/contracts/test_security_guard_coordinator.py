"""Exercise coordinator BBX and Git authorization through the public guard contract."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from unittest.mock import patch

from contracts.policies.guard_policy import get_guard_policy
from tests._support.fixtures import git, init_repo
from tests.contracts._security_guard_test_base import _SecurityGuardTestCase


class CoordinatorBbxTests(_SecurityGuardTestCase):
    def test_retired_work_is_denied_for_cli_and_mcp(self):
        args = {"repo": str(self.repo), "branch": "feat/topic", "intent": "Test", "verify_cmd": "true"}
        cli = ("work", str(self.repo), "--branch", "feat/topic", "--intent", "Test", "--verify-cmd", "true")
        for login in ("Root request", self.lock):
            self.assert_bbx("deny", "work", args, login=login, cli=cli)

    def test_coordinator_cli_supports_the_consolidated_commands(self):
        repo = str(self.repo)
        for args in (
            ("submit", repo, "--request-id", "req-1", "--branch", "feat/topic",
             "--slices", '[{"scope":{"allowed":["src/**"]}}]', "--max-attempts", "2"),
            ("status", "--pool", "--probe"),
            ("gc", repo),
            ("reverify", repo, "run-1", "security", "--auto-stage"),
            ("recast", repo, "run-1", "security"),
            ("land-batch", repo, "run-1", "--handoff"),
            ("run", repo, "run-1", "security", "--max-attempts", "2", "--fresh-session"),
            ("run", repo, "run-1", "security", "--rebase-target", "--auto-stage"),
            ("exec", repo, "--prompt", str(self.brain / "prompt.md"), "--multi-agent"),
        ):
            with self.subTest(args=args):
                self.assertEqual(self.host(command=self.bbx(*args)).action, "allow")
        for args in (
            ("child-create", repo, "--branch", "feat/topic"), ("batch-init", repo), ("run-batch", repo, "run-1"),
            ("stage", repo, "run-1", "security"), ("probe", repo),
        ):
            command = self.bbx(*args)
            with self.subTest(args=args):
                self.assertIsNone(self.guard.classify_bbx_command(command, str(self.wt)))
                self.assertEqual(self.host(command=command).action, "deny")
                self.assertEqual(self.host(command=command, login=self.lock).action, "deny")

    def test_cli_classification_uses_shared_option_validation(self):
        repo = str(self.repo)
        for args in (
            ("submit", repo, "--branch", "feat/topic", "--slices", "[]"),
            ("wait", repo, "--branch", "feat/topic", "--lease-ids", "one,,two"),
            ("abort", repo, "--branch", "feat/topic"),
            ("submit", repo, "--request-id", "req-1", "--branch", "feat/topic", "--intent", "Read files"),
            ("submit", repo, "--request-id", "req-1", "--branch", "feat/topic", "--slices", "[]", "--allow", "docs/**"),
            ("submit", repo, "--request-id", "req-1", "--branch", "feat/topic", "--slices", "{}"),
            ("exec", repo, "--prompt", "prompt.md", "--prompt-text", "Review files"),
            ("status", repo, "", "security"),
            ("run", repo, "run-1", "security", "--findings", "[1]"),
        ):
            command = self.bbx(*args)
            with self.subTest(args=args):
                self.assertIsNone(self.guard.classify_bbx_command(command, str(self.wt)))
                self.assertEqual(self.host(command=command).action, "deny")

    def test_coordinator_cli_submit_accepts_comma_separated_and_json_array_options(self):
        submit = (
            "submit", str(self.repo), "--request-id", "req-1", "--branch", "feat/topic",
            "--intent", "Test", "--verify-cmd", "true",
        )
        for value, action in (
            ("docs/**,README.md", "allow"), ('["docs/**", "README.md"]', "allow"),
            ("docs/**,,README.md", "deny"), ("[broken", "deny"),
        ):
            with self.subTest(value=value):
                self.assertEqual(self.host(command=self.bbx(*submit, "--allow", value)).action, action)

    def test_classification_prefixes_and_confirmation(self):
        command = self.bbx("run", str(self.repo), "run-1", "security", "--continue", "--note=some text")
        prefixed = "BBX_TAG='test run' " + command
        observed = self.guard.classify_bbx_command(prefixed, str(self.wt))
        self.assertEqual(observed.subcommand, "run")
        self.assertEqual(observed.repo_path, str(self.repo))
        self.assertEqual(observed.positionals, (str(self.repo), "run-1", "security"))
        self.assertEqual(observed.options, {"--continue": "", "--note": "some text"})
        self.assertEqual(self.host(command=command).action, "allow")
        self.assertEqual(
            self.host(
                command=self.bbx(
                    "submit", str(self.repo), "--request-id", "req-1", "--branch", "feat/topic",
                    "--intent", "Test", "--verify-cmd", "true",
                )
            ).action,
            "allow",
        )
        self.assertEqual(self.host(command=prefixed).action, "abstain")
        self.assertEqual(self.host(command=prefixed, login=self.lock).action, "deny")
        for invalid in (command + " && true", command + " --unexpected", self.bbx("run", ".")):
            self.assertIsNone(self.guard.classify_bbx_command(invalid, str(self.wt)))

    def test_cli_confirmation_precedence_and_identity(self):
        merge = self.bbx("merge-main", ".", "feat/topic", "a" * 40)
        update = self.bbx("update-spec", ".", "run-1", "security", "--patch", "{}")
        for command, action in ((merge, "force_ask"), (update, "ask")):
            for source in (command, shlex.join(["sh", "-c", command])):
                with self.subTest(source=source):
                    self.assertEqual(self.host(command=source).action, action)
                    self.assertEqual(self.host(command=source, login="").action, "deny")
        for source in (
            "sh ./scripts/publish-release.sh",
            "git -C . push origin main",
            "sudo true",
            "launchctl list",
            self.bbx("gc", ".", "--apply"),
            "bbx gc . --apply && true",
            merge + " && git push",
            "git push && " + merge,
            shlex.join(["sh", "-c", merge + " && git push"]),
            update + " && " + merge,
        ):
            with self.subTest(source=source):
                self.assertEqual(self.host(command=source).action, "force_ask")
        self.assertEqual(self.host(command=merge + " && git push && cat ~/.netrc").action, "deny")

    def test_confirmation_verdicts_include_matched_reasons(self):
        merge = self.bbx("merge-main", ".", "feat/topic", "a" * 40)
        update = self.bbx("update-spec", ".", "run-1", "security", "--patch", "{}")
        gc_apply = self.bbx("gc", ".", "--apply")
        self.assertEqual(
            self.host(command=merge).reason, "BBX operation requires host confirmation (bbx merge-main).",
        )
        self.assertEqual(
            self.host(command=gc_apply).reason, "BBX operation requires host confirmation (bbx gc --apply).",
        )
        self.assertEqual(
            self.host(command=update).reason, "BBX operation requires host confirmation (bbx update-spec).",
        )
        self.assertEqual(
            self.host("bbx_merge_main", args={"repo": str(self.repo), "branch": "feat/topic", "verified_sha": "a" * 40}).reason,
            "BBX operation requires host confirmation (bbx merge-main).",
        )
        self.assertEqual(
            self.host(
                "bbx_update_spec",
                args={
                    "repo": str(self.repo), "run_id": "run-1", "slice_id": "security",
                    "patch": {"verify_cmd": "python3 -B -m unittest"},
                },
            ).reason,
            "BBX operation requires host confirmation (bbx update-spec).",
        )
        self.assertEqual(
            self.host(command="echo inspect && git merge feat/x").reason,
            "Operation requires host confirmation (git merge).",
        )
        self.assertEqual(
            self.host(command="git commit --amend && git push").reason,
            "Operation requires host confirmation (git commit --amend, git push).",
        )
        self.assertEqual(
            self.host(command="sh ./scripts/publish-release.sh").reason,
            "Operation requires host confirmation (publish-release.sh).",
        )
        nested = "true"
        for _ in range(get_guard_policy().limits.nested_shell_max_depth + 1):
            nested = shlex.join(["sh", "-c", nested])
        self.assertEqual(
            self.host(command=nested).reason,
            "Operation requires host confirmation (nested shell depth).",
        )

    def test_mcp_authorizes_eager_and_lazy_calls_for_the_coordinator(self):
        repo = {"repo": str(self.repo)}
        run = {**repo, "run_id": "run-1"}
        bound = {**run, "slice_id": "security"}
        for subcommand, args, action in (
            ("submit", {
                **repo, "request_id": "req-1", "branch": "feat/topic", "intent": "Test", "verify_cmd": "git status",
            }, "allow"),
            ("exec", {**repo, "prompt_text": "Read the repository"}, "allow"),
            ("status", {"pool": True}, "allow"),
            ("run", bound, "allow"),
            ("land-batch", run, "allow"),
            ("reverify", bound, "allow"),
            ("merge-main", {**repo, "branch": "feat/topic", "verified_sha": "a" * 40}, "force_ask"),
            ("update-spec", {**bound, "patch": {"verify_cmd": "python3 -B -m unittest"}}, "ask"),
        ):
            for tool, payload in self.mcp_calls(subcommand, args):
                with self.subTest(subcommand=subcommand, tool=tool, payload=payload):
                    self.assertEqual(self.host(tool, args=payload).action, action)
                    self.assertEqual(self.host(tool, args=payload, login="").action, "deny")

    def test_coordinator_cli_and_mcp_exec_can_read_brain_prompts(self):
        prompt = self.brain / "prompt.md"
        prompt.write_text("Review the repository.", encoding="utf-8")
        cli = ("exec", str(self.repo), "--prompt", str(prompt), "--sandbox", "cow")
        args = {"repo": str(self.repo), "prompt": str(prompt), "sandbox": "cow"}
        self.assert_bbx("allow", "exec", args, cli=cli)

        for out, action in (
            (str(self.wt / "out.json"), "allow"),
            (str(self.brain / "out.json"), "allow"),
            (str(self.home / ".netrc"), "deny"),
        ):
            with self.subTest(out=out):
                self.assert_bbx(action, "exec", {**args, "out": out}, cli=(*cli, "--out", out))

        plan = self.brain / "implementation_plan.md"
        self.assertEqual(self.host("write_file", args={"path": str(plan)}).action, "allow")
        self.assertEqual(self.host("edit_file", args={"path": str(plan)}).action, "allow")

    def test_cli_and_mcp_deny_protected_repositories_and_inline_verification(self):
        repo = {"repo": str(self.repo)}
        submit = {**repo, "request_id": "req-1", "branch": "feat/topic"}
        bound = {**repo, "run_id": "run-1", "slice_id": "security"}
        for subcommand, args in (
            ("status", {"repo": str(self.home)}),
            ("merge-main", {"repo": str(self.home), "branch": "feat/topic", "verified_sha": "a" * 40}),
            ("submit", {**submit, "intent": "Test", "verify_cmd": "cat ~/.netrc"}),
            ("submit", {**submit, "intent": "Test", "verify_cmd": "cat ~/.gemini/antigravity/antigravity_state.pbtxt"}),
            ("submit", {**submit, "intent": "Test", "verify_cmd": "bbx merge-main . feat/topic " + "a" * 40}),
            ("update-spec", {**bound, "patch": {"verify_cmd": "bbx update-spec . run-1 security --patch '{}'"}}),
            ("submit", {**submit, "slices": [{"slice_id": "one", "scope": {"allowed": ["**"]}, "verify_cmd": "git push"}]}),
            ("submit", {**submit, "slices": [{"slice_id": "one", "scope": {"allowed": ["**"]}, "verify_cmd": "sudo true"}]}),
            ("update-spec", {**bound, "patch": {"verify_cmd": "echo hi > ~/.codex/config.toml"}}),
        ):
            with self.subTest(subcommand=subcommand, args=args):
                self.assert_bbx("deny", subcommand, args)

    def test_cli_and_mcp_allow_blank_inline_verify_commands_with_batch_default(self):
        base = {"repo": str(self.repo), "request_id": "req-1", "branch": "feat/topic", "verify_cmd": "true"}
        spec = {"intent": "Test", "verify_cmd": " ", "scope": {"allowed": ["**"], "protected": []}}
        self.assert_bbx("allow", "submit", {**base, "slices": [{"slice_id": "one", **spec}]}, login=self.lock)
        nested = [{"slice_id": "one", "spec": spec}]
        self.assertEqual(self.host(command=self.bbx(
            "submit", str(self.repo), "--request-id", "req-1", "--branch", "feat/topic",
            "--verify-cmd", "true", "--slices", json.dumps(nested),
        ), login=self.lock).action, "allow")

    def test_mcp_denies_invalid_arguments_and_protected_operands(self):
        repo = {"repo": str(self.repo)}
        submit = {**repo, "request_id": "req-1", "branch": "feat/topic"}
        (self.wt / "alias").symlink_to(self.home / ".netrc")
        for subcommand, args in (
            ("status", {"repo": "relative"}),
            ("status", {"slice_id": "security"}),
            ("exec", {**repo, "prompt": "prompt.md"}),
            ("exec", {**repo, "prompt": str(self.wt / "alias")}),
            ("exec", {**repo, "Prompt_Text": "Test"}),
            ("submit", {**submit, "repo": str(self.home / ".ssh"), "intent": "Test", "verify_cmd": "true"}),
        ):
            for tool, payload in self.mcp_calls(subcommand, args):
                with self.subTest(tool=tool, payload=payload):
                    self.assertEqual(self.host(tool, args=payload).action, "deny")

    def test_lazy_bbx_mcp_denies_malformed_and_unknown_calls(self):
        for server, tool, arguments in (
            ("bbx", "bbx_status", "{"),
            ("bbx-runtime_bbx", "bbx_status", "[]"),
            ("bbx", "bbx_status", None),
            ("custom_bbx", "bbx_gc", {}),
            ("bbx", None, {}),
        ):
            with self.subTest(server=server, tool=tool, arguments=arguments):
                args = {"ServerName": server, "ToolName": tool, "Arguments": arguments}
                self.assertEqual(self.host("call_mcp_tool", args=args).action, "deny")
        non_bbx = {"ServerName": "other", "ToolName": "bbx_status", "Arguments": {}}
        self.assertEqual(self.host("call_mcp_tool", args=non_bbx).action, "abstain")


class CoordinatorGitTests(_SecurityGuardTestCase):
    def test_coordinator_destructive_git_requires_force_ask(self):
        for command in (
            "git -C . merge feat/x", "git pull", "git --no-pager rebase main", "git cherry-pick HEAD",
            "env FOO=1 git reset --hard HEAD~1", "git update-ref refs/heads/x HEAD", "git read-tree HEAD",
            "git am patch", "git filter-branch", "git filter-repo", "git replace HEAD HEAD~1",
            "git commit --amend", "git commit --am", "git commit --no-amend --amend",
            "git commit -m msg --am", "git commit --message=--no-amend --am",
            "git commit --amend --end-of-options --no-amend",
            "git branch -d topic", "git branch -Df topic", "git branch --del topic",
            "git branch -D --no-delete", "git branch -M --no-move", "git branch -C --no-copy",
            "git branch --forc topic", "git branch -M topic", "git branch --mo old new",
            "git branch -C topic", "git branch --cop old new",
            "git checkout topic", "git checkout -f", "git checkout -B main", "git checkout -- a.py",
            "git checkout -b feat/new -f", "git checkout -b feat/new -- a.py", "git checkout -b",
            "git checkout -b feat/new --ours", "git checkout -b feat/new --theirs", "git checkout -b feat/new -p",
            "git checkout --conflict -b topic",
            "git switch -f main", "git switch -C main", "git switch -fC main",
            "git switch --force main", "git switch --force-cr main", "git switch --dis main",
            "git restore a.py", "git restore -SW a.py", "git restore -S -W a.py",
            "git restore --staged --no-staged a.py", "git restore -S --no-worktree --wo a.py",
            "git clean -fd", "git clean -n -f", "git clean -f -n", "git clean -d",
            "git clean --dry-run --no-dry-run", "git clean -e -n",
            "git stash drop", "git stash clear", "git worktree remove old", "git worktree prune",
            "git symbolic-ref -d HEAD", "git symbolic-ref --del HEAD",
            "git symbolic-ref HEAD refs/heads/x", "git symbolic-ref -- HEAD refs/heads/x",
            "git symbolic-ref -m reason HEAD -- refs/heads/x",
        ):
            with self.subTest(command=command):
                self.assertEqual(self.host(command=command).action, "force_ask")

    def test_coordinator_safe_git_abstains(self):
        for command in (
            "git merge-base --is-ancestor main HEAD", "git merge-tree main topic", "git fetch", "git status",
            "git commit -m --amend", "git commit -m 'fix: avoid --amend'", "git commit -am --amend",
            "git commit --mess --amend", "git commit --amend --no-am -m ok", "git commit -- --amend",
            "git branch", "git branch -a", "git branch -vv", "git branch --list", "git branch --show-current",
            "git branch --format '%(refname)'", "git branch --form='%(refname)'", "git branch --list -- -Df",
            "git branch --for", "git branch --format --delete",
            "git branch -tdirect topic main", "git branch --delete --no-delete --list",
            "git branch -d --no-delete --list", "git branch -m --no-move --list", "git branch -c --no-copy --list",
            "git checkout -b feat/new", "git checkout -qb feat/new HEAD", "git checkout -bfeature",
            "git checkout -b feat/new --end-of-options HEAD",
            "git switch main", "git switch -c feat/new", "git switch --force --no-force main",
            "git restore --staged a.py", "git restore -S a.py", "git restore --no-staged --st a.py",
            "git restore -W -S --no-wo a.py", "git restore -S -- -W", "git restore -S --source -W a.py",
            "git clean -n", "git clean -nd", "git clean --dry-run", "git clean -nf --no-for",
            "git stash", "git stash push", "git stash list", "git stash show", "git stash push drop",
            "git worktree list", "git symbolic-ref HEAD", "git symbolic-ref -q --short HEAD",
            "git symbolic-ref --delete --no-delete HEAD", "git symbolic-ref -m reason -- HEAD",
        ):
            with self.subTest(command=command):
                self.assertEqual(self.host(command=command).action, "abstain")

    def test_coordinator_feature_merge_abstains_and_other_merges_force_ask(self):
        feat_wt = self.root / "manual-feat"
        release_wt = self.root / "release-wt"
        detached_wt = self.root / "detached-wt"
        init_repo(self.repo, {"base.txt": "base\n"})
        git(self.repo, "config", "--unset", "core.hooksPath")
        git(self.repo, "worktree", "add", "-b", "feat/liaozhai", str(feat_wt))
        git(self.repo, "worktree", "add", "-b", "feat/r1-cleanroom", str(self.child))
        git(self.repo, "worktree", "add", "-b", "release/v1", str(release_wt))
        git(self.repo, "worktree", "add", "--detach", str(detached_wt), "HEAD")

        feat_q = shlex.quote(str(feat_wt))
        child_q = shlex.quote(str(self.child))
        repo_q = shlex.quote(str(self.repo))
        for command, cwd in (
            ("git merge --ff-only feat/r1-cleanroom", feat_wt),
            ("git merge --no-edit --no-ff --stat feat/r1-cleanroom", feat_wt),
            ("git merge --no-ff --commit --no-commit feat/r1-cleanroom", feat_wt),
            ("git merge --no-ff --ff-only feat/r1-cleanroom", feat_wt),
            ("git merge --ff --commit --no-edit -m 'sync tree' feat/r1-cleanroom", feat_wt),
            ("git merge -m'sync tree' feat/r1-cleanroom", feat_wt),
            ("git merge --message='sync tree' feat/r1-cleanroom", feat_wt),
            ("git merge --abort", feat_wt),
            ("env GIT_EDITOR=: git merge --continue", feat_wt),
            (f"env GIT_EDITOR=: git -C {feat_q} merge --continue", self.repo),
            ("git merge --quit", feat_wt),
            (f"git -C {child_q} merge --ff-only feat/liaozhai", feat_wt),
            (f"git -C {child_q} merge --ff-only feat/liaozhai", self.repo),
            (
                f"cd {feat_q} && echo inspect && git add base.txt && git commit -m ok "
                f"&& git -C {child_q} merge --ff-only feat/liaozhai && git rev-parse HEAD",
                self.repo,
            ),
            (
                f"git -C {feat_q} merge --ff-only feat/r1-cleanroom "
                f"&& git -C {child_q} merge --ff-only feat/r1-cleanroom",
                self.repo,
            ),
            (f"git --no-pager -C {child_q} merge -q --ff-only -- feat/liaozhai", self.repo),
            ("sh -c 'git merge --ff-only feat/r1-cleanroom'", feat_wt),
        ):
            with self.subTest(abstain=command, cwd=cwd.name):
                self.assertEqual(self.host(command=command, cwd=cwd).action, "abstain")

        for command, cwd in (
            ("git merge --ff-only feat/liaozhai", self.repo),
            (f"git -C {repo_q} merge --ff-only feat/liaozhai", feat_wt),
            ("git merge --ff-only feat/liaozhai", release_wt),
            ("git merge --ff-only feat/liaozhai", detached_wt),
            ("git merge --ff-only feat/liaozhai", self.wt),
            ("git merge feat/r1-cleanroom", feat_wt),
            ("git merge --no-ff feat/r1-cleanroom", feat_wt),
            ("git merge --ff-only --ff feat/r1-cleanroom", feat_wt),
            ("git merge --ff-only --no-ff feat/r1-cleanroom", feat_wt),
            ("git merge --no-commit --commit feat/r1-cleanroom", feat_wt),
            ("git merge -- --no-edit", feat_wt),
            ("git merge --edit feat/r1-cleanroom", feat_wt),
            ("git merge --no-edit --edit feat/r1-cleanroom", feat_wt),
            ("git merge --continue", feat_wt),
            ("git merge --no-edit --continue", feat_wt),
            ("env GIT_EDITOR=: git merge --continue", self.repo),
            ("env GIT_EDITOR=: git merge --continue feat/r1-cleanroom", feat_wt),
            ("env GIT_EDITOR=: GIT_EDITOR=vi git merge --continue", feat_wt),
            ("env GIT_EDITOR=vi git merge --continue", feat_wt),
            ("env GIT_EDITOR=: git -c core.hooksPath=/tmp/hooks merge --continue", feat_wt),
            ("git merge --continue feat/r1-cleanroom", feat_wt),
            ("git merge --abort --continue", feat_wt),
            ("git merge feat/r1-cleanroom --message", feat_wt),
            ("git merge --no-edit ''", feat_wt),
            ("git merge --ff-only --squash feat/r1-cleanroom", feat_wt),
            ("git merge --ff-only", feat_wt),
            ("git merge --ff-only feat/r1-cleanroom main", feat_wt),
            (f"git --git-dir={repo_q}/.git merge --ff-only feat/r1-cleanroom", feat_wt),
            (f"git --work-tree={repo_q} merge --ff-only feat/r1-cleanroom", feat_wt),
            ("git -c merge.ff=false merge --ff-only feat/r1-cleanroom", feat_wt),
            (f"GIT_DIR={repo_q}/.git git merge --ff-only feat/r1-cleanroom", feat_wt),
            (f"env GIT_DIR={repo_q}/.git git merge --ff-only feat/r1-cleanroom", feat_wt),
            (f"export GIT_DIR={repo_q}/.git && git merge --ff-only feat/r1-cleanroom", feat_wt),
            ("git switch main && git merge --ff-only feat/r1-cleanroom", feat_wt),
            ("git switch main && sh -c 'git merge --ff-only feat/r1-cleanroom'", feat_wt),
            ("sh -c 'git switch main' && git merge --ff-only feat/r1-cleanroom", feat_wt),
            ("git merge --ff-only feat/r1-cleanroom; git switch main", feat_wt),
            ("git config --add -- branch.feat/liaozhai.mergeOptions --edit && git merge --no-edit feat/r1-cleanroom", feat_wt),
        ):
            with self.subTest(force_ask=command, cwd=cwd.name):
                verdict = self.host(command=command, cwd=cwd)
                self.assertEqual(verdict.action, "force_ask")
                self.assertIn("git merge", verdict.reason)

        self.assertEqual(
            self.host(command="git merge --ff-only feat/liaozhai", login=self.lock, cwd=self.child).action, "deny",
        )

    def test_coordinator_controlled_continue_commits_without_running_editor(self):
        init_repo(self.repo)
        git(self.repo, "config", "--unset", "core.hooksPath")
        git(self.repo, "worktree", "add", "-b", "feat/topic", str(self.child))
        git(self.repo, "commit", "--allow-empty", "-m", "Advance main")
        git(self.child, "commit", "--allow-empty", "-m", "Advance topic")
        git(self.child, "merge", "--no-commit", "main")
        command = "env GIT_EDITOR=: git merge --continue"
        hook = self.repo / ".git/hooks/pre-commit"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        hook.chmod(0o700)
        self.assertEqual(self.host(command=command, cwd=self.child).action, "force_ask")
        hook.unlink()

        with patch.dict(os.environ, {"GIT_EDITOR": "false"}):
            self.assertEqual(self.host(command="git merge --continue", cwd=self.child).action, "force_ask")
            self.assertIn("editor", git(self.child, "merge", "--continue", check=False).stderr)
            self.assertEqual(self.host(command=command, cwd=self.child).action, "abstain")
            subprocess.run(shlex.split(command), cwd=self.child, check=True, capture_output=True, timeout=5)
        self.assertEqual(len(git(self.child, "rev-list", "--parents", "-n", "1", "HEAD").stdout.split()), 3)

    def test_coordinator_feature_merge_checks_effective_options_and_linked_worktree_hooks(self):
        init_repo(self.repo)
        git(self.repo, "config", "--unset", "core.hooksPath")
        git(self.repo, "worktree", "add", "-b", "feat/topic", str(self.child))
        command = "git merge --no-edit main"
        for key, value in (
            ("branch.feat/topic.mergeOptions", "--edit"),
            ("branch.feat/topic.mergeOptions", ""),
            ("core.hooksPath", str(self.root / "custom-hooks")),
        ):
            with self.subTest(key=key, value=value):
                git(self.repo, "config", key, value)
                self.assertEqual(self.host(command=command, cwd=self.child).action, "force_ask")
                git(self.repo, "config", "--unset", key)
        hooks = self.repo / ".git/hooks"
        hooks.mkdir(exist_ok=True)
        for name in ("pre-merge-commit", "prepare-commit-msg", "commit-msg", "post-merge"):
            with self.subTest(hook=name):
                hook = hooks / name
                hook.write_text("#!/bin/sh\n", encoding="utf-8")
                hook.chmod(0o600)
                self.assertEqual(self.host(command=command, cwd=self.child).action, "abstain")
                hook.chmod(0o700)
                self.assertEqual(self.host(command=command, cwd=self.child).action, "force_ask")
                hook.unlink()

    def test_non_delegated_merge_branch_is_coordinator_only_for_cli_and_mcp(self):
        args = {"repo": str(self.repo), "branch": "feat/topic--child", "verified_sha": "a" * 40, "cleanup": True}
        self.assert_bbx("allow", "merge-branch", args)
        self.assert_bbx("deny", "merge-branch", args, login=self.lock)
