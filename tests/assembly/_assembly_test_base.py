"""Isolated runtime, Git and release fixtures for assembly tests."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stdout
from dataclasses import replace
from functools import cached_property
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from unittest.mock import patch

from assembly._defaults import STABLE_RELEASES
from assembly.build_release import build_release_snapshot
from assembly.runtime_hook import main as hook_main
from contracts.cli.cli_contract import CLI_CONTRACT_VERSION
from contracts.ports.runner_contract import TurnResult
from contracts.primitives.runtime_env import clean_git_env
from tests._support.runtime import RuntimeTestBase as IsolatedRuntimeTestBase
from tests._support.sandbox import scratch_directory
from tests.assembly.fixtures import LoopbackListener

REPO_ROOT = Path(__file__).resolve().parents[2]
BRIDGE = REPO_ROOT / "assembly" / "bbx_mcp.py"
SHARED_RELEASE_DIR_ENV = "BBX_TEST_SHARED_RELEASE_DIR"
SHARED_STABLE_RELEASES_DIR_ENV = "BBX_TEST_SHARED_STABLE_RELEASES_DIR"
_SNAPSHOT_SHA = "a" * 40


def fake_runtime(releases, tag, *, version=CLI_CONTRACT_VERSION):
    root = releases / (tag * 40) / "bbx-runtime"
    target = root / "bin" / "bbx"
    target.parent.mkdir(parents=True)
    (root / "contracts" / "cli").mkdir(parents=True)
    (root / "contracts" / "cli" / "cli_contract.py").write_text(f"CLI_CONTRACT_VERSION = {version!r}\n", encoding="utf-8")
    target.write_text(
        '''import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time

assert os.environ["BBX_OUTPUT_PROFILE"] == "mcp"
argv = sys.argv[1:]
prompt = next((arg.removeprefix("--prompt-text=") for arg in argv if arg.startswith("--prompt-text=")), "")
markers = Path(os.environ["BBX_TEST_MARKERS"])
receipt = markers / "receipt.json"
if receipt.exists():
    sys.stdout.buffer.write(receipt.read_bytes())
    sys.exit(7 if "--stats" in argv else 0)
if prompt.startswith("long"):
    if prompt.startswith("long-stubborn"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    subprocess.Popen([sys.executable, "-B", "-c", """
import fcntl, os, signal, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
with open(sys.argv[1], 'w') as marker:
    fcntl.flock(marker, fcntl.LOCK_EX)
    marker.write(str(os.getpid()))
    marker.flush()
    time.sleep(60)
""", str(markers / f"{prompt}.grandchild")])
if prompt.startswith(("hold-", "long")):
    (markers / f"{prompt}.pid").write_text(str(os.getpid()))
    release = markers / f"{prompt}.release"
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and not release.exists():
        time.sleep(0.02)
if "--prompt-text=huge" in argv:
    sys.stdout.write("x" * 1_200_000)
    sys.exit(19)
if "--prompt-text=diagnostic" in argv:
    sys.stderr.write("y" * 1_200_000)
    sys.exit(19)
stdin = sys.stdin.read()
print(json.dumps({"ok": "--stats" not in argv, "argv": argv, "stdin": stdin, "snapshot": __file__}))
sys.exit(7 if "--stats" in argv else 0)
''', encoding="utf-8",
    )
    return target


def copy_release_tree(src: Path, dst: Path) -> Path:
    """Give the caller independent files while preserving read-only modes and symlinks."""
    if sys.platform == "darwin":
        if os.path.lexists(dst):
            raise FileExistsError(dst)
        dst.parent.mkdir(parents=True, exist_ok=True)
        # A failed clone can leave read-only subdirectories. Keep them out of dst.
        with scratch_directory(prefix="clone-", parent=dst.parent) as scratch:
            clone = scratch / "snapshot"
            try:
                subprocess.run(["/bin/cp", "-cRP", str(src.resolve(strict=True)), str(clone)], check=True)
                # Moving a directory across parents requires permission to update its '..' entry.
                clone.chmod(0o755)
                clone.rename(dst)
            except (OSError, subprocess.CalledProcessError) as exc:
                print(f"Release clone failed, copying files instead: {exc}", file=sys.stderr)
            else:
                try:
                    shutil.copymode(src, dst)
                except OSError:
                    # Return the writable copy to its cleanup owner before propagating the error.
                    dst.rename(clone)
                    raise
                return dst
    return shutil.copytree(src, dst, symlinks=True)


@contextmanager
def stable_release_snapshots():
    """Own the suite's read-only Git exports for available stable rollback targets."""
    with scratch_directory(prefix="bbx10-stable-") as scratch:
        releases = scratch / "releases"
        releases.mkdir()
        if (REPO_ROOT / ".git").exists():
            for sha in STABLE_RELEASES:
                # Isolated verification checkouts can contain only the candidate commit.
                probe = subprocess.run(
                    ["git", "-C", str(REPO_ROOT), "cat-file", "-e", f"{sha}^{{commit}}"],
                    env=clean_git_env(), capture_output=True,
                )
                if probe.returncode:
                    print(f"Skipping shared snapshot {sha}: commit unavailable in {REPO_ROOT}", file=sys.stderr)
                    continue
                build_release_snapshot(REPO_ROOT, releases, sha, from_git=True, rollback=True)
        releases.chmod(0o555)
        yield releases


@contextmanager
def release_snapshot(sha: str = _SNAPSHOT_SHA):
    """Own a read-only snapshot and its current link for the caller's lifetime."""
    with scratch_directory(prefix="bbx10-release-") as scratch:
        releases = scratch / "releases"
        snapshot = build_release_snapshot(REPO_ROOT, releases, sha)
        (releases / "current").symlink_to(snapshot, target_is_directory=True)
        releases.chmod(0o555)
        yield snapshot


class RuntimeTestBase(IsolatedRuntimeTestBase):
    @cached_property
    def listener(self) -> LoopbackListener:
        listener = LoopbackListener()
        self.addCleanup(listener.close)
        return listener

    def _env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        os.environ.update(BBX_PROXY_HOST="127.0.0.1", BBX_PROXY_PORT=str(self.listener.port))
        return {**os.environ, **(extra or {})}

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


PASS = TurnResult(True, 0, raw_text=json.dumps({
    "verdict": "PASS", "intent_aligned": True, "problem_summary": "Verified pinned checkout",
    "issues": [], "assumptions": [], "open_items": [],
}))
ISSUES = TurnResult(True, 0, raw_text=json.dumps({
    "verdict": "ISSUES_FOUND", "intent_aligned": False, "problem_summary": "Incomplete delivery",
    "issues": [{"severity": "P1", "title": "Missing output", "location": "feature.txt", "fix": "Add output"}],
    "assumptions": [], "open_items": [],
}))
ALIGNED_ISSUES = replace(ISSUES, raw_text=json.dumps({**json.loads(ISSUES.raw_text), "intent_aligned": True}))


def review_for_merge(case: RuntimeTestBase, repo: Path, branch: str, verified_sha: str) -> dict:
    """Run the frozen gate and archive an aligned model response for the expected tip."""
    with (patch("tempfile.tempdir", str(case.tmp)),
          patch.object(case.runtime.runner, "run_turn", return_value=PASS) as reviewer):
        review = case._local_bbx(case.runtime, "review", str(repo), "--branch", branch)
        reviewer.assert_called_once()
    case.assertTrue(review["frozen_objective_reviewed"])
    case.assertEqual((review["verdict"], review["intent_aligned"], review["reviewed_sha"]),
                     ("PASS", True, verified_sha))
    return review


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
        return copy_release_tree(self._shared_snap_a, self.releases_dir / sha)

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
