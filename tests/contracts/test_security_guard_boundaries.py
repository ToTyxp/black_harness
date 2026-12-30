"""Exercise slice worktree boundaries and the Git directory fence."""

from __future__ import annotations

import os
import shlex
from unittest.mock import patch

from boxes.security_guard.policy import SLICE_WORKTREE_WRITE_DENY
from tests._support.fixtures import git
from tests.contracts._security_guard_test_base import _SecurityGuardTestCase
from vocab.errors import BbxError
from vocab.ids import WORKTREE_ROOT_PREFIX


class SliceBoundaryTests(_SecurityGuardTestCase):
    def test_find_delete_scans_all_search_roots_and_defaults_to_cwd(self):
        (self.wt / "clean").mkdir()
        (self.wt / "tree/deep/.jj").mkdir(parents=True)
        (self.wt / "alias").symlink_to("tree")
        for command in ("find -H alias -delete", "find tree -delete", "find -P clean tree -type f -delete", "find -delete",
                        "find -name ordinary -delete", "find . -delete", "find tr* -delete"):
            with self.subTest(command=command):
                self.assertEqual(self.host(command=command).action, "deny")
        for command in ("find tree -print", "find clean -type f -delete"):
            self.assertEqual(self.host(command=command).action, "abstain")

    def test_glob_writes_check_matched_metadata_and_credentials(self):
        metadata = self.child / ".task-tmp"
        metadata.mkdir()
        (metadata / "scope.json").touch()
        (self.child / "auth.json").touch()
        (self.child / "ordinary").mkdir()
        for command in ("rm -rf .task-*", "rm .task-*/scope.json", "touch .task-*/new", "rm auth.*"):
            with self.subTest(command=command):
                self.assertEqual(self.host(command=command, cwd=self.child).action, "deny")
        self.assertEqual(self.host(command="rm -rf ordin*", cwd=self.child).action, "abstain")

    def test_host_metadata_writes_are_denied(self):
        for path in (".task-tmp/scope.json", "nested/.JJ/repo", ".Git/config"):
            for login in ("root", self.lock):
                self.assertEqual(self.host("edit_file", args={"path": path}, login=login).action, "deny")
                for command in ("touch " + path, "echo x > " + path, "rm -rf " + path):
                    self.assertEqual(self.host(command=command, login=login).action, "deny")
        self.assertEqual(self.host(command="rm -rf .task-tmp", cwd=self.child).rule, "guard:host.protected_path")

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

    def test_coordinator_recursive_copy_expands_sources(self):
        source = self.wt / "src"
        (source / "tree").mkdir(parents=True)
        (source / "tree/file").touch()
        (source / "plain").touch()
        target = self.wt / "out/tree"
        target.mkdir(parents=True)
        commands = ("cp -R src/* out/", "cp -R src/{plain,tree} out/", "cp -R src/{pl*,tr*} out/")
        for command in commands:
            self.assertEqual(self.host(command=command).action, "abstain", command)
        (target / "file").symlink_to(self.slice / "file")
        for command in commands:
            self.assertEqual(self.host(command=command).action, "deny", command)
        (target / "file").unlink()
        (source / "link").symlink_to(source / "plain")
        for operand in ("src/*", "src/{plain,link}", "src/{plain,missing*}", "src/**"):
            self.assertEqual(self.host(command=f"cp -R {operand} out/").action, "deny", operand)

    def test_coordinator_recursive_copy_checks_nested_targets(self):
        source = self.wt / "template/nested"
        target = self.wt / "out/template/nested"
        source.mkdir(parents=True)
        target.mkdir(parents=True)
        command = "cp -R template out"
        (source / "file").touch()
        self.assertEqual(self.host(command=command).action, "abstain")
        (target / "file").symlink_to(self.slice / "file")
        self.assertEqual(self.host(command=command).action, "deny")
        self.assertEqual(self.host(command="cp -RT template out/template").action, "deny")
        (target / "file").unlink()
        (source / "auth.json").touch()
        self.assertEqual(self.host(command=command).action, "deny")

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
        (self.slice / "reports").mkdir()
        backup = str(self.root / "backup")
        # Copying the entire slice would recreate its .task-tmp metadata.
        self.assertEqual(self.host(command=shlex.join(("cp", "-R", str(self.slice), backup))).action, "deny")
        for argv in (
            ("rm", "-rf", str(deep)), ("rm", "-rf", str(alias)),
            ("rm", "--", "-r", str(workspace)), ("chmod", "700", str(workspace)),
            ("chmod", "-R", "600", str(report)), ("touch", str(report)),
            ("mv", str(report), str(workspace)), ("mv", str(deep), str(workspace)),
            ("cp", "-R", str(self.slice / "reports"), backup),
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
        cli = ("exec", repo, "--prompt-text", "Inspect")
        args = {"repo": repo, "prompt_text": "Inspect"}
        self.assertEqual(self.host(command=self.bbx("exec", repo, "--prompt", prompt)).action, "deny")
        for output, action, reason in (
            (None, "allow", ""),
            (str(self.slice / "out.json"), "deny", SLICE_WORKTREE_WRITE_DENY),
            (str(self.child / "out.json"), "allow", ""),
        ):
            tail = () if output is None else ("--out", output)
            payload = args if output is None else {**args, "out": output}
            with self.subTest(output=output):
                self.assert_bbx(action, "exec", payload, cli=(*cli, *tail), reason=reason)
        verdict = self.host(command=self.bbx(*cli, "--out", "out.json"), cwd=self.slice)
        self.assertEqual((verdict.action, verdict.reason), ("deny", SLICE_WORKTREE_WRITE_DENY))

    def test_coordinator_bbx_remains_available(self):
        for subcommand in ("run", "reverify", "recast"):
            with self.subTest(subcommand=subcommand):
                command = self.bbx(subcommand, str(self.repo), "run-1", "security")
                self.assertEqual(self.host(command=command, cwd=self.slice).action, "allow")
        recast = self.bbx("recast", str(self.repo), "run-1", "security")
        self.assertEqual(self.host(command=recast, login=self.lock).action, "allow")
        self.binding.run_matches_branch.return_value = False
        self.assertEqual(self.host(command=recast, login=self.lock).action, "deny")


class GitFenceTests(_SecurityGuardTestCase):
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

    def test_git_fence_requires_local_admin_files(self):
        for name in ("HEAD", "config"):
            with self.subTest(name=name):
                git_dir = self.wt / f"{name}.git"
                git(self.wt, "init", "--bare", "--quiet", "--template=", str(git_dir))
                self.guard.check_git_fence(git_dir)
                (git_dir / name).unlink()
                with self.assertRaisesRegex(BbxError, f"Git {name} must be a local regular file") as caught:
                    self.guard.check_git_fence(git_dir)
                self.assertEqual(caught.exception.code, "GIT_DIRECTORY_DENY")

    def test_git_fence_requires_commondir_to_select_the_local_store(self):
        git_dir = self.wt / ".git"
        (git_dir / "objects").mkdir(parents=True)
        (git_dir / "HEAD").write_text("ref: refs/heads/test\n", encoding="utf-8")
        (git_dir / "config").touch()
        commondir = git_dir / "commondir"
        for local in (b".", b".\n", b".\r\n"):
            with self.subTest(local=local):
                commondir.write_bytes(local)
                self.guard.check_git_fence(git_dir)
        commondir.write_text(str(self.outside), encoding="utf-8")
        with self.assertRaisesRegex(BbxError, "Git common directory must be the selected directory") as caught:
            self.guard.check_git_fence(git_dir)
        self.assertEqual(caught.exception.code, "GIT_DIRECTORY_DENY")

    def test_git_fence_allows_standard_info_and_pack_subdirs_only_when_local_and_regular(self):
        git_dir = self.wt / ".git"
        commit_graphs = git_dir / "objects/info/commit-graphs"
        midx_dir = git_dir / "objects/pack/multi-pack-index.d"
        commit_graphs.mkdir(parents=True)
        midx_dir.mkdir(parents=True)
        (git_dir / "HEAD").write_text("ref: refs/heads/test\n", encoding="utf-8")
        (git_dir / "config").touch()
        self.guard.check_git_fence(git_dir)
        (commit_graphs / "commit-graph-chain").write_text("deadbeef\n", encoding="utf-8")
        (midx_dir / "multi-pack-index-chain").write_text("cafebabe\n", encoding="utf-8")
        self.guard.check_git_fence(git_dir)

        linked_file = commit_graphs / "linked"
        linked_file.symlink_to(self.outside / "target")
        with self.assertRaisesRegex(BbxError, "Git object entries must be local regular files") as caught:
            self.guard.check_git_fence(git_dir)
        self.assertEqual(caught.exception.code, "GIT_DIRECTORY_DENY")
        linked_file.unlink()

        linked_dir = git_dir / "objects/info/linked-dir"
        linked_dir.symlink_to(self.outside, target_is_directory=True)
        with self.assertRaisesRegex(BbxError, "Git object entries must be local regular files") as caught:
            self.guard.check_git_fence(git_dir)
        self.assertEqual(caught.exception.code, "GIT_DIRECTORY_DENY")
        linked_dir.unlink()

        nested_alt = commit_graphs / "alternates"
        nested_alt.write_text(str(self.outside), encoding="utf-8")
        with self.assertRaisesRegex(BbxError, "Git object alternates are forbidden") as caught:
            self.guard.check_git_fence(git_dir)
        self.assertEqual(caught.exception.code, "GIT_DIRECTORY_DENY")
        nested_alt.unlink()

        fanout_subdir = git_dir / "objects/ab/nested"
        fanout_subdir.mkdir(parents=True)
        with self.assertRaisesRegex(BbxError, "Git object entries must be local regular files") as caught:
            self.guard.check_git_fence(git_dir)
        self.assertEqual(caught.exception.code, "GIT_DIRECTORY_DENY")
