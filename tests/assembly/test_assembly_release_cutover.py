"""Release transaction failure and retention checks."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import ModuleType
import unittest
from unittest.mock import patch

from assembly import container
from assembly._defaults import STABLE_RELEASES
from contracts.primitives.atomic_io import file_lock
from tests.assembly._assembly_test_base import REPO_ROOT


class ReleaseCutoverTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.releases = root / "releases"
        self.plugins = root / "plugins"
        self.cfg = root / "cfg"
        self.old = self.releases / ("a" * 40)
        self.new = self.releases / STABLE_RELEASES[0]
        self.old.mkdir(parents=True)
        self.new.mkdir()
        self.plugins.mkdir()
        self.current = self.releases / "current"
        self.current.symlink_to(self.old.name)
        script = REPO_ROOT / "scripts/publish-release.sh"
        source = script.read_text().split("<<'PY_PUBLISH'\n", 1)[1].rsplit("\nPY_PUBLISH", 1)[0]
        self.pub = ModuleType("publisher")
        with patch.object(sys, "argv", ["-", str(REPO_ROOT)]):
            exec(compile(source, str(script), "exec"), vars(self.pub))
        self.errors = self.enterContext(redirect_stderr(StringIO()))
        self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(patch.object(self.pub, "_check_snapshot_config_dir"))
        self.enterContext(patch.object(self.pub, "validate_release_snapshot", side_effect=self.check_preparation))
        self.smoke = self.enterContext(patch.object(self.pub, "_run_smoke_checks"))

    def check_preparation(self, path, *, rollback):
        with self.assertRaises(BlockingIOError), file_lock(self.releases / ".publish.lock", blocking=False):
            self.fail("publisher lock missing")
        self.cfg.mkdir(exist_ok=True)
        with file_lock(self.cfg / self.pub.OCC_WRITERS_LOCK, blocking=False):
            self.assertTrue(rollback)

    def publish(self):
        return self.pub.main([
            "--releases-dir", str(self.releases), "--plugins-dir", str(self.plugins),
            "--config-dir", str(self.cfg), "--rollback", self.new.name,
        ])

    def test_smoke_failure_drains_new_pool_before_restore(self):
        self.smoke.side_effect = RuntimeError("smoke")
        for timeout in (False, True):
            before, after = [], []

            def drain(cfg, callback):
                before.append(self.current.resolve())
                if len(before) == 2 and timeout:
                    raise TimeoutError("busy")
                callback()
                after.append(self.current.resolve())

            with patch.object(self.pub, "drain_under_launch_lock", drain):
                self.assertEqual(self.publish(), 1)
            self.assertEqual(before, [self.old, self.new])
            self.assertEqual(after, [self.new] if timeout else [self.new, self.old])
            self.assertEqual(self.current.resolve(), after[-1])
        self.assertIn("二次排空未完成、指针未回退", self.errors.getvalue())
        self.assertNotIn("rolled back", self.errors.getvalue())

    def test_installed_writer_verifies_snapshot_under_shared_lock(self):
        runtime = self.old / "bbx-runtime"

        def verify(root):
            self.assertEqual(root, runtime)
            with self.assertRaises(BlockingIOError), file_lock(self.cfg / container.OCC_WRITERS_LOCK, blocking=False):
                self.fail("writer lock missing")

        with patch.object(container, "__file__", str(runtime / "assembly/container.py")), \
                patch.object(container.runtime_env, "verify_current_snapshot", side_effect=verify) as check:
            with container.occ_writer(self.cfg):
                check.assert_called_once_with(runtime)

    def test_cleanup_failure_keeps_successful_cutover(self):
        with patch.object(self.pub, "_retire_snapshots", side_effect=PermissionError("busy")):
            self.assertEqual(self.publish(), 0)
        self.assertEqual(self.current.resolve(), self.new)
        self.assertIn("Warning", self.errors.getvalue())

    def test_initial_timeout_and_partial_switch(self):
        with patch.object(self.pub, "drain_under_launch_lock", side_effect=TimeoutError()), \
                patch.object(self.pub, "_restore_host_state") as restore:
            self.assertEqual(self.publish(), 1)
            restore.assert_not_called()

        def drain(cfg, callback):
            with self.assertRaises(OSError):
                callback()
            self.assertEqual(os.readlink(self.current), self.old.name)
            self.assertFalse((self.plugins / "bbx-runtime").is_symlink())
            raise RuntimeError("switch failed")

        (self.plugins / "bbx-conductor").mkdir()
        with patch.object(self.pub, "drain_under_launch_lock", drain):
            self.assertEqual(self.publish(), 1)
        self.assertIn("switch failed", self.errors.getvalue())
        self.smoke.assert_not_called()

    def test_retention_and_readonly_cleanup(self):
        stable = self.releases / ("b" * 40)
        stable.mkdir()
        self.pub.STABLE_RELEASES = (*STABLE_RELEASES, stable.name)
        history = [self.releases / f"{i:064x}" for i in range(9)]
        outside = self.cfg.parent / "outside"
        outside.mkdir(mode=0o555)
        for i, path in enumerate(history):
            nested = path / "nested"
            nested.mkdir(parents=True)
            (nested / "link").symlink_to(outside)
            nested.chmod(0o555)
            path.chmod(0o555)
            os.utime(path, (100 + i, 100 + i))
        os.utime(self.old, (1, 1))
        alias = self.releases / ("c" * 40)
        alias.symlink_to(outside)
        (self.plugins / "bbx-runtime").symlink_to(history[0] / "nested")
        with file_lock(self.releases / f".build-{history[1].name}.lock"):
            self.assertEqual(self.publish(), 0, self.errors.getvalue())
        self.assertEqual(self.current.resolve(), self.new)
        self.assertTrue(self.old.exists() and alias.is_symlink())
        self.assertEqual([p for p in history if p.exists()], history[1:2])
        self.assertTrue(stable.is_dir())
        self.assertFalse(list(self.releases.glob(".trash-*")))
        self.assertEqual(outside.stat().st_mode & 0o200, 0)

    @unittest.skipUnless(Path("/usr/sbin/lsof").exists(), "requires system lsof")
    def test_occ_timeout_identifies_child(self):
        self.cfg.mkdir()
        lock = self.cfg / self.pub.OCC_WRITERS_LOCK
        code = (
            "import fcntl, sys; f = open(sys.argv[1], 'w'); "
            "fcntl.flock(f, fcntl.LOCK_SH); print('ready', flush=True); sys.stdin.read()"
        )
        with subprocess.Popen([sys.executable, "-c", code, str(lock), "private-arg"],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
            self.assertEqual(child.stdout.readline(), b"ready\n")
            with patch.object(self.pub.time, "monotonic", side_effect=[0, 16]):
                with self.assertRaisesRegex(RuntimeError, f"pid={child.pid} command=.*lock=") as error:
                    with self.pub._drain_occ(self.cfg):
                        self.fail("writer still active")
            self.assertNotIn("private-arg", str(error.exception))
