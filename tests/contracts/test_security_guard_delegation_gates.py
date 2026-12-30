"""Exercise delegation scope, frozen gates and deputy lifecycle guards."""

from __future__ import annotations

from dataclasses import replace
import json
import shlex
from unittest.mock import patch

from contracts.ports.worktree_contract import BranchContract, BranchInstanceSnapshot
from tests._support.fixtures import git, init_repo
from tests.contracts._security_guard_test_base import _DelegationGuardBase
from vocab.ids import parse_branch_ref


class DelegationGateGuardTests(_DelegationGuardBase):
    def test_directory_writes_require_node_and_all_descendants(self):
        tree = self.dep / "src/tree"
        tree.mkdir()
        (tree / "file").touch()
        self.status = replace(self.status, allowed_scope=("src/*", "src/tree/**"))
        for command in ("mv src/tree src/new", "cp -R src/tree src/new"):
            with self.subTest(command=command):
                verdict = self.host(command=command, login=self.deputy, cwd=self.dep)
                self.assertEqual(verdict.rule, "guard:deputy.outside_allow")
        self.status = replace(self.status, allowed_scope=("src/*",))
        with patch("os.scandir", side_effect=AssertionError("Check scope before disk discovery")):
            for command in ("rm -rf src/tree", "mv src/tree src/new", "cp -r src/tree src/new"):
                verdict = self.host(command=command, login=self.deputy, cwd=self.dep)
                self.assertEqual(verdict.rule, "guard:deputy.outside_allow")
        self.status = replace(self.status, allowed_scope=("src/tree/**",))
        self.assertEqual(self.host(command="rm -rf src/tree", login=self.deputy, cwd=self.dep).rule,
                         "guard:deputy.outside_allow")

    def test_recursive_copy_checks_mapped_descendants_and_links(self):
        source = self.dep / "template/a/b"
        target = self.dep / "src/out/template/a/b"
        source.mkdir(parents=True)
        target.mkdir(parents=True)
        command = "cp -Rp template src/out"
        (source / "file").touch()
        self.assertEqual(self.host(command=command, login=self.deputy, cwd=self.dep).action, "allow")
        for name in ("auth.json", ".git", ".jj", ".task-tmp"):
            with self.subTest(name=name):
                (source / name).touch()
                self.assertEqual(self.host(command=command, login=self.deputy, cwd=self.dep).action, "deny")
                (source / name).unlink()
        for link in (source / "alias", target / "file"):
            with self.subTest(link=link):
                link.symlink_to(self.dep / "src/locked.py")
                self.assertEqual(self.host(command=command, login=self.deputy, cwd=self.dep).action, "deny")
                link.unlink()
        (self.dep / "link").symlink_to("template/a/b/file")
        self.assertEqual(self.host(command="cp -R link src/out", login=self.deputy, cwd=self.dep).action, "deny")
        with patch("os.scandir", side_effect=PermissionError("unreadable")):
            self.assertEqual(self.host(command=command, login=self.deputy, cwd=self.dep).action, "deny")

    def test_directory_links_check_current_and_relocated_deputy_scope(self):
        self.status = replace(self.status, allowed_scope=("src/**",), protect=("src/deep/file",),
                              active_worker_scopes=(("src/busy",),))
        (self.dep / "src/deep/tree").mkdir(parents=True)
        (self.dep / "src/tree").mkdir()
        for path in ("src/busy", "src/deep/file", "src/file", "src/deep/busy", "src/deep/locked.py"):
            (self.dep / path).touch()
        for source, destination, link, rule in (
            ("src/tree", "src/new", "../../outside.py", "outside_allow"),
            ("src/tree", "src/new", "../busy", "protect"),
            ("src/deep/tree", "src/new", "../../outside.py", "outside_allow"),
            ("src/deep/tree", "src/new", "../../../escape", "outside_allow"),
            ("src/deep/tree", "src/new", "../locked.py", "protect"),
            ("src/deep/tree", "src/new", "../busy", "protect"),
            ("src/tree", "src/deep/new", "../file", "protect"),
            ("src/tree", "src/deep", "../file", "protect"),
        ):
            alias = self.dep / source / "link"
            alias.symlink_to(link)
            target = destination + ("/tree" if destination == "src/deep" else "")
            for program in ("mv", "cp -R"):
                command = f"{program} {source} {destination}"
                for suffix in ("", f" && echo x > {target}/link"):
                    with self.subTest(command=command + suffix, link=link):
                        verdict = self.host(command=command + suffix, cwd=self.dep, login=self.deputy)
                        self.assertEqual((verdict.action, verdict.rule), ("deny", "guard:deputy." + rule))
            alias.unlink()

    def test_moved_link_cannot_leave_branch_worktree(self):
        self.parent = replace(self.parent, active_delegation_scopes=())
        (self.child / "src/tree").mkdir(parents=True)
        (self.child / "file").touch()
        (self.child / "src/tree/link").symlink_to("../../file")
        self.assertEqual(self.host(command="mv src/tree src/new", login=self.lock).action, "allow")
        self.assertEqual(self.host(command="mv src/tree new", login=self.lock).action, "deny")

    def test_directory_tool_checks_relocated_link_against_active_delegation(self):
        self.parent = replace(self.parent, active_delegation_scopes=(("src/deep/busy",),))
        (self.child / "src/tree").mkdir(parents=True)
        (self.child / "src/deep").mkdir()
        (self.child / "src/busy").touch()
        (self.child / "src/tree/link").symlink_to("../busy")
        args = {"source": "src/tree", "destination": "src/deep"}
        verdict = self.host("move_directory", args=args, cwd=self.child, login=self.lock)
        self.assertEqual((verdict.action, verdict.rule), ("deny", "guard:host.branch_protect"))

    def test_chained_write_cannot_append_unchecked_suffix_to_moved_link(self):
        (self.dep / "src/tree").mkdir()
        (self.dep / "src/free").mkdir()
        (self.dep / "src/tree/link").symlink_to("../free")
        self.status = replace(self.status, protect=("src/free/locked",))
        command = "mv src/tree src/new"
        self.assertEqual(self.host(command=command, cwd=self.dep, login=self.deputy).action, "allow")
        self.assertEqual(self.host(command=command + " && pwd", cwd=self.dep, login=self.deputy).action, "allow")
        for suffix in (" && touch src/new/link/locked", " && echo x > src/new/link/locked"):
            verdict = self.host(command=command + suffix, cwd=self.dep, login=self.deputy)
            self.assertEqual(verdict.rule, "guard:deputy.protect")

    def test_directory_mutations_check_deep_credentials_and_metadata(self):
        self.parent = replace(self.parent, active_delegation_scopes=())
        for root, login in ((self.dep, self.deputy), (self.child, self.lock), (self.wt, "Root request")):
            deep = root / "src/tree/a/b"
            deep.mkdir(parents=True)
            for command in ("rm -rf src/tree", "mv src/tree src/moved"):
                with self.subTest(root=root, command=command):
                    self.assertNotEqual(self.host(command=command, cwd=root, login=login).action, "deny")
                    for name in ("auth.json", ".NETRC", ".git", ".JJ", ".task-tmp"):
                        (deep / name).touch()
                        self.assertEqual(self.host(command=command, cwd=root, login=login).action, "deny", name)
                        (deep / name).unlink()
                    with patch("os.scandir", side_effect=PermissionError("unreadable")):
                        self.assertEqual(self.host(command=command, cwd=root, login=login).action, "deny")
            if login != self.deputy:
                (deep / "auth.json").touch()
                for tool, args in (("delete_directory", {"path": "src/tree"}),
                                   ("move_directory", {"source": "src/tree", "destination": "src/new"})):
                    self.assertEqual(self.host(tool, args=args, cwd=root, login=login).action, "deny")

    def test_plain_file_writes_keep_exact_protection_and_reservations(self):
        self.status = replace(self.status, protect=("**/*.py",), active_worker_scopes=(("src/busy",),))
        (self.dep / "src/local.txt").touch()
        for command in ("rm src/local.txt", "rm -rf src/local.txt", "mv src/local.txt src/out",
                        "cp src/local.txt src/out"):
            with self.subTest(command=command):
                self.assertEqual(self.host(command=command, login=self.deputy, cwd=self.dep).action, "allow")
        for command in ("rm src/test.py", "mv src/local.txt src/busy", "cp src/local.txt src/test.py"):
            self.assertEqual(self.host(command=command, login=self.deputy, cwd=self.dep).rule,
                             "guard:deputy.protect")

    def test_deputy_cannot_expand_or_cross_scope_through_intermediate_links(self):
        for pattern in ("src/**", "other/**"):
            self.status = replace(self.status, allowed_scope=("src/**",))
            self.assert_bbx("deny", "delegate", {**self.base, "action": "shrink", "allow": [pattern]},
                            login=self.deputy)
        (self.dep / "src/free").touch()
        (self.dep / "src/link").symlink_to("../outside")
        (self.dep / "outside").symlink_to("src/free")
        result = self.host(command="touch src/link", login=self.deputy, cwd=self.dep)
        self.assertEqual((result.action, result.rule), ("deny", "guard:deputy.outside_allow"))

    def test_deputy_writes_require_both_names_in_current_scope(self):
        self.status = replace(self.status, protect=("src/frozen.py",))
        (self.dep / "src/ui.py").touch()
        (self.dep / "outside.py").touch()
        (self.dep / "src/alias").symlink_to("../outside.py")
        (self.dep / "alias").symlink_to("src/ui.py")
        for tool in ("edit_file", "write_file"):
            for name, rule in (
                ("outside.py", "outside_allow"), ("src/alias", "outside_allow"), ("alias", "outside_allow"),
                ("src/locked.py", "protect"), ("src/FROZEN.PY", "protect"), ("src/ui.py", None),
            ):
                verdict = self.host(tool, args={"TargetFile": str(self.dep / name)}, login=self.deputy)
                self.assertEqual(verdict.action, "deny" if rule else "allow")
                if rule:
                    self.assertEqual(verdict.rule, "guard:deputy." + rule)
        self.status = replace(self.status, allowed_scope=("src/api/**",))
        self.assertEqual(self.host("edit_file", args={"path": "src/ui.py"}, login=self.deputy, cwd=self.dep).action, "deny")

    def test_deputy_protection_covers_identical_question_mark_scope(self):
        scope = ("tests/test_??.py",)
        self.status = replace(self.status, allowed_scope=scope, protect=scope)
        for name in ("é", "e\u0301", "ß"):
            edit = self.host("edit_file", login=self.deputy, cwd=self.dep, args={"path": f"tests/test_{name}.py"})
            self.assertEqual((edit.action, edit.rule), ("deny", "guard:deputy.protect"))

    def test_delegated_reserved_and_protected_globs_match_decomposed_casefolded_paths(self):
        scope = ("src/e*.py",)
        self.parent = replace(self.parent, active_delegation_scopes=(scope,))
        original = replace(self.status, allowed_scope=scope)
        for path in ("src/é.py", "src/E\u0301.PY"):
            for protected in (False, True):
                with self.subTest(path=path, protected=protected):
                    self.status = replace(original, protect=original.protect + (scope if protected else ()))
                    action = "deny" if protected else "allow"
                    self.assertEqual(self.host("edit_file", login=self.lock, args={"path": path}).action, "deny")
                    edit = self.host("edit_file", login=self.deputy, cwd=self.dep, args={"path": path})
                    self.assertEqual(edit.action, action)
                    if protected:
                        self.assertEqual(edit.rule, "guard:deputy.protect")
                    submit = {**self.submit, "allow": [path]}
                    self.assert_bbx("deny", "submit", {**submit, "branch": "feat/topic"}, login=self.lock)
                    self.assert_bbx(action, "submit", submit, login=self.deputy)

    def test_deputy_shell_checks_visible_writes_and_denies_git_without_confirmation(self):
        for verb in ("merge", "rebase", "cherry-pick", "reset", "push", "pull", "replace", "update-ref"):
            command = f"git status && git --no-pager {verb} feat/topic"
            verdict = self.host(command=command, cwd=self.dep, login=self.deputy)
            self.assertEqual((verdict.action, verdict.rule), ("deny", "guard:deputy.git_denied"))
        for command in ("git add other.py", "touch src/frozen.py", "echo ok > other.py", "make other"):
            self.assertEqual(self.host(command=command, cwd=self.dep, login=self.deputy).action, "deny")
        for command in ("git diff | head -n 5", "touch src/ui.py && git add src/ui.py && git commit -m wire",
                        "make check", "echo ok > src/ui.py"):
            verdict = self.host(command=f"cd {shlex.quote(str(self.dep))} && {command}", login=self.deputy)
            self.assertEqual(verdict.action, "allow", verdict)

    def test_deputy_can_run_the_inspectable_shell_gate_accepted_at_open(self):
        self.gate = "sh -c 'git status'"
        opening = {"repo": str(self.repo), "branch": "feat/topic", "action": "open", "deputy_id": "ui",
                   "allow": ["src/**"], "goal": "UI", "gate": self.gate}
        self.assert_bbx("allow", "delegate", opening, login=self.lock)
        self.assertEqual(self.host(command=self.gate, cwd=self.dep, login=self.deputy).action, "allow")
        self.assertEqual(self.host(command=self.gate, cwd=self.repo, login=self.deputy).action, "deny")
        self.assertEqual(self.host(command="sh -c 'git diff'", cwd=self.dep, login=self.deputy).action, "deny")
        self.gate = "bash -ec 'make check && git status'"
        command = f"cd {shlex.quote(str(self.dep))} && {self.gate}"
        self.assertEqual(self.host(command=command, login=self.deputy).action, "allow")

    def test_deputy_runs_complete_gate_with_internal_cd_from_worktree_root(self):
        runner = "python3 -B -m unittest"
        self.gate = f"cd src && {runner}"
        opening = {"repo": str(self.repo), "branch": "feat/topic", "action": "open", "deputy_id": "ui",
                   "allow": ["src/**"], "goal": "UI", "gate": self.gate}
        self.assert_bbx("allow", "delegate", opening, login=self.lock)
        prefix = f"cd {shlex.quote(str(self.dep))} && "
        for cwd, command, action in (
            (self.dep, self.gate, "allow"), (self.repo, prefix + self.gate, "allow"),
            (self.repo, self.gate, "deny"), (self.dep / "src", self.gate, "deny"),
            (self.dep / "src", runner, "deny"), (self.dep, runner, "deny"),
            (self.dep, self.gate + " && pwd", "deny"), (self.dep, self.gate + " -v", "deny"),
        ):
            with self.subTest(cwd=cwd, command=command):
                verdict = self.host(command=command, cwd=cwd, login=self.deputy)
                self.assertEqual(verdict.action, action, verdict)
        self.gate = runner
        self.assertEqual(self.host(command=f"cd src && {runner}", cwd=self.dep, login=self.deputy).action, "deny")

    def test_frozen_gate_checks_each_directory_and_relative_write(self):
        (self.dep / "src/escape").symlink_to(self.repo)
        for gate, rule in (
            ("cd src && touch ui.py && cd .. && make check", None),
            ("sh -c 'cd src && python3 -B -m unittest'", None),
            ("cd src && make check && git reset --hard", "git_denied"),
            ("cd src && make check && git add frozen.py", "protect"),
            ("cd src && make check > locked.py", "protect"),
            ("cd src && make check && touch ../outside.py", "outside_allow"),
        ):
            with self.subTest(gate=gate):
                self.gate = gate
                verdict = self.host(command=gate, cwd=self.dep, login=self.deputy)
                self.assertEqual(verdict.action, "deny" if rule else "allow", verdict)
                if rule:
                    self.assertEqual(verdict.rule, "guard:deputy." + rule)
        for gate in (
            "cd src && cd ../.. && make check", "cd src && cd escape && make check",
            f"cd src && cd {shlex.quote(str(self.brain))} && make check",
            f"cd {shlex.quote(str(self.repo))} && pwd", "cd src && sed -i s/a/b/ locked.py",
        ):
            with self.subTest(gate=gate):
                self.gate = gate
                verdict = self.host(command=gate, cwd=self.dep, login=self.deputy)
                self.assertEqual(verdict.action, "deny", verdict)

    def test_frozen_gate_requires_complete_chain_and_restores_subshell_cwd(self):
        prefix = f"cd {shlex.quote(str(self.dep))} && "
        for suffix in (" | head -n 5", " && pwd", "; pwd", " || pwd"):
            self.assertEqual(self.host(command=prefix + self.gate + suffix, login=self.deputy).action, "deny")
        for gate, action in (
            ("(cd src && CI=1 make check) && touch src/ui.py", "allow"),
            ("(cd src && env CI=true make check) && (cd src && make test)", "allow"),
            ("(cd src && make check) && touch ui.py", "deny"),
            ("(cd src && make check > locked.py)", "deny"),
            ("(cd src && make check) && git add src/frozen.py", "deny"),
            ("(cd src && CI=1 git reset --hard)", "deny"),
            ("(cd src && make check) && GIT_DIR=hidden git status", "deny"),
            ("(cd ../.. && make check)", "deny"),
        ):
            self.gate = gate
            for cwd, command in ((self.dep, gate), (self.repo, prefix + gate)):
                with self.subTest(command=command):
                    verdict = self.host(command=command, cwd=cwd, login=self.deputy)
                    self.assertEqual(verdict.action, action, verdict)

    def test_frozen_shell_gate_enforces_nested_branch_rules(self):
        for script, rule in (
            ("touch src/ui.py", None),
            ("touch outside.py", "outside_allow"),
            ("echo ok > src/locked.py", "protect"),
            ("git add src/frozen.py", "protect"),
            ("git status && git --no-pager reset --hard", "git_denied"),
            ("bash -c 'git merge feat/topic'", "git_denied"),
        ):
            with self.subTest(script=script):
                self.gate = shlex.join(["sh", "-c", script])
                verdict = self.host(command=self.gate, cwd=self.dep, login=self.deputy)
                self.assertEqual(verdict.action, "deny" if rule else "allow", verdict)
                if rule:
                    self.assertEqual(verdict.rule, "guard:deputy." + rule)
        for gate in ("sh script.sh", "sh -c 'touch $TARGET'", "sh -c 'pwd' extra"):
            with self.subTest(gate=gate):
                self.gate = gate
                self.assertEqual(self.host(command=gate, cwd=self.dep, login=self.deputy).action, "deny")
        self.gate = "sh -c 'touch src/ui.py'"
        self.assertEqual(self.host(command=self.gate, login=self.lock).action, "deny")

    def test_implicit_git_writes_check_scope_even_without_protected_globs(self):
        init_repo(self.dep)
        self.status = replace(self.status, protect=())
        login = self.deputy.replace(" protect=src/locked.py", "")
        (self.dep / "src/new.py").touch()
        for command in ("git add -A", "git add ."):
            self.assertEqual(self.host(command=command, cwd=self.dep, login=login).action, "allow")
        (self.dep / "other.py").touch()
        for command in ("git add -A", "git add ."):
            verdict = self.host(command=command, cwd=self.dep, login=login)
            self.assertEqual((verdict.action, verdict.rule), ("deny", "guard:deputy.outside_allow"))
        git(self.dep, "add", "other.py")
        verdict = self.host(command="git commit -m wire", cwd=self.dep, login=login)
        self.assertEqual((verdict.action, verdict.rule), ("deny", "guard:deputy.outside_allow"))

    def test_squad_launch_requires_live_owned_deputies_in_every_prompt(self):
        for args in (self.launch, {"Subagents": [self.launch]}):
            self.assertEqual(self.host("invoke_subagent", login=self.lock, args=args).action, "allow")
        for args in (
            {**self.launch, "TypeName": "self"}, {**self.launch, "TypeName": "bbx-squad-lead"},
            {**self.launch, "Prompt": "instructions\n" + self.deputy},
            {**self.launch, "Prompt": self.deputy.replace("gen=2", "gen=1")},
            {**self.launch, "Prompt": self.deputy.replace(str(self.repo), str(self.outside))},
            {"Subagents": [self.launch, {"TypeName": "self"}]},
        ):
            verdict = self.host("invoke_subagent", login=self.lock, args=args)
            self.assertEqual((verdict.action, verdict.rule), ("deny", "guard:host.subagent_role_denied"))
        for action in ("list", "kill"):
            self.assertEqual(self.host("manage_subagents", login=self.lock, args={"Action": action}).action, "allow")
        self.status = replace(self.status, delegation_state="ABORTED")
        self.assertEqual(self.host("invoke_subagent", login=self.lock, args=self.launch).action, "deny")

    def test_relay_cannot_use_a_deputy_lock_to_launch_a_squad_lead(self):
        self.status = replace(self.status, protect=("src/locked.py",))
        request = json.dumps({"bbx_relay": "start", "tier": "flash", "lock": self.deputy})
        args = {"TypeName": "bbx-squad-lead", "Model": "flash", "Prompt": self.deputy}
        verdict = self.host("invoke_subagent", login=request, args=args, cwd=self.repo)
        self.assertEqual((verdict.action, verdict.rule), ("deny", "guard:host.relay_denied"))

    def test_squad_controls_only_its_delegations_and_respects_occupied_paths(self):
        opening = {**self.base, "branch": "feat/topic", "action": "open", "deputy_id": "other",
                   "allow": ["api/**"], "goal": "API", "gate": "true"}
        merge = {**self.base, "verified_sha": "a" * 40}
        abort = {**self.base, "action": "abort"}
        takeover = {**self.base, "action": "takeover", "draft_sha": "b" * 40}
        self.assert_bbx("allow", "delegate", opening, login=self.lock)
        self.binding.active_branch.side_effect = None
        self.binding.active_branch.return_value = BranchInstanceSnapshot(
            parse_branch_ref("feat/topic"), "nested", contract=BranchContract(delegation_depth=1),
        )
        self.assert_bbx("deny", "delegate", opening, login=self.lock)
        self.assert_bbx("deny", "delegate", {**opening, "branch": "feat/other"}, login=self.lock)
        self.assert_bbx("deny", "delegate", {**self.base, "action": "escalate"}, login=self.lock)
        self.assert_bbx("allow", "merge-branch", merge, login=self.lock)
        self.assert_bbx("allow", "delegate", abort, login=self.lock)
        self.assert_bbx("deny", "delegate", takeover, login=self.lock)
        self.status = replace(self.status, delegation_state="ESCALATED")
        self.assert_bbx("allow", "delegate", takeover, login=self.lock)
        self.assert_bbx("deny", "merge-branch", merge, login=self.lock, rule="guard:host.bbx_role_denied")
        self.status = replace(self.status, delegation_state="ACTIVE", delegation_parent_ref="refs/heads/feat/other")
        self.assert_bbx("deny", "merge-branch", merge, login=self.lock, rule="guard:host.bbx_role_denied")
        self.assert_bbx("deny", "delegate", abort, login=self.lock)
        self.assertEqual(self.host("invoke_subagent", login=self.lock, args=self.launch).action, "deny")
        self.assertEqual(self.host(command="touch src/ui.py", login=self.lock).action, "deny")
        for scopes in ((("src/**",),), ()):
            self.parent = replace(self.parent, active_delegation_scopes=scopes)
            action = "deny" if scopes else "allow"
            self.assertEqual(self.host("write_file", login=self.lock, args={"path": "src/ui.py"}).action, action)
            self.assert_bbx(action, "submit", {**self.submit, "branch": "feat/topic", "allow": ["src/ui.py"]},
                            login=self.lock)

    def test_parent_submit_can_reclaim_disjoint_glob_after_shrink(self):
        ui, api = "tests/test_ui_*.py", "tests/test_api_*.py"
        self.parent = replace(self.parent, active_delegation_scopes=((ui, api),))
        self.status = replace(self.status, allowed_scope=(ui, api))
        submit = {**self.submit, "branch": "feat/topic", "allow": [api]}
        self.assert_bbx("deny", "submit", submit, login=self.lock, rule="guard:host.branch_protect")
        self.assert_bbx("allow", "delegate", {**self.base, "action": "shrink", "allow": [ui]}, login=self.deputy)
        self.parent = replace(self.parent, active_delegation_scopes=((ui,),))
        self.assert_bbx("allow", "submit", submit, login=self.lock)
        self.assert_bbx("allow", "submit", {**submit, "allow": ["tests/test_[ua]*.py"]}, login=self.lock)
        for pattern in (ui, "tests/test_*.py", "tests/test_?i_*.py", "tests/test_ui_[ua]*.py"):
            self.assert_bbx("deny", "submit", {**submit, "allow": [pattern]}, login=self.lock,
                            rule="guard:host.branch_protect")
