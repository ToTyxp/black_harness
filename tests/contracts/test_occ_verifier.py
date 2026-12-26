"""Host verification checks out the committed tree and isolates execution."""

from contextlib import suppress
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from textwrap import dedent
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from boxes.worktree_occ import _verify
from tests.contracts._occ_test_base import OccTestBase


class OccVerifierExam(OccTestBase):
    def test_verify_runs_committed_tree_in_writable_ephemeral_checkout(self):
        frozen = (
            'test -d .git && git diff --exit-code HEAD && test -f base.txt '
            '&& printf cache > local-cache.tmp '
            '&& printf scratch > "$TMPDIR/check" '
            '&& test "$HOME" = "$TMPDIR"'
        )
        verify = _verify.verify(self.repo, self.base, frozen)
        self.assertTrue(verify.ok, verify)
        self.assertFalse((self.repo / "local-cache.tmp").exists())

    def test_successful_shell_exit_kills_background_process(self):
        pid_file = self.root / "background.pid"
        frozen = f"trap '' TERM; sleep 30 & echo $! > {shlex.quote(str(pid_file))}; exit 0"
        result = _verify.verify(self.repo, self.base, frozen)
        pid = int(pid_file.read_text())
        self.assertGreater(pid, 0)
        deadline = monotonic() + 2
        while monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            sleep(0.01)
        else:
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
            self.fail(f"Background process {pid} survived a successful verification")
        self.assertTrue(result.ok, result)

    def test_verifier_signals_stop_the_process_group(self):
        script = dedent("""\
            from pathlib import Path
            import signal
            import subprocess
            import sys
            from boxes.worktree_occ import _verify

            wait = subprocess.Popen.wait

            def notify_wait(process, timeout=None):
                # _execute has entered the try block that cleans up the process group.
                Path(sys.argv[3]).touch()
                return wait(process, timeout=timeout)

            subprocess.Popen.wait = notify_wait
            previous = signal.getsignal(signal.SIGTERM)
            try:
                _verify._execute(Path(sys.argv[1]), Path(sys.argv[1]), sys.argv[2], sys.stdout)
            finally:
                assert signal.getsignal(signal.SIGTERM) == previous
                print("Handler restored", flush=True)
        """)
        for sig in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(sig=sig):
                ready = self.root / f"verify-child-{sig.name}"
                waiting = self.root / f"verify-parent-{sig.name}"
                # The shell and its descendant hold the output pipe and ignore SIGTERM.
                frozen = f"trap '' TERM; sleep 30 & child=$!; echo $$ > {shlex.quote(str(ready))}; wait \"$child\""
                with subprocess.Popen([sys.executable, "-B", "-c", script, str(self.root), frozen, str(waiting)],
                                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as parent:
                    try:
                        deadline = monotonic() + 5
                        while not (waiting.is_file() and ready.is_file() and ready.stat().st_size) and monotonic() < deadline:
                            sleep(0.01)
                        self.assertTrue(ready.is_file() and ready.stat().st_size, "Verifier did not start")
                        self.assertTrue(waiting.is_file(), "Verifier did not enter process.wait")
                        parent.send_signal(sig)
                        output, _ = parent.communicate(timeout=5)
                    except BaseException:
                        if ready.is_file() and (group := ready.read_text().strip()):
                            with suppress(ProcessLookupError):
                                os.killpg(int(group), signal.SIGKILL)
                        parent.kill()
                        parent.communicate()
                        raise
                self.assertNotEqual(parent.returncode, 0)
                self.assertIn(b"Handler restored", output)

    def test_verify_toolchain_cache_and_vacuous_output(self):
        command_line = (
            'test "$PORT" = 0 && test "$HOME" = "$TMPDIR" '
            '&& test -d "$CARGO_TARGET_DIR" && test -d "$UV_CACHE_DIR" '
            '&& test -d "$PIP_CACHE_DIR" && test -d "$GOCACHE" '
            '&& test "${PATH%%:*}" = /caller/bin && test "$RUSTUP_HOME" = /caller/rustup '
            '&& test "$CARGO_HOME" = /caller/cargo'
        )
        with patch.dict("os.environ", {"PATH": f"/caller/bin:{os.environ['PATH']}", "RUSTUP_HOME": "/caller/rustup",
                                       "CARGO_HOME": "/caller/cargo"}):
            result = _verify.verify(self.repo, self.base, command_line)
        self.assertTrue(result.ok, result)
        for output in ("Ran 0 tests in 0.000s", "collected 0 items", "=== no tests ran ===",
                       "No test files found, exiting with code 0", "running 0 tests"):
            with self.subTest(output=output):
                result = _verify.verify(self.repo, self.base, f"printf '%s\\n' '{output}'")
                self.assertEqual(result.reason, "VERIFY_VACUOUS")
        for output in ("running 1 test", "test result: ok. 2 passed"):
            result = _verify.verify(self.repo, self.base, f"printf '%s\\n' 'running 0 tests' '{output}'")
            self.assertTrue(result.ok, result)
        result = _verify.verify(self.repo, self.base, "printf 'no tests ran\\n'; exit 5")
        self.assertEqual(result.reason, "VERIFY_NONZERO_EXIT")

    def test_verify_js_cache_paths_and_pnpm_configuration(self):
        self.enterContext(patch.dict(os.environ, BBX_CACHE_DIR=str(self.root / "cache")))
        cache = self.root / "cache/bbx-verify"
        frozen = (
            'test "$npm_config_cache" = "$1/npm" '
            '&& test "$pnpm_config_store_dir" = "$1/pnpm-store" '
            '&& test "$npm_config_store_dir" = "$pnpm_config_store_dir" '
            '&& test "$YARN_CACHE_FOLDER" = "$1/yarn" '
            '&& test "$YARN_GLOBAL_FOLDER" = "$1/yarn-global"'
        )
        if pnpm := shutil.which("pnpm"):
            frozen += f' && test "$({shlex.quote(pnpm)} config get store-dir)" = "$pnpm_config_store_dir"'
        result = _verify.verify(self.repo, self.base, f"set -- {shlex.quote(str(cache))}; {frozen}")
        self.assertTrue(result.ok, result)
        for name in ("npm", "pnpm-store", "yarn", "yarn-global"):
            self.assertTrue((cache / name).is_dir())
            self.assertEqual(list((cache / name).glob(".write-check-*")), [])

    def test_verify_falls_back_when_an_existing_cache_is_read_only(self):
        self.enterContext(patch.dict(os.environ, BBX_CACHE_DIR=str(self.home / ".cache")))
        read_only = self.home / ".cache/bbx-verify/yarn"
        read_only.mkdir(parents=True)
        read_only.chmod(0o500)
        self.addCleanup(read_only.chmod, 0o700)
        frozen = (
            'test "$CARGO_TARGET_DIR" = "$TMPDIR/cache/cargo-target" '
            '&& test "$npm_config_cache" = "$TMPDIR/cache/npm" '
            '&& test "$pnpm_config_store_dir" = "$TMPDIR/cache/pnpm-store" '
            '&& test "$YARN_CACHE_FOLDER" = "$TMPDIR/cache/yarn" '
            '&& printf writable > "$YARN_CACHE_FOLDER/test"'
        )
        probe = tempfile.NamedTemporaryFile

        def deny_read_only(**kwargs):
            if kwargs["dir"] == read_only:
                raise PermissionError(str(read_only))
            return probe(**kwargs)

        if os.access(read_only, os.W_OK):
            with patch.object(tempfile, "NamedTemporaryFile", side_effect=deny_read_only):
                result = _verify.verify(self.repo, self.base, frozen)
        else:
            result = _verify.verify(self.repo, self.base, frozen)
        self.assertTrue(result.ok, result)


if __name__ == "__main__":
    unittest.main()
