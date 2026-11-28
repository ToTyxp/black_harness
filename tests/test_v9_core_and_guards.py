"""Exercise V9 ledger, Git object flow, Seatbelt verification, and host approval."""

import ast
import copy
from datetime import datetime, timedelta
import errno
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

PLUGIN = Path(__file__).resolve().parents[1] / "plugin"
sys.path[:0] = [str(PLUGIN), str(PLUGIN / "scripts"), str(PLUGIN / "runtime")]

import bbx_git
import bbx_ledger
import bbx_schema
import plugin_hook
from bbx_hook_events import classify_post_tool
from guards import git_fence, policy, shell_guard
from guards.bbx_cli_spec import parse_bbx_subcommand_args
from guards.defaults import DEFAULT_WORKSPACE_AUTOPILOT, DEFAULT_WORKSPACE_PAUSED
from guards.pool_approval import PERMISSIONS, ApprovalPolicy, operation


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], stderr=subprocess.PIPE).decode().strip()


def card(slice_id, body=""):
    return (
        f"fix({slice_id}): Change source\n\nIntent: Track the change\n"
        f"Approach: Update the fixture\nVerify: Smoke check\n{body}"
    )


class RepoFixture(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="bbx-v9-")
        self.addCleanup(scratch.cleanup)
        root = self.root = Path(scratch.name).resolve()
        self.repo = root / "repo"
        self.repo.mkdir()
        self.config = root / "config"
        self.config.mkdir()
        self.enterContext(patch.dict(os.environ, {"CODEX_BLACKBOX_CONFIG_DIR": str(self.config)}))
        self.enterContext(patch.object(bbx_git, "RUNS", root / "managed"))
        git(self.repo, "init", "-q", "-b", "main", "--template=")
        git(self.repo, "config", "user.name", "BBX Sol")
        git(self.repo, "config", "user.email", "sol@bbx.local")
        (self.repo / "source.txt").write_text("pinned content\n")
        git(self.repo, "add", "source.txt")
        git(self.repo, "commit", "-qm", "base")
        self.base = git(self.repo, "rev-parse", "HEAD")
        self.scope = {"allowed": ["source.txt", "second.txt", "third.txt"], "protected": []}


class ReleasePayloadTests(unittest.TestCase):
    def test_archived_doctor_skill_is_absent(self):
        path = PLUGIN / "skills_archived/bbx-doctor/SKILL.md.disabled"
        self.assertFalse(os.path.lexists(path))


class CoreLogicTests(unittest.TestCase):
    def test_zero_test_output_recognition(self):
        for line in (b"Ran 0 tests in 0.001s\n", b"\x1b[1mcollected 0 items\x1b[0m\n", b"1..0\n",
                     b"# tests 0\n", "ℹ tests 0\n".encode(), b"i tests 0\n"):
            self.assertTrue(bbx_git._verify_was_vacuous(0, [line]))
            self.assertFalse(bbx_git._verify_was_vacuous(1, [line]))
        self.assertFalse(bbx_git._verify_was_vacuous(0, [b"Ran 1 test in 0.001s\n"]))
        self.assertFalse(bbx_git._verify_was_vacuous(0, [b"TAP version 13\n", b"1..1\n", b"# tests 1\n"]))
        self.assertFalse(bbx_git._verify_was_vacuous(0, ["ℹ tests 1\n".encode()]))

    def test_scope_globs_match_path_components(self):
        for path, pattern, expected in (
            ("packages/api/generated/file.py", "packages/*/generated/**", True),
            ("packages/api/generated", "packages/*/generated/**", True),
            ("packages/api/more/generated/file.py", "packages/*/generated/**", False),
            ("packages/api/nested/file.py", "packages/*/file.py", False),
            ("packages/x.py", "packages/**/[xy].py", True),
            ("packages/api/nested/y.py", "packages/**/[xy].py", True),
            ("packages/api/nested/file.py", "packages/api/", True),
            ("packages-other/file.py", "packages/", False),
        ):
            with self.subTest(path=path, pattern=pattern):
                self.assertEqual(git_fence.match_scope_pattern(path, pattern), expected)

    def test_trailer_block_idempotence_and_duplicates(self):
        ids = {"run_id": "run123", "slice_id": "slice", "round_id": "r2"}
        body = card("slice", "\nBBX-Round: quoted from r1\nThis line is part of the body.\n")
        stamped = git_fence.stamp_round_trailers(body, **ids)
        self.assertTrue(stamped.startswith(body))
        self.assertEqual(git_fence.stamp_round_trailers(stamped, **ids), stamped)
        for bad in (stamped.replace("BBX-Round: r2", "BBX-Round: r1"), stamped + "bbx-round: r2\n"):
            with self.assertRaises(bbx_schema.SchemaError):
                git_fence.stamp_round_trailers(bad, **ids)

    def test_paths_conflict_across_case_folds_and_file_directory_boundaries(self):
        for first, second in (("Module.py", "module.py"), ("Dir/a", "dir/b"), ("folder", "folder/a")):
            used = {}
            bbx_git._check_path_group(used, [first])
            with self.subTest(first=first, second=second), self.assertRaises(bbx_schema.SchemaError):
                bbx_git._check_path_group(used, [second])


class LedgerTests(RepoFixture):
    def test_torn_jsonl_is_repaired_and_projection_is_pure(self):
        repo, run_id, slice_id = self.repo, "run123", "slice"
        ref = "refs/heads/feat/child"

        def append(kind, **payload):
            return bbx_ledger.append_event(repo, run_id, {"type": kind, **payload})

        append("run_created", planned_slices=[slice_id, "pending"], base_sha=self.base,
               target_ref=ref, goal="deliver")
        path = bbx_ledger.run_log_path(repo, run_id)
        self.assertEqual(path.parent, self.repo / ".git/bbx/runs")
        with path.open("ab") as log:
            log.write(b'{"type":"slice_created","wt_real":"\xf0\x9f')
        self.assertEqual(len(bbx_ledger.read_events(repo, run_id)), 1)
        append("slice_created", slice_id=slice_id, wt_real=str(self.root / "wt"), backend="sol")
        append("spec_updated", slice_id=slice_id, spec={"scope": self.scope})
        append("round_started", slice_id=slice_id, round_id="r1", expected_head_sha=self.base)
        head = "b" * 40
        append("round_finished", slice_id=slice_id, round_id="r1", head_sha=head, session_id="session",
               compaction_extensions=1)
        append("slice_staged", slice_id=slice_id, round_id="r1", staged_oid=head, touched_paths=["source.txt"])
        append("batch_landing_prepared", landed_oid=head)
        self.assertEqual(bbx_ledger.load_run_state(repo, run_id)["pending_landing"]["landed_oid"], head)
        append("batch_landed", landed_oid=head, commit_map=[])

        events = bbx_ledger.read_events(repo, run_id)
        before = copy.deepcopy(events)
        state = bbx_ledger.project_run(events)
        projected = state["slices"][slice_id]
        self.assertEqual(state["planned_slices"], [slice_id, "pending"])
        self.assertEqual(state["landed"]["landed_oid"], head)
        self.assertIsNone(state["pending_landing"])
        self.assertEqual(projected["rounds"][0]["head_sha"], head)
        self.assertEqual(projected["staged_round_id"], "r1")
        self.assertEqual(projected["compaction_extensions"], 1)
        self.assertEqual(projected["spec_version"], 2)
        self.assertIsNone(projected["active_round_id"])
        projected["spec"]["scope"]["allowed"].clear()
        self.assertEqual(events, before)

        with self.assertRaisesRegex(bbx_ledger.LedgerError, "already exists"):
            append("run_created", planned_slices=[], base_sha=self.base, target_ref=ref)
        append("slice_recast", slice_id=slice_id)
        append("run_abandoned")
        state = bbx_ledger.load_run_state(repo, run_id)
        self.assertTrue(state["abandoned"])
        self.assertIsNone(state["slices"][slice_id]["staged_oid"])
        self.assertEqual(state["slices"][slice_id]["head_sha"], self.base)

        for ids in ([run_id], ["second-run", run_id]):
            bbx_ledger.write_merge_record(
                repo, verified_sha=head, target_ref=ref, main_before=self.base, main_after=head, run_ids=ids,
            )
        self.assertEqual(bbx_ledger.read_merge_records(repo)[0]["runs"], [run_id, "second-run"])

    def test_slice_lock_and_corrupt_complete_line(self):
        with bbx_ledger.slice_lock(self.repo, "run", "slice"):
            with self.assertRaises(bbx_ledger.LedgerError) as raised:
                with bbx_ledger.slice_lock(self.repo, "run", "slice"):
                    self.fail("The second slice lock should be busy")
            self.assertEqual(raised.exception.code, "SLICE_LOCK_BUSY")
            with bbx_ledger.run_lock(self.repo, "run"):
                pass
        path = bbx_ledger.run_log_path(self.repo, "run")
        path.write_bytes(b'invalid\n{"type":"run_abandoned"}\n')
        with self.assertRaises(bbx_ledger.LedgerError) as raised:
            bbx_ledger.read_events(self.repo, "run")
        self.assertEqual(raised.exception.code, "LEDGER_CORRUPT")

    def test_spec_whitelist_has_no_scope_default(self):
        spec, missing = bbx_ledger.validate_slice_spec({"intent": " x ", "context_refs": [], "mode": "legacy"})
        self.assertEqual(spec, {"intent": "x", "context_refs": []})
        self.assertEqual(set(missing), {"scope", "verify_cmd"})
        self.assertEqual(bbx_ledger.validate_slice_spec({**spec, "scope": {}}), (spec, missing))
        complete, missing = bbx_ledger.validate_slice_spec(
            {**spec, "scope": self.scope, "verify_cmd": "true"}, require_runnable=True,
        )
        self.assertFalse(missing)
        self.assertEqual(complete["scope"], self.scope)

    def test_append_and_replay_compact_rounds_without_copying_history(self):
        def append(kind, **fields):
            return bbx_ledger.append_event(self.repo, "run", {"type": kind, **fields})

        append("run_created", base_sha=self.base, target_ref="refs/heads/feat/test", planned_slices=["slice"])
        append("slice_created", slice_id="slice", wt_real=str(self.root / "wt"))
        receipt = {"state": "completed", "summary": "Delivered", "assumptions": ["fixture"]}
        raw = json.dumps(receipt, indent=2)
        spec = {"intent": "test", "scope": self.scope, "verify_cmd": "true"}
        round_fields = dict(spec=spec, spec_version=2, expected_head_sha=self.base)
        metrics = {"duration_ms": 3}
        expanded = dict(**round_fields, raw_text=raw, worker_state="completed", summary="Legacy summary",
                        turn=dict(metrics=metrics, raw_text=raw, worker_state="completed",
                                  summary=receipt["summary"], assumptions=receipt["assumptions"]))
        serialize = bbx_ledger._serialize_event

        def serialize_before_lock(record):
            self.assertFalse(bbx_ledger._HELD_RUN_LOCKS)
            return serialize(record)

        for round_id, stored_receipt in (("r1", receipt), ("r2", raw), ("r3", receipt)):
            with self.subTest(round_id=round_id):
                append("round_started", slice_id="slice", round_id=round_id, backend="started", **round_fields)
                active = bbx_ledger.load_run_state(self.repo, "run")["slices"]["slice"]
                self.assertEqual(active["backend"], "started")
                finished = dict(slice_id="slice", round_id=round_id, backend="finished",
                                worker_receipt=stored_receipt, turn={"metrics": metrics})
                if round_id == "r3":
                    finished.update(expanded)
                expected = copy.deepcopy(dict(type="round_finished", run_id="run", **finished))
                with (
                    patch.object(bbx_ledger, "deepcopy", side_effect=AssertionError("copied history")),
                    patch.object(bbx_ledger, "_serialize_event", side_effect=serialize_before_lock) as encoder,
                ):
                    appended = append("round_finished", **finished)
                    self.assertEqual(datetime.fromisoformat(appended["ts"]).utcoffset(), timedelta(0))
                    self.assertEqual({key: value for key, value in appended.items() if key != "ts"}, expected)
                    encoder.assert_called_once()
                events = bbx_ledger.read_events(self.repo, "run")
                self.assertEqual(events[-1], appended)
                state = bbx_ledger.project_run(events)["slices"]["slice"]
                self.assertEqual(state["backend"], "finished")
                projected = state["rounds"][-1]
                self.assertEqual(projected["worker_state"], "completed")
                self.assertEqual(projected["summary"], finished.get("summary", receipt["summary"]))
                for key, value in round_fields.items():
                    self.assertEqual(projected[key], value)
                self.assertEqual(projected["assumptions"], ["fixture"])
                projected["assumptions"].append("edited projection")
                self.assertEqual(projected["turn"]["assumptions"], ["fixture"])
                projected["turn"]["assumptions"].append("edited turn")
                if isinstance(stored_receipt, dict):
                    self.assertEqual(projected["worker_receipt"]["assumptions"], ["fixture"])

    def test_failed_round_preserves_slice_head_and_session(self):
        rows = [
            dict(type="run_created", run_id="run", planned_slices=["slice"], base_sha=self.base,
                 target_ref="refs/heads/feat/test"),
            dict(type="slice_created", slice_id="slice", wt_real=str(self.root / "wt"), session_id="session"),
            dict(type="round_started", slice_id="slice", round_id="r1"),
            dict(type="round_finished", slice_id="slice", round_id="r1", compaction_extensions=2),
            dict(type="slice_staged", slice_id="slice", round_id="r1", staged_oid=self.base, touched_paths=[]),
            dict(type="round_started", slice_id="slice", round_id="r2"),
        ]
        for empty_head in (None, ""):
            with self.subTest(head_sha=empty_head):
                failed = dict(type="round_finished", slice_id="slice", round_id="r2", head_sha=empty_head,
                              session_id=None, compaction_extensions=None)
                state = bbx_ledger.project_run([*rows, failed])["slices"]["slice"]
                self.assertEqual(state["backend"], "codex")
                self.assertEqual(state["head_sha"], self.base)
                self.assertEqual(state["session_id"], "session")
                self.assertEqual(state["compaction_extensions"], 2)
                self.assertEqual(state["staged_oid"], self.base)
                self.assertIsNone(state["active_round_id"])

    def test_round_start_projects_backend_and_session_together(self):
        rows = [
            dict(type="run_created", run_id="run", planned_slices=["slice"], base_sha=self.base,
                 target_ref="refs/heads/feat/test"),
            dict(type="slice_created", slice_id="slice", wt_real=str(self.root / "wt"),
                 backend="codex", session_id="old-session"),
        ]
        cases = (
            (dict(backend="gemini", continuation=False, session_id=None), ("gemini", None)),
            (dict(backend="codex", continuation=False, session_id=None), ("codex", None)),
            (dict(backend="gemini"), ("gemini", None)),
            (dict(backend="codex", continuation=True, session_id="continued"), ("codex", "continued")),
        )
        for fields, expected in cases:
            with self.subTest(started=fields):
                started = dict(type="round_started", slice_id="slice", round_id="r1", **fields)
                failed = dict(type="round_finished", slice_id="slice", round_id="r1",
                              backend=fields["backend"], session_id=None, ok=False, phase="preflight")
                for events in ([*rows, started], [*rows, started, failed]):
                    state = bbx_ledger.project_run(events)["slices"]["slice"]
                    self.assertEqual((state["backend"], state["session_id"]), expected)

    def test_spec_omits_null_optional_fields_and_wraps_schema_errors(self):
        spec = dict(intent="inspect", scope=self.scope, verify_cmd="true")
        optional = dict.fromkeys(("context_refs", "objective", "acceptance", "disambiguation", "tradeoff_bias"))
        self.assertEqual(bbx_ledger.validate_slice_spec({**spec, **optional}, require_runnable=True), (spec, []))
        self.assertEqual(bbx_ledger.validate_slice_spec({})[1], ["intent", "scope", "verify_cmd"])
        for invalid in ({"scope": []}, {"scope": None}, {"scope": {"allowed": []}}, {"context_refs": ["../repo"]}):
            with self.subTest(invalid=invalid), self.assertRaises(bbx_ledger.LedgerError) as raised:
                bbx_ledger.validate_slice_spec({**spec, **invalid})
            self.assertEqual(raised.exception.code, "BAD_SLICE_SPEC")


class SeatbeltTests(RepoFixture):
    def require_seatbelt(self):
        probe = subprocess.run(["/usr/bin/sandbox-exec", "-p", "(version 1) (allow default)", "/usr/bin/true"],
                               capture_output=True, text=True)
        if probe.returncode == 71 and "sandbox_apply: Operation not permitted" in probe.stderr:
            self.skipTest("The runner cannot apply a nested Seatbelt profile")
        self.assertEqual(probe.returncode, 0, probe.stderr)

    @unittest.skipUnless(sys.platform == "darwin", "macOS Seatbelt is required")
    def test_real_seatbelt_denies_credentials_and_network_and_only_tmp_is_writable(self):
        self.require_seatbelt()
        fake_home = self.root / "home"
        credentials = fake_home / ".aws/credentials"
        credentials.parent.mkdir(parents=True)
        credentials.write_text("synthetic credentials")
        config_secret = self.config / "private.txt"
        config_secret.write_text("synthetic BBX configuration")
        named_secret = self.root / "auth.json"
        named_secret.write_text("synthetic auth")
        netrc = fake_home / ".netrc"
        netrc.write_text("synthetic netrc")
        other_netrc = self.root / ".netrc"
        other_netrc.write_text("synthetic alternate netrc")
        child_data = bbx_git.child_create(self.repo, "feat/seatbelt")
        child = Path(child_data["child_wt"])
        worker = bbx_git.create_slice_clone(self.repo, run_id="run", slice_id="worker", base_sha=self.base,
                                            target_ref=child_data["target_ref"], scope=self.scope)
        (worker / "source.txt").write_text("uncommitted worker content")
        (self.repo / "source.txt").write_text("dirty caller content")
        script = """
import errno, os, pathlib, socket, subprocess, sys
def denied(action):
    try:
        action()
    except OSError as error:
        assert error.errno in (errno.EPERM, errno.EACCES), error
    else:
        raise AssertionError('Seatbelt allowed a forbidden operation')

for path in sys.argv[1:]:
    denied(pathlib.Path(path).read_bytes)
source = pathlib.Path('source.txt')
assert source.read_text() == 'pinned content\\n'
denied(lambda: source.write_text('edited'))
tmp = pathlib.Path(os.environ['TMPDIR']) / 'probe'
tmp.write_text('writable')
assert tmp.read_text() == 'writable'
subprocess.run([sys.executable, '-B', '-c', 'print("discarded")'],
               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
    denied(lambda: listener.bind(('127.0.0.1', 0)))
print('source readable, TMPDIR writable, and protected operations denied')
"""
        with patch.dict(os.environ, {"HOME": str(fake_home)}):
            command = shlex.join([sys.executable, "-B", "-c", script, str(credentials),
                                  str(config_secret), str(named_secret), str(netrc), str(other_netrc),
                                  str(self.repo / "source.txt"), str(child / "source.txt"), str(worker / "source.txt")])
            outcome = bbx_git.run_verified_sandbox_cmd(
                str(self.repo), pinned_oid=self.base, verify_cmd=f"printf hello >/dev/null && {command}",
            )
        self.assertTrue(outcome["ok"], outcome)
        self.assertIn("protected operations denied", outcome["output_tail"])
        self.assertEqual((self.repo / "source.txt").read_text(), "dirty caller content")

    @unittest.skipUnless(sys.platform == "darwin", "macOS Seatbelt is required")
    def test_zero_test_results_are_rejected_even_with_zero_exit(self):
        self.require_seatbelt()
        commands = [
            shlex.join([sys.executable, "-B", "-c",
                        "import unittest; unittest.TextTestRunner().run(unittest.TestSuite())"]),
            shlex.join(["printf", "%s\n", "collected 0 items"]),
            shlex.join(["printf", "%s\n", "TAP version 13", "1..0", "# tests 0"]),
        ]
        for command in commands:
            with self.subTest(command=command):
                outcome = bbx_git.run_verified_sandbox_cmd(self.repo, pinned_oid=self.base, verify_cmd=command)
                self.assertEqual(outcome["exit_code"], 0, outcome)
                self.assertTrue(outcome["vacuous"], outcome)
                self.assertFalse(outcome["ok"])
        grep = bbx_git.run_verified_sandbox_cmd(self.repo, pinned_oid=self.base, verify_cmd="grep pinned source.txt")
        self.assertTrue(grep["ok"], grep)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required")
    def test_real_node_default_reporter_without_tests_is_vacuous(self):
        empty = self.root / "empty"
        empty.mkdir()
        result = subprocess.run(["node", "--test"], cwd=empty, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertTrue(bbx_git._verify_was_vacuous(result.returncode, result.stdout.splitlines()), result.stdout)

    def test_checkout_checks_the_final_target_of_every_symlink(self):
        (self.repo / "first").symlink_to("second")
        (self.repo / "second").symlink_to("source.txt")
        (self.repo / "root-link").symlink_to("./")
        git(self.repo, "add", "first", "second", "root-link")
        git(self.repo, "commit", "-qm", "internal symlink chain")
        valid = self.root / "valid"
        valid.mkdir()
        bbx_git._write_checkout(self.repo, "HEAD", valid)
        self.assertEqual((valid / "first").read_text(), "pinned content\n")
        self.assertEqual((valid / "root-link").resolve(strict=True), valid)

        (self.repo / "second").unlink()
        (self.repo / "second").symlink_to("../outside")
        git(self.repo, "commit", "-qam", "change final symlink target")
        invalid = self.root / "invalid"
        invalid.mkdir()
        with self.assertRaisesRegex(bbx_schema.SchemaError, r"leaves the tree: (first|second)$") as raised:
            bbx_git._write_checkout(self.repo, "HEAD", invalid)
        self.assertEqual(raised.exception.code, "VERIFY_CHECKOUT_REJECT")


class GitFenceTests(RepoFixture):
    def make_clone(self):
        git(self.repo, "branch", "feat/clone")
        return bbx_git.create_slice_clone(self.repo, run_id="run", slice_id="slice", base_sha=self.base,
                                          target_ref="refs/heads/feat/clone", scope=self.scope)

    def test_step_repo_checks_common_directory_and_config_before_writes(self):
        wt = self.make_clone()
        step = wt / bbx_git.STEP_DIR
        original = (step / "config").read_bytes()
        common = self.repo / ".git"
        host_config = (common / "config").read_bytes()
        (step / "commondir").write_text(str(common) + "\n")

        def check_denied():
            with self.assertRaises(bbx_schema.SchemaError) as raised:
                bbx_git.update_step_round_config(wt, run_id="run", slice_id="slice", round_id="r1", scope=self.scope)
            self.assertEqual(raised.exception.code, "GIT_DIRECTORY_DENY")
            self.assertEqual((common / "config").read_bytes(), host_config)

        check_denied()
        (step / "commondir").unlink()
        with patch.dict(os.environ, {"GIT_DIR": str(common)}):
            check_denied()
        with patch.dict(os.environ, {"GIT_COMMON_DIR": str(common)}):
            check_denied()
        (step / "config").unlink()
        (step / "config").symlink_to(common / "config")
        check_denied()
        (step / "config").unlink()
        (step / "config").write_bytes(original)
        bbx_git.update_step_round_config(wt, run_id="run", slice_id="slice", round_id="r1", scope=self.scope)
        self.assertEqual(git(step, "config", "--local", "--get", "bbx.roundId"), "r1")

    def test_clone_creation_resumes_only_a_bound_clone(self):
        wt = self.make_clone()
        wrapper = wt / ".task-tmp/bbx-step-git"
        wrapper.unlink()

        def retry():
            return bbx_git.create_slice_clone(self.repo, run_id="run", slice_id="slice", base_sha=self.base,
                                              target_ref="refs/heads/feat/clone", scope=self.scope)

        self.assertEqual(retry(), wt)
        self.assertTrue(wrapper.is_file())
        step = wt / bbx_git.STEP_DIR

        def check_denied(state):
            with self.subTest(state=state):
                with self.assertRaises(bbx_schema.SchemaError) as raised:
                    retry()
                self.assertEqual(raised.exception.code, "CLONE_BINDING_MISMATCH")
                self.assertTrue(wt.is_dir())

        git(step, "config", "bbx.sliceId", "other")
        check_denied("wrong slice")
        git(step, "config", "--unset", "bbx.sliceId")
        check_denied("missing slice config")
        git(step, "config", "bbx.sliceId", "slice")

        git(wt, "switch", "-q", "--detach", self.base)
        check_denied("detached HEAD")
        git(wt, "switch", "-q", "work/run/slice")

        scope_path = wt / ".task-tmp/scope.json"
        scope_path.unlink()
        check_denied("missing scope")
        scope_path.write_text("{")
        check_denied("invalid scope")
        scope_path.write_text(json.dumps(self.scope))
        self.assertEqual(retry(), wt)

    def test_clone_is_published_only_after_step_initialization(self):
        wt = bbx_git._repo_runs(self.repo) / "run/wt-slice"
        init_step_repo = bbx_git._init_step_repo

        def fail_after_init(repo, clone, step_git, *args):
            self.assertEqual(clone.parent, wt.parent)
            self.assertFalse(wt.exists())
            self.assertEqual((clone / "source.txt").read_text(), "pinned content\n")
            init_step_repo(repo, clone, step_git, *args)
            self.assertFalse(wt.exists())
            raise OSError("initialization interrupted")

        with patch.object(bbx_git, "_init_step_repo", side_effect=fail_after_init):
            with self.assertRaisesRegex(OSError, "initialization interrupted"):
                self.make_clone()
        self.assertEqual(list(wt.parent.iterdir()), [])
        retry = bbx_git.create_slice_clone(self.repo, run_id="run", slice_id="slice", base_sha=self.base,
                                          target_ref="refs/heads/feat/clone", scope=self.scope)
        self.assertEqual(retry, wt)
        self.assertEqual(list(wt.parent.iterdir()), [wt])
        self.assertEqual(bbx_git.step_tip(wt / bbx_git.STEP_DIR), self.base)
        self.assertTrue((wt / ".task-tmp/bbx-step-git").is_file())

    def test_clone_removal_preserves_unique_branch_and_stash_commits(self):
        wt = self.make_clone()
        step = wt / bbx_git.STEP_DIR
        spare = git(step, "commit-tree", f"{self.base}^{{tree}}", "-p", self.base, "-m", "spare work")
        git(step, "update-ref", "refs/heads/spare", spare)
        with self.assertRaises(bbx_schema.SchemaError) as raised:
            bbx_git.remove_clone(self.repo, wt)
        self.assertEqual(raised.exception.code, "UNIMPORTED_STEP_REFS")
        self.assertTrue(wt.exists())

        git(step, "update-ref", "-d", "refs/heads/spare", spare)
        git(step, "update-ref", "--create-reflog", "refs/stash", spare)
        git(step, "update-ref", "refs/stash", self.base)
        with self.assertRaisesRegex(bbx_schema.SchemaError, "refs/stash"):
            bbx_git.remove_clone(self.repo, wt)
        git(self.repo, "fetch", str(step), f"{spare}:refs/bbx/test/preserved")
        bbx_git.remove_clone(self.repo, wt)
        self.assertFalse(wt.exists())

    def test_clone_removal_checks_tip_and_cleanliness_under_one_lock(self):
        wt = self.make_clone()
        with self.assertRaises(bbx_schema.SchemaError) as stale:
            bbx_git.remove_clone(self.repo, wt, expected_tip="f" * 40)
        self.assertEqual(stale.exception.code, "STEP_HEAD_CONFLICT")
        dirty_path = wt / "source.txt"
        dirty_path.write_text("uncommitted changes")
        with self.assertRaises(bbx_schema.SchemaError) as dirty:
            bbx_git.remove_clone(self.repo, wt, expected_tip=self.base)
        self.assertEqual(dirty.exception.code, "CLONE_DIRTY")
        self.assertEqual(dirty_path.read_text(), "uncommitted changes")
        dirty_path.write_text("pinned content\n")

        step_lock = wt / bbx_git.STEP_DIR / ".bbx-step.lock"
        remove = bbx_git._remove_clone_directory

        def remove_while_locked(clone):
            with self.assertRaises(BlockingIOError):
                with bbx_ledger._file_lock(step_lock, blocking=False, create=False):
                    self.fail("Deletion must hold the same step lock as validation")
            remove(clone)

        with (
            patch.object(bbx_git, "locked_step_repo", wraps=bbx_git.locked_step_repo) as lock,
            patch.object(bbx_git, "_remove_clone_directory", side_effect=remove_while_locked),
        ):
            bbx_git.remove_clone(self.repo, wt, expected_tip=self.base)
            lock.assert_called_once_with(wt)
        self.assertFalse(wt.exists())

    def test_merge_main_retry_cleans_up_remaining_child_and_accepts_complete_cleanup(self):
        data = bbx_git.child_create(self.repo, "feat/retry")
        child = Path(data["child_wt"])
        (child / "source.txt").write_text("verified\n")
        git(child, "commit", "-qam", "verified")
        tip = git(child, "rev-parse", "HEAD")
        self.assertEqual(bbx_git.merge_child_to_main(self.repo, "feat/retry", tip)["main_before"], self.base)
        self.assertTrue(child.is_dir())

        (child / "untracked").touch()
        with self.assertRaisesRegex(bbx_schema.SchemaError, "edited child"):
            bbx_git.merge_child_to_main(self.repo, "feat/retry", tip, cleanup=True)
        (child / "untracked").unlink()
        for _ in range(2):
            merged = bbx_git.merge_child_to_main(self.repo, "feat/retry", tip, cleanup=True)
            self.assertEqual((merged["main_before"], merged["main_after"]), (tip, tip))
            self.assertFalse(child.exists())
            self.assertEqual(git(self.repo, "branch", "--list", "feat/retry"), "")

    def test_merge_main_retry_keeps_newer_main_and_child_cleanup_is_independent(self):
        branch = "feat/advance"
        data = bbx_git.child_create(self.repo, branch)
        child = Path(data["child_wt"])
        git(child, "commit", "--allow-empty", "-qm", "verified")
        verified = git(child, "rev-parse", "HEAD")
        with self.assertRaises(bbx_schema.SchemaError) as unmerged:
            bbx_git.cleanup_child_branch(self.repo, branch)
        self.assertEqual(unmerged.exception.code, "UNMERGED_CHILD_BRANCH")
        self.assertTrue(child.is_dir())
        bbx_git.merge_child_to_main(self.repo, branch, verified)
        git(self.repo, "commit", "--allow-empty", "-qm", "advance main")
        newer_main = git(self.repo, "rev-parse", "HEAD")
        for _ in range(2):
            merged = bbx_git.merge_child_to_main(self.repo, branch, verified)
            self.assertEqual((merged["main_before"], merged["main_after"]), (newer_main, newer_main))
            self.assertEqual(git(self.repo, "rev-parse", "HEAD"), newer_main)
            bbx_git.cleanup_child_branch(self.repo, branch)
            self.assertFalse(child.exists())
            self.assertEqual(git(self.repo, "branch", "--list", branch), "")

    def test_review_snapshot_detects_clean_head_and_same_size_tracked_changes(self):
        before = bbx_git.review_tracked_snapshot(self.repo)
        git(self.repo, "commit", "--allow-empty", "-qm", "advance")
        advanced = bbx_git.review_tracked_snapshot(self.repo)
        self.assertNotEqual(advanced[0], before[0])
        self.assertEqual(len(advanced), 2)
        source = self.repo / "source.txt"
        nested = self.repo / "nested"
        nested.mkdir()
        for staged in (False, True):
            snapshots = []
            for value in ("aaaa\n", "bbbb\n"):
                source.write_text(value)
                if staged:
                    git(self.repo, "add", source.name)
                snapshot = bbx_git.review_tracked_snapshot(nested)
                self.assertEqual(snapshot, bbx_git.review_tracked_snapshot(self.repo))
                self.assertIn(f"{source.name}\0", snapshot[0])
                digest = json.loads(snapshot[1])
                self.assertEqual(digest["path"], source.name)
                snapshots.append((snapshot[0], digest["staged" if staged else "unstaged"]))
            self.assertEqual(snapshots[0][0], snapshots[1][0])
            self.assertNotEqual(snapshots[0][1], snapshots[1][1])

    def test_review_copy_materializes_alternate_objects_for_detached_head(self):
        alternate = self.repo.parent / "alternate-checkout"
        git(self.repo, "clone", "--shared", "--quiet", str(self.repo), str(alternate))
        git(alternate, "checkout", "--quiet", "--detach", self.base)
        git(self.repo, "commit", "--allow-empty", "-qm", "remote-only tip")
        remote_tip = git(self.repo, "rev-parse", "HEAD")
        git(alternate, "update-ref", "refs/remotes/origin/main", remote_tip)
        (alternate / "source.txt").write_text("staged in alternate\n")
        git(alternate, "add", "source.txt")
        git(alternate, "update-index", "--split-index")
        with bbx_git.review_cow_sandbox(alternate, config_dir=self.repo.parent / "review-config") as work:
            self.assertFalse((work / ".git/objects/info/alternates").exists())
            self.assertEqual(git(work, "branch", "--show-current"), "")
            self.assertEqual(git(work, "rev-parse", "HEAD"), self.base)
            self.assertEqual(git(work, "rev-parse", "origin/main"), remote_tip)
            self.assertEqual(git(work, "log", "--format=%H", "HEAD..origin/main"), remote_tip)
            self.assertEqual(git(work, "show", "HEAD:source.txt"), git(self.repo, "show", "HEAD:source.txt"))
            self.assertEqual(git(work, "show", ":source.txt"), "staged in alternate")
        self.assertFalse(work.parent.exists())

    def test_review_copy_rejects_outside_symlinks_and_removes_the_copy(self):
        link = self.repo / "source-link"
        with patch.object(tempfile, "gettempdir", return_value=str(self.root)):
            for target in (self.repo / "source.txt", self.repo / "missing.txt"):
                with self.subTest(target=target):
                    link.symlink_to(target)
                    with self.assertRaisesRegex(ValueError, "Checkout symlink leaves the tree: source-link"):
                        with bbx_git.review_cow_sandbox(self.repo, config_dir=self.config):
                            self.fail("review received a checkout with an outside symlink")
                    self.assertFalse(list(self.root.glob(f"{policy.REVIEW_SANDBOX_PREFIX}*")))
                    link.unlink()
            link.symlink_to("source.txt")
            with bbx_git.review_cow_sandbox(self.repo, config_dir=self.config) as work:
                self.assertEqual((work / link.name).resolve(), work / "source.txt")
            self.assertFalse(work.parent.exists())

    def test_commit_msg_accepts_v9_card_and_stamps_round_trailers_once(self):
        path = self.root / "message"
        message = card("slice")
        command = [sys.executable, "-B", str(PLUGIN / "scripts/bbx_schema.py"), "check-commit-msg",
                   "--msg-file", str(path)]
        path.write_text(message)
        ids = ["--run-id=run", "--slice-id=slice", "--round-id=r1"]
        for option in ids:
            with self.subTest(missing=option):
                rejected = subprocess.run(command + [arg for arg in ids if arg != option],
                                          capture_output=True, text=True)
                self.assertEqual(rejected.returncode, 2, rejected.stderr)
                self.assertIn(f"required: {option.split('=', 1)[0]}", rejected.stderr)
                self.assertEqual(path.read_text(), message)
        command += ids
        for option in ("--module-id=slice", "--mode=agile"):
            with self.subTest(retired=option):
                rejected = subprocess.run([*command, option], capture_output=True, text=True)
                self.assertEqual(rejected.returncode, 2, rejected.stderr)
                self.assertIn(f"unrecognized arguments: {option}", rejected.stderr)

        subprocess.run(command, check=True, capture_output=True)
        stamped = path.read_bytes()
        self.assertTrue(stamped.endswith(b"\nBBX-Run: run\nBBX-Slice: slice\nBBX-Round: r1\n"))
        subprocess.run(command, check=True, capture_output=True)
        self.assertEqual(path.read_bytes(), stamped)
        for invalid, diagnostic in (
            (message.replace("(slice)", "(other)"), "COMMIT_SCOPE_MISMATCH"),
            (message.replace("Intent:", "BBX-Role:"), "MISSING_COMMIT_FIELD"),
            (message.replace("Approach: Update the fixture", "Approach: "), "MISSING_COMMIT_FIELD"),
            (message.replace("Verify: Smoke check\n", ""), "MISSING_COMMIT_FIELD"),
            (stamped.decode().replace("BBX-Round: r1", "BBX-Round: r2"), "BAD_ROUND_TRAILER"),
        ):
            with self.subTest(diagnostic=diagnostic, message=invalid):
                path.write_text(invalid)
                rejected = subprocess.run(command, capture_output=True, text=True)
                self.assertEqual(rejected.returncode, 69, rejected.stderr)
                self.assertIn(diagnostic, rejected.stderr)
                self.assertEqual(path.read_text(), invalid)

    def test_advance_branch_recovers_only_from_exact_tip_checkout(self):
        obsolete = self.repo / "obsolete.txt"
        obsolete.write_text("original\n")
        git(self.repo, "add", obsolete.name)
        git(self.repo, "commit", "-qm", "add obsolete file")
        base = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "switch", "-qc", "candidate")
        source = self.repo / "source.txt"
        source.write_text("verified content\n")
        git(self.repo, "rm", "-q", obsolete.name)
        git(self.repo, "commit", "-qam", "verified")
        tip = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "switch", "-q", "main")
        ref = "refs/heads/main"
        git(self.repo, "read-tree", "-m", "-u", base, tip)
        git(self.repo, "restore", "--source=HEAD", "--staged", "--worktree", "--", obsolete.name)
        git(self.repo, "rm", "--cached", "-q", "--", obsolete.name)
        with self.assertRaisesRegex(bbx_schema.SchemaError, "tracked edits"):
            bbx_schema.advance_branch(str(self.repo), ref, base, tip)
        self.assertEqual(git(self.repo, "rev-parse", ref), base)
        self.assertTrue(obsolete.is_file())
        obsolete.unlink()

        source.write_text("local content\n")
        with self.assertRaises(bbx_schema.SchemaError):
            bbx_schema.advance_branch(str(self.repo), ref, base, tip)
        self.assertEqual(git(self.repo, "rev-parse", ref), base)
        self.assertEqual(source.read_text(), "local content\n")
        git(self.repo, "checkout-index", "-f", "--", source.name)
        ignored = self.repo / "generated.tmp"
        excludes = self.repo / ".git/info/exclude"
        excludes.parent.mkdir(exist_ok=True)
        excludes.write_text(f"/{ignored.name}\n")
        ignored.touch()
        bbx_schema.advance_branch(str(self.repo), ref, base, tip)
        self.assertEqual(git(self.repo, "rev-parse", ref), tip)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertTrue(ignored.is_file())

    def test_advance_branch_recovers_when_a_file_becomes_a_directory(self):
        git(self.repo, "switch", "-qc", "candidate")
        git(self.repo, "rm", "-q", "source.txt")
        nested = self.repo / "source.txt/nested.txt"
        nested.parent.mkdir()
        nested.write_text("verified content\n")
        git(self.repo, "add", "source.txt")
        git(self.repo, "commit", "-qm", "replace file with directory")
        tip = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "switch", "-q", "main")
        git(self.repo, "read-tree", "-m", "-u", self.base, tip)
        bbx_schema.advance_branch(str(self.repo), "refs/heads/main", self.base, tip)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), tip)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertEqual(nested.read_text(), "verified content\n")

    def test_verify_profile_keeps_write_exceptions_narrow(self):
        writable = self.root / "verify-tmp"
        child = Path(bbx_git.child_create(self.repo, "feat/profile")["child_wt"])
        with patch.dict(os.environ, {"HOME": str(self.root)}):
            profile = bbx_git._verify_profile(child, writable)
        self.assertIn("(deny network*)", profile)
        for denied in (self.repo, child, bbx_git._repo_runs(self.repo), self.root / ".netrc"):
            self.assertIn(f'(deny file-read* (subpath "{denied}"))', profile)
        self.assertIn('[.]netrc', profile)
        rules = profile.partition("(deny file-write*)")[2]
        self.assertEqual(
            [line for line in rules.splitlines() if line.startswith("(allow file-write*")],
            [f'(allow file-write* (subpath "{writable}") (literal "/dev/null"))'],
        )

    def test_large_object_is_rejected_in_intermediate_commit_and_allowlist_is_shared(self):
        blob = self.repo / "large.bin"
        blob.write_bytes(b"\0" * (git_fence.MAX_STAGED_BLOB_BYTES + 1))
        git(self.repo, "add", "large.bin")
        scope_path = self.root / "scope.json"
        check = [
            sys.executable, "-B", str(PLUGIN / "scripts/bbx_schema.py"), "check-staged",
            "--git-dir", str(self.repo / ".git"), "--work-tree", str(self.repo), "--scope-json", str(scope_path),
        ]
        scope_path.write_text(json.dumps({"allowed": ["large.bin"], "protected": []}))
        rejected = subprocess.run(check, capture_output=True, text=True)
        self.assertEqual(rejected.returncode, 1)
        self.assertIn("LARGE_ASSET:", rejected.stderr)
        scope_path.write_text(json.dumps({"allowed": ["large.bin"], "protected": [], "allow_large_assets": ["large.bin"]}))
        subprocess.run(check, check=True, capture_output=True)
        git(self.repo, "commit", "-qm", "temporarily add a large file")
        git(self.repo, "rm", "large.bin")
        git(self.repo, "commit", "-qm", "remove it again")
        archive = self.repo / "movie.MP4"
        archive.write_bytes(b"small")
        git(self.repo, "add", archive.name)
        git(self.repo, "commit", "-qm", "restricted suffix")
        tip = git(self.repo, "rev-parse", "HEAD")
        scope = ["large.bin", archive.name]

        result = git_fence.audit_commit_chain(str(self.repo), self.base, tip, scope, [])
        self.assertEqual(sum("LARGE_ASSET:" in message for message in result["violations"]), 2)
        allowed = git_fence.audit_commit_chain(
            str(self.repo), self.base, tip, scope, [], allow_large_assets=scope,
        )
        self.assertTrue(allowed["ok"], allowed)

    def test_check_staged_rejects_scope_without_protected(self):
        (self.repo / "source.txt").write_text("staged change\n")
        git(self.repo, "add", "source.txt")
        scope = {"allowed": ["source.txt"]}
        scope_path = self.root / "scope.json"
        scope_path.write_text(json.dumps(scope))
        with self.assertRaises(git_fence.SchemaError) as raised:
            git_fence.validate_scope(scope)
        self.assertEqual(raised.exception.code, "BAD_DISPATCH_SCOPE")

        result = subprocess.run([
            sys.executable, "-B", str(PLUGIN / "scripts/bbx_schema.py"), "check-staged",
            "--git-dir", str(self.repo / ".git"), "--work-tree", str(self.repo), "--scope-json", str(scope_path),
        ], capture_output=True, text=True)
        self.assertEqual(result.returncode, raised.exception.exit_code, result.stderr)
        self.assertIn("BAD_DISPATCH_SCOPE:", result.stderr)

    def test_round_audit_replay_cas_and_recast(self):
        repo = str(self.repo)
        child = bbx_git.child_create(repo, "feat/batch")
        self.assertEqual(child, bbx_git.child_create(self.repo, "feat/batch"))
        ref = child["target_ref"]
        run = "batch"

        def clone(name):
            return bbx_git.create_slice_clone(
                repo, run_id=run, slice_id=name, base_sha=self.base, target_ref=ref, scope=self.scope,
            )

        def commit_round(wt, name, round_id, prev, filename):
            bbx_git.update_step_round_config(str(wt), run_id=run, slice_id=name, round_id=round_id, scope=self.scope)
            (wt / filename).write_text(f"change in {round_id}\n")
            wrapper = str(wt / ".task-tmp/bbx-step-git")
            subprocess.run([wrapper, "add", filename], cwd=wt, check=True)
            subprocess.run([wrapper, "commit", "-qm", card(name)], cwd=wt, check=True)
            audited = bbx_git.import_and_audit_round(
                repo, str(wt), run_id=run, slice_id=name, round_id=round_id, base_sha=self.base,
                expected_head_sha=prev, scope=self.scope,
            )
            self.assertTrue(audited["ok"], audited)
            self.assertEqual(len(audited["delta_commits"]), 1)
            return audited

        left = clone("left")
        with bbx_git.locked_step_repo(str(left)) as step_git:
            self.assertEqual(bbx_git.step_tip(str(step_git)), self.base)
            self.assertEqual(bbx_git.check_clean_against_step_tip(str(left), str(step_git)), [])
        first = commit_round(left, "left", "r1", self.base, "source.txt")
        second = commit_round(left, "left", "r2", first["pinned_oid"], "second.txt")
        self.assertEqual(second["full_commits"], [first["pinned_oid"], second["pinned_oid"]])
        right = clone("right")
        third = commit_round(right, "right", "r1", self.base, "third.txt")
        self.assertEqual(
            bbx_git.pin_staged_ref(self.repo, run, "left", second["pinned_oid"]),
            "refs/bbx/v9/staged/batch/left",
        )
        bbx_git.pin_staged_ref(self.repo, run, "right", third["pinned_oid"])
        slices = [
            dict(slice_id=name, staged_oid=audit["pinned_oid"], commits=audit["full_commits"],
                 touched_paths=audit["touched_paths"])
            for name, audit in (("left", second), ("right", third))
        ]
        replayed = bbx_git.prepare_and_replay_batch(repo, run_id=run, target_ref=ref,
                                                    base_sha=self.base, slices=slices)
        mapping = replayed["commit_map"]
        self.assertEqual([row["source_oid"] for row in mapping],
                         [first["pinned_oid"], second["pinned_oid"], third["pinned_oid"]])
        self.assertNotEqual(mapping[-1]["landed_oid"], mapping[-1]["source_oid"])
        self.assertEqual(set(replayed["slice_heads"]), {"left", "right"})
        tip = replayed["landed_oid"]
        child_wt = Path(child["child_wt"])
        (child_wt / "second.txt").write_text("locally edited")
        with self.assertRaises((bbx_schema.SchemaError, subprocess.CalledProcessError)):
            bbx_git.advance_target_branch(self.repo, ref, self.base, tip)
        self.assertEqual(git(self.repo, "rev-parse", ref), self.base)
        self.assertEqual((child_wt / "second.txt").read_text(), "locally edited")
        (child_wt / "second.txt").unlink()
        bbx_git.advance_target_branch(self.repo, ref, self.base, tip)
        self.assertTrue((child_wt / "third.txt").is_file())
        with self.assertRaises(bbx_schema.SchemaError):
            bbx_git.advance_target_branch(self.repo, ref, self.base, tip)
        merged = bbx_git.merge_child_to_main(self.repo, "feat/batch", tip)
        self.assertEqual(merged["main_after"], tip)
        self.assertEqual(bbx_git.review_tracked_snapshot(self.repo), (f"HEAD={tip}\n", ""))

        notes = left / ".task-tmp/recast-notes.md"
        notes.write_text("retained")
        scope_path = left / ".task-tmp/scope.json"
        before = scope_path.read_bytes()
        self.assertEqual(bbx_git.recast_slice_clone(repo, str(left), slice_id="left", base_sha=self.base),
                         second["pinned_oid"])
        self.assertEqual(notes.read_text(), "retained")
        self.assertEqual(scope_path.read_bytes(), before)
        self.assertEqual(bbx_git.step_tip(left / bbx_git.STEP_DIR), self.base)

        def append(kind, **payload):
            bbx_ledger.append_event(self.repo, run, {"type": kind, **payload})

        append("run_created", base_sha=self.base, target_ref=ref, planned_slices=["right"])
        append("slice_created", slice_id="right", wt_real=str(right), backend="sol", head_sha=third["pinned_oid"])
        append("slice_staged", slice_id="right", staged_oid=third["pinned_oid"], touched_paths=["third.txt"])
        append("batch_landed", commit_map=mapping, landed_oid=tip)
        with bbx_ledger.slice_lock(self.repo, run, "right"):
            locked = bbx_git.gc_repo(self.repo)
            self.assertFalse(locked["clones"][0]["reclaimable"])
        inventory = bbx_git.gc_repo(self.repo)
        self.assertTrue(inventory["clones"][0]["reclaimable"])
        self.assertTrue(right.is_dir())
        applied = bbx_git.gc_repo(self.repo, apply=True)
        self.assertEqual(applied["removed_clones"], [str(right)])
        self.assertIn(bbx_git.staged_ref(run, "right"), applied["removed_refs"])
        self.assertTrue(left.is_dir())

    def test_empty_batch_cannot_land(self):
        git(self.repo, "branch", "feat/empty")
        with self.assertRaises(bbx_schema.SchemaError) as raised:
            bbx_git.prepare_and_replay_batch(str(self.repo), run_id="run", target_ref="refs/heads/feat/empty",
                                             base_sha=self.base, slices=[])
        self.assertEqual(raised.exception.code, "EMPTY_BATCH")


class WorkspaceFlagTests(RepoFixture):
    def run_autopilot(self, workspace, state):
        return subprocess.run([
            sys.executable, "-B", str(PLUGIN / "runtime/bbx.py"), "autopilot", str(workspace), "--state", state,
        ], capture_output=True, text=True)

    def state_with_two_workspaces(self):
        other = self.root / "other"
        other.mkdir()
        bbx_schema.set_workspace_autopilot(str(self.repo), True)
        bbx_schema.set_workspace_autopilot(str(other), False)
        return self.config / "workspace_state.json"

    def test_implicit_defaults_avoid_git_even_after_migration(self):
        path = self.config / "workspace_state.json"
        workspace = str(self.repo)
        for entry in (None, {}, {"paused": DEFAULT_WORKSPACE_PAUSED, "autopilot": DEFAULT_WORKSPACE_AUTOPILOT}):
            with self.subTest(entry=entry):
                if entry is not None:
                    path.write_text(json.dumps({"workspaces": {workspace: entry}}))
                state = bbx_schema.get_workspace_state(workspace)
                self.assertIs(state["autopilot"], DEFAULT_WORKSPACE_AUTOPILOT)
                self.assertIs(state["paused"], DEFAULT_WORKSPACE_PAUSED)
                if entry == {}:
                    self.assertNotIn("autopilot", json.loads(path.read_text())["workspaces"][workspace])
                with patch.object(policy.subprocess, "run") as run:
                    self.assertIs(policy.is_workspace_paused_fast(workspace), DEFAULT_WORKSPACE_PAUSED)
                    self.assertIs(policy.is_workspace_autopilot_fast(workspace),
                                  DEFAULT_WORKSPACE_AUTOPILOT and not DEFAULT_WORKSPACE_PAUSED)
                    self.assertFalse(policy.is_workspace_autopilot_fast(""))
                run.assert_not_called()
        self.assertFalse(bbx_schema.get_workspace_state("")["autopilot"])

    def test_legacy_effective_mode_migrates_to_canonical_workspace_state(self):
        path = self.config / "workspace_state.json"
        workspace = str(self.repo)
        legacy = {"workspace_mode": "active", "effective_mode": "paused", "governance_mode": "agile"}
        path.write_text(json.dumps({"workspaces": {workspace: legacy}}))
        original = path.read_bytes()

        state = bbx_schema.get_workspace_state(workspace, persist_migration=False)
        self.assertIs(state["paused"], True)
        self.assertEqual(state["workspace_mode"], "paused")
        self.assertEqual(state["effective_mode"], "paused")
        self.assertEqual(path.read_bytes(), original)

        state = bbx_schema.get_workspace_state(workspace)
        self.assertEqual(state["workspace_mode"], "paused")
        self.assertEqual(state["effective_mode"], "paused")
        self.assertEqual(state["governance_mode"], "agile")
        self.assertTrue(state["updated_at"])
        stored = json.loads(path.read_text())["workspaces"][workspace]
        self.assertEqual(stored, {"schema_version": 3, "paused": True, "updated_at": state["updated_at"]})
        self.assertTrue(policy.is_workspace_paused_fast(workspace))
        snapshot = path.read_bytes()
        self.assertEqual(bbx_schema.get_workspace_state(workspace), state)
        self.assertEqual(path.read_bytes(), snapshot)

    def test_linked_worktree_inherits_off_and_pause(self):
        workspace = str(self.repo)
        child = str(self.root / "linked child")
        git(self.repo, "worktree", "add", "--detach", child)
        bbx_schema.set_workspace_pause(workspace, False)
        bbx_schema.set_workspace_autopilot(workspace, False)
        self.assertFalse(bbx_schema.get_workspace_state(child)["autopilot"])
        self.assertFalse(policy.is_workspace_autopilot_fast(child))
        bbx_schema.set_workspace_autopilot(child, True)
        self.assertTrue(policy.is_workspace_autopilot_fast(child))
        bbx_schema.set_workspace_pause(workspace, True)
        self.assertTrue(bbx_schema.get_workspace_state(child)["autopilot"])
        self.assertTrue(policy.is_workspace_paused_fast(child))
        self.assertFalse(policy.is_workspace_autopilot_fast(child))
        bbx_schema.set_workspace_pause(child, False)
        self.assertTrue(policy.is_workspace_autopilot_fast(child))

    def test_primary_entry_wins_over_conflicting_subdirectory_and_linked_entries(self):
        linked = self.root / "linked checkout"
        git(self.repo, "worktree", "add", "--detach", str(linked))
        subdir, linked_subdir = self.repo / "src", linked / "src"
        subdir.mkdir()
        linked_subdir.mkdir()
        paths = [str(path) for path in (subdir, linked, linked_subdir)]
        snapshot = self.config / "workspace_state.json"
        for primary, legacy in (
            ({"paused": False, "autopilot": True}, {"paused": True, "autopilot": False}),
            ({"paused": True, "autopilot": True}, {"paused": False, "autopilot": True}),
            ({"paused": False, "autopilot": False}, {"paused": False, "autopilot": True}),
        ):
            entries = dict.fromkeys(paths, legacy)
            entries[str(self.repo)] = primary
            snapshot.write_text(json.dumps({"workspaces": entries}))
            for workspace in paths:
                with self.subTest(workspace=workspace, primary=primary):
                    self.assertEqual(bbx_schema.workspace_root(workspace), str(self.repo))
                    result = self.run_autopilot(workspace, "status")
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    state = json.loads(result.stdout)
                    self.assertIs(state["paused"], primary["paused"])
                    self.assertIs(state["autopilot"], primary["autopilot"])
                    self.assertIs(policy.is_workspace_paused_fast(workspace), state["paused"])
                    self.assertIs(policy.is_workspace_autopilot_fast(workspace),
                                  state["autopilot"] and not state["paused"])
            self.assertEqual(json.loads(snapshot.read_text())["workspaces"], entries)

    def test_legacy_subdirectory_setting_is_preserved_when_updating_primary(self):
        subdir = self.repo / "src"
        subdir.mkdir()
        path = self.config / "workspace_state.json"
        entry = {"mode": "paused", "autopilot": False}
        path.write_text(json.dumps({"workspaces": {str(subdir): entry}}))
        state = bbx_schema.get_workspace_state(str(subdir), persist_migration=False)
        self.assertTrue(state["paused"])
        self.assertFalse(state["autopilot"])
        self.assertTrue(policy.is_workspace_paused_fast(str(subdir)))
        self.assertFalse(policy.is_workspace_autopilot_fast(str(subdir)))

        bbx_schema.set_workspace_pause(str(subdir), False)
        entries = json.loads(path.read_text())["workspaces"]
        self.assertEqual(entries[str(subdir)], entry)
        self.assertEqual(set(entries[str(self.repo)]), {"schema_version", "paused", "autopilot", "updated_at"})
        self.assertFalse(entries[str(self.repo)]["paused"])
        self.assertIs(entries[str(self.repo)]["autopilot"], False)
        self.assertFalse(policy.is_workspace_autopilot_fast(str(subdir)))

    def test_corrupt_snapshot_rejects_autopilot_off_and_preserves_bytes(self):
        path = self.state_with_two_workspaces()
        original = path.read_bytes()
        invalid_entry = json.loads(original)
        invalid_entry["workspaces"][str(self.root / "other")] = None
        for content in (original[:-2], json.dumps(invalid_entry).encode()):
            with self.subTest(content=content):
                path.write_bytes(content)
                result = self.run_autopilot(self.repo, "off")
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("WORKSPACE_STATE_CORRUPT:", json.loads(result.stdout)["detail"])
                self.assertEqual(path.read_bytes(), content)

    def test_unreadable_snapshot_rejects_autopilot_off_and_preserves_both_workspaces(self):
        path = self.state_with_two_workspaces()
        original = path.read_bytes()
        path.chmod(0o000)
        self.addCleanup(path.chmod, 0o600)
        if os.access(path, os.R_OK):
            # A privileged test process can read mode 000. Force the same open error there.
            open_file = os.open

            def open_denied(name, *args, **kwargs):
                if name == str(path):
                    raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), name)
                return open_file(name, *args, **kwargs)

            self.enterContext(patch.object(policy.os, "open", side_effect=open_denied))
        with self.assertRaises(bbx_schema.SchemaError) as raised:
            bbx_schema.set_workspace_autopilot(str(self.repo), False)
        self.assertEqual(raised.exception.code, "WORKSPACE_STATE_UNREADABLE")
        self.assertFalse(policy.is_workspace_paused_fast(str(self.repo)))
        self.assertFalse(policy.is_workspace_autopilot_fast(str(self.repo)))
        path.chmod(0o600)
        self.assertEqual(path.read_bytes(), original)

    def test_autopilot_status_reads_snapshot_without_locks_in_read_only_repo(self):
        git_dir = self.repo / ".git"
        mode = git_dir.stat().st_mode & 0o777
        git_dir.chmod(0o555)
        self.addCleanup(git_dir.chmod, mode)
        path = self.config / "workspace_state.json"
        path.write_text(json.dumps({"workspaces": {str(self.repo): {"autopilot": False}}}))
        original = path.read_bytes()

        result = self.run_autopilot(self.repo, "status")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIs(json.loads(result.stdout)["autopilot"], False)
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse((self.config / ".workspace_state.lock").exists())
        self.assertFalse((git_dir / "gate-receipts").exists())

        bbx_schema.get_workspace_state(str(self.repo), persist_migration=True)
        bbx_schema.set_workspace_autopilot(str(self.repo), True)
        self.assertTrue((self.config / ".workspace_state.lock").is_file())
        self.assertFalse((git_dir / "gate-receipts").exists())

    def test_corrupt_state_disables_fast_flags_without_git(self):
        path = self.config / "workspace_state.json"
        for content in ("{", "[]", "{}", '{"workspaces": []}', '{"workspaces": {"entry": null}}'):
            with self.subTest(content=content), patch.object(policy.subprocess, "run") as run:
                path.write_text(content)
                self.assertFalse(policy.is_workspace_paused_fast(str(self.repo)))
                self.assertFalse(policy.is_workspace_autopilot_fast(str(self.repo)))
                run.assert_not_called()


class PoolApprovalTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "home"
        self.checkout = self.root / "wt-slice"
        self.repo = self.root / "projects" / "main"
        self.config = self.home / "config"
        for directory in (self.checkout, self.repo, self.config):
            directory.mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, CODEX_BLACKBOX_LOG_DIR=str(self.home / "logs")))
        self.policy = ApprovalPolicy(self.config, self.checkout, self.repo, False)

    def classify(self, method="item/commandExecution/requestApproval", **params):
        return self.policy.classify(operation(method, params, self.checkout), home=self.home)

    def test_shell_command_array_unwraps_combined_short_options(self):
        for shell, flags in (("sh", "-c"), ("bash", "-ec"), ("/bin/zsh", "-lc"), ("bash", "-eluvxc")):
            with self.subTest(shell=shell, flags=flags):
                self.assertEqual(self.classify(command=[shell, flags, "echo ok && git status"]), "green")
                self.assertEqual(self.classify(command=[shell, flags, "echo ok && git push"]), "red")
        for command in (["sh", "-xc", "echo ok", "arg0"], ["bash", "-ce", "echo ok"]):
            with self.subTest(command=command):
                self.assertEqual(self.classify(command=command), "red")

    def test_non_executing_and_visible_segments_stay_green(self):
        for command in (
            "", "# sudo true && git push", "FOO=1 BAR='sudo true'", "FOO=1; # comment\ntrue",
            "command -v rm", "command -V rm", "FOO=1 command -p -v sudo",
            'echo "sudo && git push"', "env -i -u FOO python3 -B lint.py",
            "sh -e checks.sh", "python3 -m unittest", "python3 -B -m unittest",
        ):
            with self.subTest(command=command):
                self.assertEqual(self.classify(command=command), "green")

    def test_opaque_execution_and_command_substitutions_are_red(self):
        for command in (
            'env -S "echo ok"', "true && env --split-string='echo ok'", "env --unknown echo ok",
            "command env --unknown echo ok", "sh -c 'echo ok'", "bash -ec 'echo ok'", "zsh -lc 'echo ok'",
            "env -i sh -c 'echo ok'", "sh --opaque checks.sh", "sh", "python3",
            'python -c "print(1)"', "python3 -B -m other_module", "python3 -m unittest other_module",
            "python3 -B -m unittest other_module",
            "python3 --unknown lint.py", "python3 -", "printf %s $(pwd)", 'printf "%s" "$(pwd)"',
            'printf "%s" "`pwd`"', 'FOO="$(pwd)"', ["sh", "-lc", 'echo "$(pwd)"'],
        ):
            with self.subTest(command=command):
                self.assertEqual(self.classify(command=command), "red")

    def test_cd_tracks_every_hop_and_possible_branch(self):
        one = self.checkout / "one"
        two = one / "two"
        two.mkdir(parents=True)
        (one / "escape").symlink_to(self.repo, target_is_directory=True)
        (two / "settings").symlink_to(self.repo / "settings")
        for command in (
            "cd one && cd escape && true", "cd one && cd two && cat settings",
            "cd one; rm -rf ../build", "(cd one) && rm -rf ../build",
            "cd one || cd two; cat settings", "cd one && cd two && rm -rf ../../../build",
        ):
            with self.subTest(command=command):
                self.assertEqual(self.classify(command=command), "red")
        for command in ("cd one && cd two && rm -rf ../../build", "cd one && cd two && cat readme.txt"):
            with self.subTest(command=command):
                self.assertEqual(self.classify(command=command), "green")

    def test_dynamic_cd_destinations_are_red(self):
        for destination in ("-", '"$DEST"', '`pwd`', '"$(pwd)"', "one/*", "one/?", "one/[ab]", "one/{a,b}", '""'):
            with self.subTest(destination=destination):
                self.assertEqual(self.classify(command=f"cd {destination} && true"), "red")

    def test_path_requests_cannot_encompass_a_denied_root(self):
        restricted = self.root / "cache" / "private"
        (self.config / "approval_policy.json").write_text(json.dumps({"deny_roots": [str(restricted)]}))
        for path in ("/", str(self.home), str(self.repo.parent), str(restricted.parent),
                     str(self.home / policy.BBX_RUNS_ROOT.removeprefix("~/"))):
            with self.subTest(path=path):
                self.assertEqual(self.classify(grantRoot=path), "red")
        self.assertEqual(self.classify(PERMISSIONS, permissions={"fileSystem": {"write": ["/"]}}), "red")
        self.assertEqual(self.classify(PERMISSIONS, permissions={
            "fileSystem": {"entries": [{"path": {"path": str(self.repo.parent)}}]},
        }), "red")
        self.assertEqual(self.classify(PERMISSIONS, permissions={"network": {"enabled": True}}), "green")
        self.assertEqual(self.classify(PERMISSIONS, permissions={
            "fileSystem": {"write": ["/tmp/bbx/new.txt", str(self.checkout / "output")]},
        }), "green")


class PreToolUseTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="bbx-hook-v9-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.repo, self.wt, self.other = (self.root / name for name in ("repo", "wt", "other"))
        for path in (self.repo, self.wt, self.other):
            path.mkdir()
        git(self.repo, "init", "-q", "-b", "main", "--template=")
        for run_id, paths in (("run", {"v9": self.wt, "other": self.other}), ("other", {"v9": self.other})):
            bbx_ledger.append_event(self.repo, run_id, dict(
                type="run_created", planned_slices=list(paths), target_ref="refs/heads/feat/hook", base_sha="a" * 40,
            ))
            for slice_id, path in paths.items():
                bbx_ledger.append_event(self.repo, run_id, dict(type="slice_created", slice_id=slice_id, wt_real=str(path)))
        script = self.script = self.root / policy.BBX_INSTALLED_PLUGIN.removeprefix("~/") / "runtime/bbx.py"
        script.parent.mkdir(parents=True)
        script.write_text("# fixture for realpath checks\n")
        self.enterContext(patch.dict(os.environ, HOME=str(self.root), CODEX_BLACKBOX_CONFIG_DIR=str(self.root / "config")))
        bbx_schema.set_workspace_autopilot(str(self.repo), False)
        self.enterContext(patch.object(plugin_hook, "safe_emit"))
        self.command = f"python3 -B {shlex.quote(str(script))}"
        self.lock = f"[SUBAGENT_LOCK role=squad_lead task=v9 wt={self.wt} repo={self.repo}]"

    def pre_tool_use(self, command="", *, identity="Root request", cwd=None, tool="run_command", args=None):
        result = []

        def emit(value):
            result.append(value)
            raise SystemExit(0)

        with patch.object(plugin_hook, "emit_json_and_exit", side_effect=emit), self.assertRaises(SystemExit):
            plugin_hook.handle_pre_tool_use({
                "cwd": str(cwd or self.repo), "lastUserInput": identity,
                "toolCall": {"name": tool, "args": {"CommandLine": command} if args is None else args},
            })
        return result[0]

    def decision(self, command, **kwargs):
        return self.pre_tool_use(command, **kwargs)["decision"]

    def test_coordinator_trust_requires_literal_command_and_real_path(self):
        for invocation in ("run", "land-batch", "gc", "child-create", "review", "probe", "stage", "recast", "status"):
            with self.subTest(invocation=invocation):
                self.assertEqual(self.decision(f"{self.command} {invocation}"), "allow")
        for invocation in ("batch-init", "update-spec", "merge-main", "gc --apply", "gc --app",
                           "run > output", "run && true", "run `true`", "run ${TARGET}"):
            with self.subTest(invocation=invocation):
                self.assertEqual(self.decision(f"{self.command} {invocation}"), "ask")
        counterfeit = self.other / "bbx.py"
        counterfeit.touch()
        self.assertEqual(self.decision(f"python3 {counterfeit} run"), "ask")
        self.assertEqual(self.decision(f"env {self.command} run"), "ask")

    def test_autopilot_requires_trusted_valid_bbx_commands_and_confirms_tail_anchors(self):
        bbx_schema.set_workspace_pause(str(self.repo), False)
        bbx_schema.set_workspace_autopilot(str(self.repo), True)
        counterfeit = self.other / "bbx.py"
        counterfeit.touch()
        run = f"{self.command} run {self.repo} run v9"
        autopilot = f"{self.command} autopilot {self.repo} --state"
        for command in (
            f"python3 {counterfeit} run {self.repo} run v9", f"env {run}", f"{run} > output", f"true && {run}",
            f"{run} --auto-st", f"{run} --note -x", f"{autopilot} invalid",
            f"{self.command} run {self.repo} run", f"{run} extra",
            f"{self.command} review {self.repo}", f"{self.command} batch-init {self.repo} --branch feat/x --goal x",
            f"{self.command} merge-main {self.repo} feat/x {'a' * 40}", f"{self.command} gc {self.repo} --apply",
            "bash ./scripts/publish-plugin-release.sh", "git -C . push origin main",
        ):
            with self.subTest(command=command):
                self.assertEqual(self.decision(command), "ask")
        for command in (run, f"{run} --auto-stage", f"{run} --note=-x", f"{autopilot} status",
                        f"{self.command} gc {self.repo}"):
            with self.subTest(command=command):
                self.assertEqual(self.decision(command), "allow")

    def test_locked_agent_cannot_change_specs_or_cross_boundaries(self):
        bound = f"{self.repo} run v9"
        for operation in ("run", "stage", "recast"):
            self.assertEqual(self.decision(f"{self.command} {operation} {bound}", identity=self.lock), "allow")
            for run_id, slice_id in (("run", "other"), ("other", "v9"), ("missing", "v9")):
                with self.subTest(operation=operation, run_id=run_id, slice_id=slice_id):
                    self.assertEqual(self.decision(f"{self.command} {operation} {self.repo} {run_id} {slice_id}",
                                                   identity=self.lock), "deny")
        for invocation in (
            f"run --repo={self.repo} run v9", f"stage {bound} --wt={self.wt}", f"run --re {self.other}",
            f"run {self.other} run v9", f"update-spec {bound}", f"land-batch {self.repo} run",
            "batch-init", "merge-main", "gc --ap",
        ):
            with self.subTest(invocation=invocation):
                self.assertEqual(self.decision(f"{self.command} {invocation}", identity=self.lock), "deny")
        nested = self.repo / "nested"
        nested.mkdir()
        for cwd, repo in ((self.other, self.repo), (nested, ".."), (self.repo.parent, self.repo.name)):
            with self.subTest(cwd=cwd, repo=repo):
                self.assertEqual(self.decision(f"{self.command} run {repo} run v9", identity=self.lock, cwd=cwd),
                                 "allow")
        self.assertEqual(self.decision(f"{self.command} run . run v9", identity=self.lock, cwd=self.other), "deny")
        self.assertEqual(self.decision(f"{self.command} review {self.repo} --prompt prompt.md",
                                       identity=self.lock, cwd=self.other), "deny")
        self.assertEqual(self.decision(f"{self.command} run {bound}",
                                       identity=self.lock.replace("squad_lead", "worker")), "deny")
        for wrapped in (f"true & {self.command} update-spec", f"sh -c '{self.command} update-spec'"):
            self.assertEqual(self.decision(wrapped, identity=self.lock), "deny")

    def test_locked_mutation_requires_a_slice_matcher_and_matching_task(self):
        lock = policy.parse_lock_from_entry_text(self.lock)
        command = f"{self.command} run {self.repo} run v9"
        denied = "BBX run and slice do not match the locked worktree."
        self.assertEqual(shell_guard.locked_bbx_command_denial(command, str(self.repo), lock), denied)
        with patch.object(plugin_hook, "matches_locked_slice", side_effect=RuntimeError) as matcher:
            self.assertEqual(self.decision(command, identity=self.lock.replace("task=v9", "task=other")), "deny")
            matcher.assert_not_called()
            self.assertEqual(self.decision(command, identity=self.lock), "deny")
            matcher.assert_called_once_with(str(self.repo), "run", "v9", str(self.wt))

    def test_every_locked_direct_edit_tool_is_confined_to_the_worktree(self):
        denied = {"decision": "deny", "reason": "SUBAGENT_GUARD_DENY: Tool edit target is outside the locked worktree."}
        for tool in ("write_file", "write_to_file", "edit_file", "replace_file_content", "multi_replace_file_content"):
            with self.subTest(tool=tool):
                self.assertEqual(self.pre_tool_use(identity=self.lock, cwd=self.wt, tool=tool,
                                                   args={"TargetFile": "new.txt"}), {"decision": "allow"})
                self.assertEqual(self.pre_tool_use(identity=self.lock, cwd=self.wt, tool=tool,
                                                   args={"TargetFile": str(self.repo / "new.txt")}), denied)
        self.assertEqual(self.pre_tool_use(tool="write_file", args={"TargetFile": "new.txt"}), {"decision": "allow"})
        self.assertEqual(self.pre_tool_use(identity=self.lock, tool="view_file",
                                           args={"Path": str(self.repo / "new.txt")}), {"decision": "allow"})

    def test_locked_edits_check_all_targets_and_both_path_forms(self):
        (self.wt / "escape").symlink_to(self.repo, target_is_directory=True)
        alias = self.other / "alias"
        alias.symlink_to(self.wt, target_is_directory=True)
        with patch.dict(os.environ, SLICE_WORKTREE=str(self.wt)):
            for path in ("../other/new.txt", "escape/new.txt", str(self.other / "alias/new.txt"),
                         str(self.root / "wt-prefix/new.txt")):
                with self.subTest(path=path):
                    result = self.pre_tool_use(identity=self.lock, cwd=self.wt, tool="multi_replace_file_content",
                                               args={"FilePaths": ["local.txt", path]})
                    self.assertEqual(result["decision"], "deny")
                    self.assertTrue(result["reason"].startswith("SUBAGENT_GUARD_DENY:"))
            result = self.pre_tool_use(identity=self.lock.replace(str(self.wt), "$SLICE_WORKTREE"),
                                       cwd=self.repo, tool="edit_file", args={"Paths": ["$SLICE_WORKTREE/local.txt"]})
            self.assertEqual(result, {"decision": "allow"})
        self.assertEqual(self.pre_tool_use(identity=self.lock.replace(str(self.wt), str(alias)), tool="edit_file",
                                           args={"Paths": [str(alias / "one.txt"), str(self.wt / "two.txt")]}),
                         {"decision": "allow"})

    def test_locked_edits_without_targets_check_the_tool_cwd(self):
        for cwd, args, expected in (
            (self.wt, {}, "allow"), (self.repo, {}, "deny"),
            (self.repo, {"CwD": "../wt"}, "allow"), (self.wt, {"CwD": "../other"}, "deny"),
        ):
            with self.subTest(cwd=cwd, args=args):
                self.assertEqual(self.pre_tool_use(identity=self.lock, cwd=cwd, tool="edit_file",
                                                   args=args)["decision"], expected)

    def test_coordinator_can_still_request_inline_interpreter_commands(self):
        for command in ("python3 -c 'print(1)'", "sh -c 'echo ok'"):
            with self.subTest(command=command):
                self.assertEqual(self.pre_tool_use(command), {"decision": "ask"})

    def test_shell_guard_has_no_runtime_imports(self):
        tree = ast.parse((PLUGIN / "guards/shell_guard.py").read_text(encoding="utf-8"))
        imports = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                imports.append(node.module)
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                imports.extend(alias.name for alias in node.names)
        self.assertFalse({part for name in imports for part in name.split(".")} & {"bbx_ledger", "runtime"})

    def test_ledger_slice_matcher_uses_read_only_complete_events(self):
        log = bbx_ledger.run_log_path(self.repo, "run")
        log.with_suffix(".lock").unlink()
        empty_repo = self.root / "empty"
        empty_repo.mkdir()
        git(empty_repo, "init", "-q", "-b", "main", "--template=")
        with log.open("ab") as stream:
            stream.write(b'{"type":"slice_created"}')  # Unpublished trailing event.
        matches = bbx_ledger.matches_locked_slice
        with patch.object(bbx_ledger, "_file_lock", side_effect=AssertionError("read-only lookup locked")):
            self.assertTrue(matches(self.repo, "run", "v9", str(self.wt)))
            self.assertFalse(matches(self.repo, "run", "missing", str(self.wt)))
            self.assertFalse(matches(self.repo, "run", "v9", str(self.other)))
            self.assertFalse(matches(self.repo, "missing", "v9", str(self.wt)))
            self.assertFalse(matches(empty_repo, "run", "v9", str(self.wt)))
            self.assertFalse((empty_repo / ".git/bbx").exists())
            self.assertFalse(log.with_suffix(".lock").exists())
            self.assertFalse(log.with_name("missing.lock").exists())

            moved = log.with_suffix(".saved")
            log.rename(moved)
            log.symlink_to(moved)
            self.assertFalse(matches(self.repo, "run", "v9", str(self.wt)))
            log.unlink()
            moved.rename(log)
            with log.open("ab") as stream:
                stream.write(b"\n")  # Now the malformed event is complete and must fail closed.
            self.assertFalse(matches(self.repo, "run", "v9", str(self.wt)))

    def test_ledger_slice_matcher_rejects_symlinked_runs_directory(self):
        runs = bbx_ledger.runs_dir(self.repo)
        relocated = self.root / "relocated-runs"
        runs.rename(relocated)
        runs.symlink_to(relocated, target_is_directory=True)
        self.assertFalse(bbx_ledger.matches_locked_slice(self.repo, "run", "v9", str(self.wt)))

    def test_cli_and_locked_reviewer_accept_negative_run_ids(self):
        reviewer = self.lock.replace("squad_lead", "reviewer")
        for run_id in ("-1", "-1.5"):
            with self.subTest(run_id=run_id):
                bbx_ledger.append_event(self.repo, run_id, dict(
                    type="run_created", planned_slices=[], target_ref="refs/heads/feat/hook", base_sha="a" * 40,
                ))
                args = [str(self.repo), run_id]
                result = subprocess.run([sys.executable, "-B", str(PLUGIN / "runtime/bbx.py"), "status", *args],
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(json.loads(result.stdout)["run"]["run_id"], run_id)
                self.assertEqual(parse_bbx_subcommand_args("status", args), ({}, args))
                command = shlex.join([*shlex.split(self.command), "status", *args])
                self.assertEqual(self.decision(command, identity=reviewer), "allow")

    def test_cli_and_guards_require_full_option_names(self):
        positionals = [str(self.repo), "run", "v9"]
        for flags in (("--auto-st",), ("--unknown",), ("--note", "--auto-st")):
            with self.subTest(flags=flags):
                args = [*positionals, *flags]
                result = subprocess.run([sys.executable, "-B", str(PLUGIN / "runtime/bbx.py"), "run", *args],
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(json.loads(result.stdout)["reason"], "INVALID_ARGUMENTS")
                self.assertEqual(parse_bbx_subcommand_args("run", args), (None, []))
                command = shlex.join([*shlex.split(self.command), "run", *args])
                self.assertEqual(self.decision(command, identity=self.lock), "deny")
                self.assertEqual(self.decision(command), "ask")
        command = shlex.join([*shlex.split(self.command), "run", *positionals, "--auto-stage"])
        self.assertEqual(self.decision(command, identity=self.lock), "allow")
        self.assertEqual(self.decision(f"{command} --note=--auto-st", identity=self.lock), "allow")

    def test_quoted_paths_bind_the_same_way_as_legacy_locks(self):
        wt, repo = self.root / "work tree", self.root / "source repo"
        wt.mkdir()
        repo.mkdir()
        lock = f'[SUBAGENT_LOCK role=squad_lead task=v9 wt="{wt}" repo="{repo}"]'
        expected = {"role": "squad_lead", "task": "v9", "wt": str(wt), "repo": str(repo)}
        self.assertEqual(policy.parse_lock_from_entry_text(lock), expected)
        self.assertEqual(policy.parse_lock_from_entry_text(f"<SYSTEM_MESSAGE>[Message] sender=lead content={lock}"),
                         expected)
        self.assertEqual(policy.parse_lock_from_entry_text(self.lock), {**expected, "wt": str(self.wt), "repo": str(self.repo)})
        command = f"{self.command} status {shlex.quote(str(repo))}"
        self.assertEqual(self.decision(command, identity=lock, cwd=wt), "allow")

    def test_read_only_commands_can_inspect_the_bbx_script(self):
        script = "plugin/runtime/bbx.py"
        for command in (
            f"git status --short -- {script}", f"git -C . diff -- {script}",
            f"git log -- {script}", f"git show HEAD:{script}",
            f"cat {script}", f"head -n 5 {script}", f"tail -n 5 {script}",
            f"grep result {script}", f"rg result {script}", f"wc -l {script}", f"ls -l {script}", f"stat {script}",
        ):
            with self.subTest(command=command):
                self.assertEqual(self.decision(command, identity=self.lock), "allow")

    def test_non_root_cannot_pass_bbx_script_to_an_indirect_command(self):
        identity = f"[SUBAGENT_LOCK role=squad_lead task=v9 wt={self.wt} repo={self.repo}]"
        for command in (
            "printf '%s' bbx.py", "printf '%s' script=runtime/bbx.py", "cat source.txt > runtime/bbx.py",
            "python3 runtime/bbx.py", "sh runtime/bbx.py", "env python3 runtime/bbx.py",
            "xargs python3 runtime/bbx.py", "rg --pre runtime/bbx.py pattern",
            "git diff --output runtime/bbx.py",
        ):
            with self.subTest(command=command):
                self.assertEqual(self.decision(command, identity=identity), "deny")
        self.assertEqual(self.decision("true # mentions bbx.py", identity=identity), "allow")

    def test_bbx_json_and_repo_position_are_parsed_literally(self):
        (self.repo / "orders").mkdir()
        cmd = f"{self.command} run {self.repo} run v9"
        findings = shlex.quote('[{"id":"f1"}]')
        self.assertEqual(self.decision(f"{cmd} --findings {findings}"), "allow")
        self.assertEqual(self.decision(f"{cmd} --findings={findings}", identity=self.lock), "allow")
        self.assertEqual(self.decision(f"{self.command} run --note {self.other} {self.repo} run v9",
                                       identity=self.lock), "allow")
        self.assertEqual(self.decision(f"{self.command} run {self.wt} run v9", identity=self.lock), "deny")
        self.assertEqual(self.decision(f"{self.command} probe --backend codex", identity=self.lock), "allow")
        full_findings = shlex.quote(json.dumps([
            {"id": "f1", "message": 'Keep "quoted" text, `true`, $TMPDIR and an apostrophe (\').'},
        ]))
        for options in (
            "--findings '[$VAR]'", "--findings '[`true`]'", r"--findings '[\\]'",
            f"--findings {full_findings}", '--note "clean __pycache__/*.pyc"', "--note ''", '--note ""',
        ):
            with self.subTest(options=options):
                self.assertEqual(self.decision(f"{cmd} {options}"), "allow")
                self.assertEqual(self.decision(f"{cmd} {options}", identity=self.lock), "allow")
        for source in ('[{"id":"f1"}]', '"\'"[abc]"\'"', '"[$VAR]"', '"[`true`]"', r'"[\\]"', "~root/x", "=cmd"):
            with self.subTest(source=source):
                self.assertEqual(self.decision(f"{cmd} --findings {source}"), "ask")
                self.assertEqual(self.decision(f"{cmd} --findings {source}", identity=self.lock), "deny")

    def test_home_path_preserves_repeated_slashes(self):
        self.assertEqual(policy.home_path("~//docs", self.root), f"{self.root}//docs")

    def test_bbx_host_guard_checks_paths_without_expanding_literal_values(self):
        run = f"{self.command} run {self.repo} run v9"
        review = f"{self.command} review {self.repo}"
        with patch.dict(os.environ, SECRET_DIR=str(self.root / ".ssh")):
            self.assertEqual(self.decision(f"{run} --note '$SECRET_DIR/x'"), "allow")
            self.assertEqual(self.decision(f"{run} --note '$SECRET_DIR/x'", identity=self.lock), "allow")
            self.assertEqual(self.decision(f"{review} --prompt '$SECRET_DIR/x'"), "allow")
            self.assertEqual(self.decision(f"{review} --prompt ~/.ssh/id_rsa"), "deny")

    def test_bbx_host_guard_checks_interpreter_and_script_entry_paths(self):
        (self.root / ".ssh").mkdir()
        (self.root / "python3").symlink_to(shutil.which("python3") or "/usr/bin/python3")
        traversing_script = f"~/.ssh/../{self.script.relative_to(self.root)}"
        for invocation in (f"status {shlex.quote(str(self.repo))}", "run --help", "merge-main --help"):
            for identity in ("Root request", self.lock):
                self.assertEqual(self.decision(f"{self.command} {invocation}", identity=identity), "allow")
                for prefix in (
                    traversing_script,
                    f"python3 -B {traversing_script}",
                    f"~/.ssh/../python3 -B {shlex.quote(str(self.script))}",
                ):
                    with self.subTest(prefix=prefix, invocation=invocation, identity=identity):
                        self.assertEqual(self.pre_tool_use(f"{prefix} {invocation}", identity=identity), {
                            "decision": "deny", "reason": "SUBAGENT_GUARD_DENY: Command touches a protected path.",
                        })

    def test_locked_bbx_keeps_only_existing_file_operand_roots(self):
        self.wt.rmdir()
        status = f"{self.command} status {self.repo}"
        atlas = f"{self.command} atlas {self.repo}"
        self.assertEqual(self.decision(status, identity=self.lock), "allow")
        self.assertEqual(self.decision(f"{atlas} --out={self.wt}/atlas.json", identity=self.lock), "deny")
        self.assertEqual(self.decision(f"{atlas} --out={self.repo}/atlas.json", identity=self.lock), "allow")

    def test_bbx_review_file_operands_must_stay_in_repo_or_wt(self):
        (self.wt / "alias").symlink_to(self.other, target_is_directory=True)
        cmd = f"{self.command} review {self.repo}"
        inside = f"{self.wt}/.task-tmp/prompt.md"
        self.assertEqual(self.decision(f"{cmd} --prompt {inside} --out={self.repo}/review.md",
                                       identity=self.lock), "allow")
        for operands in (
            f"--prompt={self.other}/prompt.md", f"--prompt {self.other}/prompt.md",
            f"--prompt {inside} --out={self.other}/review.md", f"--prompt {self.wt}/alias/prompt.md",
        ):
            with self.subTest(operands=operands):
                self.assertEqual(self.decision(f"{cmd} {operands}", identity=self.lock), "deny")

    def test_atlas_is_available_to_locked_roles_and_autopilot_requires_coordinator(self):
        atlas = f"{self.command} atlas {self.repo} --scope 'src,tests docs' --diagnose --json"
        autopilot = f"{self.command} autopilot {self.repo} --state"
        worker = self.lock.replace("squad_lead", "worker")
        reviewer = self.lock.replace("squad_lead", "reviewer")
        for identity in (worker, reviewer):
            self.assertEqual(self.decision(atlas, identity=identity), "allow")
            for option in (f"--out={self.wt}/atlas.json", "--refresh"):
                self.assertEqual(self.decision(f"{atlas} {option}", identity=identity), "deny")
        self.assertEqual(self.decision(f"{atlas} --refresh --out={self.wt}/atlas.json", identity=self.lock), "allow")
        self.assertEqual(self.decision(f"{atlas} --out={self.other}/atlas.json", identity=self.lock), "deny")
        self.assertEqual(self.decision(f"{autopilot} on"), "allow")
        self.assertEqual(self.decision(f"{autopilot} invalid"), "ask")
        for identity in (worker, self.lock):
            self.assertEqual(self.decision(f"{autopilot} toggle", identity=identity), "deny")

    def test_bbx_help_telemetry_is_a_generic_worktree_command(self):
        args = {"CommandLine": f"{self.command} run --help"}
        self.assertEqual(classify_post_tool("run_command", args, "", 0),
                         ("worktree", "run_command", 0, False, "NONE"))

    def test_telemetry_uses_existing_action_names(self):
        sha = "a" * 40
        for invocation, action in {
            f"run {self.repo} run slice --backend sol": "sol_worker_run",
            f"run {self.repo} run slice --backend=astra": "astra_worker_run",
            f"run {self.repo} run astra --backend codex": "sol_worker_run",
            f"run {self.repo} run slice --backend codex --tier astra": "astra_worker_run",
            f"run {self.repo} run slice --tier=sol --backend=codex": "sol_worker_run",
            f"run {self.repo} run slice --tier=astra": "astra_worker_run",
            f"review {self.repo} --prompt prompt.md --mode plan-audit": "plan_audit_run",
            f"review {self.repo} --prompt=prompt.md --mode=plan-audit": "plan_audit_run",
            f"review {self.repo} --prompt prompt.md": "reviewer_run",
            "probe": "pool_probe",
            f"child-create {self.repo} feat/child": "child_create",
            f"stage {self.repo} run slice": "stage_agile",
            f"land-batch {self.repo} run": "land_batch",
            f"merge-main {self.repo} feat/child {sha}": "child_merge",
            f"recast {self.repo} run slice": "recast_worktree",
            f"batch-init {self.repo} --branch feat/child --goal check --slices '[]'": "batch_init",
        }.items():
            with self.subTest(invocation=invocation):
                args = {"CommandLine": f"{self.command} {invocation}"}
                comp, actual, _, _, _ = classify_post_tool("run_command", args, "", 0)
                self.assertEqual(actual, action)
                if invocation.partition(" ")[0] in {"run", "review", "probe"}:
                    self.assertEqual(comp, "codex_bridge")
        for retired in (
            f"review {self.repo} --prompt prompt.md --plan",
            f"review {self.repo} --prompt prompt.md --plan-audit",
            f"run {self.repo} run slice --model astra",
            f"plan-audit {self.repo}",
            f"run-plan-audit {self.repo}",
        ):
            with self.subTest(retired=retired):
                args = {"CommandLine": f"{self.command} {retired}"}
                self.assertEqual(classify_post_tool("run_command", args, "", 0),
                                 ("worktree", "run_command", 0, False, "NONE"))

    def test_multiline_quoted_bbx_arguments_and_control_char_guards(self):
        cmd = f"{self.command} run {self.repo} run v9 --continue --auto-stage"
        single_quoted_note = (
            'Upstream Chief Architect has pre-verified all direct File: URLs, keep "待核验" replaced:\n'
            "1. Museum (CC0 1.0):\n"
            "   - Red_Monkey: https://commons.wikimedia.org/wiki/File:%27Red_Monkey%27.JPG\n"
            "2. Additional files:\n"
            "   - Met woodblock (cropped).jpg"
        )
        double_quoted_note = (
            "Keep the real Unix domain socket server (createBridgeServer) intact:\n"
            "1) Extract createBridgeHandler helper (check typeof socket.setTimeout === 'function').\n"
            "2) In test/sidecar_bridge.test.js: call t.skip('EPERM') ONLY on error?.code === 'EPERM'.\n"
            "Commit cleanly and re-run the frozen verify_cmd."
        )
        multiline_findings = '[\n  {"code": "VERIFY_FAILED", "summary": "line1\\nline2"}\n]'
        for allowed in (
            f"{cmd} --note '{single_quoted_note}'",
            f'{cmd} --note "{double_quoted_note}"',
            f"{cmd} --findings '{multiline_findings}'",
        ):
            with self.subTest(allowed=allowed[:80]):
                self.assertEqual(self.decision(allowed), "allow")
                self.assertEqual(self.decision(allowed, identity=self.lock), "allow")

        rejected = (
            f"{cmd}\nwhoami",
            f"\n{cmd}",
            f"{cmd}\n",
            f"{cmd} --note 'unterminated\nwhoami",
            f'{cmd} --note "unterminated\nwhoami',
            f"{cmd} --note 'line1\rline2'",
            f'{cmd} --note "line1\n$(id)"',
            f'{cmd} --note "line1\n`id`"',
            f'{cmd} --note "line1\n\\nline2"',
        )
        for bad in rejected:
            with self.subTest(bad=repr(bad)):
                self.assertEqual(self.decision(bad), "ask")
                self.assertEqual(self.decision(bad, identity=self.lock), "deny")

        bbx_schema.set_workspace_pause(str(self.repo), False)
        bbx_schema.set_workspace_autopilot(str(self.repo), True)
        for bad in rejected:
            with self.subTest(autopilot_bad=repr(bad)):
                self.assertEqual(self.decision(bad), "ask")

        for nul_cmd in (f"{cmd} --note 'a\x00b'", "echo 'a\x00b'"):
            for identity in ("Root request", self.lock):
                with self.subTest(nul_cmd=repr(nul_cmd), identity=identity):
                    result = self.pre_tool_use(nul_cmd, identity=identity)
                    self.assertEqual(result, {
                        "decision": "deny",
                        "reason": "SUBAGENT_GUARD_DENY: Command contains a NUL byte.",
                    })

    def test_status_slice_positional_and_extra_argument_decisions(self):
        worker = self.lock.replace("squad_lead", "worker")
        reviewer = self.lock.replace("squad_lead", "reviewer")
        single = f"{self.command} status {self.repo} run v9"
        extra = f"{single} extra"
        for identity in ("Root request", self.lock, worker, reviewer):
            with self.subTest(single_identity=identity):
                self.assertEqual(self.decision(single, identity=identity), "allow")
        self.assertEqual(self.decision(extra), "ask")
        for identity in (self.lock, worker, reviewer):
            with self.subTest(extra_identity=identity):
                self.assertEqual(self.decision(extra, identity=identity), "deny")
        bbx_schema.set_workspace_pause(str(self.repo), False)
        bbx_schema.set_workspace_autopilot(str(self.repo), True)
        self.assertEqual(self.decision(single), "allow")
        self.assertEqual(self.decision(extra), "ask")
