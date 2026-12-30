"""Release snapshot validation, rollback, and headless operation."""

from __future__ import annotations

from contextlib import chdir, ExitStack
import json
import os
from pathlib import Path
import subprocess
from unittest.mock import patch

from assembly._defaults import STABLE_RELEASES
from assembly.build_release import build_release_snapshot, validate_release_snapshot
from contracts.cli.cli_contract import MCP_HOST_TIMEOUT_SEC
from tests.assembly import _assembly_test_base
from tests.assembly._assembly_test_base import REPO_ROOT, review_for_merge
from tests.assembly.fixtures import mcp_session
from vocab import BbxError


class AssemblyReleaseTests(_assembly_test_base.AssemblyTestBase):
    def test_codex_manager_survives_readonly_export_and_detects_incomplete_release(self):
        self._use_local_snapshot()
        repo = self.tmp / "scoped"
        self.init_repo(repo)
        binary = self.snap_a / "bbx-runtime/bin/bbx-codex-mode"
        env = self._env({"BBX_RELEASES_DIR": str(self.releases_dir)})
        for action, expected in (("enable", True), ("status", True), ("disable", False)):
            result = subprocess.run([binary, action, repo], env=env, cwd=repo, text=True,
                                    capture_output=True, check=True, timeout=15)
            self.assertEqual(json.loads(result.stdout)["enabled"], expected)
        prompt = self.snap_a / "bbx-conductor/prompts/CODEX.md"
        prompt.parent.chmod(0o755)
        prompt.unlink()
        prompt.parent.chmod(0o555)
        with self.assertRaisesRegex(ValueError, "Missing release file: bbx-conductor/prompts/CODEX.md"):
            validate_release_snapshot(self.snap_a)

    def _run_publisher(self, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                "bash", str(REPO_ROOT / "scripts/publish-release.sh"),
                "--releases-dir", str(self.releases_dir),
                "--plugins-dir", str(self.plugins_dir),
                *args,
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_release_build_rejects_retired_posthoc_sources(self) -> None:
        releases = self.tmp / "rejected-releases"
        source = self.tmp / "legacy-source"
        for relative in (
            "boxes/posthoc_steward", "boxes/arch_atlas", "contracts/atlas_contract.py", "assembly/steward_cli.py",
        ):
            with self.subTest(relative=relative):
                retired = source / relative
                retired.parent.mkdir(parents=True, exist_ok=True)
                retired.symlink_to("missing")
                with self.assertRaises(BbxError) as raised:
                    build_release_snapshot(source, releases, "b" * 40)
                self.assertEqual((raised.exception.phase, raised.exception.code), ("release", "LEGACY_POSTHOC_SOURCE"))
                self.assertIn(relative, raised.exception.message)
                retired.unlink()

        sha = self.init_repo(source, {"assembly/bbx_cli.py": "", "contracts/atlas_contract.py": ""})
        with self.assertRaises(BbxError) as raised:
            build_release_snapshot(source, releases, sha, from_git=True)
        self.assertEqual(raised.exception.code, "LEGACY_POSTHOC_SOURCE")
        self.assertIn("contracts/atlas_contract.py", raised.exception.message)
        self.assertFalse((releases / sha).exists())

    def test_release_validation_rejects_retired_contract_in_snapshot(self) -> None:
        self._use_local_snapshot()
        relative = "bbx-runtime/contracts/atlas_contract.py"
        retired = self.snap_a / relative
        retired.parent.chmod(0o755)
        retired.touch()
        retired.chmod(0o444)
        retired.parent.chmod(0o555)
        with self.assertRaises(ValueError) as raised:
            validate_release_snapshot(self.snap_a)
        self.assertIn(relative, str(raised.exception))

    def test_release_and_rollback_reject_extra_bundle(self):
        self._use_local_snapshot()
        self.snap_a.chmod(0o755)
        (self.snap_a / "bbx-observer").mkdir(mode=0o555)
        self.snap_a.chmod(0o555)
        for rollback in (False, True):
            with self.subTest(rollback=rollback), self.assertRaisesRegex(
                ValueError, "Unexpected release entry: bbx-observer"
            ):
                validate_release_snapshot(self.snap_a, rollback=rollback)

    def test_rollback_rejects_unlisted_installed_snapshot_before_drain(self):
        self._use_local_snapshot()
        target = self._copy_shared_snapshot("b" * 40)
        current = self.releases_dir / "current"
        before = current.lstat()
        rejected = self._run_publisher("--rollback", target.name)
        self.assertEqual(rejected.returncode, 1, rejected.stderr)
        self.assertIn("STABLE_RELEASES", rejected.stderr)
        self.assertTrue(os.path.samestat(before, current.lstat()))
        self.assertEqual(list(self.cfg_dir.iterdir()), [])

    def test_source_release_requires_every_plugin_asset_on_validation_and_reuse(self):
        self._use_local_snapshot()
        source = REPO_ROOT / "boxes/conductor"
        assets = {p.relative_to(source) for p in source.rglob("*")
                  if p.is_file() and not p.name.startswith("._")
                  and p.name not in {".DS_Store", ".gitkeep"} and "__pycache__" not in p.parts}
        self.assertIn(Path("agents/bbx-scout.md"), assets)
        self.assertIn(Path("plugin.json"), assets)
        required = [Path("bbx-conductor") / name for name in sorted(assets)]
        required.extend(Path("bbx-runtime") / name for name in ("plugin.json", "hooks.json", "mcp_config.json"))
        before = self.snap_a.stat()
        for relative in required:
            with self.subTest(relative=relative):
                entry = self.snap_a / relative
                saved = self.tmp / "saved-asset"
                entry.parent.chmod(0o755)
                entry.rename(saved)
                entry.parent.chmod(0o555)
                try:
                    for rollback in (False, True):
                        with self.assertRaises(ValueError) as error:
                            validate_release_snapshot(self.snap_a, rollback=rollback)
                        self.assertIn(entry.name, str(error.exception))
                    with self.assertRaises(ValueError) as error:
                        build_release_snapshot(REPO_ROOT, self.releases_dir, self.sha_a)
                    self.assertIn(entry.name, str(error.exception))
                    self.assertTrue(os.path.samestat(before, self.snap_a.stat()))
                    self.assertFalse(os.path.lexists(entry))
                    self.assertFalse(entry.parent.stat().st_mode & 0o222)
                finally:
                    entry.parent.chmod(0o755)
                    saved.rename(entry)
                    entry.parent.chmod(0o555)
        validate_release_snapshot(self.snap_a)

    def test_plugin_metadata_requires_nonempty_strict_objects_without_repair(self):
        self._use_local_snapshot()
        for relative in ("bbx-runtime/plugin.json", "bbx-runtime/hooks.json", "bbx-conductor/plugin.json"):
            path = self.snap_a / relative
            original = path.read_bytes()
            before = path.stat()
            for contents in (b'{}', b'[1]', b'null', b'{"name":', b'{"x":1,"x":2}', b'{"x":NaN}', b'\xff'):
                with self.subTest(relative=relative, contents=contents):
                    path.chmod(0o644)
                    path.write_bytes(contents)
                    path.chmod(0o444)
                    with self.assertRaisesRegex(ValueError, relative):
                        validate_release_snapshot(self.snap_a, rollback=True)
                    with self.assertRaisesRegex(ValueError, relative):
                        build_release_snapshot(REPO_ROOT, self.releases_dir, self.sha_a)
                    self.assertTrue(os.path.samestat(before, path.stat()))
                    self.assertEqual(path.read_bytes(), contents)
                    self.assertFalse(path.stat().st_mode & 0o222)
            path.chmod(0o644)
            path.write_bytes(original)
            path.chmod(0o444)
        validate_release_snapshot(self.snap_a)

    def test_source_release_rejects_invalid_mcp_config_without_repair(self):
        self._use_local_snapshot()
        path = self.snap_a / "bbx-runtime/mcp_config.json"
        original = path.read_bytes()
        server = json.loads(original)["mcpServers"]["bbx"]
        self.assertEqual(server, {"command": "python3", "args": ["-B", "-u", "${PLUGIN_ROOT}/bin/bbx-mcp"],
                                  "timeoutSeconds": MCP_HOST_TIMEOUT_SEC})
        cases = [b"{}", b'{"mcpServers":', b"null", b'{"mcpServers":{},"mcpServers":{}}']
        for change in ({"command": "python"}, {"args": server["args"][1:]}, {"cwd": "${PLUGIN_ROOT}"},
                       {"timeoutSeconds": MCP_HOST_TIMEOUT_SEC + 1}, {"timeoutSeconds": float(MCP_HOST_TIMEOUT_SEC)}):
            cases.append(json.dumps({"mcpServers": {"bbx": {**server, **change}}}).encode())
        before = path.stat()
        for contents in cases:
            with self.subTest(contents=contents):
                path.chmod(0o644)
                path.write_bytes(contents)
                path.chmod(0o444)
                with self.assertRaisesRegex(ValueError, "mcp_config.json"):
                    validate_release_snapshot(self.snap_a)
                with self.assertRaisesRegex(ValueError, "mcp_config.json"):
                    build_release_snapshot(REPO_ROOT, self.releases_dir, self.sha_a)
                self.assertTrue(os.path.samestat(before, path.stat()))
                self.assertEqual(path.read_bytes(), contents)
                self.assertFalse(path.stat().st_mode & 0o222)

    def test_release_and_rollback_require_runtime_files(self):
        self._use_local_snapshot()
        runtime = self.snap_a / "bbx-runtime"
        for relative in (
            "boxes/agy_relay/__init__.py", "bin/bbx-codex-mode", "assembly/_defaults.py",
            "contracts/policies/guard_policy.py", "contracts/policies/review_policy.py",
            "contracts/ports/runner_contract.py", "contracts/cli/cli_contract.py", "contracts/cli/_cli_mcp.py",
            "contracts/primitives/__init__.py", "contracts/primitives/atomic_io.py",
            "contracts/primitives/json_strict.py", "contracts/primitives/schema.py",
            "vocab/protocol.py", "contracts/primitives/runtime_env.py",
            "contracts/cli/receipt_contract.py", "boxes/__init__.py", "vocab/__init__.py",
            "boxes/worktree_occ/hooks/pre-commit", "boxes/worktree_occ/hooks/commit-msg",
        ):
            entry = runtime / relative
            entry.parent.chmod(0o755)
            saved = self.tmp / entry.name
            entry.rename(saved)
            entry.parent.chmod(0o555)
            for rollback in (False, True):
                with self.subTest(relative=relative, rollback=rollback):
                    with self.assertRaisesRegex(ValueError, relative):
                        validate_release_snapshot(self.snap_a, rollback=rollback)
            entry.parent.chmod(0o755)
            saved.rename(entry)
            entry.parent.chmod(0o555)

    def test_resident_mcp_survives_startup_snapshot_collection(self):
        self._use_local_snapshot()
        target = self._copy_shared_snapshot(STABLE_RELEASES[0])
        runtime = self.plugins_dir / "bbx-runtime"
        with ExitStack() as stack:
            with chdir(runtime):
                session = stack.enter_context(mcp_session(runtime / "bin/bbx-mcp", os.environ.copy()))
            session.send("ping", request_id=1)
            self.assertEqual(session.receive()["result"], {})

            current = self.releases_dir / "current"
            current.unlink()
            current.symlink_to(target)
            result = self._run_publisher("--rollback", target.name, "--config-dir", str(self.cfg_dir),
                                         env=os.environ.copy())
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(self.snap_a.exists())

            session.call("bbx_unknown", 2)
            rejected = session.receive()["result"]
            self.assertTrue(rejected["isError"])
            self.assertIn("Unknown BBX tool", rejected["content"][0]["text"])
            session.proc.stdin.write("INVALID\n")
            session.proc.stdin.flush()
            self.assertEqual(session.receive()["error"]["code"], -32700)
            session.call("bbx_status", 3, stats=True)
            response = session.receive()["result"]
            stats = json.loads(response["content"][0]["text"])["ledger_stats"]
            self.assertEqual([row["action"] for row in stats["recent_anomalies"][:2]],
                             ["cli_rejected", "cli_rejected"])

    def test_release_and_rollback_reject_python_in_conductor(self) -> None:
        self._use_local_snapshot()
        script = self.snap_a / "bbx-conductor/prompts/unexpected.py"
        script.parent.chmod(0o755)
        script.touch(mode=0o444)
        script.parent.chmod(0o555)
        for rollback in (False, True):
            with self.subTest(rollback=rollback):
                with self.assertRaisesRegex(ValueError, "bbx-conductor snapshot must contain zero Python files"):
                    validate_release_snapshot(self.snap_a, rollback=rollback)

    def test_release_keeps_executable_occ_hooks(self) -> None:
        runtime = self.snap_a / "bbx-runtime"
        for hooks in (runtime / "hooks", runtime / "boxes/worktree_occ/hooks"):
            for name in ("pre-commit", "commit-msg"):
                hook = hooks / name
                self.assertTrue(hook.is_file() and os.access(hook, os.X_OK), hook)

    def test_rollback_without_primitives_fails_before_drain_and_switch(self):
        self._use_local_snapshot()
        target = self._copy_shared_snapshot(STABLE_RELEASES[0])
        contracts = target / "bbx-runtime/contracts"
        contracts.chmod(0o755)
        (contracts / "primitives").chmod(0o755)
        (contracts / "primitives").rename(self.tmp / "primitives")
        contracts.chmod(0o555)
        current = self.releases_dir / "current"
        before = current.lstat()

        rollback = self._run_publisher(
            "--rollback", target.name, "--config-dir", str(self.cfg_dir),
            env={**os.environ, "HOME": str(self.home)},
        )
        self.assertEqual(rollback.returncode, 1, rollback.stderr)
        self.assertIn("Release preparation failed: Missing release file: bbx-runtime/contracts/primitives/",
                      rollback.stderr)
        self.assertEqual(list(self.cfg_dir.iterdir()), [])
        self.assertTrue(os.path.samestat(before, current.lstat()))
        self.assertEqual(os.readlink(current), str(self.snap_a))

    def test_publish_rejects_rollback_to_steward_snapshot(self) -> None:
        self._use_local_snapshot()
        target = self._copy_shared_snapshot(STABLE_RELEASES[0])
        target.chmod(0o755)
        (target / "bbx-steward").mkdir(mode=0o555)
        target.chmod(0o555)

        rollback = self._run_publisher("--rollback", target.name)
        self.assertEqual(rollback.returncode, 1, rollback.stderr)
        self.assertIn("Release preparation failed: Retired post-hoc release entry: bbx-steward", rollback.stderr)
        self.assertEqual(os.readlink(self.releases_dir / "current"), str(self.snap_a))

    def test_publish_rejects_rollback_to_snapshot_before_mcp(self) -> None:
        self._use_local_snapshot()
        early = self._copy_shared_snapshot(STABLE_RELEASES[0])
        runtime = early / "bbx-runtime"
        runtime.chmod(0o755)
        (runtime / "mcp_config.json").unlink()
        runtime.chmod(0o555)

        current = self.releases_dir / "current"
        rollback_args = ("--rollback", early.name)
        partial = self._run_publisher(*rollback_args)
        self.assertEqual(partial.returncode, 1, partial.stderr)
        self.assertIn("Release preparation failed: Missing release file: bbx-runtime/mcp_config.json", partial.stderr)
        self.assertEqual(os.readlink(current), str(self.snap_a))

        for entry in (runtime / "bin/bbx-mcp", runtime / "assembly/bbx_mcp.py"):
            entry.parent.chmod(0o755)
            entry.unlink()
            entry.parent.chmod(0o555)
        pre_mcp = self._run_publisher(*rollback_args)
        self.assertEqual(pre_mcp.returncode, 1, pre_mcp.stderr)
        self.assertIn("Release preparation failed: Missing release file: bbx-runtime/mcp_config.json", pre_mcp.stderr)
        self.assertEqual(os.readlink(current), str(self.snap_a))

    def test_release_requires_policy_in_pinned_source(self):
        releases = self.tmp / "pinned"
        policies = ("model-policy.json", "review-policy.json", "guard-policy.json")
        for missing in policies:
            with self.subTest(missing=missing):
                source = self.tmp / f"source-{missing}"
                files = {name: (REPO_ROOT / name).read_text(encoding="utf-8") for name in policies if name != missing}
                sha = self.init_repo(source, {"assembly/bbx_cli.py": "", **files})
                (source / missing).write_bytes((REPO_ROOT / missing).read_bytes())
                with self.assertRaises(BbxError) as raised:
                    build_release_snapshot(source, releases, sha, from_git=True)
                self.assertEqual(raised.exception.code, "MISSING_SOURCE_FILE")
                self.assertIn(missing, raised.exception.message)
                self.assertFalse((releases / sha).exists())

    def test_conductor_rules_follow_snapshot_guard_policy(self) -> None:
        self._use_local_snapshot()
        policy = self.snap_a / "bbx-runtime/guard-policy.json"
        data = json.loads(policy.read_text(encoding="utf-8"))
        names = data["host_confirmation"]["release_rule_files"]
        original = names[0]
        names[0] = "CUSTOM.md"
        policy.chmod(0o644)
        policy.write_text(json.dumps(data), encoding="utf-8")
        policy.chmod(0o444)
        with self.assertRaisesRegex(ValueError, "CUSTOM.md"):
            validate_release_snapshot(self.snap_a, rollback=True)
        rules = self.snap_a / "bbx-conductor/rules"
        rules.chmod(0o755)
        (rules / original).rename(rules / names[0])
        rules.chmod(0o555)
        validate_release_snapshot(self.snap_a)
        validate_release_snapshot(self.snap_a, rollback=True)

    def test_guard_rollback_rejects_missing_policy(self) -> None:
        self._use_local_snapshot()
        runtime = self.snap_a / "bbx-runtime"
        runtime.chmod(0o755)
        policy = runtime / "guard-policy.json"
        saved = self.tmp / policy.name
        policy.rename(saved)
        runtime.chmod(0o555)
        contract = runtime / "contracts/ports/guard_contract.py"
        for source in ("", "GUARD_POLICY_VERSION = 1", "def load_guard_policy(): pass"):
            with self.subTest(source=source):
                contract.chmod(0o644)
                contract.write_text(source, encoding="utf-8")
                contract.chmod(0o444)
                with self.assertRaisesRegex(ValueError, "guard-policy.json"):
                    validate_release_snapshot(self.snap_a, rollback=True)
        runtime.chmod(0o755)
        saved.rename(policy)
        runtime.chmod(0o555)
        contract.parent.chmod(0o755)
        contract.unlink()
        contract.parent.chmod(0o555)
        with self.assertRaisesRegex(ValueError, "guard_contract.py"):
            validate_release_snapshot(self.snap_a, rollback=True)

    def test_snapshot_requires_its_own_valid_model_policy(self):
        self._use_local_snapshot()
        policy = self.snap_a / "bbx-runtime/model-policy.json"
        self.assertEqual(policy.read_bytes(), (REPO_ROOT / policy.name).read_bytes())
        self.assertFalse(policy.stat().st_mode & 0o222)
        data = json.loads(policy.read_text(encoding="utf-8"))
        data["roles"]["review"]["effort"] = "invalid"
        policy.chmod(0o644)
        policy.write_text(json.dumps(data), encoding="utf-8")
        policy.chmod(0o444)
        with self.assertRaisesRegex(ValueError, "Invalid review effort"):
            validate_release_snapshot(self.snap_a)
        with self.assertRaisesRegex(ValueError, "Invalid review effort"):
            validate_release_snapshot(self.snap_a, rollback=True)
        policy.parent.chmod(0o755)
        policy.unlink()
        policy.parent.chmod(0o555)
        with self.assertRaisesRegex(ValueError, "Missing release file: bbx-runtime/model-policy.json"):
            build_release_snapshot(REPO_ROOT, self.releases_dir, self.sha_a)
        with self.assertRaisesRegex(ValueError, "Missing release file: bbx-runtime/model-policy.json"):
            validate_release_snapshot(self.snap_a, rollback=True)

    def test_rollback_rejects_snapshot_without_either_policy_file(self) -> None:
        self._use_local_snapshot()
        target = self._copy_shared_snapshot(STABLE_RELEASES[0])
        for relative in ("bbx-runtime/contracts/policies/model_policy.py", "bbx-runtime/model-policy.json"):
            entry = target / relative
            entry.parent.chmod(0o755)
            entry.unlink()
            entry.parent.chmod(0o555)
            if relative.endswith(".py"):
                rejected = self._run_publisher("--rollback", target.name)
                self.assertEqual(rejected.returncode, 1, rejected.stderr)
                self.assertIn(f"Missing release file: {relative}", rejected.stderr)
                self.assertEqual(os.readlink(self.releases_dir / "current"), str(self.snap_a))

        with self.assertRaisesRegex(ValueError, "model_policy.py"):
            validate_release_snapshot(target, rollback=True)
        with self.assertRaisesRegex(ValueError, "Missing release file: bbx-runtime/contracts/policies/model_policy.py"):
            build_release_snapshot(REPO_ROOT, self.releases_dir, target.name)

    def test_release_build_is_idempotent(self) -> None:
        self._use_local_snapshot()
        # Reusing an existing snapshot preserves its files and permissions.
        bin_inode_before = (self.snap_a / "bbx-runtime/bin/bbx").stat().st_ino
        rebuilt = build_release_snapshot(REPO_ROOT, self.releases_dir, self.sha_a)
        self.assertEqual(rebuilt, self.snap_a)
        self.assertEqual((self.snap_a / "bbx-runtime/bin/bbx").stat().st_ino, bin_inode_before)

    def test_headless_parallel_occ_hooks_and_merge_without_conductor(self) -> None:
        self.assertFalse((self.plugins_dir / "bbx-conductor").exists())
        repo = self.tmp / "biz-repo"
        init_sha = self.init_repo(repo)
        barrier_dir = self.tmp / "barrier"
        barrier_dir.mkdir()

        slices = [
            {
                "slice_id": "s1-mod-a",
                "spec": {
                    "intent": f"SLICE_TARGET=mod_a/hello.py BARRIER={barrier_dir}",
                    "scope": {"allowed": ["mod_a/**"], "protected": ["local-a.md", "README.md"]},
                    "verify_cmd": "test -f mod_a/hello.py",
                },
            },
            {
                "slice_id": "s2-mod-b",
                "intent": f"SLICE_TARGET=mod_b/world.py BARRIER={barrier_dir} " + "中" * 25_000,
                "scope": {"allowed": ["mod_b/**"], "protected": ["local-b.md"]},
                "verify_cmd": "test -f mod_b/world.py",
            },
        ]
        branch = "feat/parallel-smoke"
        code, registered = self._run_bbx(
            "branch", str(repo), "--branch", branch, "--goal", "Deliver both modules",
            "--gate", "test -f mod_a/hello.py && test -f mod_b/world.py",
        )
        self.assertEqual(code, 0, registered)
        code, submitted = self._run_bbx(
            "submit", "--request-id", "parallel", str(repo), "--branch", branch,
            "--slices", "-", "--protect", '["README.md", "README.md"]',
            stdin=json.dumps(slices, ensure_ascii=False),
        )
        self.assertEqual(code, 0, submitted)
        run_id = submitted["run_id"]
        self.assertEqual({ticket["slice_id"] for ticket in submitted["tickets"]}, {"s1-mod-a", "s2-mod-b"})
        for ticket in submitted["tickets"]:
            code, waited = self._run_bbx("wait", str(repo), "--branch", branch, "--timeout-sec", "30",
                                         "--lease-ids", ticket["lease_id"])
            self.assertEqual(code, 0, waited)
            self.assertEqual((waited["lease_id"], waited["state"]), (ticket["lease_id"], "ABSORBED"))
        self.assertEqual(len(list(barrier_dir.glob("entered-*"))), 2)
        verified_sha = waited["landed_oid"]
        _, init_res = self._run_bbx("status", str(repo), run_id)
        self.assertNotEqual(verified_sha, init_sha)

        self.assertEqual(
            [item["spec"]["scope"]["protected"] for item in init_res["run"]["slices"].values()],
            [["local-a.md", "README.md"], ["local-b.md", "README.md"]],
        )
        other_run = "other-run"
        self.runtime.occ.batch_init(repo, branch="feat/other", goal="Other", run_id=other_run, slices=[{
            "slice_id": "s1-mod-a", "intent": "Other", "verify_cmd": "true",
            "scope": {"allowed": ["mod_a/**"], "protected": ["README.md"]},
        }])
        lock_msg = f"[SUBAGENT_LOCK role=squad_lead branch={branch} repo={repo} protect=README.md]"
        child = Path(registered["child_wt"])
        reverify_args = {"repo": str(repo), "run_id": run_id, "slice_id": "s1-mod-a"}
        for cwd, tool, args, expected in (
            (repo, "bbx_reverify", reverify_args, "allow"),
            (repo, "bbx_reverify", {**reverify_args, "run_id": other_run}, "deny"),
            (child, "edit_file", {"path": str(child / "README.md")}, "deny"),
            (child, "run_command", {"commandLine": "git merge main"}, "allow"),
        ):
            with self.subTest(tool=tool, args=args):
                payload = json.dumps({
                    "cwd": str(cwd), "workspace": str(repo), "lastUserInput": lock_msg,
                    "toolCall": {"name": tool, "args": args},
                })
                hook_code, out = self._run_hook("PreToolUse", payload)
                self.assertEqual(hook_code, 0, out)
                decision = json.loads(out)
                self.assertEqual(decision["decision"], expected, decision)

        with patch.dict(os.environ, self._env()):
            review_for_merge(self, repo, branch, verified_sha)
        code, merged = self._run_bbx("merge-main", str(repo), branch, verified_sha, "--cleanup")
        self.assertEqual(code, 0, merged)
        self.assertTrue((repo / "mod_a/hello.py").is_file())
        self.assertTrue((repo / "mod_b/world.py").is_file())
        self.assertFalse(child.exists())
