"""Exercise branch file, shell and Git guards through the public guard contract."""

from __future__ import annotations

import os
from pathlib import Path
import shlex
from unittest.mock import patch

from contracts.ports.guard_contract import BranchWorktreeStatus
from tests._support.fixtures import git, init_repo
from tests.contracts._security_guard_test_base import _SecurityGuardTestCase


class BranchShellTests(_SecurityGuardTestCase):
    def test_branch_edits_require_registered_explicit_unprotected_targets(self):
        (self.child / "docs").mkdir()
        (self.child / "docs/guard.md").touch()
        (self.child / "dir").mkdir()
        (self.child / "dir/CaféX.md").touch()
        (self.child / "alias").symlink_to("docs/guard.md")
        (self.child / "dir/alias").symlink_to("../docs/guard.md")
        for tool, args, action in (
            ("read_file", {"path": str(self.slice / "file")}, "allow"),
            ("edit_file", {"path": "local.txt"}, "allow"),
            ("create_directory", {"path": "new"}, "allow"),
            ("write_file", {}, "deny"),
            ("write_file", {"path": ""}, "deny"),
            ("write_file", {"paths": ["local.txt", ""]}, "deny"),
            ("write_file", {"paths": []}, "deny"),
            ("write_file", {"path": "docs/new.md"}, "deny"),
            ("write_file", {"path": "CAFE\u0301x.md"}, "deny"),
            ("write_file", {"path": "alias"}, "deny"),
            ("write_file", {"path": "wt-other/new.md"}, "deny"),
            ("write_file", {"path": str(self.repo / "main.md")}, "deny"),
            ("write_file", {"path": str(self.child.parent / "sibling/new.md")}, "deny"),
            ("delete_directory", {"path": "docs"}, "deny"),
            ("delete_directory", {"path": "dir"}, "deny"),
            ("delete_directory", {"path": "."}, "deny"),
            ("move_directory", {"sourcePath": "dir", "destinationPath": "renamed"}, "deny"),
            ("rename_file", {"oldPath": "dir"}, "deny"),
        ):
            with self.subTest(tool=tool, args=args):
                self.assertEqual(self.host(tool, login=self.protected_lock, args=args).action, action)
        (self.child / "dir/alias").unlink()
        for tool in ("move_directory", "rename_file"):
            verdict = self.host(tool, login=self.protected_lock, args={"sourcePath": "dir", "destinationPath": "dir2"})
            self.assertEqual(verdict.action, "allow")
        self.binding.resolve_child_worktree.return_value = BranchWorktreeStatus(self.child, False)
        self.assertEqual(self.host("write_file", login=self.lock, args={"path": "local.txt"}).action, "deny")
        self.assertEqual(self.host(command="touch local.txt", login=self.lock).action, "deny")
        self.assertEqual(self.host(command="ls", login=self.lock, cwd=self.repo).action, "allow")

    def test_recursive_protect_does_not_block_plain_file_tools(self):
        lock = self.lock[:-1] + " protect=**/*.py]"
        (self.child / "local.txt").touch()
        self.assertEqual(self.host("delete_file", args={"path": "local.txt"}, login=lock).action, "allow")
        self.assertEqual(self.host("delete_directory", args={"path": "tree"}, login=lock).action, "deny")

    def test_move_file_checks_actual_destination_in_existing_directory(self):
        lock = self.lock[:-1] + " protect=**/*.py]"
        (self.child / "local.txt").touch()
        (self.child / "out").mkdir()
        args = {"SourcePath": "local.txt", "DestinationPath": "out"}
        for tool in ("move_file", "rename_file"):
            with self.subTest(tool=tool):
                self.binding.resolve_child_worktree.return_value = BranchWorktreeStatus(self.child, True)
                self.assertEqual(self.host(tool, args=args, login=lock).action, "allow")
                self.binding.resolve_child_worktree.return_value = BranchWorktreeStatus(
                    self.child, True, active_worker_scopes=(("out/other.txt",),),
                )
                self.assertEqual(self.host(tool, args=args, login=lock).action, "allow")
                for status in (BranchWorktreeStatus(self.child, True, protect=("out/local.txt",)),
                               BranchWorktreeStatus(self.child, True, active_worker_scopes=(("out/local.txt",),))):
                    self.binding.resolve_child_worktree.return_value = status
                    self.assertEqual(self.host(tool, args=args, login=lock).rule, "guard:host.branch_protect")

    def test_checker_follows_components_from_aliased_checkout_entrance(self):
        alias = self.root / "parent-alias"
        alias.symlink_to(self.child.parent)
        checkout = alias / self.child.name
        (self.child / "safe").mkdir()
        (self.child / "safe/deep").mkdir()
        (self.child / "back").symlink_to("../" + self.child.name + "/safe")
        (self.child / "link").symlink_to("safe/deep")
        (self.child / "missing").symlink_to("safe/new")
        self.binding.resolve_child_worktree.return_value = BranchWorktreeStatus(
            self.child, True, active_worker_scopes=(("safe/busy",),),
        )
        for suffix, action in (
            ("safe/out", "allow"), ("link/../out", "allow"), ("link/../busy", "deny"),
            ("link/../docs/x", "deny"), ("back/file", "deny"), ("missing", "deny"),
            (f"link/../../{self.child.name}/safe/out", "deny"),
            (f"../{self.child.name}/safe/out", "deny"),
        ):
            with self.subTest(suffix=suffix):
                verdict = self.host("write_file", args={"path": str(checkout / suffix)}, login=self.protected_lock)
                self.assertEqual(verdict.action, action, verdict)

    def test_git_bracket_paths_require_own_literal_option_and_exact_hook_override(self):
        init_repo(self.child)
        target = "app/[[...slug]]/page.tsx"
        (self.child / target).parent.mkdir(parents=True)
        (self.child / target).touch()
        for path in (target, "foo]"):
            command = f"git add -- '{path}'"
            verdict = self.host(command=command, login=self.lock)
            self.assertEqual(verdict.action, "deny")
            self.assertIn("git --literal-pathspecs add", verdict.reason)
            self.assertEqual(self.host(command="git --literal-pathspecs status && " + command,
                                       login=self.lock).action, "deny")
        command = f"git -c core.hooksPath=/dev/null --literal-pathspecs add -- '{target}'"
        self.assertEqual(self.host(command=command, login=self.protected_lock).action, "allow")
        alias = self.root / "child-alias"
        alias.symlink_to(self.child)
        self.assertEqual(self.host(command=command, cwd=alias, login=self.protected_lock).action, "allow")
        self.assertEqual(self.host(command=command, login=self.lock[:-1] + " protect=app/**]").action, "deny")
        for config in ("core.hookspath=/dev/null", "core.hooksPath=/tmp", "core.editor=/dev/null"):
            self.assertEqual(self.host(command=f"git -c {config} status", login=self.lock).action, "deny")
        self.assertTrue(self.rpc(command="git -c core.hooksPath=/dev/null status").accept)
        self.assertFalse(self.rpc(command="git -c core.editor=/dev/null status").accept)

    def test_branch_shell_whitelists_and_protected_targets(self):
        init_repo(self.repo)
        git(self.repo, "worktree", "add", "-b", "feat/topic", str(self.child))
        (self.child / "docs").mkdir()
        (self.child / "docs/guard.md").touch()
        (self.child / "alias").symlink_to("docs/guard.md")
        (self.child / "tree").mkdir()
        (self.child / "tree/alias").symlink_to("../docs/guard.md")
        for command in (
            "pwd", "rg --files", "git --no-optional-locks status", "git diff --stat",
        ):
            self.assertEqual(self.host(command=command, login=self.lock, cwd=self.repo).action, "allow")
        for command in (
            "python3 -B -m unittest", "sh -c pwd", "touch local.txt", "cat < file", "echo ok > local.txt",
            "find . -delete", "file -C", "rg --pre=tool file", "git add file", "git clean -n", "git merge main",
            "git status",
            "git diff --output=local.txt", "git -c core.editor=tool status",
        ):
            with self.subTest(repo_command=command):
                self.assertEqual(self.host(command=command, login=self.lock, cwd=self.repo).action, "deny")
        for command in (
            "git status", "git diff", "git log", "git show", "git rev-parse HEAD", "git ls-files",
            "git ls-tree HEAD", "git cat-file -t HEAD", "git add local.txt", "git commit -m message",
            "git restore -- local.txt", "git reset --hard HEAD", "git merge main", "git merge --abort",
            "git -C . status", "touch local.txt", "echo ok > local.txt",
            "cp docs/guard.md local.txt", "mv local.txt renamed.txt", "rm -rf unused", "mkdir -p new/sub",
            "git status && git merge main && git status", "git add local.txt && git commit -m message",
        ):
            with self.subTest(child_command=command):
                self.assertEqual(self.host(command=command, login=self.protected_lock).action, "allow")
        for command in (
            "git push origin main", "git checkout main", "git switch main", "git branch new", "git tag new",
            "git update-ref refs/heads/main HEAD", "git worktree list", "git rebase main", "git merge other",
            "git merge --no-ff main", "git -C .. status", "git --git-dir=.git status", "git --work-tree=. status",
            "git -c core.editor=tool status", "git --exec-path=/tmp status", "git diff --ext-diff",
            "git merge --continue", "git add docs/guard.md", "git restore -- docs/guard.md", "git reset HEAD -- docs/guard.md",
            "git commit -m message -- docs/guard.md",
            "git add --pathspec-from-file=list", "python3 -B -m unittest", "sh -c pwd",
            "git reset --soft main && git reset --hard HEAD", "git merge main && touch local.txt",
            "touch docs/guard.md", "touch alias", "echo ok > alias", "echo ok >> docs/new.md",
            "echo ok > wt-other/x", "rm -rf docs", "mv docs saved", "rm -rf tree", "mv tree moved",
            "mv tree docs", "cp local.txt docs", "mv local.txt 'Café9.md'", "touch .git",
        ):
            with self.subTest(child_command=command):
                self.assertEqual(self.host(command=command, login=self.protected_lock).action, "deny")

    def test_branch_shell_transitions_from_host_cwd_via_cd_or_git_c(self):
        init_repo(self.repo)
        git(self.repo, "worktree", "add", "-b", "feat/topic", str(self.child))
        (self.child / "docs").mkdir()
        (self.child / "docs/guard.md").touch()
        child = shlex.quote(str(self.child))
        repo = shlex.quote(str(self.repo))
        outside = shlex.quote(str(self.outside))
        for start_cwd in (self.repo, self.outside):
            for command in (
                f"cd {child} && git --no-optional-locks status --porcelain",
                f"cd {child} && git merge main",
                f"cd {child} && git diff --stat | head -n 5",
                f"cd {child} && touch local.txt",
                f"git -C {child} --no-optional-locks status --porcelain",
                f"git --no-optional-locks -C {child} rev-parse --verify refs/heads/main",
                f"git -C {child} merge main",
                f"cd {repo} && git --no-optional-locks status",
                f"git -C {repo} --no-optional-locks status",
            ):
                with self.subTest(start_cwd=start_cwd, allow=command):
                    self.assertEqual(
                        self.host(command=command, login=self.protected_lock, cwd=start_cwd).action, "allow",
                    )
            for command in (
                f"cd {child} && git status; rm -rf {outside}",
                f"cd {child} && git status || touch local.txt",
                f"cd {child} && cd {outside} && pwd",
                f"cd {child} && touch docs/guard.md",
                f"cd {child} && git push origin main",
                f"git -C {child} -C {outside} status",
                f"git -C {child} status > {child}/out.txt",
                f"git -c core.editor=vi -C {child} status",
                f"cd {repo} && git merge main",
                f"cd {repo} && touch main.txt",
                f"git -C {repo} status",
                f"git -C {repo} merge main",
            ):
                with self.subTest(start_cwd=start_cwd, deny=command):
                    self.assertEqual(
                        self.host(command=command, login=self.protected_lock, cwd=start_cwd).action, "deny",
                    )
        self.binding.resolve_child_worktree.return_value = BranchWorktreeStatus(self.child, False)
        for command in (f"cd {child} && git status", f"git -C {child} status"):
            self.assertEqual(self.host(command=command, login=self.protected_lock, cwd=self.repo).action, "deny")

    def test_branch_git_directory_and_redirect_verdicts(self):
        (self.child / "sub").mkdir()
        child = shlex.quote(str(self.child))
        protected = "Command writes to a path protected by the branch lock."
        for command, cwd, action, reason in (
            (f"git --no-pager -C {child} -C sub status", self.outside, "allow", ""),
            ("git -C '' status", self.child, "allow", ""),
            ("git -C", self.child, "deny", "Git operation is outside the branch policy."),
            ("git -c -C status", self.child, "deny", "Git global option is outside the branch policy."),
            ("git -C sub -C ../.. status", self.child, "deny", "Command path is outside the locked checkout."),
            ("git -C sub add ../docs/x", self.child, "deny", protected),
            ("git -C sub status > docs/x", self.child, "deny", protected),
        ):
            with self.subTest(command=command):
                verdict = self.host(command=command, cwd=cwd, login=self.protected_lock)
                self.assertEqual((verdict.action, verdict.reason), (action, reason))

    def test_branch_shell_cwd_denial_guides_commands_from_outside_the_lock(self):
        child_wt = self.child.with_name("feature checkout")
        child_wt.mkdir()
        child = shlex.quote(str(child_wt))
        repo = shlex.quote(str(self.repo))
        request = {"login": self.lock, "cwd": self.outside}
        for registered in (False, True):
            with self.subTest(registered=registered):
                self.binding.resolve_child_worktree.return_value = BranchWorktreeStatus(child_wt, registered)
                verdict = self.host(command="pwd", **request)
                self.assertEqual(verdict.action, "deny")
                self.assertIn(f"`cd {repo} && ...` or `git -C {repo} ...` (read-only)", verdict.reason)
                self.assertIn("Invoke BBX CLI directly without `cd`.", verdict.reason)
                if registered:
                    self.assertIn(f"`cd {child} && ...` or `git -C {child} ...` (writable)", verdict.reason)
                else:
                    self.assertNotIn(str(child_wt), verdict.reason)

                for command in (
                    f"cd {repo} && pwd", f"git -C {repo} diff --stat", self.bbx("status", str(self.repo)),
                ):
                    with self.subTest(command=command):
                        self.assertEqual(self.host(command=command, **request).action, "allow")
                for command in (f"cd {child} && touch local.txt", f"git -C {child} diff --stat"):
                    with self.subTest(command=command):
                        self.assertEqual(
                            self.host(command=command, **request).action, "allow" if registered else "deny",
                        )

    def test_branch_shell_cwd_denial_guides_chained_git_commands(self):
        child = shlex.quote(str(self.child))
        repo = shlex.quote(str(self.repo))
        request = {"login": self.lock, "cwd": self.outside}
        for registered in (False, True):
            with self.subTest(registered=registered):
                self.binding.resolve_child_worktree.return_value = BranchWorktreeStatus(self.child, registered)
                for target in (repo, child):
                    with self.subTest(target=target):
                        verdict = self.host(
                            command=f"git -C {repo} --no-optional-locks status && git -C {target} diff --stat",
                            **request,
                        )
                        self.assertEqual(verdict.action, "deny")
                        self.assertIn("For chained Git/shell commands", verdict.reason)
                        self.assertIn(f"`cd {repo} && ...` (read-only)", verdict.reason)
                        self.assertNotIn("git -C", verdict.reason)
                        if registered:
                            self.assertIn(f"`cd {child} && ...` (writable)", verdict.reason)
                        else:
                            self.assertNotIn(str(self.child), verdict.reason)

                verdict = self.host(command=f"cd {repo} && git --no-optional-locks status && git diff --stat", **request)
                self.assertEqual(verdict.action, "allow")

    def test_branch_git_cannot_change_to_a_readonly_directory_outside_checkout(self):
        self.assertEqual(self.host(command="git -C . status", login=self.lock).action, "allow")
        verdict = self.host(command=shlex.join(["git", "-C", str(self.brain), "status"]), login=self.lock)
        self.assertEqual((verdict.action, verdict.reason), (
            "deny", "Git working directory is outside the branch checkout.",
        ))

    def test_branch_git_checks_implicit_writes_in_registered_linked_worktree(self):
        init_repo(self.repo, {"docs/guard.md": "original\n"})
        git(self.repo, "worktree", "add", "-b", "feat/topic", str(self.child))
        (self.repo / "new.txt").touch()
        git(self.repo, "add", "new.txt")
        git(self.repo, "commit", "-m", "unprotected upstream change")
        self.assertEqual(self.host(command="git merge main", login=self.protected_lock).action, "allow")
        (self.repo / "docs/guard.md").write_text("upstream\n", encoding="utf-8")
        git(self.repo, "commit", "-am", "protected upstream change")
        self.assertEqual(self.host(command="git merge main", login=self.protected_lock).action, "deny")
        self.assertEqual(self.host(command="git merge main", login=self.lock).action, "allow")
        untracked = self.child / "docs/untracked.txt"
        untracked.touch()
        verdict = self.host(command="git add -A", login=self.protected_lock)
        self.assertEqual((verdict.action, verdict.reason), (
            "deny", "Command writes to a path protected by the branch lock.",
        ))
        untracked.unlink()
        verdict = self.host(command="git restore --source=main .", login=self.protected_lock)
        self.assertEqual((verdict.action, verdict.reason), (
            "deny", "Command writes to a path protected by the branch lock.",
        ))
        # Match the source in the worktree while retaining the original content in the index.
        git(self.child, "restore", "--source=main", "--worktree", "--", "docs/guard.md")
        verdict = self.host(command="git restore --source=main --staged .", login=self.protected_lock)
        self.assertEqual((verdict.action, verdict.reason), (
            "deny", "Command writes to a path protected by the branch lock.",
        ))
        (self.child / "docs/guard.md").unlink()
        for command in ("git add -A", "git restore .", "git reset --hard HEAD"):
            with self.subTest(command=command):
                self.assertEqual(self.host(command=command, login=self.protected_lock).action, "deny")
        verdict = self.host(command="git commit -am message", login=self.protected_lock)
        self.assertEqual((verdict.action, verdict.reason), (
            "deny", "Command writes to a path protected by the branch lock.",
        ))
        git(self.child, "add", "-u")
        self.assertEqual(self.host(command="git commit -m message", login=self.protected_lock).action, "deny")
        verdict = self.host(command="git restore --staged .", login=self.protected_lock)
        self.assertEqual((verdict.action, verdict.reason), (
            "deny", "Command writes to a path protected by the branch lock.",
        ))

    def test_merge_checks_active_attributes_across_worktree_index_and_trees(self):
        init_repo(self.repo)
        git(self.repo, "worktree", "add", "-b", "feat/topic", str(self.child))
        (self.home / ".gitconfig").write_text('[filter "lfs"]\n\tclean = cat\n\tsmudge = cat\n')
        command = "git merge main"
        self.assertEqual(self.host(command=command, login=self.lock).action, "allow")
        git(self.repo, "config", "core.hooksPath", "hooks")
        denied = self.host(command=command, login=self.lock)
        self.assertIn("-c core.hooksPath=/dev/null", denied.reason)
        command = "git -c core.hooksPath=/dev/null merge main"
        self.assertEqual(self.host(command=command, login=self.lock).action, "allow")
        attrs = self.child / ".gitattributes"
        attrs.write_text("*.md merge=custom\n")
        self.assertEqual(self.host(command=command, login=self.lock).action, "deny")
        git(self.child, "add", ".gitattributes")
        attrs.write_text("*.md merge=union\n")
        self.assertEqual(self.host(command=command, login=self.lock).action, "deny")
        git(self.child, "reset", "--", ".gitattributes")
        attrs.unlink()
        (self.repo / ".gitattributes").write_text("*.md filter=lfs\n")
        git(self.repo, "add", ".gitattributes")
        git(self.repo, "commit", "-m", "Apply filter to tracked files")
        denied = self.host(command=command, login=self.lock)
        self.assertEqual(denied.action, "deny")
        self.assertIn("filter", denied.reason)

    def test_attribute_macro_applies_only_in_predicted_merge_tree(self):
        init_repo(self.repo, {"docs/readme.md": "Read\n"})
        git(self.repo, "worktree", "add", "-b", "feat/topic", str(self.child))
        (self.child / "docs/.gitattributes").write_text("*.md document\n")
        git(self.child, "add", "docs/.gitattributes")
        git(self.child, "commit", "-m", "Mark documents")
        (self.repo / ".gitattributes").write_text("[attr]document filter=lfs\n")
        git(self.repo, "add", ".gitattributes")
        git(self.repo, "commit", "-m", "Define document macro")
        denied = self.host(command="git merge main", login=self.lock)
        self.assertEqual(denied.action, "deny")
        self.assertIn("filter", denied.reason)

    def test_branch_merge_checks_paths_after_directory_renames(self):
        cache = self.root / "cache"
        self.enterContext(patch.dict(os.environ, BBX_CACHE_DIR=str(cache)))
        init_repo(self.repo, {"src/one.txt": "one\n", "src/two.txt": "two\n"})
        git(self.repo, "switch", "-c", "feat/parent")
        git(self.repo, "worktree", "add", "-b", "feat/topic", str(self.child))
        self.binding.resolve_child_worktree.return_value = BranchWorktreeStatus(
            self.child, True, base_ref="refs/heads/feat/parent",
        )
        git(self.child, "mv", "src", "docs")
        git(self.child, "commit", "-m", "Rename directory on child branch")
        (self.repo / "outside-docs.txt").touch()
        git(self.repo, "add", "outside-docs.txt")
        git(self.repo, "commit", "-m", "Unprotected upstream change")
        command = "git merge --no-edit feat/parent"
        self.assertEqual(self.host(command=command, login=self.protected_lock).action, "allow")
        for target in ("main", "feat/topic"):
            self.assertEqual(self.host(command=f"git merge --no-edit {target}", login=self.lock).action, "deny")
        (self.repo / "src/new.txt").write_text("new\n", encoding="utf-8")
        git(self.repo, "add", "src/new.txt")
        git(self.repo, "commit", "-m", "Add file to the directory before rename")
        objects = self.repo / ".git/objects"
        before = set(objects.rglob("*"))
        verdict = self.host(command=command, login=self.protected_lock)
        self.assertEqual((verdict.action, verdict.reason), (
            "deny", "Command writes to a path protected by the branch lock.",
        ))
        self.assertEqual(self.host(command=command, login=self.lock).action, "allow")
        self.assertEqual(set(objects.rglob("*")), before)
        self.assertEqual(list((cache / "bbx-guard").iterdir()), [])

    def test_branch_merge_continue_requires_single_merge_head_from_frozen_base(self):
        base = init_repo(self.repo, {"local.txt": "base\n", "docs/guard.md": "protected\n"})
        git(self.repo, "switch", "-c", "feat/parent")
        git(self.repo, "worktree", "add", "-b", "feat/topic", str(self.child))
        self.binding.resolve_child_worktree.return_value = BranchWorktreeStatus(
            self.child, True, base_ref="refs/heads/feat/parent",
        )
        for worktree, label in ((self.repo, "parent"), (self.child, "child")):
            (worktree / "local.txt").write_text(label + "\n", encoding="utf-8")
            git(worktree, "commit", "-am", label)
        command = "git merge --no-edit feat/parent"
        self.assertEqual(self.host(command=command, login=self.protected_lock).action, "allow")
        self.assertEqual(git(self.child, "merge", "--no-edit", "feat/parent", check=False).returncode, 1)
        (self.child / "local.txt").write_text("resolved\n", encoding="utf-8")
        git(self.child, "add", "local.txt")
        command = "git merge --continue"
        self.assertEqual(self.host(command=command, login=self.protected_lock).action, "allow")
        self.assertEqual(self.host(command="git merge --abort", login=self.protected_lock).action, "allow")
        (self.child / "docs/guard.md").write_text("protected edit\n", encoding="utf-8")
        git(self.child, "add", "docs/guard.md")
        self.assertEqual(self.host(command=command, login=self.protected_lock).action, "deny")

        merge_head = Path(git(self.child, "rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD").stdout.strip())
        unrelated = git(self.child, "rev-parse", "HEAD").stdout
        for pending in (unrelated, f"{base}\n{base}\n", ""):
            with self.subTest(pending=pending):
                merge_head.write_text(pending, encoding="ascii")
                verdict = self.host(command=command, login=self.lock)
                self.assertEqual(verdict.action, "deny")
                self.assertIn("MERGE_HEAD", verdict.reason)
