"""Exercise turn sandbox profiles and RPC enforcement through the guard contract."""

from __future__ import annotations

from dataclasses import replace
import json
import os
import shlex
from unittest.mock import patch

from contracts.policies.guard_policy import get_guard_policy
from contracts.ports.guard_contract import (
    RPC_COMMAND_APPROVAL, RPC_FILE_CHANGE_APPROVAL, RPC_PERMISSIONS_APPROVAL,
    RpcApprovalRequest, TurnSandboxPolicy, TurnSandboxRequest,
)
from contracts.primitives.runtime_env import resolve_pool_socket_path, toolchain_env
from tests.contracts._security_guard_test_base import _SecurityGuardTestCase
from vocab.ids import WORKTREE_ROOT_PREFIX


class TurnSandboxTests(_SecurityGuardTestCase):
    def assert_rpc_session_reads(self, role, mode):
        policy = self.guard.resolve_turn_sandbox(self.request(role, mode))
        plan = str(self.brain / "plan.md")
        self.assertTrue(self.rpc(policy=policy, command=["cat", plan]).accept)
        log = str(self.brain / ".system_generated/logs/transcript.jsonl")
        result = self.rpc(policy=policy, command=["cat", log])
        self.assertEqual((result.accept, result.rule), (False, "guard:rpc.outside_turn_sandbox"))

    def test_worker_denies_all_approvals_before_inspecting_params(self):
        policy = self.guard.resolve_turn_sandbox(self.request("worker", "readonly"))
        for method, params in (
            (RPC_COMMAND_APPROVAL, {"command": "pwd"}),
            (RPC_COMMAND_APPROVAL, {"command": ["cat", str(self.brain / "plan.md")]}),
            (RPC_COMMAND_APPROVAL, {"command": "sh -c 'git status'"}),
            (RPC_FILE_CHANGE_APPROVAL, {"changes": [{"path": "local"}]}),
            (RPC_FILE_CHANGE_APPROVAL, {}),
            (RPC_PERMISSIONS_APPROVAL, {"permissions": {"fileSystem": {"read": ["local"]}}}),
            (RPC_PERMISSIONS_APPROVAL, {"permissions": {"network": {}}}),
        ):
            with self.subTest(method=method, params=params):
                direct = RpcApprovalRequest(method, params, role="worker", cwd=policy.cwd, repo=policy.repo)
                for result in (self.guard.evaluate_rpc_approval(direct), self.rpc(method, policy=policy, **params)):
                    self.assertEqual((result.accept, result.rule), (False, "guard:rpc.worker_tools_denied"))

    def test_worker_isolates_repo_and_managed_checkouts(self):
        cwd = self.worktrees / ".worker-cwd"
        cwd.mkdir(mode=0o700)
        sibling = self.root / (WORKTREE_ROOT_PREFIX + "other")
        sibling.mkdir()
        alias = self.root / "repo-link"
        alias.symlink_to(self.repo)
        req = replace(self.request("worker", "readonly"), cwd=str(cwd), repo=str(alias))
        policy = self.guard.resolve_turn_sandbox(req)
        self.assertEqual(policy.repo, str(self.repo))
        self.assertIsNone(policy.turn_tmp)
        for root in (self.repo, self.child.parent, self.slice.parent, sibling):
            self.assertEqual(policy.filesystem[str(root)], "none")
            self.assertIn(str(root), policy.denied_roots)
        self.assertFalse(any(cwd.is_relative_to(root) for root in policy.denied_roots))
        for path in (self.repo, alias / "src", self.child, self.slice, sibling):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.guard.resolve_turn_sandbox(replace(req, cwd=str(path)))
        for binary in (alias / "codex", self.child / "codex"):
            with self.subTest(binary=binary), self.assertRaisesRegex(ValueError, "codex_bin"):
                self.guard.resolve_turn_sandbox(replace(req, codex_bin=str(binary)))

    def test_review_session_reads(self):
        self.assert_rpc_session_reads("review", "cow")

    def test_exec_session_reads(self):
        self.assert_rpc_session_reads("exec", "readonly")
        self.assert_rpc_session_reads("exec", "cow")

    def request(self, role, mode):
        return TurnSandboxRequest(
            role, mode, str(self.wt), str(self.repo), profile_name="bbx_turn_test",
            turn_tmp=str(self.turn_tmp) if mode != "readonly" else None,
        )

    def test_signed_profiles_and_json_round_trip(self):
        (self.wt / ".jj").mkdir()
        for role, mode, git, jj, git_write in (
            ("exec", "readonly", "read", "read", False),
            ("worker", "readonly", "none", "none", False),
            ("review", "cow", "read", "none", False),
            ("exec", "cow", "write", "read", True),
        ):
            with self.subTest(role=role, mode=mode):
                policy = self.guard.resolve_turn_sandbox(self.request(role, mode))
                self.assertEqual(policy, TurnSandboxPolicy.from_dict(json.loads(json.dumps(policy.to_dict()))))
                self.assertEqual(policy.policy_id, f"guard:rpc_roles.{role}.{mode}")
                self.assertEqual(policy.profile_name, "bbx_turn_test")
                self.assertFalse(policy.network_access)
                self.assertFalse(policy.allow_jj)
                self.assertEqual((policy.git_dir_access, policy.allow_git_write), (git, git_write))
                fs = {":root": "read", **dict.fromkeys(policy.denied_roots, "none")}
                env = {"GIT_OPTIONAL_LOCKS": "0"}
                if mode != "readonly":
                    self.assertEqual(policy.writable_roots, (str(self.wt), str(self.turn_tmp)))
                    env["TMPDIR"] = str(self.turn_tmp)
                    env.update(toolchain_env(self.turn_tmp))
                    fs.update({str(self.wt): "write", str(self.turn_tmp): "write",
                               str(self.wt / ".git"): git, str(self.wt / ".jj"): jj})
                else:
                    self.assertFalse(policy.writable_roots)
                if role == "worker":
                    self.assertIn(str(self.repo), policy.denied_roots)
                    self.assertIn(str(self.worktrees), policy.denied_roots)
                    fs.update({str(self.wt / ".git"): git, str(self.wt / ".jj"): jj})
                self.assertEqual(policy.filesystem, fs)
                self.assertEqual(policy.env_set, env)

    def test_invalid_role_and_overlapping_private_roots_fail_closed(self):
        req = self.request("review", "cow")
        for bad in (replace(req, role="worker"), replace(req, turn_tmp=None),
                    replace(self.request("worker", "readonly"), turn_tmp=str(self.turn_tmp))):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.guard.resolve_turn_sandbox(bad)
        config = self.root / "runtime"
        config.mkdir()
        private = self.root / "private"
        (config / "approval_policy.json").write_text(json.dumps({"deny_roots": [str(private / "data")]}))
        alias = self.root / "alias"
        alias.symlink_to(self.wt, target_is_directory=True)
        for tmp in (
            "/tmp/turn", "/private/tmp/turn", config / "turn", self.wt / "scratch", self.root, alias / "tmp",
            self.repo / "tmp", self.home / ".ssh/tmp", self.home / ".gemini-codex-runs/tmp",
            private, private / "data/tmp",
        ):
            with self.subTest(tmp=tmp), self.assertRaises(ValueError):
                self.guard.resolve_turn_sandbox(replace(req, config_dir=str(config), turn_tmp=str(tmp)))

    def test_private_scratch_cannot_overlap_host_overrides(self):
        req = self.request("review", "cow")
        for key in ("BBX_PLUGINS_DIR", "BBX_RELEASES_DIR", "BBX_CONFIG_DIR", "BBX_LOG_DIR", "BBX_SMOKE_TMPDIR"):
            with self.subTest(key=key), patch.dict(os.environ, {key: str(self.turn_tmp.parent)}):
                with self.assertRaisesRegex(ValueError, "turn_tmp overlaps"):
                    self.guard.resolve_turn_sandbox(req)
        for key in ("CODEX_BIN", "BBX_RUNTIME_BIN"):
            with self.subTest(key=key), patch.dict(os.environ, {key: str(self.turn_tmp / "bin/tool")}):
                with self.assertRaisesRegex(ValueError, "turn_tmp overlaps"):
                    self.guard.resolve_turn_sandbox(req)

    def test_external_pool_socket_directory_is_denied_at_pool_and_turn_scope(self):
        config = self.root / ("c" * 110)
        directory = resolve_pool_socket_path(config).parent
        self.assertNotEqual(directory, config)
        self.assertIn(str(directory), self.guard.worker_seatbelt_denied_paths(config))
        req = replace(self.request("exec", "readonly"), config_dir=str(config))
        policy = self.guard.resolve_turn_sandbox(req)
        self.assertEqual(policy.filesystem[str(directory.resolve())], "none")
        with self.assertRaisesRegex(ValueError, "pool socket directory"):
            self.guard.resolve_turn_sandbox(replace(req, codex_bin=str(directory / "codex")))

    def test_pool_denials_include_only_checkout_independent_local_roots(self):
        config = self.root / "runtime"
        config.mkdir()
        baseline = self.guard.worker_seatbelt_denied_paths(config)
        alias = self.home / "alias"
        target = self.root / "private"
        alias.symlink_to(target)
        absolute = self.root / "host-private"
        (config / "approval_policy.json").write_text(json.dumps({
            "deny_roots": [str(absolute), "~/alias", "local"],
        }))
        shared = self.guard.worker_seatbelt_denied_paths(config)
        self.assertEqual(shared, baseline | {str(absolute), str(alias), str(target)})
        req = replace(self.request("exec", "readonly"), config_dir=str(config))
        policy = self.guard.resolve_turn_sandbox(req)
        self.assertEqual(set(policy.denied_roots), shared | {str(self.wt / "local")})

    def test_explicit_codex_home_protects_alias_and_target(self):
        source = self.root / "source"
        source.mkdir()
        alias = self.root / "alias"
        alias.symlink_to(source)
        req = replace(self.request("exec", "cow"), codex_home=str(alias))
        policy = self.guard.resolve_turn_sandbox(req)
        for name in get_guard_policy().paths.codex_home_sensitive_entries:
            self.assertIn(str(alias / name), policy.denied_roots)
            self.assertIn(str(source / name), policy.denied_roots)

    def test_local_and_custom_home_denials_are_frozen_for_both_layers(self):
        config = self.root / "runtime"
        config.mkdir()
        source = self.wt / "custom-home"
        binary = self.root / "bin/codex"
        binary.parent.mkdir()
        binary.symlink_to(source / "packages/codex")
        private = self.wt / "private"
        settings = config / "approval_policy.json"
        req = replace(self.request("exec", "cow"), config_dir=str(config),
                      codex_home=str(source), codex_bin=str(self.entry))
        before = self.guard.resolve_turn_sandbox(req)

        def check_private_access(profile, allowed):
            rule = profile.policy_id if allowed else "guard:rpc.outside_turn_sandbox"
            for access in ("read", "write"):
                with self.subTest(access=access, allowed=allowed):
                    entry = {"path": {"type": "path", "path": str(private)}, "access": access}
                    decision = self.rpc(RPC_PERMISSIONS_APPROVAL, policy=profile,
                                        permissions={"fileSystem": {"entries": [entry]}})
                    self.assertEqual((decision.accept, decision.rule), (allowed, rule))

        check_private_access(before, True)
        settings.write_text(json.dumps({"deny_roots": [
            str(source), str(binary.parent), str(config / "codex-home"), str(private),
        ]}))
        with self.assertRaisesRegex(ValueError, "codex_bin"):
            self.guard.resolve_turn_sandbox(replace(req, codex_bin=str(binary)))
        policy = self.guard.resolve_turn_sandbox(req)
        self.assertNotIn(str(private), before.filesystem)
        check_private_access(before, True)
        check_private_access(policy, False)
        for root in (source, binary.parent, config / "codex-home"):
            self.assertIn(str(root), policy.denied_roots)
        for root in (private, config, *(source / p for p in get_guard_policy().paths.codex_home_sensitive_entries)):
            self.assertIn(str(root), policy.denied_roots)
            self.assertEqual(policy.filesystem[str(root)], "none")
        self.assertIn(str(private), self.guard.worker_seatbelt_denied_paths(config))
        settings.write_text('{"deny_roots": []}')
        for path in ("private/file", "custom-home/config.toml"):
            decision = self.rpc(policy=policy, command=f"cat {path}")
            self.assertEqual(decision.rule, "guard:rpc.outside_turn_sandbox")
        self.assertTrue(self.rpc(policy=self.guard.resolve_turn_sandbox(req), command="cat private/file").accept)
        settings.write_text('{"deny_roots": [null]}')
        self.assertEqual(self.rpc(config_dir=config, command="pwd").rule, "guard:rpc.invalid_request")

    def test_codex_binary_cannot_unprotect_the_runtime_config(self):
        config = self.root / "runtime"
        binary = config / "bin/codex"
        binary.parent.mkdir(parents=True)
        binary.touch()
        alias = self.root / "codex"
        alias.symlink_to(binary)
        link = config / "link"
        link.symlink_to(self.entry)
        config_alias = self.root / "config-link"
        config_alias.symlink_to(config)
        req = replace(self.request("exec", "cow"), config_dir=str(config))
        for path in (binary, alias, link, config_alias / "link"):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "config_dir"):
                self.guard.resolve_turn_sandbox(replace(req, codex_bin=str(path)))
        policy = self.guard.resolve_turn_sandbox(replace(req, codex_bin=str(self.entry)))
        self.assertEqual(policy.filesystem[str(config)], "none")

    def test_codex_binary_cannot_override_a_sensitive_root(self):
        target = self.home / ".ssh/codex"
        target.parent.mkdir()
        target.touch()
        alias = self.root / "bin"
        alias.symlink_to(target.parent)
        for binary in (target, alias / "codex"):
            with self.subTest(binary=binary), self.assertRaisesRegex(ValueError, "codex_bin"):
                self.guard.worker_seatbelt_denied_paths(codex_bin=str(binary))

    def test_local_git_denial_restricts_the_signed_profile_and_implicit_operations(self):
        config = self.root / "runtime"
        config.mkdir()
        settings = config / "approval_policy.json"
        admin = self.wt / ".git"
        admin.mkdir()
        (self.wt / "sub").mkdir()
        (self.wt / "alias").symlink_to(admin)
        req = replace(self.request("exec", "cow"), config_dir=str(config))
        settings.write_text('{"deny_roots": [".git"]}')
        with self.assertRaisesRegex(ValueError, "denied Git"):
            self.guard.resolve_turn_sandbox(replace(req, codex_bin=str(admin / "codex")))
        for root in (".git", ".GIT", str(admin), "alias"):
            with self.subTest(root=root):
                settings.write_text(json.dumps({"deny_roots": [root]}))
                policy = self.guard.resolve_turn_sandbox(req)
                self.assertEqual(policy.filesystem[str(admin)], "none")
                self.assertEqual((policy.git_dir_access, policy.allow_git_write), ("none", False))
                decision = self.rpc(readonly=False, config_dir=config, command="git reset --hard")
                self.assertEqual(decision.rule, "guard:rpc.git_write_denied")
                settings.write_text('{"deny_roots": []}')
                for cmd in ("git reset --hard", "git -C sub status", "sh -c 'git commit -m x'", "touch .git/index"):
                    self.assertFalse(self.rpc(policy=policy, command=cmd).accept, cmd)
                self.assertTrue(self.rpc(policy=policy, command="touch local").accept)
                self.assertTrue(self.rpc(readonly=False, config_dir=config, command="git reset --hard").accept)

    def test_rpc_checks_frozen_git_fields_and_actual_admin_paths(self):
        policy = self.guard.resolve_turn_sandbox(self.request("exec", "cow"))
        cmd = "git reset --hard"
        invalid = replace(policy, git_dir_access="read")
        self.assertEqual(self.rpc(policy=invalid, command=cmd).rule, "guard:rpc.invalid_request")
        admin = self.wt / ".git"
        for denied in (admin, admin / "index"):
            restricted = replace(policy, denied_roots=(*policy.denied_roots, str(denied)))
            self.assertEqual(self.rpc(policy=restricted, command=cmd).rule, "guard:rpc.outside_turn_sandbox")
        admin.symlink_to(self.outside)
        self.assertFalse(self.rpc(policy=policy, command=cmd).accept)
        admin.unlink()
        admin.write_text(f"gitdir: {self.outside}\n")
        self.assertFalse(self.rpc(policy=policy, command=cmd).accept)
        admin.unlink()
        admin.mkdir()
        (admin / "commondir").write_text(f"{self.outside}\n")
        self.assertFalse(self.rpc(policy=policy, command=cmd).accept)

    def test_rpc_checks_implicit_git_paths_after_directory_changes(self):
        config = self.root / "runtime"
        config.mkdir()
        (self.wt / "sub/deep").mkdir(parents=True)
        (config / "approval_policy.json").write_text(json.dumps({
            "deny_roots": ["sub/.git"],
        }))
        policy = self.guard.resolve_turn_sandbox(replace(self.request("exec", "cow"), config_dir=str(config)))
        self.assertTrue(self.rpc(policy=policy, command="git reset --hard").accept)
        for cmd in ("git -C sub reset --hard", "cd sub/deep && git status", "sh -c 'git -C sub log'"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.rpc(policy=policy, command=cmd).rule, "guard:rpc.outside_turn_sandbox")

    def test_rpc_git_and_jj_depend_on_role_even_in_nested_shells(self):
        local_writes = (
            "git reset --soft HEAD~1", "git restore local.txt", "git checkout -- local.txt",
            "git commit --amend", "git read-tree HEAD",
        )
        for cmd in local_writes:
            with self.subTest(command=cmd):
                self.assertTrue(self.rpc(command=cmd, readonly=False).accept)
                self.assertFalse(self.rpc(command=cmd, readonly=True).accept)
                self.assertEqual(self.host(command=cmd, login="").action, "deny")
        for readonly in (False, True):
            self.assertFalse(self.rpc(command="git push", readonly=readonly).accept)
        for role, mode in (("review", "cow"), ("exec", "cow"), ("exec", "readonly")):
            policy = self.guard.resolve_turn_sandbox(self.request(role, mode))
            with self.subTest(policy=policy.policy_id):
                self.assertTrue(self.rpc(policy=policy, command="git status && git diff && git log").accept)
                for cmd in (*local_writes, "git add file", "git commit -m test", "git bisect start",
                            "git switch topic", "git merge main", "git reset --hard", "git update-ref HEAD x"):
                    result = self.rpc(policy=policy, command=shlex.join(["sh", "-c", cmd]))
                    self.assertEqual(result.accept, policy.allow_git_write, cmd)
                    if not result.accept:
                        self.assertEqual(result.rule, "guard:rpc.git_write_denied")
                for cmd in ("git push", "git diff --ext-diff", "git -c x=y status", "git diff --out=file"):
                    self.assertEqual(self.rpc(policy=policy, command=cmd).rule, "guard:rpc.git_write_denied")
                self.assertEqual(self.rpc(policy=policy, command="sh -c 'jj status'").rule, "guard:rpc.jj_denied")

    def test_rpc_network_escalation_and_malformed_inputs(self):
        for method, params in (
            (RPC_COMMAND_APPROVAL, {"networkApprovalContext": {}}),
            (RPC_COMMAND_APPROVAL, {"additionalPermissions": {"network": {"enabled": True}}}),
            (RPC_PERMISSIONS_APPROVAL, {"permissions": {"network": {"enabled": True}}}),
        ):
            decision = self.rpc(method, readonly=False, command="pwd", **params)
            self.assertFalse(decision.accept)
            self.assertEqual(decision.rule, "guard:rpc.network_denied")
        self.assertEqual(self.rpc(command="pwd", sandboxPermissions="require_escalated").rule,
                         "guard:rpc.escalation_denied")
        for params in ({"command": []}, {"command": "pwd", "permissions": []}, {"command": "pwd", "cwd": 1}):
            self.assertEqual(self.rpc(**params).rule, "guard:rpc.invalid_request")

    def test_rpc_ancestor_grants_and_checkout_aliases(self):
        policy = self.guard.resolve_turn_sandbox(self.request("exec", "cow"))
        denied = str(self.wt / "src/private")
        policy = replace(policy, denied_roots=(*policy.denied_roots, denied))
        alias = self.root / "alias"
        alias.symlink_to(self.wt)
        (self.wt / "broken").symlink_to("absent")
        (self.wt / "return").symlink_to("../" + self.wt.name)
        for path, expected in (
            (alias / "src", False), (alias / "src/public", True), (alias / "broken/new", False),
            (alias / "return/file", False), (alias / ".system_generated", False),
        ):
            with self.subTest(path=path):
                direct = self.rpc(RPC_PERMISSIONS_APPROVAL, policy=policy,
                                  permissions={"fileSystem": {"write": [str(path)]}})
                root = self.rpc(RPC_FILE_CHANGE_APPROVAL, policy=policy, grantRoot=str(path),
                                changes=[{"path": "local"}])
                self.assertEqual((root.accept, root.rule), (direct.accept, direct.rule))
                self.assertEqual(root.accept, expected, root)
        self.assertTrue(self.rpc(policy=policy, cwd=str(alias), command="git status").accept)

    def test_all_rpc_write_channels_use_turn_roots_and_real_targets(self):
        (self.wt / "alias").symlink_to(self.outside, target_is_directory=True)
        for role, mode in (("review", "cow"), ("exec", "cow")):
            policy = self.guard.resolve_turn_sandbox(self.request(role, mode))
            with self.subTest(policy=policy.policy_id):
                self.assertTrue(self.rpc(policy=policy, command='echo ok > "$TMPDIR/result"').accept)
                self.assertTrue(self.rpc(policy=policy, command="""sh -c 'touch "$TMPDIR/file"'""").accept)
                self.assertEqual(self.rpc(policy=policy, command="touch .git/index").accept, policy.allow_git_write)
                for target in (".git/index", str(self.turn_tmp / "file")):
                    decision = self.rpc(
                        RPC_PERMISSIONS_APPROVAL, policy=policy,
                        permissions={"fileSystem": {"entries": [{"path": {"path": target}, "access": "write"}]}},
                    )
                    self.assertEqual(decision.accept, policy.allow_git_write or target != ".git/index")
                local = {"changes": [{"path": "local", "kind": {"move_path": str(self.turn_tmp / "out")}}]}
                grant = self.rpc(RPC_FILE_CHANGE_APPROVAL, policy=policy, grantRoot=str(self.wt), **local)
                self.assertEqual(grant.accept, policy.allow_git_write)
                self.assertTrue(self.rpc(RPC_FILE_CHANGE_APPROVAL, policy=policy, grantRoot=str(self.turn_tmp), **local).accept)
                decision = self.rpc(RPC_FILE_CHANGE_APPROVAL, policy=policy, grantRoot=str(self.wt))
                self.assertEqual(decision.rule, "guard:rpc.pathless_file_change")
                for path in ("/private/tmp/data", "../other", "alias/file", ".jj/store", str(self.repo / ".git")):
                    for method, params in (
                        (RPC_COMMAND_APPROVAL, {"command": f"echo ok > {path}"}),
                        (RPC_COMMAND_APPROVAL, {"command": f"touch {path}"}),
                        (RPC_COMMAND_APPROVAL, {"command": "pwd", "additionalPermissions": {
                            "fileSystem": {"write": [path]},
                        }}),
                        (RPC_PERMISSIONS_APPROVAL, {"permissions": {"fileSystem": {"write": [path]}}}),
                        (RPC_FILE_CHANGE_APPROVAL, {"grantRoot": path, **local}),
                        (RPC_FILE_CHANGE_APPROVAL, {"changes": [{"path": "file", "kind": {"move_path": path}}]}),
                    ):
                        result = self.rpc(method, policy=policy, **params)
                        self.assertFalse(result.accept, params)
                        self.assertEqual(result.rule, "guard:rpc.outside_turn_sandbox", params)
