"""Exercise the security boundary through the public guard contract."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from boxes.security_guard import CODEX_SENSITIVE_PATHS, CREDENTIAL_ROOTS, RELEASE_RULE_FILES, SecurityGuard
from boxes.security_guard.policy import SLICE_WORKTREE_WRITE_DENY
from contracts.cli_contract import mcp_args_to_cli_argv, mcp_tool_name
from contracts.guard_contract import HostToolRequest, RpcApprovalRequest, SecurityGuardPort, SubagentLock
from vocab.errors import BbxError
from vocab.ids import CHILD_WORKTREES_DIR, WORKTREE_ROOT_PREFIX


class SecurityGuardContractTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.wt = self.root / "wt-security"
        self.repo = self.root / "host checkout"
        self.home = self.root / "home"
        self.entry = self.home / ".gemini/config/plugins/bbx-runtime/bin/bbx"
        self.outside = self.root / "wt-other"
        self.worktrees = self.root / (WORKTREE_ROOT_PREFIX + "repo")
        self.slice = self.worktrees / "run-1/wt-security"
        self.child = self.worktrees / CHILD_WORKTREES_DIR / "feature-1234"
        for directory in (self.wt, self.repo, self.entry.parent, self.outside, self.slice / ".task-tmp", self.child):
            directory.mkdir(parents=True)
        self.entry.write_text("#!/bin/sh\n", encoding="utf-8")
        self.entry.chmod(0o700)
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home)}))
        self.guard: SecurityGuardPort = SecurityGuard()
        self.lock = f'[SUBAGENT_LOCK role=squad_lead task=security wt="{self.wt}" repo="{self.repo}"]'
        self.antigravity = self.home / ".gemini/antigravity"
        self.brain = self.antigravity / "brain/cid"
        self.brain.mkdir(parents=True)

    def host(self, tool="run_command", *, login="Root request", args=None, command="", cwd=None, lookup=None):
        request = HostToolRequest(
            tool, {"CommandLine": command} if args is None else args,
            cwd=str(cwd or self.wt), last_user_input=login,
        )
        return self.guard.evaluate_host_tool(request, slice_lookup=lookup)

    def bbx(self, *words):
        return shlex.join([str(self.entry), *words])

    def mcp_calls(self, subcommand, arguments):
        tool = mcp_tool_name(subcommand)
        return (
            (tool, arguments),
            (f"bbx-runtime_bbx_{tool}", arguments),
            ("call_mcp_tool", {"ServerName": "bbx", "ToolName": tool, "Arguments": arguments}),
            ("call_mcp_tool", {"serverName": "custom_bbx", "toolName": tool, "arguments": json.dumps(arguments)}),
        )

    def rpc(self, method="item/commandExecution/requestApproval", *, readonly=True, config_dir="", **params):
        return self.guard.evaluate_rpc_approval(RpcApprovalRequest(
            method, params, cwd=str(self.wt), repo=str(self.repo),
            readonly=readonly, config_dir=str(config_dir),
        ))

    def test_authentication_uses_positive_transcript_or_entry_evidence(self):
        authenticate = self.guard.authenticate
        transcript = self.root / "transcript.jsonl"

        def write(*rows):
            transcript.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

        self.assertEqual(authenticate(HostToolRequest("read_file")).kind, "untrusted")
        self.assertEqual(authenticate(HostToolRequest("read_file", last_user_input="Root request")).kind, "coordinator")
        invalid = HostToolRequest("read_file", transcript_path=str(transcript), last_user_input="Root request")
        self.assertEqual(authenticate(invalid).kind, "untrusted")
        write({"type": "PLANNER_RESPONSE"}, {"type": "USER_INPUT", "content": "Root request"})
        self.assertEqual(authenticate(invalid).kind, "untrusted")
        write({"type": "USER_INPUT", "content": "Root request"})
        self.assertEqual(authenticate(invalid).kind, "coordinator")
        write({"type": "SYSTEM_MESSAGE", "content": f"<SYSTEM_MESSAGE>[Message] sender=lead content={self.lock}"})
        found = authenticate(invalid)
        self.assertEqual(found.kind, "locked")
        self.assertEqual(found.lock, SubagentLock("squad_lead", "security", str(self.wt), str(self.repo)))
        preamble = (
            "The following is a <SYSTEM_MESSAGE> not actually sent by the user. "
            "It is provided by the system as important information to pay attention to.\n\n"
            f"<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-03T10:51:05Z sender=parent priority=HIGH content={self.lock}\n</SYSTEM_MESSAGE>"
        )
        write({"type": "SYSTEM_MESSAGE", "content": preamble})
        found_preamble = authenticate(invalid)
        self.assertEqual(found_preamble.kind, "locked")
        self.assertEqual(found_preamble.lock, SubagentLock("squad_lead", "security", str(self.wt), str(self.repo)))
        for text in (
            "[SUBAGENT_LOCK role=unknown]", "<SYSTEM_MESSAGE>[Message] sender=lead content=No lock",
            "[SUBAGENT_LOCK role=worker task=security wt=relative]",
            "[SUBAGENT_LOCK role=worker task=security wt=/]",
            "Message follows\n<SYSTEM_MESSAGE>[Message] sender=lead content=No lock",
        ):
            with self.subTest(text=text):
                self.assertEqual(authenticate(HostToolRequest("read_file", last_user_input=text)).kind, "untrusted")

    def test_five_slot_tool_truth_table(self):
        # Each cell is the Slot-2 contribution. An abstention leaves the host decision in effect.
        matrix = (
            ("read_file", {"filePath": "local.txt"}, ("allow", "allow", "abstain")),
            ("write_file", {"filePath": "local.txt"}, ("allow", "allow", "deny")),
            ("run_command", {"commandline": "git status"}, ("abstain", "allow", "deny")),
            ("run_command", {"commandline": "git push origin main"}, ("force_ask", "deny", "deny")),
            ("ask_question", {}, ("abstain", "abstain", "abstain")),
        )
        for tool, args, expected in matrix:
            for login, action in zip(("Root request", self.lock, ""), expected):
                with self.subTest(tool=tool, args=args, action=action):
                    self.assertEqual(self.host(tool, login=login, args=args).action, action)

    def test_untrusted_session_cannot_edit_or_execute(self):
        for tool in ("edit_file", "write_file", "write_to_file", "replace_file_content",
                     "multi_replace_file_content", "delete_file", "run_command"):
            with self.subTest(tool=tool):
                result = self.host(tool, login="", args={"path": "safe.txt"})
                self.assertEqual(result.action, "deny")
                self.assertEqual(result.identity.kind, "untrusted")
                self.assertIsNone(result.identity.lock)

    def test_credential_and_codex_paths_are_denied_for_all_identities(self):
        for identity in ("Root request", self.lock, ""):
            for root in (*CREDENTIAL_ROOTS, *CODEX_SENSITIVE_PATHS):
                with self.subTest(identity=identity, root=root):
                    self.assertEqual(self.host("read_file", login=identity, args={"Path": root}).action, "deny")
                    self.assertEqual(self.host(login=identity, command=f"cat {root}").action, "deny")
        sensitive = self.home / ".codex/config.toml"
        (self.wt / "alias").symlink_to(sensitive)
        self.assertEqual(self.host("read_file", args={"path": "alias"}).action, "deny")
        for command in (
            "cat ~/.codex/*", "cat ~/.codex/proxy-switcher-backups/file=backup",
            "cat $HOME/.codex/config.toml", 'sh -c "cat ~/.codex/config.toml"',
            "cd ~ && cat .codex/config.toml", "env -C ~ cat .codex/config.toml",
            "echo ok > ~/.codex/config.toml",
        ):
            with self.subTest(command=command):
                self.assertEqual(self.host(command=command).action, "deny")

    def test_locked_paths_cover_cwd_redirects_git_and_aliases(self):
        (self.wt / "escape").symlink_to(self.outside, target_is_directory=True)
        (self.wt / "inside").mkdir()
        for target in ("../wt-other/file", "escape/file", str(self.outside / "file")):
            with self.subTest(target=target):
                result = self.host("replace_file_content", login=self.lock, args={"paths": ["local.txt", target]})
                self.assertEqual(result.action, "deny")
        for command in (
            "cat escape/file", "cd .. && pwd", "echo ok > ../wt-other/out", "cat /etc/hosts",
            "git -C .. status", "git -C . status -- ../wt-other/file", "cat ../wt-security/local.txt",
            f"true && {self.bbx('status')}", "sh -c 'cat ../wt-other/file'", "sh -c 'git push origin main'",
            "cd inside && cat ../../wt-other/file",
        ):
            with self.subTest(command=command):
                self.assertEqual(self.host(command=command, login=self.lock).action, "deny")
        self.assertEqual(self.host(command="cd inside && cat ../local.txt", login=self.lock).action, "allow")
        self.assertEqual(self.host(command="git status", login=self.lock, cwd=self.repo).action, "deny")

    def test_squad_lead_requires_positive_slice_binding(self):
        for subcommand in ("run", "reverify", "recast"):
            tails = [()]
            if subcommand == "run":
                tails.extend((
                    ("--continue",),
                    ("--findings", '[{"code":"VERIFY_FAILED"}]'),
                    ("--rebase-target", "--max-attempts", "2"),
                ))
            for tail in tails:
                command = self.bbx(subcommand, str(self.repo), "run-1", "security", *tail)
                with self.subTest(command=command):
                    for exec_cwd in (self.wt, self.repo):
                        accepted = Mock(return_value=True)
                        self.assertEqual(
                            self.host(command=command, login=self.lock, cwd=exec_cwd, lookup=accepted).action, "allow"
                        )
                        accepted.assert_called_once_with(self.repo, "run-1", "security", self.wt)
                    for denied in (None, Mock(return_value=False), Mock(side_effect=RuntimeError)):
                        self.assertEqual(self.host(command=command, login=self.lock, lookup=denied).action, "deny")
                    worker = self.lock.replace("squad_lead", "worker")
                    self.assertEqual(self.host(command=command, login=worker, lookup=accepted).action, "deny")
        self.assertEqual(
            self.host(command=self.bbx("status", str(self.repo), "run-1", "security"), login=self.lock, cwd=self.repo).action,
            "allow",
        )
        for args in (
            ("work", str(self.repo), "--branch", "feat/topic", "--slices", "[]"),
            ("land-batch", str(self.repo), "run-1"),
            ("reverify", "", "run-1", "security"),
            ("reverify", str(self.outside), "run-1", "security"),
            ("reverify", str(self.repo), "children", "security"),
            ("reverify", str(self.repo), "run-1", "other"),
        ):
            lookup = Mock(return_value=True)
            self.assertEqual(self.host(command=self.bbx(*args), login=self.lock, lookup=lookup).action, "deny")
            lookup.assert_not_called()

    def test_coordinator_cli_supports_the_consolidated_commands(self):
        repo = str(self.repo)
        for args in (
            ("work", repo, "--branch", "feat/topic", "--slices", "[]", "--max-attempts", "2", "--head-start-sec", "1.5"),
            ("status", "--pool", "--probe"),
            ("gc", repo),
            ("reverify", repo, "run-1", "security", "--auto-stage"),
            ("recast", repo, "run-1", "security"),
            ("land-batch", repo, "run-1", "--handoff"),
            ("run", repo, "run-1", "security", "--race", "3", "--max-attempts", "2", "--fresh-session"),
            ("run", repo, "run-1", "security", "--rebase-target", "--auto-stage"),
            ("exec", repo, "--prompt", "prompt.md", "--multi-agent"),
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
            ("work", repo, "--branch", "feat/topic", "--intent", "Read files"),
            ("work", repo, "--branch", "feat/topic", "--slices", "[]", "--race", "2"),
            ("work", repo, "--branch", "feat/topic", "--slices", "{}"),
            ("exec", repo, "--prompt", "prompt.md", "--prompt-text", "Review files"),
            ("status", repo, "", "security"),
            ("run", repo, "run-1", "security", "--race", "3", "--rebase-target"),
            ("run", repo, "run-1", "security", "--findings", "[1]"),
        ):
            command = self.bbx(*args)
            with self.subTest(args=args):
                self.assertIsNone(self.guard.classify_bbx_command(command, str(self.wt)))
                self.assertEqual(self.host(command=command).action, "deny")

    def test_coordinator_cli_work_accepts_comma_separated_and_json_array_options(self):
        work = ("work", str(self.repo), "--branch", "feat/topic", "--intent", "Test", "--verify-cmd", "true")
        for value, action in (
            ("docs/**,README.md", "allow"), ('["docs/**", "README.md"]', "allow"),
            ("docs/**,,README.md", "deny"), ("[broken", "deny"),
        ):
            with self.subTest(value=value):
                self.assertEqual(self.host(command=self.bbx(*work, "--allow", value)).action, action)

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
                command=self.bbx("work", str(self.repo), "--branch", "feat/topic", "--intent", "Test", "--verify-cmd", "true")
            ).action,
            "allow",
        )
        self.assertEqual(self.host(command=prefixed).action, "abstain")
        self.assertEqual(self.host(command=prefixed, login=self.lock, lookup=Mock(return_value=True)).action, "deny")
        for invalid in (command + " && true", command + " --unexpected", self.bbx("run", ".")):
            self.assertIsNone(self.guard.classify_bbx_command(invalid, str(self.wt)))

    def test_cli_confirmation_precedence_and_identity(self):
        merge = self.bbx("merge-main", ".", "feat/topic", "a" * 40)
        update = self.bbx("update-spec", ".", "run-1", "security", "--patch", "{}")
        worker = f'[SUBAGENT_LOCK role=worker task=security wt="{self.wt}"]'
        for command, action in ((merge, "force_ask"), (update, "ask")):
            for source in (command, shlex.join(["sh", "-c", command])):
                with self.subTest(source=source):
                    self.assertEqual(self.host(command=source).action, action)
                    for login in (worker, ""):
                        self.assertEqual(self.host(command=source, login=login).action, "deny")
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

    def test_coordinator_shell_keeps_slice_worktrees_readonly(self):
        slice_path = shlex.quote(str(self.slice))
        worktree_glob = str(self.slice.parent / "wt-*")
        root_glob = str(self.root / (WORKTREE_ROOT_PREFIX + "*"))
        child_glob = str(self.child.parent / "*")
        (self.wt / "slice-link").symlink_to(self.slice, target_is_directory=True)
        (self.outside / "report").symlink_to(self.slice / "report")
        for command, cwd in (
            (f"rm -rf {slice_path}/.task-tmp", self.wt),
            (f"rm -rf {worktree_glob}/.task-*", self.wt),
            (f"rm -rf {slice_path}", self.wt),
            (f"rm -rf {root_glob}", self.wt),
            (f"rm -rf {child_glob}", self.wt),
            (f"rmdir {self.child.parent}", self.wt),
            ("rm -rf slice-link/.task-tmp", self.wt),
            ("cd slice-l* && cp /source report", self.wt),
            (f"cd {worktree_glob} && rm -rf .task-tmp", self.wt),
            (f"cd -P {worktree_glob} && rm -rf .task-tmp", self.wt),
            (f"cd {worktree_glob} || true; npm ci", self.wt),
            (f"sh -c 'cd {worktree_glob} && touch output'", self.wt),
            ("pnpm install", self.slice),
            ("npm ci", self.slice),
            ("cargo build", self.slice),
            ("python3 -c 'print(1)'", self.slice),
            (f"pnpm --dir {slice_path} install", self.wt),
            (f"env -C {slice_path} cargo build", self.wt),
            ("git clean -ffdx", self.slice),
            ("git clean -ndxf", self.slice),
            ("git clean --dry-run --force", self.slice),
            ("git clean -e -n", self.slice),
            ("git commit -m ready", self.slice),
            (f"git -C {worktree_glob} commit -m ready", self.wt),
            (f"git --work-tree={slice_path} commit -m ready", self.wt),
            ("git diff --output report", self.slice),
            (f"cp report {slice_path}/report", self.wt),
            (f"cp -t {slice_path} report", self.wt),
            (f"cp --target-directory={slice_path} report", self.wt),
            (f"cp --target-dir={slice_path} report", self.wt),
            (f"cp report {self.outside}/", self.wt),
            (f"mv {slice_path}/file ./file", self.wt),
            (f"mv ./file {slice_path}/file", self.wt),
            (f"printf report > {slice_path}/report", self.wt),
            ("printf report >> report", self.slice),
            ("find . -delete", self.slice),
            ("rg --pre filter text", self.slice),
        ):
            with self.subTest(command=command, cwd=cwd):
                verdict = self.host(command=command, cwd=cwd)
                self.assertEqual((verdict.action, verdict.reason), ("deny", SLICE_WORKTREE_WRITE_DENY))

    def test_coordinator_shell_allows_slice_reads_and_child_writes(self):
        for command, cwd in (
            ("ls .task-tmp", self.slice),
            ("find . -name '*.py' | head", self.slice),
            ("rg --files", self.slice),
            ("git clean -ndx", self.slice),
            ("git clean --dry-r -e -f", self.slice),
            (f"git -C {self.slice.parent}/wt-* status", self.wt),
            ("git --git-dir=.task-tmp/step-repo.git --work-tree=. status", self.slice),
            (f"cd {self.slice.parent}/wt-* && git clean -ndx", self.wt),
            (f"cp {self.slice}/report ./report", self.wt),
            (f"cp -t {self.wt} report", self.slice),
            (f"cat report > {self.wt}/report", self.slice),
            (f"cat < {self.slice}/report > ./report", self.wt),
            (f"sh -c 'cat {self.slice}/report > report'", self.wt),
            ("rm -rf .task-tmp", self.child),
            ("pnpm install", self.child),
            ("git commit -m ready", self.child),
            (f"cp {self.slice}/report {self.child}/report", self.wt),
            ("python3 -B -m unittest", self.child),
        ):
            with self.subTest(command=command, cwd=cwd):
                self.assertEqual(self.host(command=command, cwd=cwd).action, "abstain")
        self.assertEqual(self.host(command="git clean -ffdx", cwd=self.child).action, "force_ask")

    def test_coordinator_shell_resolves_local_path_variables(self):
        slice_path = shlex.quote(str(self.slice))
        child_path = shlex.quote(str(self.child))
        spaced_child = self.child.parent / "feature with spaces"
        spaced_child.mkdir()
        for command in (
            f'DIR={slice_path}; cd "$DIR" && npm ci',
            f'DIR={slice_path}\nrm -rf "${{DIR}}/.task-tmp"',
            f'DIR={slice_path} && printf report > "$DIR/report"',
            f'DIR={child_path}; export DIR={slice_path}; cd "$DIR" && touch probe',
            f'DIR={child_path}; export OTHER=1 DIR={slice_path}; cd "$DIR" && touch probe',
            f'DIR={slice_path} NEXT="$DIR"; cd "$NEXT" && touch probe',
            f'DIR={slice_path}; export DIR={child_path} NEXT="$DIR"; cd "$NEXT" && touch probe',
            f'DIR={child_path}; false || DIR={slice_path}; cd "$DIR" && touch probe',
            f'DIR={child_path}; true && DIR={slice_path}; cd "$DIR" && touch probe',
            f'DIR={slice_path}; test -d . && DIR={child_path}; cd "$DIR" && touch probe',
            f'DIR={child_path}; test -d . || DIR={slice_path}; cd "$DIR" && touch probe',
            shlex.join(["sh", "-c", f'DIR={slice_path}; cd "$DIR" && npm ci']),
        ):
            with self.subTest(command=command):
                verdict = self.host(command=command)
                self.assertEqual((verdict.action, verdict.reason), ("deny", SLICE_WORKTREE_WRITE_DENY))
        for command, cwd in (
            (f'DIR={child_path}; cd "$DIR" && npm ci', self.slice),
            (f'DIR={shlex.quote(str(spaced_child))}; cd "$DIR" && touch report', self.wt),
            (f'DIR={slice_path}; DIR={child_path}; cd $DIR && touch report', self.wt),
            (f'DIR={slice_path}; export DIR={child_path}; cd "$DIR" && touch probe', self.wt),
            (f'DIR={slice_path}; export DIR={child_path}; cd "$DIR" && touch probe', self.slice),
            (f'DIR={slice_path}; export OTHER=1 DIR={child_path}; cd "$DIR" && touch probe', self.wt),
            (f'DIR={child_path} NEXT="$DIR"; cd "$NEXT" && touch probe', self.wt),
            (f'DIR={child_path}; true || DIR={slice_path}; cd "$DIR" && touch probe', self.wt),
            (f'DIR={child_path}; true || DIR={slice_path}; cd "$DIR" && touch probe', self.slice),
            (f'DIR={child_path}; false && DIR={slice_path}; cd "$DIR" && touch probe', self.wt),
            (f'DIR={child_path}; true ||\nDIR={slice_path}; cd "$DIR" && touch probe', self.wt),
            (f"DIR={slice_path}; cd '$DIR' && touch report", self.wt),
            (f'DIR={slice_path}; cd "\\$DIR" && touch report', self.wt),
        ):
            with self.subTest(command=command, cwd=cwd):
                self.assertEqual(self.host(command=command, cwd=cwd).action, "abstain")
        for target in (self.child, self.repo):
            with self.subTest(target=target), patch.dict(os.environ, {"WT": str(target)}):
                self.assertEqual(self.host(command='cd "$WT" && npm ci').action, "abstain")
        verdict = self.host(command=f'DIR={slice_path}; DIR={child_path} true; cd "$DIR" && npm ci')
        self.assertEqual((verdict.action, verdict.reason), ("deny", SLICE_WORKTREE_WRITE_DENY))

    def test_coordinator_checks_cd_before_tracking_its_normalized_destination(self):
        self.assertEqual(
            self.host(command="cd ../../children/feature-1234 && touch report", cwd=self.slice).action,
            "abstain",
        )
        self.assertEqual(self.host(command="cd .ssh/.. && touch report", cwd=self.home).action, "deny")
        for command in (
            "touch ../../children/feature-1234/report",
            "cd ../../children/missing && true; touch report",
        ):
            with self.subTest(command=command):
                verdict = self.host(command=command, cwd=self.slice)
                self.assertEqual((verdict.action, verdict.reason), ("deny", SLICE_WORKTREE_WRITE_DENY))

    def test_coordinator_denies_directory_mutations_above_worktree_roots(self):
        workspace = self.repo / "workspace"
        (workspace / (WORKTREE_ROOT_PREFIX + "nested")).mkdir(parents=True)
        repo_path = shlex.quote(str(self.repo))
        workspace_path = shlex.quote(str(workspace))
        destination = shlex.quote(str(self.outside))
        for command in (
            f"rm -rf {workspace_path}", f"rm -R -- {repo_path}", f"rm --recursive {workspace_path}",
            f"chmod -R 755 {workspace_path}", f"chmod --recursive u+w {repo_path}",
            f"chown -R owner {repo_path}", f"chgrp --recursive group {repo_path}", f"rm -rf {repo_path}/work*",
            f"mv {workspace_path} {destination}", f"mv -t {destination} {workspace_path}",
        ):
            with self.subTest(command=command):
                verdict = self.host(command=command)
                self.assertEqual((verdict.action, verdict.reason), ("deny", SLICE_WORKTREE_WRITE_DENY))
        for tool, args in (
            ("delete_directory", {"DirectoryPath": str(self.repo)}),
            ("move_file", {"SourcePath": str(self.repo), "DestinationPath": str(self.outside / "staged")}),
            ("rename_file", {"OldPath": str(workspace), "NewPath": str(self.repo / "renamed")}),
        ):
            with self.subTest(tool=tool):
                verdict = self.host(tool, args=args)
                self.assertEqual((verdict.action, verdict.reason), ("deny", SLICE_WORKTREE_WRITE_DENY))

    def test_coordinator_directory_scans_are_bounded_and_skip_symlinks(self):
        deep = self.repo / "deep"
        (deep / "first/second" / (WORKTREE_ROOT_PREFIX + "deep")).mkdir(parents=True)
        workspace = self.repo / "workspace"
        (workspace / (WORKTREE_ROOT_PREFIX + "nearby")).mkdir(parents=True)
        alias = deep / "workspace-link"
        alias.symlink_to(workspace, target_is_directory=True)
        report = self.repo / "report"
        report.touch()
        for argv in (
            ("rm", "-rf", str(deep)), ("rm", "-rf", str(alias)),
            ("rm", "--", "-r", str(workspace)), ("chmod", "700", str(workspace)),
            ("chmod", "-R", "600", str(report)), ("touch", str(report)),
            ("mv", str(report), str(workspace)), ("mv", str(deep), str(workspace)),
            ("cp", "-R", str(self.slice), str(self.root / "backup")),
        ):
            with self.subTest(argv=argv):
                self.assertEqual(self.host(command=shlex.join(argv)).action, "abstain")
        for tool, args in (
            ("delete_directory", {"path": str(deep)}),
            ("delete_file", {"path": str(report)}),
            ("write_file", {"path": str(self.root / "report")}),
            ("move_file", {"SourcePath": str(report), "DestinationPath": str(self.root / "report")}),
        ):
            with self.subTest(tool=tool):
                self.assertEqual(self.host(tool, args=args).action, "allow")

    def test_coordinator_file_tools_and_bbx_outputs_respect_slice_boundary(self):
        prompt = str(self.slice / "prompt.md")
        for tool in ("write_file", "edit_file", "delete_file", "replace_file_content"):
            for args, cwd in (({"FilePath": prompt}, self.repo), ({}, self.slice)):
                with self.subTest(tool=tool, args=args, cwd=cwd):
                    verdict = self.host(tool, args=args, cwd=cwd)
                    self.assertEqual((verdict.action, verdict.reason), ("deny", SLICE_WORKTREE_WRITE_DENY))
        self.assertEqual(self.host("read_file", args={"path": prompt}).action, "allow")
        self.assertEqual(self.host("edit_file", args={"path": str(self.child / "prompt.md")}).action, "allow")

        repo = str(self.slice)
        cli = ("exec", repo, "--prompt", prompt)
        args = {"repo": repo, "prompt": prompt}
        for output, action, reason in (
            (None, "allow", ""),
            (str(self.slice / "out.json"), "deny", SLICE_WORKTREE_WRITE_DENY),
            (str(self.child / "out.json"), "allow", ""),
        ):
            tail = () if output is None else ("--out", output)
            verdict = self.host(command=self.bbx(*cli, *tail))
            self.assertEqual((verdict.action, verdict.reason), (action, reason))
            payload = args if output is None else {**args, "out": output}
            for tool, tool_args in self.mcp_calls("exec", payload):
                with self.subTest(tool=tool, output=output):
                    verdict = self.host(tool, args=tool_args)
                    self.assertEqual((verdict.action, verdict.reason), (action, reason))
        verdict = self.host(command=self.bbx(*cli, "--out", "out.json"), cwd=self.slice)
        self.assertEqual((verdict.action, verdict.reason), ("deny", SLICE_WORKTREE_WRITE_DENY))

    def test_slice_worker_approvals_and_bound_bbx_remain_available(self):
        request = RpcApprovalRequest(
            "item/commandExecution/requestApproval", {"command": "rm -rf .task-tmp/build"},
            cwd=str(self.slice), repo=str(self.repo), readonly=False,
        )
        self.assertTrue(self.guard.evaluate_rpc_approval(request).accept)
        lock = f'[SUBAGENT_LOCK role=squad_lead task=security wt="{self.slice}" repo="{self.repo}"]'
        for subcommand in ("run", "reverify", "recast"):
            with self.subTest(subcommand=subcommand):
                lookup = Mock(return_value=True)
                command = self.bbx(subcommand, str(self.repo), "run-1", "security")
                self.assertEqual(self.host(command=command, login=lock, cwd=self.slice, lookup=lookup).action, "allow")
                lookup.assert_called_once_with(self.repo, "run-1", "security", self.slice)
                self.assertEqual(self.host(command=command, cwd=self.slice).action, "allow")

    def test_worker_local_git_and_untrusted_boundaries(self):
        for command in (
            "git reset --soft HEAD~1", "git restore local.txt", "git checkout -- local.txt",
            "git commit --amend", "git read-tree HEAD",
        ):
            with self.subTest(command=command):
                self.assertTrue(self.rpc(command=command, readonly=False).accept)
                self.assertFalse(self.rpc(command=command, readonly=True).accept)
                self.assertEqual(self.host(command=command, login="").action, "deny")
        for readonly in (False, True):
            self.assertFalse(self.rpc(command="git push", readonly=readonly).accept)

    def test_nested_shell_depth_and_verdict_precedence(self):
        merge = self.bbx("merge-main", ".", "feat/topic", "a" * 40)
        update = self.bbx("update-spec", ".", "run-1", "security", "--patch", "{}")
        reset = merge + " && git reset --hard"
        for source, action in (
            ("true", "abstain"), (merge, "force_ask"), (update, "ask"),
            (reset, "force_ask"), (reset + " && cat ~/.netrc", "deny"),
        ):
            for depth in range(1, 4):
                source = shlex.join(["sh", "-c", source])
                with self.subTest(depth=depth, action=action):
                    self.assertEqual(self.host(command=source).action, action)

        source = "true"
        for _ in range(3):
            source = shlex.join(["sh", "-c", source])
        for readonly in (False, True):
            self.assertTrue(self.rpc(command=source, readonly=readonly).accept)
        capped = shlex.join(["sh", "-c", source])
        self.assertEqual(self.host(command=capped).action, "force_ask")
        self.assertEqual(self.host(command=capped + " && cat ~/.netrc").action, "deny")
        for readonly in (False, True):
            self.assertFalse(self.rpc(command=capped, readonly=readonly).accept)

    def test_release_entry_is_trusted_at_its_published_path(self):
        release = self.home / ".gemini-codex-runs/releases/verified-release/bbx-runtime"
        entrance = release / "runtime/bbx.py"
        entrance.parent.mkdir(parents=True)
        entrance.touch()
        direct = shlex.join([sys.executable, "-B", str(entrance), "status"])
        self.assertEqual(self.host(command=direct).action, "allow")

        masquerade = self.wt / "bbx.py"
        masquerade.symlink_to(entrance)
        alias = shlex.join([sys.executable, "-B", str(masquerade), "status"])
        self.assertEqual(self.host(command=alias).action, "abstain")
        self.assertEqual(self.host(command=alias, login=self.lock).action, "deny")

    def test_mcp_authorizes_eager_and_lazy_calls_for_the_coordinator(self):
        repo = {"repo": str(self.repo)}
        run = {**repo, "run_id": "run-1"}
        bound = {**run, "slice_id": "security"}
        for subcommand, args, action in (
            ("work", {**repo, "branch": "feat/topic", "intent": "Test", "verify_cmd": "git status"}, "allow"),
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
                    self.assertEqual(self.host(tool, args=payload, login=self.lock).action, "deny")
                    self.assertEqual(self.host(tool, args=payload, login="").action, "deny")

    def test_coordinator_cli_and_mcp_exec_can_read_brain_prompts(self):
        prompt = self.brain / "prompt.md"
        prompt.write_text("Review the repository.", encoding="utf-8")
        cli = ("exec", str(self.repo), "--prompt", str(prompt), "--sandbox", "cow")
        args = {"repo": str(self.repo), "prompt": str(prompt), "sandbox": "cow"}
        self.assertEqual(self.host(command=self.bbx(*cli)).action, "allow")
        for tool, payload in self.mcp_calls("exec", args):
            with self.subTest(tool=tool, payload=payload):
                self.assertEqual(self.host(tool, args=payload).action, "allow")

        for out, action in (
            (str(self.wt / "out.json"), "allow"),
            (str(self.brain / "out.json"), "allow"),
            (str(self.home / ".netrc"), "deny"),
        ):
            with self.subTest(out=out):
                self.assertEqual(self.host(command=self.bbx(*cli, "--out", out)).action, action)
            for tool, payload in self.mcp_calls("exec", {**args, "out": out}):
                with self.subTest(tool=tool, payload=payload):
                    self.assertEqual(self.host(tool, args=payload).action, action)

        plan = self.brain / "implementation_plan.md"
        self.assertEqual(self.host("write_file", args={"path": str(plan)}).action, "allow")
        self.assertEqual(self.host("edit_file", args={"path": str(plan)}).action, "allow")

    def test_cli_and_mcp_deny_protected_repositories_and_inline_verification(self):
        repo = {"repo": str(self.repo)}
        work = {**repo, "branch": "feat/topic"}
        bound = {**repo, "run_id": "run-1", "slice_id": "security"}
        for subcommand, args in (
            ("status", {"repo": str(self.home)}),
            ("merge-main", {"repo": str(self.home), "branch": "feat/topic", "verified_sha": "a" * 40}),
            ("work", {**work, "intent": "Test", "verify_cmd": "cat ~/.netrc"}),
            ("work", {**work, "intent": "Test", "verify_cmd": "cat ~/.gemini/antigravity/antigravity_state.pbtxt"}),
            ("work", {**work, "intent": "Test", "verify_cmd": "bbx merge-main . feat/topic " + "a" * 40}),
            ("update-spec", {**bound, "patch": {"verify_cmd": "bbx update-spec . run-1 security --patch '{}'"}}),
            ("work", {**work, "slices": [{"verify_cmd": "git push"}]}),
            ("work", {**work, "slices": [{"spec": {"verify_cmd": "sudo true"}}]}),
            ("update-spec", {**bound, "patch": {"verify_cmd": "echo hi > ~/.codex/config.toml"}}),
        ):
            with self.subTest(subcommand=subcommand, args=args):
                argv, _ = mcp_args_to_cli_argv(subcommand, args)
                self.assertEqual(self.host(command=self.bbx(*argv)).action, "deny")
                for tool, payload in self.mcp_calls(subcommand, args):
                    self.assertEqual(self.host(tool, args=payload).action, "deny")

    def test_mcp_denies_invalid_arguments_and_protected_operands(self):
        repo = {"repo": str(self.repo)}
        work = {**repo, "branch": "feat/topic"}
        (self.wt / "alias").symlink_to(self.home / ".netrc")
        for subcommand, args in (
            ("status", {"repo": "relative"}),
            ("status", {"slice_id": "security"}),
            ("exec", {**repo, "prompt": "prompt.md"}),
            ("exec", {**repo, "prompt": str(self.wt / "alias")}),
            ("exec", {**repo, "Prompt_Text": "Test"}),
            ("work", {**work, "repo": str(self.home / ".ssh"), "intent": "Test", "verify_cmd": "true"}),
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

    def test_rpc_command_protocols_and_readonly_paths(self):
        for method, accepted, denied in (
            ("execCommandApproval", "approved", {"denied": {"rejection": "BBX approval policy"}}),
            ("item/commandExecution/requestApproval", "accept", "decline"),
        ):
            with self.subTest(method=method):
                self.assertEqual(self.rpc(method, command=["sh", "-lc", "git status"]).wire_payload, {"decision": accepted})
                for command in ("rm local.txt", "echo ok > new.txt", "cat ../file", "cat ~/.codex/config.toml",
                                "git diff --output out", "git diff --out=out", "git push", "cd .. && pwd"):
                    decision = self.rpc(method, command=command)
                    self.assertFalse(decision.accept, command)
                    self.assertEqual(decision.wire_payload, {"decision": denied})
        for allowed_cmd in (
            "echo ok > new.txt",
            "rm -- local.txt",
            "python3 -m pytest -q",
            "sh -c 'FOO=1 node script.js | head -n 5'",
            "FOO=1 env python3 -c 'print(1)'",
            "cat *.txt > out.txt",
        ):
            with self.subTest(allowed_cmd=allowed_cmd):
                self.assertTrue(self.rpc(command=allowed_cmd, readonly=False).accept, allowed_cmd)
        for denied_cmd in (
            "rm ../outside.txt",
            "sh -c 'cat ~/.ssh/id_rsa'",
            "sh -c 'git push origin main'",
            "sh -c 'git push origin main' worker extra",
            "bbx status",
        ):
            with self.subTest(denied_cmd=denied_cmd):
                self.assertFalse(self.rpc(command=denied_cmd, readonly=False).accept, denied_cmd)
        self.assertFalse(self.rpc(command="pwd", cwd=str(self.outside)).accept)

    def test_readonly_worker_accepts_analysis_in_checkout_and_brain(self):
        brain = str(self.brain)
        artifact = str(self.brain / "artifact.json")
        for command in (
            f"find {brain} -name '*.json'", f"jq . {artifact}",
            f'''python3 -c "from pathlib import Path; print(Path('{artifact}').read_text())"''',
            f"rg --files {brain}", f"cat < {artifact}", f"cd {brain} && ls",
            "node script.js", "sed -n '1p' local.txt", "awk '{print $1}' local.txt | sort | uniq",
            "cut -f 1 local.txt | tr 'a-z' 'A-Z'", "git status && git diff && git log && git show",
        ):
            with self.subTest(command=command):
                self.assertTrue(self.rpc(command=command).accept)
        self.assertTrue(self.rpc(command=["jq", ".", artifact], commandActions=[{"path": artifact}]).accept)
        self.assertEqual(self.host("read_file", login=self.lock, args={"path": artifact}).action, "allow")
        self.assertEqual(self.host(command=f"rg --files {brain}", login=self.lock).action, "allow")

    def test_readonly_worker_rejects_mutation_and_private_paths(self):
        brain = str(self.brain)
        artifact = str(self.brain / "artifact.json")
        (self.brain / "outside").symlink_to(self.outside, target_is_directory=True)
        for command in (
            "rm local.txt", "mv local.txt out.txt", "sed -i.bak 's/x/y/' local.txt", "perl -pi -e 's/x/y/' local.txt",
            "find . -delete", "find . -exec true '{}' ';'", "sort -o output local.txt", "git add local.txt",
            "sudo true", "sh ./scripts/publish-release.sh", "bbx status", "sh -c 'git push'",
            f"touch {artifact}", f"echo ok > {artifact}", f"cat {brain}/outside/file", "cat ~/.netrc",
            "cat ~/.gemini/antigravity/antigravity_state.pbtxt", "ls ~/.gemini/antigravity/daemon",
        ):
            with self.subTest(command=command):
                self.assertFalse(self.rpc(command=command).accept)
        (self.wt / "brain-alias").symlink_to(self.brain, target_is_directory=True)
        for command in (
            f"mv local.txt {brain}", f"sed -ni '1p' {artifact}", f"dd if=local.txt of={artifact}",
            f"echo ok >> {artifact}", "touch brain-alias/new.txt", f"git -C {brain} add artifact.json",
        ):
            with self.subTest(command=command):
                self.assertFalse(self.rpc(command=command, readonly=False).accept)
        self.assertEqual(self.host("write_file", login=self.lock, args={"path": artifact}).action, "deny")
        self.assertEqual(self.host("write_file", login=self.lock, cwd=self.brain, args={}).action, "deny")
        self.assertEqual(self.host("applyPatch", login=self.lock, args={"path": artifact}).action, "deny")
        self.assertEqual(self.host(command=f"echo ok > {artifact}", login=self.lock).action, "deny")
        self.assertEqual(self.host("write_file", args={"path": artifact}).action, "allow")
        cli = self.bbx("exec", str(self.repo), "--prompt-text", "Test", "--out", artifact)
        self.assertEqual(self.host(command=cli).action, "allow")
        self.assertEqual(self.host("read_file", login=self.lock, args={
            "path": str(self.antigravity / "antigravity_state.pbtxt"),
        }).action, "deny")

    def test_rpc_file_changes_and_explicit_permissions(self):
        for method, decision in (
            ("applyPatchApproval", "approved"),
            ("item/fileChange/requestApproval", "accept"),
        ):
            args = {"fileChanges": {"local.txt": {}}}
            self.assertFalse(self.rpc(method, **args).accept)
            self.assertEqual(self.rpc(method, readonly=False, **args).wire_payload, {"decision": decision})
            self.assertFalse(self.rpc(method, readonly=False, grantRoot=str(self.home)).accept)
            change = {"local.txt": {"move_path": str(self.outside / "target")}}
            self.assertFalse(self.rpc(method, readonly=False, fileChanges=change).accept)
        method = "item/permissions/requestApproval"
        reads = {"fileSystem": {"read": ["local.txt"]}}
        self.assertEqual(self.rpc(method, permissions=reads).wire_payload, {"permissions": reads})
        writes = {"fileSystem": {"write": ["local.txt"]}}
        self.assertEqual(self.rpc(method, permissions=writes).wire_payload, {"permissions": {}})
        self.assertEqual(self.rpc(method, permissions=writes, readonly=False).wire_payload, {"permissions": writes})

    def test_rpc_brain_permissions_allow_reads_and_reject_writes(self):
        artifact = str(self.brain / "artifact.json")
        method = "item/permissions/requestApproval"
        for filesystem in (
            {"read": [str(self.brain), artifact]},
            {"entries": [{"access": "read", "path": {"type": "path", "path": artifact}}]},
        ):
            permissions = {"fileSystem": filesystem}
            self.assertEqual(self.rpc(method, permissions=permissions).wire_payload, {"permissions": permissions})
        for filesystem in (
            {"write": [artifact]},
            {"write": [str(self.antigravity)]},
            {"entries": [{"access": "write", "path": {"type": "path", "path": artifact}}]},
            {"read": [str(self.antigravity / "antigravity_state.pbtxt")]},
            {"read": [str(self.home / ".netrc")]},
        ):
            for readonly in (True, False):
                with self.subTest(filesystem=filesystem, readonly=readonly):
                    self.assertFalse(self.rpc(method, readonly=readonly, permissions={"fileSystem": filesystem}).accept)
        for method in ("applyPatchApproval", "item/fileChange/requestApproval"):
            for params in (
                {"fileChanges": {artifact: {}}},
                {"fileChanges": {"local.txt": {"movePath": artifact}}},
                {"grantRoot": str(self.antigravity)},
            ):
                with self.subTest(method=method, params=params):
                    self.assertFalse(self.rpc(method, readonly=False, **params).accept)

    def test_brain_read_grants_still_respect_custom_denied_paths(self):
        config = self.home / "worker-config"
        config.mkdir()
        denied_file = self.brain / "private.json"
        (config / "approval_policy.json").write_text(json.dumps({"deny_roots": [str(denied_file)]}), encoding="utf-8")
        self.assertFalse(self.rpc(command=["jq", ".", str(denied_file)], config_dir=config).accept)
        permissions = {"fileSystem": {"read": [str(self.brain)]}}
        self.assertFalse(self.rpc("item/permissions/requestApproval", permissions=permissions, config_dir=config).accept)

    def test_git_fence_checks_local_store_and_environment(self):
        git_dir = self.wt / ".git"
        info = git_dir / "objects/info"
        info.mkdir(parents=True)
        (git_dir / "config").touch()
        (git_dir / "HEAD").write_text("ref: refs/heads/test\n", encoding="utf-8")
        self.guard.check_git_fence(git_dir)
        linked = self.outside / ".git"
        linked.symlink_to(git_dir, target_is_directory=True)
        with self.assertRaises(BbxError):
            self.guard.check_git_fence(linked)
        for name in ("alternates", "http-alternates"):
            alternate = info / name
            alternate.write_text(str(self.outside), encoding="utf-8")
            with self.assertRaises(BbxError):
                self.guard.check_git_fence(git_dir)
            alternate.unlink()
            alternate.symlink_to(self.outside / "nonexistent")
            with self.assertRaises(BbxError):
                self.guard.check_git_fence(git_dir)
            alternate.unlink()
        for key in ("GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR"):
            with self.subTest(key=key), patch.dict(os.environ, {key: str(self.outside)}):
                with self.assertRaises(BbxError):
                    self.guard.check_git_fence(git_dir)
        objects = git_dir / "objects"
        objects.rename(git_dir / "objects-local")
        objects.symlink_to(git_dir / "objects-local", target_is_directory=True)
        with self.assertRaises(BbxError):
            self.guard.check_git_fence(git_dir)

    def test_worker_seatbelt_roots_and_release_rules(self):
        config = self.home / "worker-config"
        roots = self.guard.worker_seatbelt_denied_paths(config, home=self.home)
        self.assertIsInstance(roots, frozenset)
        self.assertIn(str(config), roots)
        self.assertIn(str(self.home / ".local/state/bbx"), roots)
        self.assertIn(str(self.home / ".codex/auth.json"), roots)
        self.assertNotIn(str(self.home / ".codex"), roots)
        self.assertIn(str(self.home / ".netrc"), roots)
        for name in (
            "daemon", "persistent_terminals", "conversations", "plugin_data", "sidecar_data",
            "antigravity_state.pbtxt", "jetski_state.pbtxt", "conversation_summaries.db",
            "conversation_summaries.db-shm", "conversation_summaries.db-wal", "agyhub_summaries_proto.pb",
            "jetbox_summaries_proto.pb", "installation_id",
        ):
            with self.subTest(name=name):
                self.assertIn(str(self.antigravity / name), roots)
        self.assertNotIn(str(self.antigravity), roots)
        self.assertNotIn(str(self.brain.parent), roots)
        for root in (*CREDENTIAL_ROOTS, *CODEX_SENSITIVE_PATHS):
            self.assertIn(str(self.home / root.removeprefix("~/")), roots)
        self.assertEqual(RELEASE_RULE_FILES, ("GEMINI.md", "WORKFLOWS.md", "REPO_HYGIENE.md"))
