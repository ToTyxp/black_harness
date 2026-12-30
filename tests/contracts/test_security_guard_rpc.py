"""Exercise RPC approvals and worker sandbox boundaries through the public guard contract."""

from __future__ import annotations

import json
import shlex
from unittest.mock import patch

from boxes.security_guard import CODEX_SENSITIVE_PATHS, CREDENTIAL_ROOTS, RELEASE_RULE_FILES
from contracts.policies.guard_policy import get_guard_policy
from contracts.ports.guard_contract import RPC_PERMISSIONS_APPROVAL
from tests.contracts._security_guard_test_base import _SecurityGuardTestCase


class RpcApprovalTests(_SecurityGuardTestCase):
    def test_symlink_home_keeps_brain_readonly_and_credentials_private(self):
        for home in (self.use_symlink_home(), self.home):
            artifact = home / self.brain.relative_to(self.home) / "artifact.json"
            with self.subTest(home=home):
                self.assertTrue(self.rpc(command=f"cat {artifact}").accept)
                self.assertFalse(self.rpc(command=f"touch {artifact}", readonly=False).accept)
                self.assertEqual(self.host(command=f"cat {home}/.codex/config.toml").action, "deny")

    def test_recursive_mutations_check_deep_credentials_and_metadata(self):
        deep = self.wt / "tree/a/b"
        deep.mkdir(parents=True)
        for command in ("rm -rf tree", "mv tree moved"):
            with self.subTest(command=command):
                self.assertTrue(self.rpc(command=command, readonly=False).accept)
                for name in ("auth.json", ".NETRC", ".git", ".JJ", ".task-tmp"):
                    (deep / name).touch()
                    self.assertFalse(self.rpc(command=command, readonly=False).accept, name)
                    (deep / name).unlink()
                with patch("os.scandir", side_effect=PermissionError("unreadable")):
                    self.assertFalse(self.rpc(command=command, readonly=False).accept)

    def test_verify_command_uses_worker_static_checks(self):
        validate = self.guard.validate_verify_command
        for command in ("python3 -B -m unittest", "git status", "sh -c 'git status'", "rm -rf local-build"):
            with self.subTest(command=command):
                self.assertIsNone(validate(command, str(self.wt)))
        for command in ("", "# only a comment", "echo \0", "git push", "cat ~/.ssh/id_rsa",
                        "sh -c 'cat ~/.netrc'", "rm -rf /", f"touch {self.brain}/artifact", self.bbx("status")):
            with self.subTest(command=command):
                self.assertIsInstance(validate(command, str(self.wt)), str)

    def test_nested_shell_depth_and_verdict_precedence(self):
        max_depth = get_guard_policy().limits.nested_shell_max_depth
        merge = self.bbx("merge-main", ".", "feat/topic", "a" * 40)
        update = self.bbx("update-spec", ".", "run-1", "security", "--patch", "{}")
        reset = merge + " && git reset --hard"
        for source, action in (
            ("true", "abstain"), (merge, "force_ask"), (update, "ask"),
            (reset, "force_ask"), (reset + " && cat ~/.netrc", "deny"),
        ):
            for depth in range(1, max_depth + 1):
                source = shlex.join(["sh", "-c", source])
                with self.subTest(depth=depth, action=action):
                    self.assertEqual(self.host(command=source).action, action)

        source = "true"
        for _ in range(max_depth):
            source = shlex.join(["sh", "-c", source])
        for readonly in (False, True):
            self.assertTrue(self.rpc(command=source, readonly=readonly).accept)
        capped = shlex.join(["sh", "-c", source])
        self.assertEqual(self.host(command=capped).action, "force_ask")
        self.assertEqual(self.host(command=capped + " && cat ~/.netrc").action, "deny")
        for readonly in (False, True):
            self.assertFalse(self.rpc(command=capped, readonly=readonly).accept)

    def test_rpc_command_approval_and_readonly_paths(self):
        self.assertTrue(self.rpc(command=["sh", "-lc", "git status"]).accept)
        for command in ("rm local.txt", "echo ok > new.txt", "cat ../file", "cat ~/.codex/config.toml",
                        "git diff --output out", "git diff --out=out", "git push", "cd .. && pwd"):
            self.assertFalse(self.rpc(command=command).accept, command)
        for allowed_cmd in (
            "echo ok > new.txt",
            "rm -- local.txt",
            "sh -c 'cat local.txt | head -n 5'",
        ):
            with self.subTest(allowed_cmd=allowed_cmd):
                self.assertTrue(self.rpc(command=allowed_cmd, readonly=False).accept, allowed_cmd)
        for opaque in (
            "python3 -m pytest -q",
            "sh -c 'FOO=1 node script.js | head -n 5'",
            "FOO=1 env python3 -c 'print(1)'",
            "cat *.txt > out.txt",
            "eval 'git push'",
        ):
            with self.subTest(opaque=opaque):
                decision = self.rpc(command=opaque, readonly=False)
                self.assertFalse(decision.accept)
                self.assertEqual(decision.rule, "guard:rpc.escalation_denied")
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

    def test_rpc_rejects_retired_and_unknown_approval_methods(self):
        for method in ("execCommandApproval", "applyPatchApproval", "item/unknown/requestApproval"):
            with self.subTest(method=method):
                decision = self.rpc(method, readonly=False, command="pwd", fileChanges={"local.txt": {}})
                self.assertFalse(decision.accept)
                self.assertEqual(decision.reason, "Unsupported RPC approval method.")

    def test_readonly_exec_accepts_analysis_in_checkout_and_brain(self):
        brain = str(self.brain)
        artifact = str(self.brain / "artifact.json")
        for command in (
            f"find {brain} -name '*.json'", f"jq . {artifact}",
            f"rg --files {brain}", f"cat < {artifact}", f"cd {brain} && ls",
            "head -n 1 local.txt | sort | uniq",
            "cut -f 1 local.txt | tr 'a-z' 'A-Z'", "git status && git diff && git log && git show",
        ):
            with self.subTest(command=command):
                self.assertTrue(self.rpc(command=command).accept)
        for command in (
            f'''python3 -c "from pathlib import Path; print(Path('{artifact}').read_text())"''',
            "node script.js", "sed -n '1p' local.txt", "awk '{print $1}' local.txt | sort | uniq",
        ):
            with self.subTest(command=command):
                self.assertEqual(self.rpc(command=command).rule, "guard:rpc.escalation_denied")
        self.assertTrue(self.rpc(command=["jq", ".", artifact], commandActions=[{"path": artifact}]).accept)
        self.assertEqual(self.host("read_file", login=self.lock, args={"path": artifact}).action, "allow")
        self.assertEqual(self.host(command=f"rg --files {brain}", login=self.lock).action, "allow")

    def test_readonly_exec_rejects_mutation_and_private_paths(self):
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
        method = "item/fileChange/requestApproval"
        args = {"fileChanges": {"local.txt": {}}}
        self.assertFalse(self.rpc(method, **args).accept)
        self.assertTrue(self.rpc(method, readonly=False, **args).accept)
        self.assertFalse(self.rpc(method, readonly=False, grantRoot=str(self.home)).accept)
        change = {"local.txt": {"move_path": str(self.outside / "target")}}
        self.assertFalse(self.rpc(method, readonly=False, fileChanges=change).accept)
        method = "item/permissions/requestApproval"
        reads = {"fileSystem": {"read": ["local.txt"]}}
        self.assertTrue(self.rpc(method, permissions=reads).accept)
        writes = {"fileSystem": {"write": ["local.txt"]}}
        self.assertFalse(self.rpc(method, permissions=writes).accept)
        self.assertTrue(self.rpc(method, permissions=writes, readonly=False).accept)

    def test_rpc_brain_permissions_allow_reads_and_reject_writes(self):
        artifact = str(self.brain / "artifact.json")
        method = "item/permissions/requestApproval"
        for filesystem in (
            {"read": [str(self.brain), artifact]},
            {"entries": [{"access": "read", "path": {"type": "path", "path": artifact}}]},
        ):
            permissions = {"fileSystem": filesystem}
            self.assertTrue(self.rpc(method, permissions=permissions).accept)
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
        for params in (
            {"fileChanges": {artifact: {}}},
            {"fileChanges": {"local.txt": {"movePath": artifact}}},
            {"grantRoot": str(self.antigravity)},
        ):
            with self.subTest(params=params):
                self.assertFalse(self.rpc("item/fileChange/requestApproval", readonly=False, **params).accept)

    def test_brain_read_grants_still_respect_custom_denied_paths(self):
        config = self.home / "worker-config"
        config.mkdir()
        denied_file = self.brain / "private.json"
        (config / "approval_policy.json").write_text(json.dumps({"deny_roots": [str(denied_file)]}), encoding="utf-8")
        self.assertFalse(self.rpc(command=["jq", ".", str(denied_file)], config_dir=config).accept)
        permissions = {"fileSystem": {"read": [str(self.brain)]}}
        self.assertFalse(self.rpc("item/permissions/requestApproval", permissions=permissions, config_dir=config).accept)

    def test_session_log_patterns_and_ancestor_grants(self):
        generated = self.brain / ".system_generated"
        for pattern in (".SYSTEM_GENERATED/LOGS", ".system_*/lo?s", ".system_generated/[l]ogs"):
            result = self.rpc(command=["cat", f"{self.brain}/{pattern}/transcript.jsonl"])
            self.assertEqual((result.accept, result.rule), (False, "guard:rpc.outside_turn_sandbox"), pattern)
        for path in (generated / "logs-old", generated / "steps/logs"):
            self.assertTrue(self.rpc(command=["cat", str(path / "output.txt")]).accept)
        permissions = {"fileSystem": {"read": [str(generated)]}}
        result = self.rpc(RPC_PERMISSIONS_APPROVAL, permissions=permissions)
        self.assertEqual((result.accept, result.rule), (False, "guard:rpc.outside_turn_sandbox"))

    def test_new_session_logs_leave_seatbelt_roots_unchanged(self):
        config = self.home / "worker-config"
        before = self.guard.worker_seatbelt_denied_paths(config, home=self.home)
        (self.brain.parent / "new_cid/.system_generated/logs").mkdir(parents=True)
        self.assertEqual(self.guard.worker_seatbelt_denied_paths(config, home=self.home), before)

    def test_worker_seatbelt_roots_and_release_rules(self):
        config = self.home / "worker-config"
        roots = self.guard.worker_seatbelt_denied_paths(config, home=self.home)
        self.assertIsInstance(roots, frozenset)
        self.assertIn(str(config), roots)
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
