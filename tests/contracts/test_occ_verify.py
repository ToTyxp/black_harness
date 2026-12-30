"""Managed checkout retention and local gate cleanup."""

from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager
import errno
from io import BytesIO
import os
from pathlib import Path
import signal
import subprocess
from threading import Barrier, Event, Lock, current_thread, main_thread
from unittest.mock import Mock, patch

from boxes.worktree_occ import WorktreeOccEngine, _gate_runtime, _verify
from contracts.policies.review_policy import GateExecutionPolicy
from vocab import GATE_SLOTS_SUBDIR, TURN_TIMEOUT_EXIT_CODE
from contracts.ports.worktree_contract import CowHandle
from contracts.primitives import atomic_io
from tests.contracts._occ_test_base import DEFAULT_VERIFY_CMD, OccTestBase, command, commit_paths


class GateAdmissionExam(OccTestBase):
    def test_single_slot_wait_precedes_checkout_and_preserves_execution_budget(self):
        config = self.root / "gate-config"
        engine = WorktreeOccEngine(self.unexpected_worker, config_dir=config)
        policy = GateExecutionPolicy(1, 1, 5, 1)
        sandbox = _verify.cow_sandbox_at
        with ExitStack() as holder, patch.object(_verify, "cow_sandbox_at", wraps=sandbox) as cow, \
                patch.object(_gate_runtime, "monotonic", return_value=0.0) as clock, \
                patch.object(_verify, "time") as phases:
            phases.perf_counter.return_value = 0.0
            holder.enter_context(_gate_runtime.acquire_gate_slot(config, policy))

            def release(delay):
                cow.assert_not_called()
                self.assertGreater(delay, 0)
                clock.return_value = phases.perf_counter.return_value = 2.0
                holder.close()

            with patch.object(_gate_runtime, "sleep", side_effect=release) as pause:
                result = engine.verify_checkout(self.repo, "echo ready", gate_policy=policy)
            pause.assert_called_once()
            cow.assert_called_once()
        self.assertTrue(result.ok, result)
        self.assertIn("ready", result.output_tail)
        self.assertEqual(result.queue_wait_ms, 2000)
        self.assertEqual((result.setup_ms, result.exec_ms, result.postcheck_ms), (0, 0, 0))

    def test_two_slots_allow_overlap_and_queue_timeout_creates_no_checkout(self):
        config = self.root / "gate-config"
        policy = GateExecutionPolicy(1, 2, 1, 2)
        with _gate_runtime.acquire_gate_slot(config, policy), _gate_runtime.acquire_gate_slot(config, policy):
            with patch.object(_verify, "cow_sandbox_at") as cow:
                result = _verify.verify_checkout(self.repo, "true", gate_policy=policy, config_dir=config)
                cow.assert_not_called()
            self.assertEqual((result.ok, result.exit_code, result.reason), (False, TURN_TIMEOUT_EXIT_CODE, "VERIFY_TIMEOUT"))
            self.assertIn("Gate queue timeout", result.output_tail)
            self.assertGreater(result.queue_wait_ms, 0)
            self.assertEqual((result.setup_ms, result.exec_ms, result.postcheck_ms), (0, 0, 0))
        with _gate_runtime.acquire_gate_slot(config, policy) as waited:
            self.assertGreaterEqual(waited, 0)

    def test_reject_symlink_slot_directory(self):
        target = self.root / "redirect"
        target.mkdir()
        (self.root / GATE_SLOTS_SUBDIR).symlink_to(target, target_is_directory=True)
        with self.assertRaises((ValueError, OSError)):
            with _gate_runtime.acquire_gate_slot(self.root, GateExecutionPolicy(1, 2, 1, 1)):
                self.fail("Accepted a symlink slot directory")
        self.assertEqual(list(target.iterdir()), [])

    def test_invalid_policy_is_rejected_before_verification(self):
        for policy in (False, object(), GateExecutionPolicy(True, 2, 1, 1), GateExecutionPolicy(2, 1, 1, 1),
                       GateExecutionPolicy(1, 2, 0, 1), GateExecutionPolicy(1, 2, 1, -1)):
            with self.subTest(policy=policy), patch.object(_verify, "cow_sandbox_at") as cow:
                with self.assertRaises(ValueError):
                    _verify.verify_checkout(self.repo, "true", gate_policy=policy)
                with self.assertRaises(ValueError):
                    _verify.verify_at(self.repo, "true", self.base, _verify.g.MAIN_REF, self.base, gate_policy=policy)
                cow.assert_not_called()


class CowExam(OccTestBase):
    def test_unconfirmed_checkout_survives_exit_and_inner_gate_cleans_up(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        with engine.create_cow_sandbox(self.repo) as handle:
            root = handle.checkout.parent.parent
            self.assertTrue(engine.verify_checkout(handle.checkout, DEFAULT_VERIFY_CMD).ok)
            self.assertEqual(list(root.iterdir()), [handle.checkout.parent])
        self.assertTrue(handle.checkout.is_dir())
        handle.mark_stopped()
        self.assertFalse(handle.checkout.parent.exists())

    def test_cow_released_on_preparation_failure_but_retained_on_unknown_stop(self):
        sandbox = _verify.cow_sandbox_at
        handles = []

        @contextmanager
        def observe(*args, **kwargs):
            with sandbox(*args, **kwargs) as handle:
                self.addCleanup(handle.mark_stopped)
                observed = CowHandle(handle.checkout, Mock(wraps=handle.mark_stopped))
                handles.append(observed)
                yield observed

        with patch.object(_verify, "cow_sandbox_at", new=observe):
            for entry, operation in (("tmp", "mkdir"), ("output", "open")):
                original = getattr(Path, operation)

                def no_space(path, *args, **kwargs):
                    if handles and path == handles[-1].checkout.parent / entry:
                        raise OSError(errno.ENOSPC, f"cannot prepare {entry}")
                    return original(path, *args, **kwargs)

                with self.subTest(entry=entry), patch.object(Path, operation, new=no_space), \
                        patch.object(_verify, "_execute") as execute:
                    before = len(handles)
                    result = _verify.verify_checkout(self.repo, DEFAULT_VERIFY_CMD)
                    self.assertEqual(len(handles), before + 1)
                    execute.assert_not_called()
                    self.assertEqual(result.reason, "VERIFY_SETUP_FAILED")
                    self.assertIn(f"cannot prepare {entry}", result.output_tail)
                    handles[-1].mark_stopped.assert_called_once_with()
                    self.assertFalse(handles[-1].checkout.parent.exists())

            with patch.object(_verify, "_execute", return_value=0) as execute:
                result = _verify.verify_checkout(self.repo, DEFAULT_VERIFY_CMD)
                execute.assert_called_once()
            self.assertTrue(result.ok, result)
            handles[-1].mark_stopped.assert_called_once_with()
            self.assertFalse(handles[-1].checkout.parent.exists())

            with patch.object(_verify, "_execute", side_effect=OSError("stop unconfirmed")) as execute:
                result = _verify.verify_checkout(self.repo, DEFAULT_VERIFY_CMD)
                execute.assert_called_once()
            self.assertEqual(result.reason, "VERIFY_EXECUTION_FAILED")
            handles[-1].mark_stopped.assert_not_called()
            self.assertTrue(handles[-1].checkout.is_dir())
            handles[-1].mark_stopped()
            self.assertFalse(handles[-1].checkout.parent.exists())

    def test_quoted_paths_match_whole_existing_files_only(self):
        names = ("src/plain.py", "src/report(1).py", "src/two words.py", "src/[route].py")
        (self.repo / "src").mkdir(exist_ok=True)
        for name in names:
            (self.repo / name).touch()
        (self.repo / "src/escape").symlink_to(self.root / "outside")
        (self.root / "outside").touch()
        prefix = self.repo / "src/report"
        for exists in (False, True):
            if exists:
                prefix.touch()
            self.assertEqual(prefix.exists(), exists)
            for quote in ('"', "'"):
                with self.subTest(prefix=exists, quote=quote):
                    tokens = (*names, "src/report(2).py", "src/escape", "src", "../outside")
                    output = " ".join(f"{quote}{name}{quote}" for name in tokens)
                    facts = _verify._log_facts(BytesIO(output.encode()), self.repo)
                    self.assertEqual(facts, (False, tuple(sorted(names)), 0))
                    split = b" " * (65536 - len('"src/report(')) + f"{quote}src/report(1).py{quote}".encode()
                    self.assertEqual(_verify._log_facts(BytesIO(split), self.repo),
                                     (False, ("src/report(1).py",), 0))
        self.assertEqual(_verify._log_facts(BytesIO(b'"src/report(2).py"'), self.repo), (False, (), 0))

    def test_log_overlap_inside_quotes_does_not_expose_path_prefixes(self):
        (self.repo / "src").mkdir(exist_ok=True)
        (self.repo / "src/report").touch()
        for quote, other in ((b'"', b"'"), (b"'", b'"')):
            with self.subTest(quote=quote):
                # The overlap starts inside the quoted text, before src/report.
                token = quote + b"other src/report(2).py" + quote
                output = b" " * 49147 + token + b" " * 20000
                self.assertEqual(_verify._log_facts(BytesIO(output), self.repo), (False, (), 0))

                # An opposite quote cannot close a span across multiple reads.
                body = quote + b"other " + other + b" " * (2 * 65536) + b"src/report(2).py"
                output = body + quote + b"base.txt"
                self.assertEqual(_verify._log_facts(BytesIO(output), self.repo),
                                 (False, ("base.txt",), 0))
                self.assertEqual(_verify._log_facts(BytesIO(body + b"\nbase.txt"), self.repo),
                                 (False, ("base.txt",), 1))

    def test_candidate_only_git_view_and_route_attribution(self):
        paths = ("app/[[...slug]]/page.tsx", "src/app/[locale]/page.tsx")
        for name in paths:
            path = self.repo / name
            path.parent.mkdir(parents=True)
            path.write_text("route")
        commit_paths(self.repo, "routes", ".")
        head = command(self.repo, "rev-parse", "HEAD").stdout.strip()
        gate = (f'test "$(git rev-parse HEAD)" = {head} && ! git symbolic-ref -q HEAD '
                f'&& ! git cat-file -e {self.base} && test ! -e .git/objects/info/alternates '
                '&& test -z "$(git remote)" && git diff --exit-code HEAD && git ls-files '
                '&& test -d "$GOMODCACHE" && test "$CARGO_TARGET_DIR" = "$TMPDIR/cache/cargo-target"')
        result = _verify.verify(self.repo, head, gate)
        self.assertTrue(result.ok, result)
        self.assertTrue(set(paths).issubset(result.matched_repo_paths))
        self.assertEqual(command(self.repo, "symbolic-ref", "HEAD").stdout.strip(), "refs/heads/main")

    def test_many_builds_one_quiet_template_and_isolates_writers(self):
        (self.repo / "alias").symlink_to("base.txt")
        commit_paths(self.repo, "Link", "alias")
        head = command(self.repo, "rev-parse", "HEAD").stdout.strip()
        barrier = Barrier(2, timeout=15)
        roots = set()
        run = subprocess.run
        packs = []

        def observe(argv, **kwargs):
            if "pack-objects" in argv:
                packs.append(argv)
            return run(argv, **kwargs)

        def check(checkout, writable, frozen, log):
            roots.add(writable)
            self.assertEqual(writable.parent, checkout.parent)
            self.assertTrue((checkout / "alias").is_symlink())
            for path in checkout.rglob("*"):
                if path.is_file():
                    self.assertEqual(path.lstat().st_nlink, 1, path)
            self.assertEqual(command(checkout, "rev-list", "--count", "--all").stdout.strip(), "1")
            self.assertEqual((checkout / ".git/shallow").read_text().strip(), head)
            self.assertNotEqual(command(checkout, "symbolic-ref", "-q", "HEAD", check=False).returncode, 0)
            self.assertNotEqual(command(checkout, "cat-file", "-e", self.base, check=False).returncode, 0)
            self.assertFalse((checkout / ".git/objects/info/alternates").exists())
            self.assertFalse(command(checkout, "remote").stdout)
            if frozen == "dirty":
                (checkout / "base.txt").write_text("changed")
            barrier.wait()
            if frozen == "clean":
                self.assertEqual((checkout / "base.txt").read_text(), "base\n")
            return 0

        with patch.object(subprocess, "run", new=observe), self.verifier(side_effect=check):
            results = _verify.verify_many(self.repo, head, ["dirty", "clean", "dirty"], max_parallel=2)
        self.assertEqual(list(results), ["clean", "dirty"])
        self.assertTrue(results["clean"].ok, results)
        self.assertEqual(results["dirty"].reason, "VERIFY_CHECKOUT_CHANGED")
        self.assertEqual(len(roots), 2)
        self.assertFalse(any(root.exists() for root in roots))
        self.assertEqual(len(packs), 1)
        self.assertIn("-q", packs[0])

    def test_clone_removes_partial_copy_before_independent_fallback(self):
        source, target = self.root / "source", self.root / "copy"
        source.mkdir()
        (source / "file").write_text("original")
        (source / "link").symlink_to("file")

        def failed(argv, **kwargs):
            self.assertEqual(argv, ["/bin/cp", "-cRP", str(source), str(target)])
            target.mkdir()
            (target / "partial").touch()
            return subprocess.CompletedProcess(argv, 1)

        with patch.object(_verify.sys, "platform", "darwin"), patch.object(subprocess, "run", new=failed):
            _verify._clone_checkout(source, target)
        self.assertFalse((target / "partial").exists())
        self.assertTrue((target / "link").is_symlink())
        self.assertEqual((target / "file").stat().st_nlink, 1)
        (target / "file").write_text("copy")
        self.assertEqual((source / "file").read_text(), "original")

    def test_empty_single_template_failure_and_serial_policy(self):
        with patch.object(_verify, "_clone_checkout") as clone:
            self.assertEqual(_verify.verify_many(self.repo, self.base, []), {})
            result = _verify.verify_many(self.repo, self.base, [DEFAULT_VERIFY_CMD] * 2)[DEFAULT_VERIFY_CMD]
            self.assertTrue(result.ok)
            clone.assert_not_called()
        with patch.object(_verify, "_checkout", side_effect=ValueError("bad tree")) as build:
            failed = _verify.verify_many(self.repo, self.base, ["b", "a"])
            build.assert_called_once()
        self.assertEqual([r.reason for r in failed.values()], ["VERIFY_SETUP_FAILED"] * 2)
        workers = set()

        def check(*args):
            workers.add(current_thread())
            return 0

        with patch.object(_verify, "get_max_parallel_verifies", return_value=1), self.verifier(side_effect=check):
            results = _verify.verify_many(self.repo, self.base, ["b", "a", "c"])
        self.assertEqual(len(workers), 1)
        for item in [result, *results.values(), _verify.verify_checkout(self.repo, DEFAULT_VERIFY_CMD)]:
            self.assertTrue(item.ok, item)
            self.assertEqual(item.queue_wait_ms, 0)
            for value in (item.setup_ms, item.exec_ms, item.postcheck_ms):
                self.assertIs(type(value), int)
                self.assertGreaterEqual(value, 0)
            self.assertGreater(item.setup_ms, 0)

    def test_interruption_broadcasts_before_join_and_restores_handlers(self):
        register = _verify._ProcessGroups.register
        send = _verify._signal_group
        for sig, error in ((signal.SIGTERM, SystemExit), (signal.SIGINT, KeyboardInterrupt)):
            with self.subTest(sig=sig):
                previous = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
                ready = Event()
                lock = Lock()
                workers = {}
                broadcasts = []
                entered = False

                def registered(groups, pid):
                    register(groups, pid)
                    with lock:
                        workers[pid] = current_thread()
                        if len(workers) == 2:
                            ready.set()

                def observe(pid, signum):
                    broadcasts.append((pid, signum, current_thread()))
                    send(pid, signum)

                def interrupt(pending, **kwargs):
                    nonlocal entered
                    self.assertIs(current_thread(), main_thread())
                    if not entered:
                        entered = True
                        self.assertTrue(ready.wait(15), "both verification groups must be registered")
                        self.assertIsNot(signal.getsignal(sig), previous[sig])
                        # Deliver on the protected main thread while both sessions are live.
                        signal.raise_signal(sig)
                    return wait(pending, **kwargs)

                with patch.object(_verify._ProcessGroups, "register", new=registered), \
                        patch.object(_verify, "_signal_group", new=observe), \
                        patch.object(_verify, "wait", new=interrupt), self.assertRaises(error) as caught:
                    _verify.verify_many(self.repo, self.base, ["exec sleep 30", "exec sleep 31"], max_parallel=2)
                self.assertTrue(entered)
                if sig == signal.SIGTERM:
                    self.assertEqual(caught.exception.code, 128 + sig)
                self.assertEqual([s for _, s, _ in broadcasts], [signal.SIGTERM] * 2 + [signal.SIGKILL] * 2)
                for sent in (signal.SIGTERM, signal.SIGKILL):
                    self.assertEqual({pid for pid, s, t in broadcasts if s == sent and t is main_thread()}, set(workers))
                for pid, thread in workers.items():
                    self.assertFalse(thread.is_alive())
                    with self.assertRaises(ProcessLookupError):
                        os.killpg(pid, 0)
                self.assertEqual({s: signal.getsignal(s) for s in previous}, previous)

    def test_interruption_cleanup_error_matrix(self):
        for sig in (signal.SIGTERM, signal.SIGINT):
            for phase in (signal.SIGTERM, signal.SIGKILL):
                for position in (0, 1):
                    for failure in (PermissionError, OSError, ProcessLookupError, None):
                        with self.subTest(sig=sig, phase=phase, position=position, failure=failure):
                            self._check_interrupted_batch(sig, phase, position, failure)

    def _check_interrupted_batch(self, sig, phase, position, failure):
        previous = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
        groups = _verify._ProcessGroups()
        ready = Barrier(3, timeout=15)
        release = Event()
        workers = {}
        broadcasts = []
        shutdown_calls = []
        pids = {"a": 101, "b": 202}
        errors = {PermissionError: errno.EPERM, OSError: errno.EIO, ProcessLookupError: errno.ESRCH}

        def check(template, oid, cmd, registry, template_ms):
            pid = pids[cmd]
            registry.register(pid)
            workers[pid] = current_thread()
            ready.wait()
            release.wait(15)
            registry.finish(pid)

        def interrupt(pending, **kwargs):
            ready.wait()
            self.assertEqual(groups.active, set(pids.values()))
            self.assertIsNot(signal.getsignal(sig), previous[sig])
            signal.raise_signal(sig)
            return set(), pending

        def send(pid, sent):
            index = sum(s == sent for _, s in broadcasts)
            broadcasts.append((pid, sent))
            if sent == phase and index == position and failure is not None:
                raise failure(errors[failure], "injected group failure")

        with ThreadPoolExecutor(max_workers=2) as pool:
            shutdown = pool.shutdown

            def join(*args, **kwargs):
                shutdown_calls.append((args, kwargs, list(broadcasts)))
                release.set()
                shutdown(*args, **kwargs)

            noisy = failure in (PermissionError, OSError)
            capture = self.assertLogs if noisy else self.assertNoLogs
            expected = SystemExit if sig == signal.SIGTERM else KeyboardInterrupt
            with patch.object(_verify, "_checkout"), \
                    patch.object(_verify, "_ProcessGroups", return_value=groups), \
                    patch.object(_verify, "ThreadPoolExecutor", return_value=pool), \
                    patch.object(pool, "shutdown", new=join), \
                    patch.object(_verify, "_private_check", new=check), \
                    patch.object(_verify, "wait", new=interrupt), \
                    patch.object(os, "killpg", new=send), capture(level="WARNING") as logs:
                try:
                    with self.assertRaises(expected) as caught:
                        _verify.verify_many(self.repo, self.base, list(pids), max_parallel=2)
                    if sig == signal.SIGTERM:
                        self.assertEqual(caught.exception.code, 143)
                    self.assertTrue(groups.stopped)
                    self.assertFalse(groups.active)
                    self.assertEqual(set(workers), set(pids.values()))
                    self.assertFalse(any(thread.is_alive() for thread in workers.values()))
                    self.assertEqual({s: signal.getsignal(s) for s in previous}, previous)
                    order = [pid for pid, sent in broadcasts if sent == signal.SIGTERM]
                    self.assertCountEqual(order, pids.values())
                    sequence = [(pid, sent) for sent in (signal.SIGTERM, signal.SIGKILL) for pid in order]
                    self.assertEqual(broadcasts, sequence)
                    self.assertEqual(shutdown_calls, [((), {"wait": True, "cancel_futures": True}, sequence)])
                    if noisy:
                        self.assertEqual(len(logs.output), 1)
                        for evidence in (str(order[position]), phase.name, "injected group failure"):
                            self.assertIn(evidence, logs.output[0])
                finally:
                    # Drain even a broken implementation before removing the signal mocks.
                    release.set()
                    shutdown(wait=True, cancel_futures=True)
                    for sent, handler in previous.items():
                        signal.signal(sent, handler)

    def test_finish_and_late_registration_record_each_cleanup_failure(self):
        groups = _verify._ProcessGroups()
        broadcasts = []

        def denied(pid, sig):
            broadcasts.append((pid, sig))
            raise PermissionError(errno.EPERM, "group denied")

        with patch.object(os, "killpg", new=denied), self.assertLogs(level="WARNING") as logs:
            groups.register(101)
            groups.finish(101)
            self.assertFalse(groups.active)
            groups.cancel()
            groups.register(202)
            groups.finish(202)
            self.assertFalse(groups.active)
        self.assertEqual(broadcasts, [(101, signal.SIGKILL), (202, signal.SIGTERM), (202, signal.SIGKILL)])
        self.assertEqual(len(logs.output), len(broadcasts))
        for message, (pid, sig) in zip(logs.output, broadcasts):
            for evidence in (str(pid), sig.name, "group denied"):
                self.assertIn(evidence, message)

    def test_interrupt_survives_cancel_and_shutdown_exceptions(self):
        for sig, expected in ((signal.SIGTERM, SystemExit), (signal.SIGINT, KeyboardInterrupt)):
            with self.subTest(sig=sig):
                previous = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}

                def interrupt(pending, **kwargs):
                    signal.raise_signal(sig)
                    return set(), pending

                with patch.object(_verify, "_checkout"), patch.object(_verify, "wait", new=interrupt), \
                        patch.object(_verify._ProcessGroups, "cancel", side_effect=OSError("cancel")) as cancel, \
                        patch.object(_verify, "ThreadPoolExecutor") as executor:
                    pool = executor.return_value
                    pool.shutdown.side_effect = OSError("shutdown")
                    try:
                        with self.assertRaises(expected) as caught:
                            _verify.verify_many(self.repo, self.base, ["a", "b"], max_parallel=2)
                        if sig == signal.SIGTERM:
                            self.assertEqual(caught.exception.code, 143)
                        cancel.assert_called_once_with()
                        pool.shutdown.assert_called_once_with(wait=True, cancel_futures=True)
                        self.assertEqual({s: signal.getsignal(s) for s in previous}, previous)
                    finally:
                        for sent, handler in previous.items():
                            signal.signal(sent, handler)

    def test_changed_gate_evidence_has_one_preview(self):
        for change in ("echo change >base.txt", "git rm --cached base.txt",
                       "git symbolic-ref HEAD refs/heads/new", "git update-index --skip-worktree base.txt"):
            with self.subTest(change=change):
                result = _verify.verify(self.repo, self.base, f'printf "%50000s" x && {change}')
                self.assertEqual(result.reason, "VERIFY_CHECKOUT_CHANGED")
                self.assertEqual(result.output_tail.count("[... elided"), 1)
                self.assertEqual((self.repo / "base.txt").read_text(), "base\n")

    def test_cleanup_error_preserves_gate_verdict(self):
        remove = atomic_io.rmtree_owned

        def cleanup(root):
            remove(root)
            raise PermissionError("cleanup failure")

        with patch.object(atomic_io, "rmtree_owned", cleanup), self.assertLogs(level="WARNING"):
            result = _verify.verify_checkout(self.repo, DEFAULT_VERIFY_CMD)
        self.assertTrue(result.ok, result)

    def test_path_and_evidence_survive_log_read_boundaries(self):
        log = BytesIO(b" " * (65536 - 3) + b"base.txt\n" + b" " * (65536 - 5) + b"[no test files]\n")
        self.assertEqual(_verify._log_facts(log, self.repo), (True, ("base.txt",), 2))

    def test_summary_requires_real_word_boundaries_across_bounded_reads(self):
        class BoundedLog(BytesIO):
            def readline(self, size=-1):
                if not 0 < size <= 65536:
                    raise AssertionError(f"unbounded log read: {size}")
                return super().readline(size)

        for summary, prior in ((b"no tests ran", b""), (b"Ran 0 tests", b""),
                               (b"3 passed", b"no tests ran\n"), (b"Ran 1 test", b"no tests ran\n")):
            for offset in (-1, 0, 1):
                for suffix in (b"x" * 9, b" " * 9, b"", b"\n"):
                    with self.subTest(summary=summary, offset=offset, suffix=suffix):
                        padding = b" " * (65536 + offset - len(summary))
                        output = prior + padding + summary + suffix
                        complete = not suffix.startswith(b"x")
                        expected = complete if not prior else not complete
                        self.assertEqual(_verify._log_facts(BoundedLog(output), self.repo),
                                         (expected, (), output.count(b"\n")))
                # A retained suffix can start in the middle of a word too.
                padding = b"x" * (65536 - _verify._LOG_OVERLAP + offset)
                output = prior + padding + summary + b" " * (3 * 65536)
                self.assertEqual(_verify._log_facts(BoundedLog(output), self.repo),
                                 (bool(prior), (), prior.count(b"\n")))

    def test_go_package_verdict_waits_for_the_end_of_the_line(self):
        prefix = b"?\tpkg/a\t[no test files]\nok\tpkg/b\t0.01s "
        for padding in (0, 65530, 3 * 65536):
            output = prefix + b" " * padding + b"[no tests to run]"
            with self.subTest(padding=padding):
                self.assertEqual(_verify._log_facts(BytesIO(output), self.repo), (True, (), 1))
                self.assertEqual(_verify._log_facts(BytesIO(output + b"\nok\tpkg/c\t0.1s"), self.repo),
                                 (False, (), 2))

    def test_explicit_zero_without_any_positive_evidence(self):
        for output, vacuous in (("? pkg [no test files]", True), ("cargo check", False),
                                ("? pkg [no test files]\nok pkg/sub 0.3s", False),
                                ("? pkg [no test files]\nok pkg/sub 0.3s [no tests to run]", True),
                                ("ok pkg/a 0.1s [no tests to run]\nok pkg/b (cached) [no tests to run]", True),
                                ("ok pkg/a 0.1s\nok pkg/b 0.2s [no tests to run]\n? pkg/c [no test files]", False),
                                ("Ran 0 tests\nRan 1 test in 0.5s", False),
                                ("no tests ran\n3 passed", False)):
            with self.subTest(output=output):
                result = _verify.verify(self.repo, self.base, f"printf '%s\\n' '{output}'")
                self.assertEqual(result.vacuous, vacuous, result)
                self.assertEqual(result.ok, not vacuous, result)
