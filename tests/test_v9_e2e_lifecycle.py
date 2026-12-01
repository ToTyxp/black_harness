"""V9 CLI integration against real Git repositories and macOS Seatbelt."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

PLUGIN = Path(__file__).resolve().parents[1] / "plugin"
CLI = PLUGIN / "runtime" / "bbx.py"
BRANCH = "feat/lifecycle"
REF = f"refs/heads/{BRANCH}"
SESSION = "offline:worker-session"
REVIEW_SESSION = "offline:review-session"
REVIEW_OUTPUT = "Review complete.\n"


def worker_turn(request, *, action, name, rendezvous):
    from bbx_adapters import TurnResult

    cwd = Path(request.cwd)
    if rendezvous:
        barrier = Path(rendezvous)
        (barrier / name).touch()
        deadline = time.monotonic() + 15
        while len(list(barrier.iterdir())) < 2:
            if time.monotonic() >= deadline:
                raise TimeoutError("Both slices must enter their turns concurrently")
            time.sleep(0.02)
    if action in {"resume", "next", "amend"} and request.session_id != SESSION:
        raise AssertionError(f"Worker session was not reused: {request.session_id!r}")

    def step(*args):
        result = subprocess.run(["./.task-tmp/bbx-step-git", *args], cwd=cwd, capture_output=True, text=True)
        if result.returncode:
            raise RuntimeError(result.stderr)
        return result.stdout.strip()

    if action != "resume":
        path = f"src/{name}.txt"
        content = "next" if action == "next" else "updated"
        if action == "amend":
            content = "amended"
        (cwd / path).write_text(f"{content} {name}\n", encoding="utf-8")
        step("add", path)
        if action == "amend":
            step("-c", f"core.hooksPath={os.devnull}", "commit", "--amend", "--no-verify", "-qm", "Amended")
        else:
            msg = (f"fix({name}): Update fixture\n\n"
                   "Intent: Exercise the real step hook\nApproach: Update the tracked file\n"
                   "Verify: Read the pinned file")
            step("commit", "-qm", msg)
    if action == "interrupt":
        return TurnResult(False, 75, request.backend, SESSION, reason="idle_timeout", can_retry_salvage=True)
    receipt = {"state": "completed", "summary": "Fixture complete", "assumptions": []}
    return TurnResult(True, 0, request.backend, SESSION, worker_state=receipt["state"],
                      summary=receipt["summary"], raw_text=json.dumps(receipt))


def review_turn(*, backend, repo_dir, prompt_text, role, effort, session_id, edit=None, commit=False, stage=False,
                model=None):
    from bbx_adapters import TurnResult

    assert prompt_text == "Review the checkout." and session_id == REVIEW_SESSION
    if edit:
        (Path(repo_dir) / edit).write_text("other edit\n")
        if commit:
            subprocess.run(["git", "commit", "-qam", "Concurrent edit"], cwd=repo_dir, check=True)
        elif stage:
            subprocess.run(["git", "add", "--", edit], cwd=repo_dir, check=True)
    else:
        (Path(repo_dir) / ".DS_Store").write_bytes(b"refreshed")
    return TurnResult(True, 0, backend, session_id, raw_text=REVIEW_OUTPUT)


def isolated_review_turn(request, worker, config, executable, home, model=None, service_tier=None, **_kwargs):
    from bbx_adapters import TurnResult

    cwd = Path(request.cwd)
    assert not worker and request.tier == "reviewer" and request.model == "sol"
    assert model and service_tier == "ultrafast"
    assert cwd != Path(request.repo) and cwd.parent.name.startswith("bbx-review-")
    assert not (cwd / ".task-tmp").exists()

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()

    assert git("rev-parse", "--git-common-dir") == ".git"
    assert git("show", "HEAD:src/left.txt") == "baseline"
    assert git("show", ":src/left.txt") == "staged edit"
    assert git("branch", "--show-current") == "review-source"
    assert git("rev-parse", "review-tag") == git("rev-parse", "HEAD")
    assert (cwd / "src/left.txt").read_text() == "unstaged edit\n"
    assert (cwd / "untracked.txt").read_text() == "untracked\n"
    snapshot = {
        "cwd": str(cwd),
        "ignored": git("check-ignore", "--", "ignored.txt"),
        "status": git("status", "--short", "--branch"),
    }
    probe = cwd / ".task-tmp"
    probe.mkdir()
    subprocess.run([sys.executable, "-B", "-c", "from pathlib import Path; Path('probe').touch()"],
                   cwd=probe, check=True)
    probe.chmod(0o500)
    (cwd / "src/left.txt").write_text("changed only in review\n")
    git("add", "src/left.txt")
    return TurnResult(True, 0, request.backend, raw_text=json.dumps(snapshot)), "", None


def model_fixture_main(argv):
    """Install the offline adapter before the fresh CLI process imports it."""
    sys.path[:0] = [str(PLUGIN), str(PLUGIN / "scripts"), str(CLI.parent)]
    import bbx_adapters
    import bbx_git
    import bbx_ledger

    scenario = json.loads(argv[0])
    if fault := scenario.get("recast_fault"):
        import bbx

        if fault == "install_wrapper":
            with patch.object(bbx_git, "_install_wrapper", side_effect=OSError("wrapper install failed")):
                return bbx.main(argv[1:])
        append_event = bbx_ledger.append_event

        def fail_recast_event(repo, run_id, event):
            if event["type"] == "slice_recast":
                raise OSError("recast ledger write failed")
            return append_event(repo, run_id, event)

        with patch.object(bbx_ledger, "append_event", side_effect=fail_recast_event):
            return bbx.main(argv[1:])
    if scenario.get("interrupt_merge"):
        import bbx
        from bbx_delivery import _branch_tip
        from bbx_schema import MAIN_REF

        write = bbx_ledger.write_merge_record

        def interrupt_final_write(repo, **fields):
            if _branch_tip(repo, MAIN_REF) == fields["verified_sha"]:
                raise KeyboardInterrupt
            return write(repo, **fields)

        with patch.object(bbx_ledger, "write_merge_record", side_effect=interrupt_final_write):
            return bbx.main(argv[1:])
    verify_fixture = scenario.pop("verify_fixture", False)
    if scenario.get("isolated_review"):
        replacements = {
            "_codex_executable": lambda **_: "offline",
            "_proxy_preflight": dict,
            "prepare_home": lambda config, *_: config,
            "_dispatch_codex": isolated_review_turn,
        }
    elif scenario.get("review"):
        replacements = {"run_review": lambda **kwargs: review_turn(
            **kwargs, edit=scenario.get("edit"), commit=scenario.get("commit", False),
            stage=scenario.get("stage", False),
        )}
    else:
        replacements = {"run_turn": lambda request: worker_turn(request, **scenario)}
    with patch.multiple(bbx_adapters, **replacements):
        import bbx

        verify = patch.object(bbx_git, "run_verified_sandbox_cmd", return_value={"ok": True, "exit_code": 0})
        with verify if verify_fixture else nullcontext():
            return bbx.main(argv[1:])


class LifecycleFixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="bbx-lifecycle-"))).resolve()
        home, config = self.root / "home", self.root / "config"
        home.mkdir()
        config.mkdir()
        self.env = dict(os.environ, HOME=str(home), CODEX_BLACKBOX_CONFIG_DIR=str(config),
                        CODEX_BLACKBOX_LOG_DIR=str(self.root / "logs"), GIT_CONFIG_NOSYSTEM="1",
                        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_COUNT="0", GIT_TERMINAL_PROMPT="0", LC_ALL="C")
        self.repo = self.root / "project"
        self.repo.mkdir()
        self.git("init", "--template=", "--initial-branch=main")
        self.git("config", "user.name", "Lifecycle Fixture")
        self.git("config", "user.email", "fixture@example.test")
        (self.repo / "src").mkdir()
        for name in ("left", "right", "followup"):
            (self.repo / "src" / f"{name}.txt").write_text("baseline\n", encoding="utf-8")
        self.git("add", "src")
        self.git("commit", "-qm", "Baseline")
        self.base = self.git("rev-parse", "HEAD")

    def git(self, *args, cwd=None):
        result = subprocess.run(["git", *args], cwd=cwd or self.repo, env=self.env,
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def cli(self, command, *args, model=None, ok=True, crash=False):
        runner = [str(CLI)] if model is None else [__file__, "--offline-model", json.dumps(model)]
        invocation = [sys.executable, "-B", *runner, command, str(self.repo), *map(str, args)]
        if crash:
            invocation = ["/bin/sh", "-c", 'export BBX_TEST_LAND_PID=$$; exec "$@"', "land", *invocation]
        result = subprocess.run(invocation, env=self.env, capture_output=True, text=True, timeout=45)
        if crash:
            self.assertEqual(result.returncode, -signal.SIGKILL, result)
            return
        self.assertEqual(result.returncode, 0 if ok else 1, result)
        payload = json.loads(result.stdout)
        self.assertIs(payload["ok"], ok, payload)
        return payload

    def batch(self, run_id, *slices, verify=None):
        manifest = []
        for name in slices:
            path = f"src/{name}.txt"
            command = shlex.join(["grep", "-Fx", f"updated {name}", path])
            manifest.append({"slice_id": name, "intent": f"Update {name}",
                             "scope": {"allowed": [path], "protected": []}, "verify_cmd": verify or command})
        result = self.cli("batch-init", "--branch", BRANCH, "--goal", "Verify staged changes",
                          "--run-id", run_id, "--slices", json.dumps(manifest))
        return result["run"]["slices"]

    def turn(self, run_id, name, *args, action="commit", ok=True, rendezvous=None, verify_fixture=False):
        return self.cli("run", run_id, name, *args, ok=ok, model={
            "action": action, "name": name, "rendezvous": str(rendezvous) if rendezvous else None,
            "verify_fixture": verify_fixture,
        })

    def trailers(self, commit):
        raw = self.git("show", "-s", "--format=%(trailers:unfold=true)", commit)
        return dict(line.split(": ", 1) for line in raw.splitlines())

    def assert_trailers(self, commit, run_id, name, round_id):
        expected = {"BBX-Run": run_id, "BBX-Slice": name, "BBX-Round": round_id}
        trailers = self.trailers(commit)
        self.assertEqual({tag: trailers.get(tag) for tag in expected}, expected)

    def assert_staged(self, result, run_id, name, clone):
        verify = result["verify"]
        self.assertEqual((verify["ok"], verify["exit_code"], verify["vacuous"]), (True, 0, False))
        self.assertTrue(result["staged"])
        oid = result["pinned_oid"]
        self.assertEqual(result["staged_oid"], oid)
        self.assertEqual(self.git("rev-parse", f"refs/bbx/v9/staged/{run_id}/{name}"), oid)
        self.assertFalse(Path(clone).exists())
        return oid

    def runtime_json(self, code, *args):
        output = subprocess.run(
            [sys.executable, "-B", "-c", code, str(self.repo), *map(str, args)],
            env=dict(self.env, PYTHONPATH=os.pathsep.join(map(str, (PLUGIN, CLI.parent, PLUGIN / "scripts")))),
            capture_output=True, text=True, check=True, timeout=20,
        )
        return json.loads(output.stdout)

    def events(self, run_id):
        return self.runtime_json(
            "import json, sys; from bbx_ledger import read_events; print(json.dumps(read_events(*sys.argv[1:])))",
            run_id,
        )


@unittest.skipUnless(sys.platform == "darwin", "macOS Seatbelt is required")
class SeatbeltLifecycleTests(LifecycleFixture):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        probe = subprocess.run(["/usr/bin/sandbox-exec", "-p", "(version 1) (allow default)", "/usr/bin/true"],
                               capture_output=True, text=True)
        if probe.returncode == 71 and "sandbox_apply: Operation not permitted" in probe.stderr:
            raise unittest.SkipTest("The runner cannot apply a nested Seatbelt profile")
        probe.check_returncode()

    def test_parallel_batches_land_and_merge_with_commit_attribution(self):
        child = Path(self.cli("child-create", BRANCH)["child_wt"])
        first = self.batch("batch-one", "left", "right")
        barrier = self.root / "parallel-turns"
        barrier.mkdir()
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = {name: pool.submit(self.turn, "batch-one", name, "--auto-stage", rendezvous=barrier)
                    for name in first}
            sources = {name: self.assert_staged(jobs[name].result(), "batch-one", name, first[name]["wt_real"])
                       for name in first}
        landed = self.cli("land-batch", "batch-one")
        mapping = landed["commit_map"]
        self.assertEqual([(row["slice_id"], row["source_oid"]) for row in mapping], list(sources.items()))
        self.assertEqual(landed["slice_heads"], {row["slice_id"]: row["landed_oid"] for row in mapping})
        self.assertNotEqual(mapping[-1]["source_oid"], mapping[-1]["landed_oid"])
        self.assertEqual(self.git("rev-list", "--reverse", f"{self.base}..{REF}").splitlines(),
                         [row["landed_oid"] for row in mapping])
        for row in mapping:
            self.assert_trailers(row["source_oid"], "batch-one", row["slice_id"], "r1")
            self.assertEqual(self.trailers(row["landed_oid"]), self.trailers(row["source_oid"]))
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=child), landed["landed_oid"])
        self.assertEqual(self.git("rev-parse", "main"), self.base)

        second = self.batch("batch-two", "followup")
        later = self.turn("batch-two", "followup", "--auto-stage")
        self.assert_staged(later, "batch-two", "followup", second["followup"]["wt_real"])
        tip = self.cli("land-batch", "batch-two")["landed_oid"]
        merged = self.cli("merge-main", BRANCH, tip, "--cleanup")
        self.assertEqual(self.git("rev-parse", "HEAD"), tip)
        for name in ("left", "right", "followup"):
            self.assertEqual(self.git("show", f"HEAD:src/{name}.txt"), f"updated {name}")
        self.assertFalse(child.exists())
        self.assertEqual(self.git("status", "--porcelain"), "")
        record_path = Path(merged["merge_record"])
        self.assertEqual(record_path.parts[-2:], ("merges", f"{tip}.json"))
        record = json.loads(record_path.read_text())
        self.assertEqual(record["schema"], "bbx.merge.v2")
        self.assertEqual(
            {key: record[key] for key in ("verified_sha", "target_ref", "main_before", "main_after", "runs")},
            {"verified_sha": tip, "target_ref": REF, "main_before": self.base,
             "main_after": tip, "runs": ["batch-one", "batch-two"]},
        )
        self.assertRegex(record["instance_id"], r"^inst_[0-9a-f]{16}$")
        self.assertTrue(record["merged_at"])
        self.assertEqual([entry["run_id"] for entry in record["run_entries"]], ["batch-one", "batch-two"])
        self.assertTrue(all(entry["has_merged_evidence"] and entry["ledger_offset"] > 0 for entry in record["run_entries"]))
        self.assertEqual(record["reviews"], [])

    def test_r2_keeps_r1_trailers_and_lands_both_commits(self):
        state = self.batch("rounds", "left")["left"]
        first = self.turn("rounds", "left")
        self.cli("update-spec", "rounds", "left", "--patch",
                 json.dumps({"verify_cmd": "grep -Fx 'next left' src/left.txt"}))
        second = self.turn("rounds", "left", "--continue", "--expect-round", "r1", "--auto-stage", action="next")
        tip = self.assert_staged(second, "rounds", "left", state["wt_real"])
        self.assertEqual(second["audit"]["delta_commits"], [tip])
        self.assertEqual(second["full_commits"], [first["head_sha"], tip])
        result = self.cli("land-batch", "rounds")
        self.assertEqual([row["source_oid"] for row in result["commit_map"]], second["full_commits"])
        for index, row in enumerate(result["commit_map"], start=1):
            self.assert_trailers(row["landed_oid"], "rounds", "left", f"r{index}")

    def test_exit_75_salvages_then_zero_delta_resume_verifies_and_stages(self):
        state = self.batch("recovery", "left")["left"]
        interrupted = self.turn("recovery", "left", "--auto-stage", action="interrupt", ok=False)
        self.assertEqual(interrupted["turn"]["exit_code"], 75)
        self.assertEqual(interrupted["session_id"], SESSION)
        self.assertEqual(interrupted["salvage"], {
            "salvaged_count": 1, "previous_head_sha": self.base,
            "salvaged_head_sha": interrupted["head_sha"], "rejected_reason": None,
        })
        self.assertFalse(interrupted["staged"])
        self.assertIsNone(interrupted["verify"])
        resumed = self.turn("recovery", "left", "--continue", "--expect-round", "r1", "--auto-stage", action="resume")
        tip = self.assert_staged(resumed, "recovery", "left", state["wt_real"])
        self.assertEqual(resumed["audit"]["delta_commits"], [])
        self.assertEqual(tip, interrupted["head_sha"])
        self.assert_trailers(tip, "recovery", "left", "r1")

    def test_verify_rejects_nonzero_and_empty_tests(self):
        for name, verify, exit_code, reason, vacuous in (
            ("left", "exit 5", 5, "VERIFY_NONZERO_EXIT", False),
            ("right", "printf 'Ran 0 tests\\n'", 0, "VERIFY_VACUOUS", True),
        ):
            with self.subTest(name=name):
                state = self.batch(f"verify-{name}", name, verify=verify)[name]
                result = self.turn(f"verify-{name}", name, "--auto-stage", ok=False)
                self.assertEqual(result["reason"], reason, result)
                self.assertEqual(result["verify"]["exit_code"], exit_code)
                self.assertIs(result["verify"]["vacuous"], vacuous)
                self.assertFalse(result["staged"])
                self.assertEqual(self.git("for-each-ref", "--format=%(refname)", "refs/bbx/v9/staged"), "")
                self.assertTrue(Path(state["wt_real"]).exists())


class GitAndReviewLifecycleTests(LifecycleFixture):
    def test_receipt_git_stat_reports_a_missing_object(self):
        stat = self.runtime_json(
            "import json, sys; from bbx_git import receipt_git_stat; "
            "repo, base, missing = sys.argv[1:]; print(json.dumps(receipt_git_stat(repo, '', base, missing)))",
            self.base, "f" * 40,
        )
        self.assertEqual(stat, "Git 统计不可用")

    def test_step_commit_uses_canonical_round_config(self):
        run_id, name = "step-config", "left"
        state = self.batch(run_id, name)[name]
        step_repo = Path(state["wt_real"]) / ".task-tmp/step-repo.git"

        def round_config():
            output = self.git("config", "--local", "--get-regexp", r"^bbx\.", cwd=step_repo)
            return dict(line.split(" ", 1) for line in output.splitlines())

        expected = {"bbx.runid": run_id, "bbx.sliceid": name}
        self.assertEqual(round_config(), expected)

        interrupted = self.turn(run_id, name, action="interrupt", ok=False)
        head = interrupted["salvage"]["salvaged_head_sha"]
        self.assertNotEqual(head, self.base)
        self.assertEqual(round_config(), {**expected, "bbx.roundid": "r1"})
        self.assert_trailers(head, run_id, name, "r1")

    def test_step_wrapper_no_longer_exports_bundles(self):
        clone = Path(self.batch("step-wrapper", "left")["left"]["wt_real"])
        wrapper = clone / ".task-tmp/bbx-step-git"
        output = self.root / "step.bundle"
        result = subprocess.run([wrapper, "export-bundle", output], env=self.env, cwd=clone,
                                capture_output=True, text=True, timeout=20)
        self.assertNotEqual(result.returncode, 0, result)
        self.assertIn("is not a git command", result.stderr)
        self.assertFalse(output.exists())

    def test_clone_rejects_case_aliases_for_run_and_slice_directories(self):
        clone = Path(self.batch("case-path", "left")["left"]["wt_real"])
        rejected = self.runtime_json("""
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch
import bbx_git

repo, checkout, base, ref = sys.argv[1:]
clone = Path(checkout)
scope = json.loads((clone / ".task-tmp/scope.json").read_bytes())
original_listdir = os.listdir
rejected = []
for component in (clone.parent, clone):
    def listdir(directory):
        return [name.upper() if directory == component.parent and name == component.name else name
                for name in original_listdir(directory)]

    with patch.object(os, "listdir", side_effect=listdir):
        try:
            bbx_git.create_slice_clone(repo, run_id="case-path", slice_id="left", base_sha=base,
                                       target_ref=ref, scope=scope)
        except bbx_git.schema.SchemaError as exc:
            rejected.append([exc.code, exc.message])
print(json.dumps(rejected))
""", clone, self.base, REF)
        self.assertEqual([code for code, _ in rejected], ["CLONE_BINDING_MISMATCH"] * 2)
        for (_, detail), component in zip(rejected, (clone.parent, clone)):
            self.assertTrue(detail.endswith(str(component)), detail)

    def test_landing_recovers_after_process_dies_between_ref_and_ledger(self):
        self.batch("crash", "left")
        self.turn("crash", "left", "--auto-stage", verify_fixture=True)
        # Kill the CLI after Git commits the child ref but before batch_landed.
        hook = self.repo / ".git/hooks/reference-transaction"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(
            '#!/bin/sh\n'
            '[ "$1" = committed ] && [ -n "${BBX_TEST_LAND_PID:-}" ] || exit 0\n'
            'while read -r old new ref; do\n'
            f'  [ "$ref" != {REF} ] || kill -KILL "$BBX_TEST_LAND_PID"\n'
            'done\n'
        )
        hook.chmod(0o700)
        self.cli("land-batch", "crash", crash=True)
        prepared = self.events("crash")[-1]
        self.assertEqual(prepared["type"], "batch_landing_prepared")
        self.assertEqual(self.git("rev-parse", REF), prepared["landed_oid"])
        recovered = self.cli("land-batch", "crash")
        self.assertEqual(recovered["commit_map"], prepared["commit_map"])
        self.assertEqual(recovered["landed_oid"], prepared["landed_oid"])
        kinds = [event["type"] for event in self.events("crash")]
        self.assertEqual(kinds[-2:], ["batch_landing_prepared", "batch_landed"])
        self.assertEqual(kinds.count("batch_landing_prepared"), 1)
        retry = self.cli("land-batch", "crash")
        core_fields = ("ok", "run_id", "target_ref", "current_tip", "landed_oid", "commit_map", "slice_heads")
        self.assertEqual({key: retry[key] for key in core_fields}, {key: recovered[key] for key in core_fields})
        self.assertEqual([event["type"] for event in self.events("crash")], kinds)

    def test_two_batches_land_concurrently_on_one_child(self):
        for name in ("left", "right"):
            self.batch(name, name)
            self.turn(name, name, "--auto-stage", verify_fixture=True)
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(self.cli, "land-batch", name) for name in ("left", "right")]
            tips = {job.result()["landed_oid"] for job in jobs}
        self.assertEqual(set(self.git("rev-list", f"{self.base}..{REF}").splitlines()), tips)
        for name in ("left", "right"):
            self.assertEqual(self.git("show", f"{REF}:src/{name}.txt"), f"updated {name}")

    def rebased_landed_child(self):
        child = Path(self.cli("child-create", BRANCH)["child_wt"])
        self.batch("rebased", "left")
        (child / "src" / "left.txt").write_text("landed change\n")
        self.git("add", "src/left.txt", cwd=child)
        self.git("commit", "-qm", "Land batch", "-m", "BBX-Run: rebased", cwd=child)
        landed = self.git("rev-parse", "HEAD", cwd=child)
        subprocess.run(
            [sys.executable, "-B", "-c",
             "import sys; from bbx_ledger import append_event; "
             "append_event(sys.argv[1], 'rebased', {'type': 'batch_landed', 'landed_oid': sys.argv[2]})",
             str(self.repo), landed],
            env=dict(self.env, PYTHONPATH=os.pathsep.join(map(str, (PLUGIN, CLI.parent, PLUGIN / "scripts")))),
            capture_output=True, check=True, timeout=20,
        )
        self.git("commit", "--allow-empty", "-qm", "Advance main")
        main_before = self.git("rev-parse", "HEAD")
        self.git("rebase", "main", cwd=child)
        verified = self.git("rev-parse", "HEAD", cwd=child)
        self.assertNotEqual(verified, landed)
        return child, main_before, verified

    def test_merge_records_rebased_batch_before_cleanup_and_retries(self):
        child, main_before, verified = self.rebased_landed_child()
        dirty = child / "pending.txt"
        dirty.write_text("preserve me")
        self.cli("merge-main", BRANCH, verified, "--cleanup", ok=False)
        self.assertEqual(self.git("rev-parse", "main"), verified)
        record, = self.cli("status")["merges"]
        self.assertEqual((record["main_before"], record["runs"]), (main_before, ["rebased"]))
        self.assertTrue(dirty.exists())
        dirty.unlink()
        for _ in range(2):
            merged = self.cli("merge-main", BRANCH, verified, "--cleanup")
            self.assertEqual(merged["main_before"], main_before)
            self.assertFalse(child.exists())
            self.assertEqual(self.cli("status")["merges"], [record])

    def test_merge_retry_after_interrupted_final_write_and_further_main_advance(self):
        child, main_before, verified = self.rebased_landed_child()
        stopped = self.cli("merge-main", BRANCH, verified, "--cleanup", model={"interrupt_merge": True}, ok=False)
        self.assertEqual(stopped["reason"], "INTERRUPTED")
        self.assertEqual(self.git("rev-parse", "main"), verified)
        self.assertTrue(child.is_dir())
        self.assertEqual(self.cli("status")["merges"], [])
        pending = self.repo / ".git" / "bbx" / "merges" / f".{verified}.pending"
        pending_data = json.loads(pending.read_text())
        intent = {"verified_sha": verified, "target_ref": REF, "main_before": main_before,
                  "main_after": verified, "runs": ["rebased"]}
        self.assertEqual({key: pending_data[key] for key in intent}, intent)
        self.assertRegex(pending_data["instance_id"], r"^inst_[0-9a-f]{16}$")
        self.assertTrue(pending_data["merged_at"])
        self.git("commit", "--allow-empty", "-qm", "Main advances beyond verified child")
        later = self.git("rev-parse", "main")
        self.assertNotEqual(later, verified)

        for _ in range(2):
            merged = self.cli("merge-main", BRANCH, verified, "--cleanup")
            self.assertEqual((merged["main_before"], merged["main_after"]), (main_before, verified))
            self.assertEqual(self.git("rev-parse", "main"), later)
            self.assertEqual(self.git("for-each-ref", "--format=%(refname)", REF), "")
            self.assertFalse(child.exists())
            self.assertFalse(pending.exists())
            recorded, = self.cli("status")["merges"]
            self.assertEqual(recorded["schema"], "bbx.merge.v2")
            self.assertEqual({key: recorded[key] for key in intent}, intent)
            self.assertEqual(recorded["instance_id"], pending_data["instance_id"])
            self.assertEqual(recorded["merged_at"], pending_data["merged_at"])
            self.assertNotIn("intent_source", recorded)

    def test_merge_simplification_threshold_and_pre_invocation_reminder(self):
        child = Path(self.cli("child-create", BRANCH)["child_wt"])
        for index in range(9):
            self.git("commit", "--allow-empty", "-qm", f"Child change {index + 1}", cwd=child)
        ninth = self.git("rev-parse", "HEAD", cwd=child)
        self.assertNotIn("simplification_due", self.cli("merge-main", BRANCH, ninth))

        self.git("commit", "--allow-empty", "-qm", "Child change 10", cwd=child)
        tenth = self.git("rev-parse", "HEAD", cwd=child)
        merged = self.cli("merge-main", BRANCH, tenth, "--cleanup")
        due = merged["simplification_due"]
        self.assertTrue(due["due"])
        self.assertEqual((due["main_sha"], due["last_scanned_main_sha"]), (tenth, self.base))
        self.assertEqual((due["commits_since_last"], due["threshold"]), (10, 10))

        def reminders(text, session):
            payload = {
                "hookEventName": "PreInvocation", "cwd": str(self.repo), "workspacePaths": [str(self.repo)],
                "lastUserInput": text, "conversationId": session,
            }
            result = subprocess.run(
                [sys.executable, "-B", str(PLUGIN / "scripts/plugin_hook.py")], env=self.env,
                text=True, input=json.dumps(payload), capture_output=True, timeout=20, check=True,
            )
            return [message for step in json.loads(result.stdout).get("injectSteps", [])
                    if (message := step["systemMessage"]["systemMessage"]).startswith("[BBX Simplification Due]")]

        self.assertEqual(reminders("/plan Review changes", "planning"), [])
        self.assertEqual(reminders("Continue the discussion", "planning"), [])
        with ThreadPoolExecutor(max_workers=2) as pool:
            calls = [pool.submit(reminders, "Proceed", f"coordinator-{i}") for i in range(2)]
            self.assertEqual([line for future in calls for line in future.result()], [due["reminder"]])
        self.assertEqual(reminders("Proceed", "coordinator-0"), [])

        self.git("commit", "--allow-empty", "-qm", "Another main change")
        next_reminder, = reminders("Continue the work", "coordinator-0")
        self.assertIn("11", next_reminder)
        self.assertEqual(next_reminder.splitlines(), [next_reminder])

    def test_failed_main_fast_forward_clears_pending_without_recording_merge(self):
        child, main_before, verified = self.rebased_landed_child()
        edited = self.repo / "src" / "left.txt"
        edited.write_text("local main edit\n")

        result = self.cli("merge-main", BRANCH, verified, "--cleanup", ok=False)
        self.assertEqual((result["phase"], result["reason"]), ("command", "DIRTY_OR_MOVED_WORKTREE"))
        self.assertIn("tracked edits", result["detail"])
        self.assertEqual(self.git("rev-parse", "main"), main_before)
        self.assertEqual(self.cli("status")["merges"], [])
        self.assertFalse((self.repo / ".git" / "bbx" / "merges" / f".{verified}.pending").exists())
        self.assertEqual(self.git("rev-parse", REF), verified)
        self.assertTrue(child.is_dir())
        self.assertEqual(edited.read_text(), "local main edit\n")

    def test_child_create_reports_main_branch_guard_reason(self):
        result = self.cli("child-create", "main", ok=False)
        self.assertEqual((result["phase"], result["reason"]), ("command", "MAIN_BRANCH_DENY"))
        self.assertIn("branch other than main", result["detail"])

    def test_review_disallows_output_in_any_worktree_or_common_git(self):
        child = Path(self.cli("child-create", BRANCH)["child_wt"])
        prompt = self.root / "review.md"
        prompt.write_text("Review the checkout.")
        primary = self.repo
        self.repo = primary / "src"
        for out in (primary / ".git" / "out.md", child / "out.md", primary / "out.md"):
            with self.subTest(out=out):
                result = self.cli("review", "--prompt", prompt, "--out", out, ok=False)
                self.assertEqual(result["reason"], "OUTPUT_INSIDE_REVIEW_TREE")
                self.assertFalse(out.exists())
        self.repo = self.root / "separate-checkout"
        self.repo.mkdir()
        common = self.root / "separate-git-dir"
        self.git("init", "--template=", "--separate-git-dir", str(common))
        out = common / "out.md"
        result = self.cli("review", "--prompt", prompt, "--out", out, ok=False)
        self.assertEqual(result["reason"], "OUTPUT_INSIDE_REVIEW_TREE")
        self.assertFalse(out.exists())

    def test_executable_review_runs_in_a_disposable_copy_of_a_linked_worktree(self):
        prompt = self.root / "review.md"
        prompt.write_text("Review the checkout.")
        worktree = self.root / "linked-worktree"
        self.git("tag", "review-tag")
        self.git("worktree", "add", "-b", "review-source", str(worktree))
        exclude = self.repo / ".git" / "info" / "exclude"
        exclude.parent.mkdir(exist_ok=True)
        exclude.write_text("/ignored.txt\n")
        self.repo = worktree
        tracked = worktree / "src/left.txt"
        tracked.write_text("staged edit\n")
        self.git("add", "src/left.txt")
        tracked.write_text("unstaged edit\n")
        (worktree / "untracked.txt").write_text("untracked\n")
        (worktree / "ignored.txt").write_text("ignored\n")
        ignored = self.git("check-ignore", "--", "ignored.txt")
        before = self.git("status", "--short", "--branch")
        result = self.cli("review", "--prompt", prompt, "--model", "sol", model={"isolated_review": True})
        self.assertNotIn("warning", result)
        snapshot = json.loads(result["raw_text"])
        self.assertEqual(snapshot["ignored"], ignored)
        self.assertEqual(snapshot["status"], before)
        self.assertFalse(Path(snapshot["cwd"]).parent.exists())
        self.assertFalse((worktree / ".task-tmp").exists())
        self.assertEqual(tracked.read_text(), "unstaged edit\n")
        self.assertEqual(self.git("show", ":src/left.txt"), "staged edit")
        self.assertEqual(self.git("status", "--short", "--branch"), before)

    def test_review_git_does_not_copy_a_symlinked_exclude_file(self):
        exclude = self.repo / ".git" / "info" / "exclude"
        exclude.parent.mkdir(exist_ok=True)
        target = self.root / "external-exclude"
        target.write_text("/ignored.txt\n")
        exclude.symlink_to(target)
        sandbox = self.root / "sandbox"
        sandbox.mkdir()
        self.runtime_json(
            "import sys; from pathlib import Path; from bbx_git import _copy_review_git; "
            "_copy_review_git(*map(Path, sys.argv[1:])); print('null')",
            sandbox,
        )
        copied = sandbox / ".git" / "info" / "exclude"
        self.assertFalse(copied.is_symlink())
        self.assertFalse(copied.exists())

    def test_review_detects_head_changes_and_equal_length_edits(self):
        (self.repo / "src/left.txt").write_text("first edit\n")
        (self.repo / "src/followup.txt").write_text("other local edit\n")
        prompt = self.root / "review.md"
        prompt.write_text("Review the checkout.")
        subdir = self.repo / "docs"
        subdir.mkdir()
        for path, commit in (("src/left.txt", False), ("src/right.txt", True)):
            with self.subTest(path=path):
                root = self.repo
                self.repo = subdir
                result = self.cli("review", "--prompt", prompt, "--session", REVIEW_SESSION,
                                  model={"review": True, "edit": path, "commit": commit})
                self.repo = root
                self.assertEqual(result["warning"], {"reason": "REVIEW_TREE_CHANGED", "paths": [path]})
                if not commit:
                    self.git("commit", "-qam", "First review edit")

    def test_review_detects_edits_before_the_first_commit(self):
        self.repo = self.root / "unborn"
        self.repo.mkdir()
        self.git("init", "--template=")
        file = self.repo / "file.txt"
        file.write_text("baseline\n")
        unchanged = self.repo / "unchanged.txt"
        unchanged.write_text("other local edit\n")
        self.git("add", "--", file.name, unchanged.name)
        prompt = self.root / "review.md"
        prompt.write_text("Review the checkout.")
        result = self.cli("review", "--prompt", prompt, "--session", REVIEW_SESSION,
                          model={"review": True, "edit": file.name, "stage": True})
        self.assertEqual(result["warning"], {"reason": "REVIEW_TREE_CHANGED", "paths": [file.name]})

    def test_hook_bypassing_amend_is_rejected(self):
        state = self.batch("rewrite", "left")["left"]
        first = self.turn("rewrite", "left", action="interrupt", ok=False)
        original = first["salvage"]["salvaged_head_sha"]
        self.assertNotEqual(original, self.base)
        result = self.turn("rewrite", "left", "--continue", "--auto-stage", action="amend", ok=False)
        self.assertEqual((result["phase"], result["reason"]), ("audit", "FENCE_REJECTED"), result)
        self.assertIn(f"does not descend from {original}", " ".join(result["audit"]["violations"]))
        self.assertFalse(result["staged"])
        self.assertIsNone(result["verify"])
        self.assertEqual(result["head_sha"], original)
        step_repo = Path(state["wt_real"]) / ".task-tmp/step-repo.git"
        self.assertNotEqual(self.git("rev-parse", "refs/heads/step", cwd=step_repo), original)

    def test_recast_archives_step_commits_and_preserves_notes(self):
        state = self.batch("recast", "left")["left"]
        interrupted = self.turn("recast", "left", action="interrupt", ok=False)
        clone = Path(state["wt_real"])
        notes = clone / ".task-tmp/recast-notes.md"
        notes.write_text("Keep this diagnosis.\n")
        scope = notes.with_name("scope.json").read_bytes()
        (clone / "src/left.txt").write_text("Uncommitted state")
        recast = self.cli("recast", "recast", "left", "--reason", "Retry from baseline")
        self.assertEqual(recast["archive_ref"], interrupted["head_sha"])
        refs = self.git("for-each-ref", "--format=%(objectname)", "refs/bbx/v9/recast/recast/left/")
        self.assertEqual(refs, interrupted["head_sha"])
        self.assertEqual(notes.read_text(), "Keep this diagnosis.\n")
        self.assertEqual(notes.with_name("scope.json").read_bytes(), scope)
        self.assertEqual((clone / "src/left.txt").read_text(), "baseline\n")
        state = self.cli("status", "recast")["run"]["slices"]["left"]
        self.assertEqual(state["head_sha"], self.base)
        self.assertIsNone(state["session_id"])

    def test_recast_restores_notes_after_wrapper_install_fails(self):
        clone = Path(self.batch("recast-io", "left")["left"]["wt_real"])
        task_tmp = clone / ".task-tmp"
        (task_tmp / "recovery").mkdir()
        notes = {
            task_tmp / "recast-notes.md": b"Keep these exact bytes.\n\xff\n",
            task_tmp / "recovery/recast-notes.md": b"Keep nested notes too.\n",
        }
        for path, data in notes.items():
            path.write_bytes(data)
            path.chmod(0o640)

        failed = self.cli("recast", "recast-io", "left", model={"recast_fault": "install_wrapper"}, ok=False)
        self.assertEqual(failed["detail"], "wrapper install failed")
        self.assertTrue(all(not path.exists() for path in notes))

        self.cli("recast", "recast-io", "left")
        for path, data in notes.items():
            self.assertEqual(path.read_bytes(), data)
            self.assertEqual(path.stat().st_mode & 0o777, 0o640)
        self.assertFalse((task_tmp / ".recast-notes-backup").exists())

    def test_recast_reuses_archive_after_ledger_write_fails(self):
        run_id = "recast-ledger"
        clone = Path(self.batch(run_id, "left")["left"]["wt_real"])
        tip = self.turn(run_id, "left", action="interrupt", ok=False)["head_sha"]
        self.assertNotEqual(tip, self.base)

        failed = self.cli("recast", run_id, "left", model={"recast_fault": "append_event"}, ok=False)
        self.assertEqual(failed["detail"], "recast ledger write failed")
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=clone), self.base)
        self.assertEqual(self.git("rev-parse", "refs/heads/step", cwd=clone / ".task-tmp/step-repo.git"), self.base)
        self.assertNotIn("slice_recast", [event["type"] for event in self.events(run_id)])
        pending = json.loads((clone / ".task-tmp/.recast-pending.json").read_text())
        self.assertEqual((pending["base_sha"], pending["archived"]), (self.base, tip))
        self.assertEqual(self.git("rev-parse", pending["archive_ref"]), tip)

        result = self.cli("recast", run_id, "left")
        self.assertEqual(result["archive_ref"], tip)
        event = self.events(run_id)[-1]
        self.assertEqual((event["type"], event["archive_ref"]), ("slice_recast", tip))
        self.assertEqual(self.git("for-each-ref", "--format=%(refname)", f"refs/bbx/v9/recast/{run_id}/left/"),
                         pending["archive_ref"])

    def test_recast_moves_untracked_root_notes_into_task_directory(self):
        root_data = b"Diagnosis from the original checkout root.\n"
        task_data = b"Diagnosis from task storage.\n"
        for has_task_note in (False, True):
            with self.subTest(has_task_note=has_task_note):
                run_id = "recast-two-notes" if has_task_note else "recast-root-note"
                clone = Path(self.batch(run_id, "left")["left"]["wt_real"])
                root_note = clone / "recast-notes.md"
                task_note = clone / ".task-tmp/recast-notes.md"
                root_note.write_bytes(root_data)
                if has_task_note:
                    task_note.write_bytes(task_data)

                self.cli("recast", run_id, "left")
                self.assertFalse(root_note.exists())
                self.assertIn(root_data, task_note.read_bytes())
                if has_task_note:
                    self.assertIn(task_data, task_note.read_bytes())
                excerpt, dirty = self.runtime_json(
                    "import json, sys; from pathlib import Path; import bbx_git; wt = Path(sys.argv[2]); "
                    "print(json.dumps([bbx_git.read_recast_notes_excerpt(wt), "
                    "bbx_git.check_clean_against_step_tip(wt, wt / bbx_git.STEP_DIR)]))", clone,
                )
                self.assertIn(root_data.decode().strip(), excerpt)
                self.assertEqual(dirty, [])

    def test_recast_keeps_root_notes_tracked_by_baseline(self):
        content = "Baseline notes.\n"
        (self.repo / "recast-notes.md").write_text(content)
        self.git("add", "recast-notes.md")
        self.git("commit", "-qm", "Track baseline notes")
        clone = Path(self.batch("recast-tracked-note", "left")["left"]["wt_real"])

        self.cli("recast", "recast-tracked-note", "left")

        self.assertEqual((clone / "recast-notes.md").read_text(), content)
        self.assertFalse((clone / ".task-tmp/recast-notes.md").exists())
        self.assertEqual(self.git("diff", "HEAD", "--", "recast-notes.md", cwd=clone), "")

    def test_review_preserves_output_and_session_when_finder_refreshes_ds_store(self):
        metadata = self.repo / ".DS_Store"
        prompt = self.root / "review.md"
        prompt.write_text("Review the checkout.")
        for already_exists in (False, True):
            with self.subTest(already_exists=already_exists):
                if already_exists:
                    metadata.write_bytes(b"old")
                out = self.root / f"review-output-{already_exists}.md"
                result = self.cli("review", "--prompt", prompt, "--out", out, "--session", REVIEW_SESSION,
                                  model={"review": True})
                self.assertEqual((result["exit_code"], result["session_id"]), (0, REVIEW_SESSION))
                if already_exists:
                    self.assertNotIn("warning", result)
                self.assertEqual(metadata.read_bytes(), b"refreshed")
                self.assertEqual(result["out"], str(out))
                self.assertEqual(out.read_text(), REVIEW_OUTPUT)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--offline-model"]:
        sys.exit(model_fixture_main(sys.argv[2:]))
    unittest.main()
