"""Publication and rollback of snapshots exported from pinned Git commits."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from assembly.build_release import _extract_git_commit_tree, build_release_snapshot, validate_release_snapshot
from contracts.cli.cli_contract import derive_mcp_timeouts
from tests.assembly import _assembly_test_base
from tests.assembly._assembly_test_base import REPO_ROOT
from tests.assembly.fixtures import commit, git, init_repo


class AssemblyPublishFromGitTests(_assembly_test_base.RuntimeTestBase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        scratch = TemporaryDirectory(prefix="bbx-release-git-")
        cls.addClassCleanup(scratch.cleanup)
        cls.release_repo = Path(scratch.name) / "repo"
        # Seed pinned releases with only the source trees used by the publisher.
        for layer in ("vocab", "contracts", "boxes", "assembly", "scripts"):
            shutil.copytree(REPO_ROOT / layer, cls.release_repo / layer, symlinks=True,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"))
        shutil.copy2(REPO_ROOT / "model-policy.json", cls.release_repo)
        shutil.copy2(REPO_ROOT / "review-policy.json", cls.release_repo)
        shutil.copy2(REPO_ROOT / "guard-policy.json", cls.release_repo)
        # Exercise the historical config lookup in a commit with the required model policy.
        runtime_env = cls.release_repo / "contracts/primitives/runtime_env.py"
        current = runtime_env.read_text(encoding="utf-8")
        config_lookup = 'source.get("BBX_CONFIG_DIR", "")'
        if current.count(config_lookup) != 1:
            raise AssertionError("Expected one config lookup to replace in the rollback fixture")
        legacy_lookup = 'source.get("CODEX_BLACKBOX_CONFIG_DIR", "")'
        runtime_env.write_text(current.replace(config_lookup, legacy_lookup), encoding="utf-8")
        cls.legacy_release = init_repo(cls.release_repo)
        runtime_env.write_text(current, encoding="utf-8")
        policy_path = cls.release_repo / "model-policy.json"
        original = policy_path.read_bytes()
        policy = json.loads(original)
        policy["timeouts"]["turn_sec"] = 721.25
        policy_path.write_text(json.dumps(policy))
        cls.first_release = commit(cls.release_repo, "-am", "chore: v10 release 1")
        policy_path.write_bytes(original)
        (cls.release_repo / "README.md").write_text("# V10 Release 2\n", encoding="utf-8")
        cls.second_release = commit(cls.release_repo, "-am", "chore: v10 release 2")

    def setUp(self) -> None:
        super().setUp()
        self.publish_root = self.tmp / "publish"
        self.publish_plugins = self.publish_root / "plugins"
        self.publish_cfg = self.publish_root / "cfg"
        for path in (self.publish_plugins, self.publish_cfg):
            path.mkdir(parents=True)

    def _run_publisher(
        self, releases: str | Path, *args: str, extra_env: dict[str, str] | None = None, check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                "bash", str(self.release_repo / "scripts/publish-release.sh"),
                "--releases-dir", str(releases),
                "--plugins-dir", str(self.publish_plugins),
                *args,
            ],
            cwd=self.publish_root,
            env=self._env({"BBX_CONFIG_DIR": str(self.publish_cfg), **(extra_env or {})}),
            capture_output=True,
            text=True,
            timeout=60,
            check=check,
        )

    def test_git_export_from_4fdc987(self) -> None:
        sha = "4fdc987206443e9cb04b24d033eef8faa93dcdc3"
        probe = git(REPO_ROOT, "cat-file", "-e", sha, check=False)
        if probe.returncode == 1:
            self.skipTest(f"Historical Git object {sha} unavailable")
        probe.check_returncode()

        snapshot = build_release_snapshot(REPO_ROOT, self.tmp / "releases", sha, from_git=True)
        runtime = snapshot / "bbx-runtime"
        timeouts = json.loads((runtime / "model-policy.json").read_bytes())["timeouts"]
        self.assertEqual(timeouts, {"turn_sec": 600.0, "model_catalog_sec": 10.0})
        server = json.loads((runtime / "mcp_config.json").read_bytes())["mcpServers"]["bbx"]
        self.assertEqual(server["timeoutSeconds"], derive_mcp_timeouts(timeouts["turn_sec"])[1])

    def test_git_export_with_historical_two_key_timeouts(self) -> None:
        source = self.tmp / "two-key-source"
        shutil.copytree(self.release_repo, source, symlinks=True, ignore=shutil.ignore_patterns(".git"))
        policy = source / "model-policy.json"
        data = json.loads(policy.read_bytes())
        data["timeouts"] = {"turn_sec": 600.0, "model_catalog_sec": 10.0}
        policy.write_text(json.dumps(data), encoding="utf-8")

        # Reproduce the strict timeout contract of 4fdc987 without requiring its Git object.
        loader = source / "contracts/policies/model_policy.py"
        current = loader.read_text(encoding="utf-8")
        historical = current.replace(', "detach_sec", "stalled_detach_sec"', "")
        historical = historical.replace(
            '    if timeouts["detach_sec"] > timeouts["stalled_detach_sec"]:\n'
            '        raise ValueError("Expected timeouts.detach_sec <= timeouts.stalled_detach_sec")\n', "")
        historical = historical.replace(
            'DETACH_TIMEOUT_SEC = _POLICY.timeouts["detach_sec"]\n'
            'STALLED_DETACH_TIMEOUT_SEC = _POLICY.timeouts["stalled_detach_sec"]\n', "")
        loader.write_text(historical, encoding="utf-8")
        sha = init_repo(source)

        snapshot = build_release_snapshot(source, self.tmp / "releases", sha, from_git=True)
        runtime = snapshot / "bbx-runtime"
        self.assertEqual(json.loads((runtime / policy.name).read_bytes())["timeouts"], data["timeouts"])
        server = json.loads((runtime / "mcp_config.json").read_bytes())["mcpServers"]["bbx"]
        self.assertEqual(server["timeoutSeconds"], derive_mcp_timeouts(data["timeouts"]["turn_sec"])[1])

    def test_git_export_and_cache_use_only_target_policy_loaders(self):
        for name in ("load_model_policy", "load_review_policy", "load_guard_policy"):
            self.enterContext(patch(f"assembly.build_release.{name}", side_effect=AssertionError(name)))
        args = self.release_repo, self.tmp / "releases", self.first_release
        snapshot = build_release_snapshot(*args, from_git=True)
        self.assertEqual(build_release_snapshot(*args, from_git=True), snapshot)
        validate_release_snapshot(snapshot, rollback=True)
        policy = snapshot / "bbx-runtime/model-policy.json"
        data = json.loads(policy.read_bytes())
        del data["timeouts"]["detach_sec"]
        policy.chmod(0o644)
        policy.write_text(json.dumps(data))
        policy.chmod(0o444)
        with self.assertRaisesRegex(ValueError, "timeouts"):
            build_release_snapshot(*args, from_git=True)

    def test_pinned_policy_determines_reproducible_mcp_config(self):
        configs = []
        for name in ("one", "two"):
            snapshot = build_release_snapshot(self.release_repo, self.tmp / name, self.first_release, from_git=True)
            configs.append((snapshot / "bbx-runtime/mcp_config.json").read_bytes())
        self.assertEqual(configs[0], configs[1])
        server = json.loads(configs[0])["mcpServers"]["bbx"]
        self.assertEqual(server["timeoutSeconds"], derive_mcp_timeouts(721.25)[1])

    def test_review_policy_and_engine_are_required_on_historical_rollback(self) -> None:
        snapshot = build_release_snapshot(self.release_repo, self.tmp / "releases", self.first_release, from_git=True)
        runtime = snapshot / "bbx-runtime"
        policy = runtime / "review-policy.json"
        contract = runtime / "contracts/ports/review_contract.py"
        engine = runtime / "boxes/review_engine"
        self.assertEqual(policy.read_bytes(), (REPO_ROOT / policy.name).read_bytes())
        for path in (policy, contract, engine / "engine.py"):
            self.assertEqual(path.stat().st_mode & 0o777, 0o444)
        policy.chmod(0o644)
        policy.write_text("{}", encoding="utf-8")
        policy.chmod(0o444)
        with self.assertRaisesRegex(ValueError, "review policy"):
            validate_release_snapshot(snapshot, rollback=True)
        for path in (policy, contract, engine):
            path.parent.chmod(0o755)
            if path.is_dir():
                path.chmod(0o755)
            path.rename(self.tmp / path.name)
            path.parent.chmod(0o555)
            if path != engine:
                with self.assertRaisesRegex(ValueError, "Missing release file"):
                    validate_release_snapshot(snapshot, rollback=True)
        with self.assertRaisesRegex(ValueError, "review_contract.py"):
            validate_release_snapshot(snapshot, rollback=True)
        with self.assertRaisesRegex(ValueError, "review_contract.py"):
            validate_release_snapshot(snapshot)

    def test_publish_release_single_pointer_swap_and_v10_rollback(self) -> None:
        rel_dir = self.publish_root / "releases"
        # Use two distinct V10 commits so --from-git extracts exact Git trees.
        sha_1, sha_2 = self.first_release, self.second_release

        (self.publish_plugins / "bbx-observer").symlink_to(rel_dir / "current/bbx-observer")
        for sha in (sha_1, sha_2):
            res = self._run_publisher(rel_dir, "--target-sha", sha)
            self.assertTrue(json.loads(res.stdout.strip().splitlines()[-1])["ok"])
            self.assertEqual(
                {bundle.name for bundle in (rel_dir / sha).iterdir()},
                {"bbx-runtime", "bbx-conductor"},
            )
            self.assertFalse((rel_dir / sha / "bbx-runtime/runtime/bbx.py").exists())

        # An earlier MCP snapshot can still contain the retired wrapper.
        compat_entry = rel_dir / sha_1 / "bbx-runtime/runtime/bbx.py"
        compat_entry.parent.chmod(0o755)
        shutil.copy2(rel_dir / sha_1 / "bbx-runtime/bin/bbx", compat_entry)
        compat_entry.parent.chmod(0o555)

        self.assertEqual(os.readlink(rel_dir / "current"), str(rel_dir / sha_2))
        for b in ("bbx-runtime", "bbx-conductor"):
            self.assertEqual(os.readlink(self.publish_plugins / b), str(rel_dir / "current" / b))
        self.assertFalse(os.path.lexists(self.publish_plugins / "bbx-observer"))

        # Verify .pool-launch.lock was released before/after smoke check!
        lock_fd = os.open(self.publish_cfg / ".pool-launch.lock", os.O_RDWR)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)

        result = self._run_publisher(rel_dir, "--rollback", sha_1)
        self.assertEqual(json.loads(result.stdout)["mode"], "rollback_v10")
        self.assertEqual(os.readlink(rel_dir / "current"), str(rel_dir / sha_1))

    def test_rollback_rejects_damaged_guard_policy_before_cutover(self) -> None:
        releases = self.publish_root / "releases"
        self._run_publisher(releases, "--target-sha", self.second_release)
        target = build_release_snapshot(self.release_repo, releases, self.first_release, from_git=True)
        policy = target / "bbx-runtime/guard-policy.json"
        self.assertEqual(policy.read_bytes(), (REPO_ROOT / policy.name).read_bytes())
        self.assertEqual(policy.stat().st_mode & 0o777, 0o444)
        policy.chmod(0o644)
        policy.write_text("{}", encoding="utf-8")
        policy.chmod(0o444)
        for error in ("Invalid guard policy", "Missing release file: bbx-runtime/guard-policy.json"):
            with self.subTest(error=error):
                with self.assertRaisesRegex(ValueError, error):
                    validate_release_snapshot(target)
                result = self._run_publisher(releases, "--rollback", target.name, check=False)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(error, result.stderr)
                self.assertEqual((releases / "current").resolve(), releases / self.second_release)
            if policy.exists():
                policy.parent.chmod(0o755)
                policy.unlink()
                policy.parent.chmod(0o555)

    def _build_historical_snapshot(self, rel_dir: Path, sha: str) -> Path:
        # Export with the historical builder so the snapshot has its original contract.
        source = self.tmp / sha
        source.mkdir()
        _extract_git_commit_tree(REPO_ROOT, sha, source)
        subprocess.run(
            [sys.executable, "-B", "-c",
             "import sys; from pathlib import Path; from assembly.build_release import build_release_snapshot; "
             "build_release_snapshot(Path.cwd(), Path(sys.argv[1]), sys.argv[2])", str(rel_dir), sha],
            cwd=source, check=True, timeout=15,
        )
        return rel_dir / sha

    def test_rollback_to_11_1_validates_snapshot_guard_policy(self) -> None:
        sha = "bc45b1d1612cb82a7c67ae48a93244052d74ac59"
        if git(REPO_ROOT, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode:
            self.skipTest("Historical commit unavailable in tree-only checkout")
        releases = self.publish_root / "releases"
        snapshot = self._build_historical_snapshot(releases, sha)
        policy = snapshot / "bbx-runtime/guard-policy.json"
        data = json.loads(policy.read_bytes())
        self.assertNotIn("deputy_bbx", data["host_roles"])
        with self.assertRaisesRegex(ValueError, "Invalid guard policy"):
            validate_release_snapshot(snapshot, rollback=True)
        with self.assertRaisesRegex(ValueError, "Unexpected release entry: bbx-observer"):
            validate_release_snapshot(snapshot)

        del data["host_roles"]["squad_lead_bbx"]
        policy.chmod(0o644)
        policy.write_text(json.dumps(data), encoding="utf-8")
        policy.chmod(0o444)
        with self.assertRaisesRegex(ValueError, "Invalid guard policy"):
            validate_release_snapshot(snapshot, rollback=True)

    def _build_pre_guard_snapshot(self, rel_dir: Path, sha: str) -> Path:
        snapshot = self._build_historical_snapshot(rel_dir, sha)
        self.assertFalse((snapshot / "bbx-runtime/guard-policy.json").exists())
        with self.assertRaisesRegex(ValueError, "guard-policy.json"):
            validate_release_snapshot(snapshot, rollback=True)
        with self.assertRaisesRegex(ValueError, "Unexpected release entry: bbx-observer"):
            validate_release_snapshot(snapshot)
        return snapshot

    def test_rollback_to_pre_guard_snapshot_with_review_policy(self) -> None:
        sha = "b4a06db3a4cbdb48bd3b3c776a1642a2bc8b1dc5"
        if git(REPO_ROOT, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode:
            self.skipTest("Historical commit unavailable in tree-only checkout")
        releases = self.publish_root / "releases"
        snapshot = self._build_pre_guard_snapshot(releases, sha)
        self.assertTrue((snapshot / "bbx-runtime/review-policy.json").is_file())
        self._run_publisher(releases, "--target-sha", self.first_release)
        rejected = self._run_publisher(releases, "--rollback", sha, check=False)
        self.assertEqual(rejected.returncode, 1)
        self.assertIn("guard-policy.json", rejected.stderr)
        self.assertEqual((releases / "current").resolve(), releases / self.first_release)

    def _build_pre_rename_snapshot(self, rel_dir: Path) -> Path:
        sha = "864d3b2d46d8529e7844b66b6d21247c19cffb6c"
        if git(REPO_ROOT, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode:
            # Tree-only checkouts retain coverage of the historical pool lookup.
            return build_release_snapshot(self.release_repo, rel_dir, self.legacy_release, from_git=True)
        snapshot = self._build_pre_guard_snapshot(rel_dir, sha)
        self.assertFalse((snapshot / "bbx-runtime/model-policy.json").exists())
        self.assertFalse((snapshot / "bbx-runtime/contracts/policies/model_policy.py").exists())
        return snapshot

    def test_publish_checks_current_pre_rename_snapshot_pool(self) -> None:
        rel_dir = self.publish_root / "releases"
        legacy_snapshot = self._build_pre_rename_snapshot(rel_dir)
        current = rel_dir / "current"
        current.symlink_to(legacy_snapshot.name, target_is_directory=True)
        runtime = self.publish_plugins / "bbx-runtime"
        runtime.symlink_to(current / runtime.name, target_is_directory=True)

        legacy_env = {"CODEX_BLACKBOX_CONFIG_DIR": str(self.publish_cfg)}
        publish_args = ("--target-sha", self.first_release)
        default_launch_lock = self.home / ".config/bbx-runtime/.pool-launch.lock"
        rejected = self._run_publisher(
            rel_dir, *publish_args, extra_env={**legacy_env, "BBX_CONFIG_DIR": ""}, check=False,
        )
        self.assertEqual(rejected.returncode, 1, rejected.stderr)
        self.assertIn("Current snapshot resolves its Codex pool directory", rejected.stderr)
        self.assertIn("Set BBX_CONFIG_DIR and CODEX_BLACKBOX_CONFIG_DIR", rejected.stderr)
        self.assertEqual(os.readlink(current), legacy_snapshot.name)
        self.assertEqual(os.readlink(runtime), str(current / runtime.name))
        self.assertFalse(default_launch_lock.exists())
        self.assertFalse((self.publish_cfg / ".pool-launch.lock").exists())

        published = self._run_publisher(rel_dir, *publish_args, extra_env=legacy_env)
        self.assertTrue(json.loads(published.stdout)["ok"])
        self.assertEqual(os.readlink(current), str(rel_dir / self.first_release))
        self.assertTrue((self.publish_cfg / ".pool-launch.lock").is_file())
        self.assertFalse(default_launch_lock.exists())

    def test_rollback_preserves_custom_pool_with_legacy_config_lookup(self) -> None:
        rel_dir = self.publish_root / "releases"
        legacy_snapshot = build_release_snapshot(self.release_repo, rel_dir, self.legacy_release, from_git=True)
        self._run_publisher(rel_dir, "--target-sha", self.first_release)

        current = rel_dir / "current"
        custom_cfg = self.publish_root / "rollback-cfg"
        rollback_args = ("--rollback", legacy_snapshot.name)
        new_env = {"BBX_CONFIG_DIR": str(custom_cfg)}
        for legacy_cfg in ("", str(self.publish_root / "stale-legacy-cfg")):
            with self.subTest(legacy_cfg=legacy_cfg):
                rejected = self._run_publisher(
                    rel_dir, *rollback_args,
                    extra_env={**new_env, "CODEX_BLACKBOX_CONFIG_DIR": legacy_cfg}, check=False,
                )
                self.assertEqual(rejected.returncode, 1, rejected.stderr)
                self.assertIn("BBX_CONFIG_DIR and CODEX_BLACKBOX_CONFIG_DIR", rejected.stderr)
                self.assertEqual(os.readlink(current), str(rel_dir / self.first_release))
                self.assertFalse((custom_cfg / ".pool-launch.lock").exists())

        alias = self.publish_root / "rollback-cfg-alias"
        alias.symlink_to(custom_cfg)
        aligned_env = {**new_env, "CODEX_BLACKBOX_CONFIG_DIR": str(alias)}
        result = self._run_publisher(rel_dir, *rollback_args, "--config-dir", str(custom_cfg), extra_env=aligned_env)
        self.assertEqual(json.loads(result.stdout)["mode"], "rollback_v10")
        self.assertEqual(os.readlink(current), str(legacy_snapshot))
        self.assertTrue((custom_cfg / ".pool-launch.lock").is_file())

        # Pool status succeeds even when the pool is absent, so record the path it tries to read.
        trace = self.tmp / "pool-state-reads"
        (self.tmp / "sitecustomize.py").write_text(
            "import sys\n"
            "def record(event, args):\n"
            "    if event == 'open' and str(args[0]).endswith('/pool-state.json'):\n"
            f"        with open({str(trace)!r}, 'a', encoding='utf-8') as out:\n"
            "            print(args[0], file=out)\n"
            "if sys.argv[1:] == ['status', '--pool']:\n"
            "    sys.addaudithook(record)\n",
            encoding="utf-8",
        )
        subprocess.run(
            [sys.executable, "-B", str(self.publish_plugins / "bbx-runtime/bin/bbx"), "status", "--pool"],
            cwd=self.publish_root,
            env=self._env({**aligned_env, "PYTHONPATH": str(self.tmp)}),
            check=True, capture_output=True, timeout=15,
        )
        self.assertEqual(trace.read_text(encoding="utf-8").splitlines(), [str(custom_cfg / "pool-state.json")])

    def test_publish_with_relative_release_dir_rolls_back_on_failed_smoke(self) -> None:
        head_sha = self.first_release

        # Non-existent commit SHA rejected (--from-git)!
        bad_pub = self._run_publisher(self.tmp / "r2", "--target-sha", "f" * 40, check=False)
        self.assertNotEqual(bad_pub.returncode, 0)

        # Relative --releases-dir publishes the two-bundle snapshot.
        self._run_publisher("./releases-rel", "--target-sha", head_sha)
        rel_dir = self.publish_root / "releases-rel"
        self.assertTrue((self.publish_plugins / "bbx-runtime/bin/bbx").is_file())
        self.assertFalse((self.publish_plugins / "bbx-steward").exists())
        self.assertFalse(os.path.lexists(rel_dir / "current/bbx-steward"))

        # Failing post-swap smoke check rolls back pointer to previous state!
        runtime = self.publish_plugins / "bbx-runtime"
        runtime.unlink()
        runtime.symlink_to(rel_dir / head_sha / "bbx-runtime")
        observer = self.publish_plugins / "bbx-observer"
        observer.symlink_to(rel_dir / head_sha / "bbx-observer")
        previous_plugins = {link.name: os.readlink(link) for link in self.publish_plugins.iterdir()}
        bad_smoke_parent = self.publish_root / "not-a-dir-file"
        bad_smoke_parent.write_text("block mkdir", encoding="utf-8")
        fail_smoke = self._run_publisher(
            rel_dir, "--target-sha", self.second_release,
            extra_env={"BBX_SMOKE_TMPDIR": str(bad_smoke_parent)}, check=False,
        )
        self.assertNotEqual(fail_smoke.returncode, 0)
        self.assertEqual(os.readlink(rel_dir / "current"), str((rel_dir / head_sha).resolve()))
        self.assertEqual({link.name: os.readlink(link) for link in self.publish_plugins.iterdir()}, previous_plugins)
