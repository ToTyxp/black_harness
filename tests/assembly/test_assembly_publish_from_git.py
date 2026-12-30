"""Publication and rollback of snapshots exported from pinned Git commits."""

from __future__ import annotations

from dataclasses import replace
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from assembly._defaults import STABLE_RELEASES
from assembly.build_release import build_release_snapshot, validate_release_snapshot
from contracts.cli.cli_contract import MCP_HOST_TIMEOUT_SEC, derive_mcp_timeouts
from contracts.policies.model_policy import get_worker_context_policy
from contracts.policies.review_policy import load_review_policy
from tests.assembly import _assembly_test_base
from tests.assembly._assembly_test_base import REPO_ROOT
from tests.assembly.fixtures import commit, git, init_repo
from vocab import BbxError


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
        policy_path = cls.release_repo / "model-policy.json"
        original = policy_path.read_bytes()
        policy = json.loads(original)
        policy["worker_context"]["max_context_rounds"] = 2
        policy["effort_turn_timeouts"]["max"]["max_sec"] = 2721.25
        policy_path.write_text(json.dumps(policy))
        cls.first_release = init_repo(cls.release_repo)
        defaults = cls.release_repo / "assembly/_defaults.py"
        defaults.write_text(defaults.read_text().replace(STABLE_RELEASES[0], cls.first_release))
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
            env={**os.environ, "BBX_CONFIG_DIR": str(self.publish_cfg), **(extra_env or {})},
            capture_output=True,
            text=True,
            timeout=60,
            check=check,
        )

    def test_current_source_and_git_export_agree_on_assets_and_mcp(self):
        snapshots = []
        for from_git in (False, True):
            args = self.release_repo, self.tmp / f"current-{from_git}", self.second_release
            snapshot = build_release_snapshot(*args, from_git=from_git)
            self.assertEqual(build_release_snapshot(*args, from_git=from_git), snapshot)
            validate_release_snapshot(snapshot, from_git=from_git)
            validate_release_snapshot(snapshot, rollback=True)
            self.assertTrue((snapshot / "bbx-conductor/agents/bbx-scout.md").is_file())
            config = (snapshot / "bbx-runtime/mcp_config.json").read_bytes()
            self.assertEqual(json.loads(config)["mcpServers"]["bbx"]["timeoutSeconds"], MCP_HOST_TIMEOUT_SEC)
            snapshots.append(({p.relative_to(snapshot) for p in snapshot.rglob("*") if p.is_file()}, config))
        self.assertEqual(*snapshots)

    def test_source_and_git_exports_scale_mcp_timeout_with_gate_budget(self):
        source = self.tmp / "gate-source"
        shutil.copytree(self.release_repo, source, ignore=shutil.ignore_patterns(".git"))
        path = source / "review-policy.json"
        data = json.loads(path.read_bytes())
        data["preflight"]["gate_execution"]["queue_timeout_sec"] = MCP_HOST_TIMEOUT_SEC + 1
        path.write_text(json.dumps(data), encoding="utf-8")
        sha = init_repo(source)
        gate = load_review_policy(path).preflight.gate_execution
        _, expected = derive_mcp_timeouts(gate_policy=gate)
        self.assertGreater(expected, MCP_HOST_TIMEOUT_SEC)
        for from_git in (False, True):
            with self.subTest(from_git=from_git):
                snapshot = build_release_snapshot(source, self.tmp / f"gate-{from_git}", sha, from_git=from_git)
                config = json.loads((snapshot / "bbx-runtime/mcp_config.json").read_bytes())
                self.assertEqual(config["mcpServers"]["bbx"]["timeoutSeconds"], expected)

    def _publisher_with_extra_prompts(self):
        publisher = self.tmp / "publisher-with-extras"
        prompts = publisher / "boxes/conductor/prompts"
        shutil.copytree(self.release_repo / "boxes/conductor/prompts", prompts)
        for name in ("._CODEX.md", "local.json"):
            (prompts / name).write_text("extra", encoding="utf-8")
        return patch("assembly.build_release.__file__", str(publisher / "assembly/build_release.py"))

    def test_git_snapshot_ignores_publisher_only_prompts(self):
        args = self.release_repo, self.tmp / "pinned", self.second_release
        with self._publisher_with_extra_prompts():
            snapshot = build_release_snapshot(*args, from_git=True)
            self.assertEqual(build_release_snapshot(*args, from_git=True), snapshot)
            validate_release_snapshot(snapshot, rollback=True)
            for name in ("._CODEX.md", "local.json"):
                self.assertFalse((snapshot / "bbx-conductor/prompts" / name).exists())

    def test_incomplete_conductor_cannot_be_published_from_source_or_git(self):
        source = self.tmp / "partial-source"
        shutil.copytree(self.release_repo, source, ignore=shutil.ignore_patterns(".git"))
        (source / "boxes/conductor/agents/bbx-scout.md").unlink()
        sha = init_repo(source)
        for from_git in (False, True):
            with self.subTest(from_git=from_git):
                releases = self.tmp / f"partial-{from_git}"
                with self.assertRaisesRegex(ValueError, "bbx-conductor/agents/bbx-scout.md"):
                    build_release_snapshot(source, releases, sha, from_git=from_git)
                self.assertFalse(os.path.lexists(releases / sha))
                self.assertEqual(list(releases.glob(".staging-*")), [])

    def test_incomplete_publisher_cannot_mask_missing_conductor_assets(self):
        source = self.tmp / "publisher"
        shutil.copytree(self.release_repo, source, ignore=shutil.ignore_patterns(".git"))
        conductor = source / "boxes/conductor"
        prompts = conductor / "prompts"
        review_assets = ("prompts/CODE_REVIEW_PROMPT.md", "prompts/CODE_REVIEW_SCHEMA.json")
        # An unrelated prompt keeps the file count above the minimum even with a missing template.
        (prompts / "extra.md").write_text("extra", encoding="utf-8")
        releases = self.tmp / "incomplete"
        with patch("assembly.build_release.__file__", str(source / "assembly/build_release.py")):
            for relative in ("agents/bbx-squad-lead.md", "agents/bbx-deputy-lead.md", "skills/bbx-plan-max/SKILL.md",
                             "prompts/PLAN_AUDIT_PROMPT.md", *review_assets):
                with self.subTest(relative=relative):
                    entry = conductor / relative
                    saved = self.tmp / "saved"
                    entry.rename(saved)
                    try:
                        with self.assertRaisesRegex(ValueError, f"bbx-conductor/{relative}"):
                            build_release_snapshot(source, releases, self.second_release)
                        self.assertFalse((releases / self.second_release).exists())
                        self.assertEqual(list(releases.glob(".staging-*")), [])
                    finally:
                        saved.rename(entry)

    def test_invalid_conductor_manifest_rejected_before_source_and_git_publication(self):
        source = self.tmp / "invalid-manifest"
        shutil.copytree(self.release_repo, source, ignore=shutil.ignore_patterns(".git"))
        (source / "boxes/conductor/plugin.json").write_bytes(b'{"name":1,"name":2}')
        sha = init_repo(source)
        for from_git in (False, True):
            with self.subTest(from_git=from_git):
                releases = self.tmp / f"invalid-{from_git}"
                with self.assertRaisesRegex(ValueError, "bbx-conductor/plugin.json"):
                    build_release_snapshot(source, releases, sha, from_git=from_git)
                self.assertFalse((releases / sha).exists())
                self.assertEqual(list(releases.glob(".staging-*")), [])

    def _check_stable_config(self, args, snapshot):
        conductor = snapshot / "bbx-conductor"
        self.assertFalse((conductor / "agents/bbx-scout.md").exists())
        self.assertEqual(sum(p.is_file() for p in conductor.rglob("*")), 12)
        validate_release_snapshot(snapshot, rollback=True)
        path = snapshot / "bbx-runtime/mcp_config.json"
        config = json.loads(path.read_bytes())
        server = config["mcpServers"]["bbx"]
        self.assertEqual(server["timeoutSeconds"], 2800)
        self.assertNotEqual(server["timeoutSeconds"], MCP_HOST_TIMEOUT_SEC)
        server["timeoutSeconds"] = MCP_HOST_TIMEOUT_SEC
        path.chmod(0o644)
        path.write_text(json.dumps(config), encoding="utf-8")
        path.chmod(0o444)
        with self.assertRaisesRegex(ValueError, "mcp_config.json.*2800"):
            validate_release_snapshot(snapshot, rollback=True)
        with self.assertRaisesRegex(ValueError, "mcp_config.json.*2800"):
            build_release_snapshot(*args, from_git=True, rollback=True)
        self.assertEqual(json.loads(path.read_bytes()), config)

    def test_rollback_uses_target_timeout_without_worker_context_or_scout(self):
        # Exercise the stable target contract even in a checkout without historical Git objects.
        source = self.tmp / "stable-source"
        shutil.copytree(self.release_repo, source, ignore=shutil.ignore_patterns(".git"))
        (source / "boxes/conductor/agents/bbx-scout.md").unlink()
        (source / "contracts/primitives/batch_edits.py").unlink()
        (source / "contracts/policies/model_policy.py").write_text('''
from pathlib import Path
from types import SimpleNamespace
from contracts.primitives.json_strict import loads_strict


def load_model_policy():
    policy = loads_strict((Path(__file__).resolve().parents[2] / "model-policy.json").read_bytes())
    return SimpleNamespace(max_turn_sec=max(row["max_sec"] for row in policy["effort_turn_timeouts"].values()))
''', encoding="utf-8")
        (source / "contracts/cli/cli_contract.py").write_text("MCP_HOST_TIMEOUT_SEC = 2800\n", encoding="utf-8")
        args = source, self.tmp / "stable", init_repo(source)
        with self._publisher_with_extra_prompts():
            snapshot = build_release_snapshot(*args, from_git=True, rollback=True)
            self.assertEqual(build_release_snapshot(*args, from_git=True, rollback=True), snapshot)
            self._check_stable_config(args, snapshot)

    def test_git_export_from_stable_release(self) -> None:
        if not (REPO_ROOT / ".git").exists():
            self.skipTest("No Git metadata in source export")
        sha = STABLE_RELEASES[0]
        probe = git(REPO_ROOT, "cat-file", "-e", sha, check=False)
        if probe.returncode == 1:
            self.skipTest(f"Historical Git object {sha} unavailable")
        probe.check_returncode()

        args = REPO_ROOT, self.tmp / "releases", sha
        snapshot = build_release_snapshot(*args, from_git=True, rollback=True)
        self.assertEqual(build_release_snapshot(*args, from_git=True, rollback=True), snapshot)
        with self.assertRaisesRegex(
            ValueError, r"Missing release file: bbx-runtime/contracts/primitives/batch_edits\.py",
        ):
            build_release_snapshot(*args, from_git=True)
        runtime = snapshot / "bbx-runtime"
        policy = json.loads((runtime / "model-policy.json").read_bytes())
        turn_sec = max(row["max_sec"] for row in policy["effort_turn_timeouts"].values())
        server = json.loads((runtime / "mcp_config.json").read_bytes())["mcpServers"]["bbx"]
        _, expected = derive_mcp_timeouts(turn_sec, worker_context=None, gate_policy=None)
        self.assertEqual(server["timeoutSeconds"], expected)
        self._check_stable_config(args, snapshot)

    def test_retired_git_export_is_rejected(self):
        sha = "4fdc987206443e9cb04b24d033eef8faa93dcdc3"
        if not (REPO_ROOT / ".git").exists() or git(REPO_ROOT, "cat-file", "-e", sha, check=False).returncode:
            self.skipTest(f"Historical Git object {sha} unavailable")
        with self.assertRaisesRegex(ValueError, "ARCHIVE_SUBDIR"):
            build_release_snapshot(REPO_ROOT, self.tmp / "releases", sha, from_git=True)

    def test_git_export_pipeline_diagnostics_and_reaping(self):
        # Real pipes and children, with a watchdog so a blocked stderr write fails the test.
        program = '''
import os, signal, sys
signal.alarm(10)
side, status, size, passthrough, *argv = sys.argv[1:]
sys.stderr.write(side + "-start" + "x" * int(size) + side + "-end")
sys.stderr.flush()
if passthrough == "yes":
    os.execvp(argv[0], argv)
if side == "archive":
    sys.stdout.buffer.write(b"stream")
else:
    assert sys.stdin.buffer.read() == b"stream"
sys.exit(int(status))
'''
        popen = subprocess.Popen
        for git_rc, tar_rc, size in ((7, 0, 0), (0, 9, 0), (7, 9, 128 * 1024), (0, 0, 128 * 1024)):
            with self.subTest(git_rc=git_rc, tar_rc=tar_rc, size=size):
                children = []
                success = not (git_rc or tar_rc)

                def launch(argv, **kwargs):
                    if argv[0] == "git" and "archive" in argv:
                        side, status = "archive", git_rc
                    elif argv[0] == "tar":
                        side, status = "untar", tar_rc
                    else:
                        return popen(argv, **kwargs)
                    child = popen([sys.executable, "-B", "-c", program, side, str(status), str(size),
                                   "yes" if success else "no", *argv], **kwargs)
                    children.append(child)
                    return child

                releases = self.tmp / f"pipeline-{git_rc}-{tar_rc}"
                args = self.release_repo, releases, self.second_release
                with patch("assembly.build_release.subprocess.Popen", side_effect=launch):
                    if success:
                        snapshot = build_release_snapshot(*args, from_git=True)
                        self.assertTrue((snapshot / "bbx-runtime/plugin.json").is_file())
                    else:
                        with self.assertRaises(BbxError) as raised:
                            build_release_snapshot(*args, from_git=True)
                        error = raised.exception
                        self.assertEqual((error.phase, error.code), ("release", "GIT_ARCHIVE_FAILED"))
                        self.assertIn(f"git archive rc={git_rc}, tar rc={tar_rc}", error.message)
                        for side in ("archive", "untar"):
                            self.assertIn(side + "-start" + "x" * size + side + "-end", error.message)
                        self.assertFalse((releases / self.second_release).exists())
                self.assertEqual([child.returncode for child in children], [git_rc, tar_rc])
                for child in children:
                    with self.assertRaises(ChildProcessError):
                        os.waitpid(child.pid, os.WNOHANG)

    def test_cached_incompatible_snapshots_fail_before_drain(self):
        for missing in ("ARCHIVE_SUBDIR", "WORKSPACE_ID_FILE", "text_budget.py", "hooks.json", "mcp_config.json"):
            with self.subTest(missing=missing):
                releases = self.publish_root / missing
                runtime = build_release_snapshot(
                    self.release_repo, releases, self.first_release, from_git=True,
                ) / "bbx-runtime"
                if missing == "mcp_config.json":
                    path = runtime / missing
                    path.chmod(0o644)
                    path.write_bytes(b'{"mcpServers":')
                    path.chmod(0o444)
                elif missing in ("text_budget.py", "hooks.json"):
                    path = runtime / ("contracts/primitives/text_budget.py" if missing == "text_budget.py" else missing)
                    path.parent.chmod(0o755)
                    path.unlink()
                    path.parent.chmod(0o555)
                else:
                    path = runtime / "vocab/protocol.py"
                    path.chmod(0o644)
                    path.write_text(path.read_text().replace(missing, "REMOVED"))
                    path.chmod(0o444)
                for flag in ("--target-sha", "--rollback"):
                    result = self._run_publisher(releases, flag, self.first_release, check=False)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn(missing, result.stderr)
                    self.assertFalse(os.path.lexists(releases / "current"))
                    self.assertEqual(list(self.publish_cfg.iterdir()), [])
                    self.assertEqual(list(self.publish_plugins.iterdir()), [])

    def test_git_export_with_historical_two_key_timeouts(self) -> None:
        source = self.tmp / "two-key-source"
        shutil.copytree(self.release_repo, source, symlinks=True, ignore=shutil.ignore_patterns(".git"))
        policy = source / "model-policy.json"
        data = json.loads(policy.read_bytes())
        del data["effort_turn_timeouts"]
        data["timeouts"] = {"turn_sec": 600.0, "model_catalog_sec": 10.0}
        policy.write_text(json.dumps(data), encoding="utf-8")

        # Reproduce the strict timeout contract of 4fdc987 without requiring its Git object.
        loader = source / "contracts/policies/model_policy.py"
        loader.write_text("""
from pathlib import Path
from types import SimpleNamespace
from contracts.primitives.json_strict import loads_strict
from contracts.primitives.schema import check_keys


def load_model_policy():
    data = loads_strict((Path(__file__).resolve().parents[2] / "model-policy.json").read_bytes())
    timeouts = check_keys(data["timeouts"], {"turn_sec", "model_catalog_sec"}, "timeouts")
    return SimpleNamespace(timeouts=timeouts)
""", encoding="utf-8")
        sha = init_repo(source)

        snapshot = build_release_snapshot(source, self.tmp / "releases", sha, from_git=True)
        runtime = snapshot / "bbx-runtime"
        self.assertEqual(json.loads((runtime / policy.name).read_bytes())["timeouts"], data["timeouts"])
        server = json.loads((runtime / "mcp_config.json").read_bytes())["mcpServers"]["bbx"]
        _, expected = derive_mcp_timeouts(data["timeouts"]["turn_sec"], worker_context=None, gate_policy=None)
        self.assertEqual(server["timeoutSeconds"], expected)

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
        context = replace(get_worker_context_policy(), max_context_rounds=2)
        self.assertEqual(server["timeoutSeconds"], derive_mcp_timeouts(2721.25, worker_context=context)[1])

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

        for sha in (sha_1, sha_2):
            links = {link: link.lstat().st_ino for link in self.publish_plugins.iterdir()}
            res = self._run_publisher(rel_dir, "--target-sha", sha)
            for link, inode in links.items():
                self.assertEqual(link.lstat().st_ino, inode)
            self.assertTrue(json.loads(res.stdout.strip().splitlines()[-1])["ok"])
            self.assertEqual(
                {bundle.name for bundle in (rel_dir / sha).iterdir()},
                {"bbx-runtime", "bbx-conductor"},
            )
            self.assertFalse((rel_dir / sha / "bbx-runtime/runtime/bbx.py").exists())

        self.assertEqual(os.readlink(rel_dir / "current"), str(rel_dir / sha_2))
        for b in ("bbx-runtime", "bbx-conductor"):
            self.assertEqual(os.readlink(self.publish_plugins / b), str(rel_dir / "current" / b))

        # Verify .pool-launch.lock was released before/after smoke check!
        lock_fd = os.open(self.publish_cfg / ".pool-launch.lock", os.O_RDWR)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)

        runtime = self.publish_plugins / "bbx-runtime"
        conductor = self.publish_plugins / "bbx-conductor"
        runtime.unlink()
        runtime.symlink_to(rel_dir / sha_2 / runtime.name)
        conductor.unlink()
        result = self._run_publisher(rel_dir, "--rollback", sha_1)
        for link in (runtime, conductor):
            self.assertEqual(os.readlink(link), str(rel_dir / "current" / link.name))
        self.assertEqual(json.loads(result.stdout)["mode"], "rollback_v10")
        self.assertEqual(os.readlink(rel_dir / "current"), str(rel_dir / sha_1))

    def test_missing_stable_snapshot_is_exported_only_for_allowed_rollback(self):
        releases = self.publish_root / "releases"
        rejected = self._run_publisher(releases, "--rollback", self.second_release, check=False)
        self.assertEqual(rejected.returncode, 1)
        self.assertIn("STABLE_RELEASES", rejected.stderr)
        self.assertFalse((releases / self.second_release).exists())
        self.assertFalse((releases / "current").is_symlink())
        self.assertEqual(list(self.publish_cfg.iterdir()), [])

        self._run_publisher(releases, "--target-sha", self.second_release)
        result = self._run_publisher(releases, "--rollback", self.first_release)
        self.assertEqual(json.loads(result.stdout)["mode"], "rollback_v10")
        self.assertEqual((releases / "current").resolve(), releases / self.first_release)
        self.assertTrue((releases / self.second_release).is_dir())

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
