"""Tier-1 worktree OCC exams for dispatch, rounds, and verification."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from textwrap import dedent
from threading import Barrier, Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _delivery, _git, _verify
from boxes.worktree_occ._rounds import WORKER_HARNESS_INSTRUCTIONS
from boxes.worktree_occ.hooks.rules import check_path
from contracts.runner_contract import WORKER_RECEIPT_SCHEMA, TurnRequest, TurnResult
from contracts.worktree_contract import WORK_VERIFY_PASS_TAIL_CHARS
from tests.contracts._occ_test_base import OccTestBase, command, complete, message, parsed_prompt
from vocab import BbxError


class WorktreeOccExam(OccTestBase):
    def test_parallel_rounds_publish_and_fast_forward(self):
        barrier = Barrier(2, timeout=8)
        fenced = []

        def worker(request):
            payload = parsed_prompt(request)
            sid = payload["slice_id"]
            self.assertEqual(request.sandbox, "worktree")
            self.assertEqual(request.instructions, WORKER_HARNESS_INSTRUCTIONS)
            if sid == "one":
                self.assertEqual((request.model, request.effort), ("custom-worker-model", "high"))
            else:
                self.assertEqual((request.model, request.effort), (None, None))
            self.assertEqual(payload["context_refs"], ["base.txt"])
            barrier.wait()
            self.commit(request)
            return complete()

        engine = WorktreeOccEngine(worker, git_fence=fenced.append)
        run = self.init(engine, "one", "two")
        child = Path(run["child_wt"])
        _, state = _git.repository(child)
        self.assertEqual(state.common, self.repo / ".git")
        with state.run_lock("batch"), state.run_lock("batch"):
            self.assertEqual(engine.status(child, "batch")["run"]["base_sha"], self.base)
        with self.verifier(side_effect=self.verify_output), ThreadPoolExecutor(2) as threads:
            first = threads.submit(
                engine.run_slice, self.repo, "batch", "one", model="custom-worker-model", effort="high", auto_stage=True
            )
            second = threads.submit(engine.run_slice, child, "batch", "two", auto_stage=True)
            results = [future.result(timeout=20) for future in (first, second)]
        for result in results:
            self.assertTrue(result["staged"], result)
            self.assertEqual(command(self.repo, "rev-parse", result["staged_ref"]).stdout.strip(),
                             result["staged_oid"])
            self.assertTrue(any(path.name == "step-repo.git" for path in fenced))
        state_root = self.repo / ".git" / "bbx"
        for lock in (".policy.lock", "runs/batch.lock", "slices/batch__one.lock", "slices/batch__two.lock"):
            self.assertTrue((state_root / lock).is_file())

        landed = engine.land_batch(child, "batch")
        self.assertEqual(landed, engine.land_batch(self.repo, "batch"))
        self.assertEqual(len(landed["commit_map"]), 2)
        self.assertEqual(command(child, "status", "--porcelain").stdout, "")
        self.assertTrue((child / "src/two.txt").is_file())
        self.assertFalse((self.repo / "src/two.txt").exists())
        merged = engine.merge_main(child, "feat/delivery", landed["landed_oid"], cleanup=True)
        self.assertEqual(merged["main_before"], self.base)
        self.assertEqual(merged["main_after"], landed["landed_oid"])
        self.assertEqual(merged["run_ids"], ["batch"])
        self.assertEqual(json.loads(Path(merged["merge_record"]).read_bytes())["main_after"], landed["landed_oid"])
        self.assertTrue((self.repo / "src/one.txt").is_file())
        self.assertEqual(command(self.repo, "status", "--porcelain").stdout, "")
        self.assertFalse(child.exists())
        self.assertEqual(merged, engine.merge_main(self.repo, "feat/delivery", landed["landed_oid"]))
        self.assertEqual(len(engine.gc(self.repo, apply=True)["removed_clones"]), 2)

    def test_hooks_and_host_audit_reject_out_of_scope(self):
        def worker(request):
            wt = Path(request.cwd)
            sid = parsed_prompt(request)["slice_id"]
            target = wt / "src/protected.txt"
            target.write_text("changed\n", encoding="utf-8")
            command(wt, "add", "--", "src/protected.txt")
            rejected = command(wt, "commit", "-m", message(sid), check=False)
            self.assertIn("Protected path", rejected.stderr)
            command(wt, "restore", "--staged", "--worktree", "src/protected.txt")
            big = wt / "src/big.bin"
            big.write_bytes(b"x" * (2 * 1024 * 1024 + 1))
            command(wt, "add", "--", "src/big.bin")
            rejected = command(wt, "commit", "-m", message(sid), check=False)
            self.assertIn("exceeds 2 MiB", rejected.stderr)
            command(wt, "rm", "-f", "--", "src/big.bin")
            (wt / "src/valid.txt").write_text("sample", encoding="utf-8")
            command(wt, "add", "--", "src/valid.txt")
            rejected = command(wt, "commit", "-m", f"feat({sid}): Missing body", check=False)
            self.assertIn("requires Intent", rejected.stderr)
            rejected = command(wt, "commit", "-m", message(sid) + "\n\nBBX-Run: wrong", check=False)
            self.assertIn("trailers must match", rejected.stderr)
            accepted = command(wt, "commit", "-m", message(sid))
            self.assertEqual(accepted.returncode, 0)
            self.assertIn("BBX-Run: batch\nBBX-Slice: guarded\nBBX-Round: r1",
                          command(wt, "log", "-1", "--format=%B").stdout)
            (wt / "base.txt").write_text("outside scope", encoding="utf-8")
            command(wt, "add", "--", "base.txt")
            rejected = command(wt, "commit", "-m", message(sid), check=False)
            self.assertIn("outside allowed", rejected.stderr)
            command(wt, "commit", "--no-verify", "-m",
                    message(sid) + "\n\nBBX-Run: batch\nBBX-Slice: guarded\nBBX-Round: r1")
            return complete()

        engine = WorktreeOccEngine(worker)
        self.init(engine, "guarded")
        with self.verifier(side_effect=self.verify_output) as execute:
            result = engine.run_slice(self.repo, "batch", "guarded", auto_stage=True)
        self.assertEqual(result["reason"], "GIT_FENCE_DENY", result)
        self.assertIn("outside allowed", result["failure"]["error"])
        execute.assert_not_called()
        with self.assertRaisesRegex(BbxError, "guarded"):
            engine.stage_slice(self.repo, "batch", "guarded")

    def test_verify_runs_committed_tree_in_writable_ephemeral_checkout(self):
        frozen = (
            'test ! -e .git && test -f base.txt '
            '&& printf cache > local-cache.tmp '
            '&& printf scratch > "$TMPDIR/check" '
            '&& test "$HOME" = "$TMPDIR"'
        )
        verify = _verify.verify(self.repo, self.base, frozen)
        self.assertTrue(verify["ok"], verify)
        self.assertFalse((self.repo / "local-cache.tmp").exists())

    def test_verifier_signals_stop_the_process_group(self):
        script = dedent("""\
            from pathlib import Path
            import signal
            import sys
            from boxes.worktree_occ import _verify

            previous = signal.getsignal(signal.SIGTERM)
            try:
                _verify._execute(Path(sys.argv[1]), Path(sys.argv[1]), sys.argv[2], sys.stdout)
            finally:
                assert signal.getsignal(signal.SIGTERM) == previous
                print("Handler restored", flush=True)
        """)
        for sig in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(sig=sig):
                ready = self.root / f"verify-{sig.name}"
                # The shell and its descendant hold the output pipe and ignore SIGTERM.
                frozen = f"trap '' TERM; sleep 30 & child=$!; echo $$ > {shlex.quote(str(ready))}; wait \"$child\""
                with subprocess.Popen([sys.executable, "-B", "-c", script, str(self.root), frozen],
                                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as parent:
                    try:
                        deadline = monotonic() + 5
                        while not (ready.exists() and ready.stat().st_size) and monotonic() < deadline:
                            sleep(0.01)
                        self.assertTrue(ready.is_file() and ready.stat().st_size, "Verifier did not start")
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
        self.assertTrue(result["ok"], result)
        for output in ("Ran 0 tests in 0.000s", "collected 0 items", "=== no tests ran ===",
                       "No test files found, exiting with code 0", "running 0 tests"):
            with self.subTest(output=output):
                result = _verify.verify(self.repo, self.base, f"printf '%s\\n' '{output}'")
                self.assertEqual(result["reason"], "VERIFY_VACUOUS")
        for output in ("running 1 test", "test result: ok. 2 passed"):
            result = _verify.verify(self.repo, self.base, f"printf '%s\\n' 'running 0 tests' '{output}'")
            self.assertTrue(result["ok"], result)
        result = _verify.verify(self.repo, self.base, "printf 'no tests ran\\n'; exit 5")
        self.assertEqual(result["reason"], "VERIFY_NONZERO_EXIT")

    def test_verify_js_cache_paths_and_pnpm_configuration(self):
        cache = self.root / ".cache/bbx-verify"
        frozen = (
            'test "$npm_config_cache" = "$1/npm" '
            '&& test "$pnpm_config_store_dir" = "$1/pnpm-store" '
            '&& test "$npm_config_store_dir" = "$pnpm_config_store_dir" '
            '&& test "$YARN_CACHE_FOLDER" = "$1/yarn" '
            '&& test "$YARN_GLOBAL_FOLDER" = "$1/yarn-global"'
        )
        if pnpm := shutil.which("pnpm"):
            frozen += f' && test "$({shlex.quote(pnpm)} config get store-dir)" = "$pnpm_config_store_dir"'
        with patch.object(Path, "home", return_value=self.root):
            result = _verify.verify(self.repo, self.base, f"set -- {shlex.quote(str(cache))}; {frozen}")
        self.assertTrue(result["ok"], result)
        for name in ("npm", "pnpm-store", "yarn", "yarn-global"):
            self.assertTrue((cache / name).is_dir())
            self.assertEqual(list((cache / name).glob(".write-check-*")), [])

    def test_verify_falls_back_when_an_existing_cache_is_read_only(self):
        read_only = self.root / ".cache/bbx-verify/yarn"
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

        with patch.object(Path, "home", return_value=self.root):
            if os.access(read_only, os.W_OK):
                with patch.object(tempfile, "NamedTemporaryFile", side_effect=deny_read_only):
                    result = _verify.verify(self.repo, self.base, frozen)
            else:
                result = _verify.verify(self.repo, self.base, frozen)
        self.assertTrue(result["ok"], result)

    def test_scope_allows_root_files_with_double_star_and_preserves_protection(self):
        check_path("src/cafe\u0301.py", {"allowed": ["SRC/CAFÉ.PY"], "protected": []})
        check_path("readme.md", {"allowed": ["README.md"], "protected": []})
        scope = {"allowed": ["**"], "protected": ["README.md", "SRC/CAFÉ.PY"]}
        for path in ("Makefile", "src/module.py"):
            check_path(path, scope)
        for path in ("readme.md", "src/cafe\u0301.py"):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "Protected path"):
                check_path(path, scope)
        for path in (".GIT/config", "src/.git/config", ".task-tmp/receipt"):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "Managed metadata"):
                check_path(path, scope)
        with self.assertRaisesRegex(ValueError, "outside allowed"):
            check_path("readme.md", {"allowed": ["*.md"], "protected": []})

    def test_work_lands_single_slice_and_reports_diff_and_assumptions(self):
        session = self.root / "coordinator session"
        session.mkdir()
        (session / "implementation_plan.md").write_text("# Write README\n", encoding="utf-8")

        def worker(request):
            payload = parsed_prompt(request)
            self.assertEqual(payload["agy_session_dir"], str(session))
            self.assertIsInstance(request, TurnRequest)
            self.assertNotIn("agy_session_dir_instructions", payload)
            self.assertEqual(request.instructions.count("strictly read-only references"), 1)
            self.assertNotIn("goal", payload)
            self.assertEqual(request.output_schema, WORKER_RECEIPT_SCHEMA)
            self.assertTrue(all(field["description"] for field in request.output_schema["properties"].values()))
            self.assertEqual((request.model, request.effort), ("exam-model", "high"))
            self.commit(request, destination="README.md")
            return TurnResult(True, 0, worker_state="completed", assumptions=("README is new",))

        engine = WorktreeOccEngine(worker)
        result = engine.work(
            self.repo, branch="delivery", goal="Write README", model="exam-model", effort="high",
            agy_session_dir=str(session), slices=[{"slice_id": "readme", "intent": "Write README",
                                                  "verify_cmd": "test -f README.md", "scope": {"allowed": ["**"]}}],
        )
        self.assertTrue(result["ok"], result)
        self.assertTrue(engine.resolve_child_worktree(self.repo, "delivery").registered)
        self.assertEqual(result["branch"], "feat/delivery")
        self.assertEqual(result["target_ref"], "refs/heads/feat/delivery")
        self.assertEqual(result["base_sha"], self.base)
        child = Path(result["child_wt"])
        self.assertEqual(result["head_sha"], _git.head(child))
        self.assertEqual(result["landed_oid"], result["head_sha"])
        self.assertEqual(result["changed_files"], ["README.md"])
        self.assertIn("README.md", result["diff_stat"])
        self.assertEqual(result["assumptions"], ["README is new"])
        self.assertTrue(result["results"][0]["staged"])
        self.assertEqual(result["land"]["mode"], "handoff")
        self.assertEqual(_git.head(self.repo), self.base)
        self.assertEqual(_delivery.diff_summary(self.repo, self.base, self.base),
                         {"changed_files": [], "diff_stat": ""})

    def test_work_compacts_successful_auto_heal_and_preserves_failed_stage_diagnostics(self):
        tail = "日志" * WORK_VERIFY_PASS_TAIL_CHARS + "last line\n"

        def worker(request):
            wt = Path(request.cwd)
            if parsed_prompt(request)["round_id"] == "r1":
                self.commit(request)
                (wt / "scratch").touch()
            else:
                (wt / "scratch").unlink()
            return complete()

        engine = WorktreeOccEngine(worker)
        publish = _git.publish_ref

        def fail_stage(repo, ref, oid):
            if ref == _git.staged_ref("stage-failure", "heal"):
                raise BbxError("stage", "STAGE_FAILED", "Could not publish staged ref")
            return publish(repo, ref, oid)

        for run_id, ok in (("stage-failure", False), ("recovered", True)):
            with self.subTest(run_id=run_id), patch.object(_git, "publish_ref", side_effect=fail_stage):
                result = engine.work(self.repo, branch="delivery", goal="Heal", run_id=run_id, slices=[{
                    "slice_id": "heal", "intent": "Write a file", "scope": {"allowed": ["src/**"]},
                    "verify_cmd": f"printf '%s' {shlex.quote(tail)}",
                }])
                [row] = result["results"]
                self.assertIs(result["ok"], ok, result)
                self.assertIs(row["ok"], ok)
                self.assertTrue(row["verify"]["ok"], row)
                self.assertNotIn("spec", row)
                self.assertEqual((row["spec_version"], row["auto_heal_from"]), (1, "r1"))
                output = row["verify"]["output_tail"]
                item = engine.status(self.repo, run_id, "heal")["run"]["slices"]["heal"]
                attempt = item["rounds"][-1]
                self.assertEqual(attempt["spec"], item["spec"])
                self.assertEqual(attempt["verify"]["output_tail"], tail)
                self.assertEqual(json.loads(attempt["findings"])["reason"], "CLONE_DIRTY")
                if ok:
                    prefix = "...(truncated)\n"
                    self.assertNotIn("findings", row)
                    self.assertEqual(output, prefix + tail[-(WORK_VERIFY_PASS_TAIL_CHARS - len(prefix)):])
                else:
                    self.assertEqual(row["reason"], "STAGE_FAILED")
                    self.assertEqual(row["findings"], attempt["findings"])
                    self.assertEqual(output, tail)

    def test_work_dispatches_flat_and_nested_specs_with_defaults_and_verify_override(self):
        barrier = Barrier(3, timeout=8)
        default = "test -f base.txt"
        explicit = "test -f src/override.txt"
        session = str(self.root / "session")
        common = {"intent": "Write a file", "acceptance": ["File exists"], "disambiguation": ["Use the slice ID"],
                  "scope": {"allowed": ["src/**"]}}

        def worker(request):
            payload = parsed_prompt(request)
            sid = payload["slice_id"]
            expected = (explicit if sid == "override" else default, session)
            self.assertEqual((payload["verify_cmd"], payload["agy_session_dir"]), expected)
            for key in ("intent", "acceptance", "disambiguation"):
                self.assertEqual(payload[key], common[key])
            barrier.wait()
            self.commit(request)
            return TurnResult(True, 0, worker_state="completed", assumptions=(sid,))

        engine = WorktreeOccEngine(worker)
        slices = [
            {"slice_id": "flat", **common},
            {"slice_id": "nested", "spec": {**common, "verify_cmd": "  ", "agy_session_dir": ""}},
            {"slice_id": "override", "spec": {**common, "verify_cmd": explicit, "agy_session_dir": session}},
        ]
        result = engine.work(self.repo, branch="delivery", goal="Parallel work", slices=slices, head_start_sec=0,
                             default_verify_cmd=default, agy_session_dir=session)
        self.assertTrue(result["ok"], result)
        self.assertEqual([row["slice_id"] for row in result["results"]], ["flat", "nested", "override"])
        self.assertEqual(result["changed_files"], ["src/flat.txt", "src/nested.txt", "src/override.txt"])
        self.assertEqual(result["assumptions"], ["flat", "nested", "override"])
        self.assertEqual(result["coordinator_wakeups"], 3)
        self.assertGreaterEqual(result["batch_wall_ms"], result["critical_path_ms"])
        self.assertGreater(result["parallel_speedup_ratio"], 0)
        self.assertEqual(slices[1]["spec"]["verify_cmd"], "  ")

    def test_work_rejects_slice_overrides_of_the_batch_session(self):
        engine = WorktreeOccEngine(lambda _: self.fail("Unexpected worker"))
        spec = {"intent": "Write a file", "agy_session_dir": str(self.root / "override")}
        for item in ({"slice_id": "flat", **spec}, {"slice_id": "nested", "spec": spec}):
            with self.subTest(slice_id=item["slice_id"]), self.assertRaises(BbxError) as caught:
                engine.work(self.repo, branch="delivery", goal="Work", slices=[item],
                            agy_session_dir=str(self.root / "coordinator"))
            self.assertEqual((caught.exception.phase, caught.exception.code), ("spec", "BAD_SLICE_SPEC"))
        self.assertFalse(engine.resolve_child_worktree(self.repo, "delivery").registered)
        self.assertEqual(engine.status(self.repo)["runs"], [])

    def test_work_rejects_multislice_race_before_initializing(self):
        engine = WorktreeOccEngine(lambda _: self.fail("Unexpected worker"))
        with self.assertRaises(BbxError) as err:
            engine.work(self.repo, branch="delivery", goal="Race", slices=[{"slice_id": "a"}, {"slice_id": "b"}],
                        race=2)
        self.assertEqual((err.exception.phase, err.exception.code, err.exception.exit_code),
                         ("work", "INVALID_RACE_MODE", 2))
        self.assertIsNone(_git.ref_oid(self.repo, "refs/heads/feat/delivery"))

    def test_work_lands_single_slice_race_winner(self):
        def worker(request):
            self.commit(request)
            return complete()

        engine = WorktreeOccEngine(worker)
        result = engine.work(
            self.repo, branch="delivery", goal="Race", race=2, default_verify_cmd="test -f base.txt",
            slices=[{"slice_id": "race", "intent": "Write a file", "scope": {"allowed": ["src/**"]}}],
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(result["results"][0]["race_candidates"]), 2)
        self.assertEqual(result["changed_files"], ["src/race.txt"])

    def test_auto_heal_escalates_effective_effort_and_keeps_session_and_commits(self):
        calls = []

        def worker(request):
            calls.append(request)
            wt = Path(request.cwd)
            if len(calls) == 1:
                self.commit(request)
                (wt / "scratch").touch()
            elif len(calls) == 2:
                (wt / "scratch").unlink()
            return TurnResult(True, 0, session_id=f"session-{len(calls)}" if request.session_id is None
                              else request.session_id, worker_state="completed", metrics={"effort": "high"})

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "heal")
        self.assertNotIn("effort", run["manifest"]["heal"])
        self.assertNotIn("effort", engine.update_spec(self.repo, "batch", "heal", patch={"effort": ""})["spec"])
        with self.assertRaises(BbxError):
            engine.update_spec(self.repo, "batch", "heal", patch={"effort": "invalid"})
        engine.update_spec(self.repo, "batch", "heal", patch={"effort": "medium"})
        result = engine.run_slice(self.repo, "batch", "heal", max_attempts=2)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["auto_healed"])
        self.assertEqual([call.effort for call in calls], ["medium", "xhigh"])
        self.assertEqual(calls[1].session_id, "session-1")
        findings = json.loads(parsed_prompt(calls[1])["findings"])
        self.assertEqual((findings["reason"], findings["round_id"]), ("CLONE_DIRTY", "r1"))
        self.assertEqual(result["delta_commits"], [])
        self.assertEqual(len(result["full_commits"]), 1)
        self.assertTrue(engine.run_slice(self.repo, "batch", "heal", findings="Recheck the commit")["ok"])
        self.assertEqual(calls[2].session_id, "session-1")
        self.assertTrue(engine.run_slice(self.repo, "batch", "heal", findings="Fresh review",
                                         fresh_session=True)["ok"])
        self.assertIsNone(calls[3].session_id)

    def test_race_protects_verifier_cancels_losers_and_recovers_adoption(self):
        barrier = Barrier(3, timeout=12)
        callbacks = []
        original_head = None

        def worker(request):
            if request.cancel_check is None:
                self.commit(request, destination="src/original.txt")
                return TurnResult(True, 0, session_id="original-session", worker_state="completed")
            wt = Path(request.cwd)
            index = int(wt.name.split("-")[1])
            callbacks.append(index)
            self.assertIsNone(request.session_id)
            self.assertEqual(parsed_prompt(request)["expected_head_sha"], original_head)
            barrier.wait()
            if index == 1:
                self.commit(request)
                return TurnResult(True, 0, session_id="temporary-session", worker_state="completed")
            deadline = monotonic() + 12
            while not request.cancel_check() and monotonic() < deadline:
                sleep(0.01)
            self.assertTrue(request.cancel_check())
            self.assertEqual(_git.ref_oid(self.repo, _git.imported_ref("batch", "racer")), original_head)
            return TurnResult(False, 75, reason="CANCELLED")

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "racer", command_line="python3 tests/check.py")
        wt = Path(run["slices"]["racer"]["wt_real"])
        with self.assertRaises(BbxError) as err:
            engine.run_slice(self.repo, "batch", "racer", race=3)
        self.assertEqual(err.exception.code, "UNPROTECTED_VERIFY_TARGET")
        self.assertEqual(callbacks, [])
        self.assertEqual(engine.status(self.repo, "batch")["run"]["slices"]["racer"]["rounds"], [])
        engine.update_spec(self.repo, "batch", "racer", patch={
            "verify_cmd": "test -f base.txt && test ! -e tests/check.py",
            "scope": {"allowed": ["src/**"], "protected": ["tests/**"]},
        })
        original = engine.run_slice(self.repo, "batch", "racer")
        self.assertTrue(original["ok"], original)
        original_head = original["head_sha"]
        rename = Path.rename

        def interrupted(source, target):
            if target == wt and source.name.startswith(".race-"):
                raise KeyboardInterrupt
            return rename(source, target)

        with patch.object(Path, "rename", interrupted), self.assertRaises(KeyboardInterrupt):
            engine.run_slice(self.repo, "batch", "racer", race=3, auto_stage=True)
        pending = engine.status(self.repo, "batch")["run"]["slices"]["racer"]["pending_race"]
        self.assertTrue(Path(pending["backup_dir"]).is_dir())
        self.assertFalse(wt.exists())
        recovered = engine.run_slice(self.repo, "batch", "racer", race=3)
        self.assertTrue(recovered["staged"], recovered)
        self.assertEqual(recovered["race_winner"], 1)
        self.assertEqual([row["reason"] for row in recovered["race_candidates"]], ["", "CANCELLED", "CANCELLED"])
        self.assertEqual(sorted(callbacks), [1, 2, 3])
        self.assertTrue(wt.is_dir())
        self.assertTrue((wt / "src/original.txt").is_file())
        self.assertEqual(recovered["full_commits"][0], original_head)
        self.assertEqual(list(wt.parent.glob(".race-*")), [])
        item = engine.status(self.repo, "batch")["run"]["slices"]["racer"]
        self.assertIsNone(item["pending_race"])
        self.assertIsNone(item["session_id"])

    def test_race_all_blocked_reports_no_reverify_candidate(self):
        def worker(request):
            self.commit(request)
            return TurnResult(True, 0, worker_state="blocked")

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "racer")
        wt = Path(run["slices"]["racer"]["wt_real"])
        result = engine.run_slice(self.repo, "batch", "racer", race=2)
        self.assertEqual(result["reason"], "RACE_NO_WINNER")
        self.assertIn("No race candidate is available for reverify", result["hint"])
        self.assertEqual([row["reason"] for row in result["race_candidates"]], ["WORKER_NOT_COMPLETED"] * 2)
        self.assertEqual(list(wt.parent.glob(".race-*")), [])
        self.assertEqual(_git.head(wt), self.base)
        self.assertIsNone(_git.ref_oid(self.repo, _git.imported_ref("batch", "racer")))
        engine.update_spec(self.repo, "batch", "racer", patch={"verify_cmd": "test -f src/racer.txt"})
        with self.assertRaises(BbxError) as caught:
            engine.reverify_slice(self.repo, "batch", "racer")
        self.assertEqual(caught.exception.code, "NO_COMPLETED_CANDIDATE")

    def test_run_batch_head_start_is_bounded_and_scorecard_preserves_slice_errors(self):
        first = Event()
        siblings = Barrier(2, timeout=12)

        def worker(request):
            sid = parsed_prompt(request)["slice_id"]
            if sid == "head":
                if first.is_set():
                    return complete()
                self.commit(request)
                first.set()
                return TurnResult(True, 0, session_id="head-session", worker_state="completed")
            self.assertTrue(first.is_set())
            siblings.wait()
            if sid == "breaker":
                return TurnResult(False, 75, reason="TURN_LOOP_BREAKER")
            self.commit(request)
            return complete()

        engine = WorktreeOccEngine(worker)
        self.init(engine, "head", "broken", "breaker", "sibling")
        engine.update_spec(self.repo, "batch", "broken", patch={"verify_cmd": ""})
        with self.verifier(side_effect=[5, 0, 0]):
            result = engine.run_batch(self.repo, "batch", head_start_sec=30, auto_stage=True)
        self.assertFalse(result["ok"])
        self.assertEqual([row["slice_id"] for row in result["results"]], ["head", "broken", "breaker", "sibling"])
        self.assertEqual([row["reason"] for row in result["results"]],
                         ["", "SPEC_INCOMPLETE", "TURN_LOOP_BREAKER", ""])
        self.assertEqual(result["loop_breakers_tripped"], 1)
        self.assertEqual(result["auto_healed_slices"], 1)
        self.assertEqual(result["coordinator_wakeups"], 5)
        self.assertGreaterEqual(result["batch_wall_ms"], result["critical_path_ms"])
        self.assertLess(result["batch_wall_ms"], 30000)
        self.assertGreater(result["parallel_speedup_ratio"], 0)


if __name__ == "__main__":
    unittest.main()
