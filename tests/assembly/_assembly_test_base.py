"""Isolated runtime, Git and release fixtures for assembly tests."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stdout
from functools import cached_property
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from assembly.bbx_cli import main as bbx_main
from assembly.build_release import build_release_snapshot
from assembly.container import build_runtime
from assembly.runtime_hook import main as hook_main
from boxes.codex_runner import CodexRunner
from boxes.codex_runner.transport import SOCKET_NAME
from boxes.codex_runner.wire import STATE
from tests.assembly.fixtures import LoopbackListener, init_repo

REPO_ROOT = Path(__file__).resolve().parents[2]
SHARED_RELEASE_DIR_ENV = "BBX_TEST_SHARED_RELEASE_DIR"
_SNAPSHOT_SHA = "a" * 40


def _cleanup_tmp(scratch: TemporaryDirectory) -> None:
    # Restore directory write bits for deletion without following release symlinks.
    for root, _, _ in os.walk(scratch.name):
        os.chmod(root, 0o700)
    scratch.cleanup()


@contextmanager
def release_snapshot(sha: str = _SNAPSHOT_SHA):
    """Own a read-only snapshot and its current link for the caller's lifetime."""
    scratch = TemporaryDirectory(prefix="bbx10-release-")
    try:
        releases = Path(scratch.name).resolve() / "releases"
        snapshot = build_release_snapshot(REPO_ROOT, releases, sha)
        (releases / "current").symlink_to(snapshot, target_is_directory=True)
        releases.chmod(0o555)
        yield snapshot
    finally:
        _cleanup_tmp(scratch)


class RuntimeTestBase(unittest.TestCase):
    init_repo = staticmethod(init_repo)

    def setUp(self) -> None:
        scratch = TemporaryDirectory(prefix="bbx10-")
        self.addCleanup(_cleanup_tmp, scratch)
        self.tmp = Path(scratch.name).resolve()
        self.fake_bin = Path(__file__).with_name("fake_codex_server.py").resolve()

        self.home = self.tmp / "home"
        self.cfg_dir = self.tmp / "cfg"
        self.log_dir = self.tmp / "logs"
        for directory in (self.home, self.cfg_dir, self.log_dir):
            directory.mkdir()

    def tearDown(self) -> None:
        if (self.cfg_dir / SOCKET_NAME).exists() or (self.cfg_dir / STATE).exists():
            self.assertTrue(CodexRunner(config_dir=self.cfg_dir).drain_pool(5.0), "Test pool failed to drain")

    @cached_property
    def listener(self) -> LoopbackListener:
        listener = LoopbackListener()
        self.addCleanup(listener.close)
        return listener

    @cached_property
    def runtime(self):
        return build_runtime(config_dir=self.cfg_dir, log_dir=self.log_dir)

    def _env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = dict(os.environ)
        env.update({
            "HOME": str(self.home),
            "CODEX_BIN": str(self.fake_bin),
            "BBX_PROXY_HOST": "127.0.0.1",
            "BBX_PROXY_PORT": str(self.listener.port),
            "BBX_CONFIG_DIR": str(self.cfg_dir),
            "BBX_LOG_DIR": str(self.log_dir),
        })
        if extra:
            env.update(extra)
        return env

    def _local_bbx(self, rt, *args: str, expected_code: int = 0) -> dict:
        with redirect_stdout(StringIO()) as stdout:
            code = bbx_main(args, container=rt)
        receipt = json.loads(stdout.getvalue())
        self.assertEqual(code, expected_code, receipt)
        return receipt

    def _run_ticket(self, repo, ticket):
        return self.runtime.occ.run_job(Path(repo), lease_id=ticket["lease_id"], generation=ticket["generation"])

    def _submit_wait(self, repo, *options, expected_code=0):
        # Keep injected runner fixtures in process while exercising real registration, jobs and absorption.
        branch = options[options.index("--branch") + 1]
        with patch("assembly.bbx_cli.launch_jobs"):
            submitted = self._local_bbx(self.runtime, "submit", repo, *options)
        tickets = submitted["tickets"]
        self.assertTrue(tickets)
        with ThreadPoolExecutor(max_workers=len(tickets)) as pool:
            jobs = [pool.submit(self._run_ticket, repo, ticket) for ticket in tickets]
            for job in jobs:
                job.result()
        for ticket in tickets:
            result = self._local_bbx(self.runtime, "wait", repo, "--branch", branch, "--timeout-sec", "0",
                                     "--lease-ids", ticket["lease_id"], expected_code=expected_code)
            self.assertEqual((result["run_id"], result["lease_id"]), (submitted["run_id"], ticket["lease_id"]))
            if not expected_code:
                self.assertEqual(result["state"], "ABSORBED")
        return result

    def _local_hook(self, rt, event: str, stdin_text: str) -> tuple[int, str]:
        with patch.dict(os.environ, self._env()), redirect_stdout(StringIO()) as stdout:
            code = hook_main(["--event", event], stdin_text=stdin_text, container=rt)
        return code, stdout.getvalue().strip()

    def _pre_tool_decision(self, rt, payload: dict) -> dict:
        code, out = self._local_hook(rt, "PreToolUse", json.dumps(payload))
        self.assertEqual(code, 0, out)
        return json.loads(out)


class AssemblyTestBase(RuntimeTestBase):
    sha_a = _SNAPSHOT_SHA

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        shared = os.environ.get(SHARED_RELEASE_DIR_ENV)
        cls._shared_snap_a = Path(shared) if shared else cls.enterClassContext(release_snapshot(cls.sha_a))

    def setUp(self) -> None:
        super().setUp()
        self.releases_dir = self.home / ".gemini-codex-runs" / "releases"
        self.plugins_dir = self.home / ".gemini" / "config" / "plugins"
        for directory in (self.releases_dir.parent, self.plugins_dir):
            directory.mkdir(parents=True)
        self.snap_a = self._shared_snap_a
        # The guard trusts a runtime only when its resolved entry is inside releases.
        self.releases_dir.symlink_to(self.snap_a.parent, target_is_directory=True)
        current = self.releases_dir / "current"
        # Start with only bbx-runtime mounted for headless tests.
        (self.plugins_dir / "bbx-runtime").symlink_to(current / "bbx-runtime", target_is_directory=True)
        self.bbx_bin = self.plugins_dir / "bbx-runtime" / "bin" / "bbx"
        self.hook_bin = self.plugins_dir / "bbx-runtime" / "runtime" / "runtime_hook.py"

    def _use_local_snapshot(self) -> None:
        self.releases_dir.unlink()
        self.snap_a = self._copy_shared_snapshot(self.sha_a)
        current = self.releases_dir / "current"
        current.symlink_to(self.snap_a, target_is_directory=True)

    def _copy_shared_snapshot(self, sha: str) -> Path:
        # Keep permissions and contents while giving cutover and tampering tests their own files.
        return shutil.copytree(self._shared_snap_a, self.releases_dir / sha)

    def _run_bbx(self, *args: str, extra_env: dict[str, str] | None = None, stdin: str | None = None) -> tuple[int, dict]:
        proc = subprocess.run(
            [sys.executable, "-B", str(self.bbx_bin), *args],
            input=stdin,
            env=self._env(extra_env),
            capture_output=True,
            text=True,
            timeout=60,
        )
        out = proc.stdout.strip().splitlines()[-1]
        return proc.returncode, json.loads(out)

    def _run_hook(self, event: str, stdin_text: str) -> tuple[int, str]:
        proc = subprocess.run(
            [sys.executable, "-B", str(self.hook_bin), "--event", event],
            input=stdin_text,
            env=self._env(),
            capture_output=True,
            text=True,
            timeout=15,
        )
        return proc.returncode, proc.stdout.strip()
