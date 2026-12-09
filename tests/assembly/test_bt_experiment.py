"""Offline CLI transcripts for the behavior-tree spike."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import bt_squad_experiment as experiment_script


SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "bt_squad_experiment.py"
TARGET = "refs/heads/feat/spike"
STUB = r'''
import json
from pathlib import Path
import subprocess
import sys
import time

command, repo, *args = sys.argv[1:]
repo = Path(repo)
root = repo.parent
child = root / "child checkout"
state_path = root / "state.json"
state = json.loads(state_path.read_text())
with (root / "calls.jsonl").open("a") as calls:
    calls.write(json.dumps([command, *args]) + "\n")
target = "refs/heads/feat/spike"
main_ref = "refs/heads/main"


def git(cwd, *argv):
    return subprocess.check_output(["git", "-C", str(cwd), *argv], text=True).strip()


def head(cwd):
    return git(cwd, "rev-parse", "HEAD")


def commit(cwd, file, value):
    (cwd / file).write_text(value)
    git(cwd, "add", "--", file)
    git(cwd, "commit", "-qm", value)
    return head(cwd)


def finish(payload, code=0):
    state_path.write_text(json.dumps(state))
    print("BBX diagnostic")
    print(json.dumps(payload))
    sys.exit(code)


def landing(oid, prior, ids, pending=(), conflicts=()):
    return {"advanced": bool(oid), "current_tip": prior, "target_ref": target, "mode": "handoff",
            "landed_oid": oid, "slice_heads": dict.fromkeys(ids, oid or prior), "commit_map": [],
            "shared_paths_merged": [], "staged_checks": [], "partial": bool(pending or conflicts),
            "pending_slices": list(pending), "conflicted_slices": list(conflicts)}


if command == "status":
    if args:
        assert args == [state["run"]["run_id"]]
        finish({"ok": True, "contract_version": "10.3", "run": state["run"]})
    main = head(repo)
    tip = head(child)
    last = state.get("latest_review")
    status = ("UNREVIEWED" if last is None else "HEAD_ADVANCED" if last["reviewed_sha"] != tip
              else "MAIN_DRIFTED" if last["main_base_sha"] != main or subprocess.run(
                  ["git", "-C", str(child), "merge-base", "--is-ancestor", main, tip]).returncode
              else "FRESH")
    finish({"ok": True, "contract_version": "10.3", "branches": [{
        "configured": True, "branch": "feat/spike", "target_ref": target, "head_sha": tip,
        "plan": None, "goal": state.get("goal", "Implement the change"), "gate": "make check",
        "main_base_sha": main, "instance_id": "instance-1", "contract_version": 3,
        "protect": state.get("protect", []), "review_status": status, "latest_review": last,
    }], "runs": [], "total_runs": 0, "merges": [], "total_merges": 0})

if command == "exec":
    assert args[:3] == ["--sandbox", "readonly", "--prompt-text"] and args[4] == "--schema"
    schema = Path(args[5])
    assert json.loads(schema.read_text())["properties"]["slices"]["type"] == "array"
    state["schema"] = str(schema)
    finish({"ok": True, "exit_code": 0, "sandbox": "readonly", "repo_head_sha": head(repo),
            "raw_text": "", "summary": json.dumps({"slices": state["plan_slices"]}), "reason": "",
            "detail": "", "metrics": {}, "session_id": "planner-session", "out": None})

if command == "work":
    branch_flag, branch, run_flag, run_id, slices_flag, encoded = args
    assert (branch_flag, branch, run_flag, slices_flag) == ("--branch", "feat/spike", "--run-id", "--slices")
    slices = json.loads(encoded)
    ids = [row["slice_id"] for row in slices]
    assert run_id not in state.setdefault("run_ids", [])
    state["run_ids"].append(run_id)
    base = head(child)
    run = {"run_id": run_id, "target_ref": target, "child_wt": str(child), "base_sha": base,
           "instance_id": "instance-1", "contract_version": 3, "planned_slices": ids,
           "pending_landing": None, "landed": None, "partial_landed": None, "slices": {}}
    state["run"] = run
    work_mode = state.get("work_mode", "ok")
    reply = {"run_id": run_id, "target_ref": target, "branch": branch, "base_sha": base,
             "child_wt": str(child), "results": []}
    if work_mode == "ok":
        file = "delivery.txt"
        if repair_files := state.get("gate_repair_files"):
            if len(state["run_ids"]) > 1:
                assert len(slices) == 1
                sid = ids[0]
                scope = slices[0]["spec"]["scope"]
                repaired = state.setdefault("gate_repaired_files", [])
                repair_file = next((path for path in repair_files if path in scope["allowed"]
                                    and path not in scope["protected"] and path not in repaired), None)
                if repair_file is None:
                    attempt = {"round_id": "r1", "state": "finished", "reason": "NO_COMMITS",
                               "ok": False, "full_commits": [], "clean": True, "pinned_oid": base}
                    run["slices"][sid] = {"ready": True, "head_sha": base, "rounds": [attempt],
                                          "staged_oid": None, "pending_stage": None}
                    finish({**reply, "ok": False, "failed_slices": ids,
                            "results": [{**attempt, "slice_id": sid, "run_id": run_id}]}, 1)
                file = repair_file
                repaired.append(file)
        tip = commit(child, file, run_id)
        if state.get("expect_gate_repair") and len(state["run_ids"]) > 1 and len(ids) != 1:
            fixed, *unrelated = ids
            land = landing(tip, base, [fixed], pending=unrelated)
            run["partial_landed"] = land
            for sid in ids:
                attempt = {"round_id": "r1", "state": "finished", "reason": "" if sid == fixed else "NO_COMMITS"}
                run["slices"][sid] = {"ready": True, "base_sha": base, "rounds": [attempt],
                                      "staged_oid": tip if sid == fixed else None}
            finish({**reply, "ok": False, "failed_slices": unrelated, "handoff": land}, 1)
        if len(state["run_ids"]) == 1 and state.get("expect_gate_repair"):
            tip = commit(child, "unrelated.txt", "independent delivery")
        land = landing(tip, base, ids)
        run["landed"] = land
        finish({**reply, "ok": True, "head_sha": tip, "landed_oid": tip,
                "land": {"run_id": run_id, **land}, "assumptions": [], "diff_stat": "1 file changed"})
    if work_mode in {"recover", "no_rebase"}:
        if work_mode == "recover":
            assert ids == ["first", "slow", "stage", "conflict"]
            partial = commit(child, "delivery.txt", "partial")
            git(child, "reset", "--hard", base)
            run["pending_landing"] = landing(partial, base, ["first"], ["slow", "stage"], ["conflict"])
        else:
            assert ids == ["conflict"]
            reply["handoff"] = landing(None, base, [], conflicts=ids)
        for sid in ids:
            staged = base if sid in ("first", "conflict") else None
            attempt = {"round_id": "r1", "state": "finished", "turn": {
                "exit_code": 124 if sid == "slow" else 0, "ok": sid != "slow",
                "worker_state": "" if sid == "slow" else "completed",
            }, "ok": bool(staged), "staged": bool(staged), "run_id": run_id, "slice_id": sid}
            run["slices"][sid] = {"slice_id": sid, "base_sha": base, "ready": True,
                                  "rounds": [attempt], "staged_oid": staged,
                                  "pending_stage": base if sid == "stage" else None}
            reply["results"].append(attempt)
        if work_mode == "recover":
            reply["failed_slices"] = ["slow", "stage"]
        finish({**reply, "ok": False}, 1)
    started = work_mode == "outer_timeout"
    for index, sid in enumerate(ids):
        candidate = base
        rounds = []
        if started and index == 0:
            rounds = [{"round_id": "r1", "state": "started"}]
        if started and sid == "verified":
            candidate = commit(child, "verified.txt", "verified candidate")
            git(child, "reset", "--hard", base)
            rounds = [{"round_id": "r1", "state": "finished", "dispatch_kind": "worker",
                       "ok": True, "staged": False, "fence_ok": True, "pinned_oid": candidate,
                       "turn": {"ok": True, "exit_code": 0, "worker_state": "completed"},
                       "verify": {"ok": True, "exit_code": 0, "reason": ""}}]
        run["slices"][sid] = {"ready": True, "base_sha": base, "head_sha": candidate,
                              "staged_oid": None, "pending_stage": None, "rounds": rounds}
    if started:
        state_path.write_text(json.dumps(state))
        print("worker started", flush=True)
        time.sleep(60)
    if work_mode == "bad_output":
        state_path.write_text(json.dumps(state))
        print("malformed {")
        sys.exit(1)
    finish({**reply, "ok": False, "failed_slices": ids}, 1)

if command in {"run", "reverify", "land-batch"}:
    run = state["run"]
    assert args[0] == run["run_id"]
    prior = head(child)
    if command == "land-batch":
        assert args[1:] == ["--handoff"]
        if land := run["pending_landing"]:
            assert prior == land["current_tip"]
            git(child, "merge", "--ff-only", land["landed_oid"])
            run["partial_landed"] = land
            run["pending_landing"] = None
        else:
            conflicts = [sid for sid, item in run["slices"].items()
                         if sid == "conflict" and item["base_sha"] == run["base_sha"]]
            pending = [sid for sid, item in run["slices"].items() if not item["staged_oid"]]
            included = [sid for sid in run["planned_slices"] if sid not in pending + conflicts]
            previous = (run["partial_landed"] or {}).get("slice_heads", {})
            progress = set(included) - previous.keys()
            oid = commit(child, "delivery.txt", "land " + ",".join(included)) if progress else None
            land = landing(oid, prior, included, pending, conflicts)
            if oid:
                run["partial_landed" if land["partial"] else "landed"] = land
        finish({"ok": True, "run_id": args[0], **land})
    assert run["pending_landing"] is None, "RUN_CLOSED"
    sid = args[1]
    flags = args[2:]
    item = run["slices"][sid]
    resume_stage = False
    if "--rebase-target" in flags:
        assert sid == "conflict" and prior != item["base_sha"], "REBASE_TARGET_UNCHANGED"
        item.update(base_sha=prior, head_sha=prior, staged_oid=None, pending_stage=None)
        assert "first" in run["partial_landed"]["slice_heads"]
    elif command == "reverify":
        resume_stage = bool(item.pop("pending_stage"))
        if resume_stage:
            assert sid == "stage"
        else:
            assert sid == "verified" and item["rounds"][-1]["ok"] is True and item["staged_oid"] is None
    else:
        assert ("--continue" in flags) == bool(item["rounds"])
    assert "--auto-stage" in flags
    expected = len(item["rounds"])
    if expected:
        assert flags[flags.index("--expect-round") + 1] == str(expected)
    else:
        assert "--expect-round" not in flags
    if state.get("recovery_error"):
        finish({"ok": False, "phase": "round", "code": state["recovery_error"], "error": "original error"}, 1)
    timeouts = state.get("worker_timeouts", {})
    if command == "run" and timeouts.get(sid, 0):
        timeouts[sid] -= 1
        attempt = {"ok": False, "run_id": args[0], "slice_id": sid, "round_id": f"r{expected + 1}",
                   "state": "finished", "staged": False, "reason": "turn_timeout",
                   "turn": {"ok": False, "exit_code": 124, "worker_state": "", "reason": "turn_timeout"}}
        item["rounds"].append(attempt)
        finish(attempt, 1)
    item["staged_oid"] = item.get("head_sha", prior) if sid == "verified" else prior
    round_id = f"r{expected if resume_stage else expected + 1}"
    if not resume_stage:
        item["rounds"].append({"round_id": round_id, "state": "finished"})
    finish({"ok": True, "run_id": args[0], "slice_id": sid, "round_id": round_id,
            "staged": True, "staged_oid": item["staged_oid"]})

if command == "review":
    assert args == ["--branch", "feat/spike"]
    tip, main = head(child), head(repo)
    missing_repairs = set(state.get("gate_repair_files", [])) - set(state.get("gate_repaired_files", []))
    mode = "gate" if missing_repairs else state["reviews"].pop(0)
    receipt = {"repo_head_sha": tip, "main_base_sha": main, "instance_id": "instance-1",
               "session_id": "review-session", "summary": "", "reason": "", "detail": "", "metrics": {}}
    if mode == "gate":
        output = state.get("gate_outputs", ["gate assertion"]).pop(0)
        finish({**receipt, "ok": False, "exit_code": 1, "reason": "REVIEW_GATE_FAILED",
                "gate_result": {"ok": False, "command": "make check", "exit_code": 2,
                                "reason": "VERIFY_NONZERO_EXIT", "output_tail": output, "vacuous": False}}, 1)
    if mode == "refresh":
        assert git(repo, "merge-base", main, tip) == main
        git(repo, "update-ref", main_ref, tip)
    if mode in {"diverge", "protect", "conflict"}:
        file = {"diverge": "upstream.txt", "protect": state.get("protected_file", "README.md"),
                "conflict": "delivery.txt"}[mode]
        commit(repo, file, "new main")
    verdict = "ISSUES_FOUND" if mode == "issues" else "PASS"
    report = {"verdict": verdict, "intent_aligned": mode != "misaligned", "problem_summary": mode,
              "issues": [{"severity": "P1", "title": "fix", "location": state.get("issue_location", "delivery.txt:1"),
                          "fix": "Correct it"}] if mode == "issues" else [],
              "assumptions": [], "open_items": []}
    number = (state.get("latest_review") or {}).get("round", 0) + 1
    archive = root / ("review-%d.json" % number)
    archive.write_text(json.dumps(report))
    record = {"round": number, "contract_version": 3, "reviewed_sha": tip, "main_base_sha": main,
              "diff_stat": "1 file changed", "out_path": str(archive), "verdict": verdict,
              "intent_aligned": report["intent_aligned"], "base_refresh_only": False}
    state["latest_review"] = record
    if mode == "stale":
        receipt["repo_head_sha"] = main
    finish({**receipt, **record, "ok": True, "exit_code": 0, "out": str(archive)})

raise AssertionError(command)
'''


class BtExperimentTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix="bbx-bt-offline-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "repo"
        self.child = self.root / "child checkout"
        self.env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
        self.repo.mkdir()
        self.git(self.repo, "init", "-qb", "main")
        self.git(self.repo, "config", "user.name", "BBX stub")
        self.git(self.repo, "config", "user.email", "bbx@example.invalid")
        (self.repo / "README.md").write_text("baseline")
        self.git(self.repo, "add", "README.md")
        self.git(self.repo, "commit", "-qm", "baseline")
        self.git(self.repo, "worktree", "add", "-qb", "feat/spike", str(self.child))
        self.binary = self.root / "fake-bbx"
        self.binary.write_text("#!" + sys.executable + "\n" + STUB)
        self.binary.chmod(0o700)
        self.state = self.root / "state.json"

    def git(self, cwd, *args):
        return subprocess.check_output(["git", "-C", str(cwd), *args], text=True, env=self.env).strip()

    @staticmethod
    def slices(*ids):
        return [{"slice_id": sid, "intent": "Implement change", "verify_cmd": "python3 -B -m unittest",
                 "scope": {"allowed": ["delivery.txt"], "protected": []}} for sid in ids]

    def experiment(self, *, slices="default", **state):
        self.state.write_text(json.dumps({"reviews": ["pass"], **state}))
        args = [str(self.repo), "--branch", "feat/spike", "--bbx-bin", str(self.binary),
                "--timeout", "30", "--child-wt", str(self.child)]
        if slices is not None:
            args.extend(["--slices", json.dumps(self.slices("s1") if slices == "default" else slices)])
        if state.get("work_mode") == "outer_timeout":
            call = experiment_script.BbxCliAdapter.call

            def short_work_timeout(adapter, command, *args):
                if command == "work":
                    with patch.object(adapter, "timeout", 3):
                        return call(adapter, command, *args)
                return call(adapter, command, *args)

            stdout, stderr = StringIO(), StringIO()
            with (patch.dict(os.environ, self.env), redirect_stdout(stdout), redirect_stderr(stderr),
                  patch.object(experiment_script.BbxCliAdapter, "call", short_work_timeout)):
                returncode = experiment_script.main(args)
            result = subprocess.CompletedProcess(args, returncode, stdout.getvalue(), stderr.getvalue())
        else:
            result = subprocess.run([sys.executable, "-B", str(SCRIPT), *args],
                                    capture_output=True, text=True, env=self.env, timeout=60)
        try:
            outcome = json.loads(result.stdout)
        except ValueError:
            self.fail(f"Invalid experiment output {result.stdout!r}\n{result.stderr}")
        self.assertEqual(result.returncode, 0 if outcome["ok"] else 1, (outcome, result.stderr))
        self.assertIn("[DET]", result.stderr)
        path = self.root / "calls.jsonl"
        self.assertTrue(path.is_file(), (outcome, result.stderr))
        calls = [json.loads(line) for line in path.read_text().splitlines()]
        self.assertNotIn("merge-main", [call[0] for call in calls])
        return outcome, [call for call in calls if call != ["status"]], result.stderr

    def test_green_handoff(self):
        outcome, calls, stderr = self.experiment()
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(["work", "review"], [call[0] for call in calls])
        self.assertEqual(outcome["verified_sha"], self.git(self.child, "rev-parse", "HEAD"))
        self.assertEqual(outcome["reviewed_sha"], outcome["verified_sha"])
        self.assertEqual(outcome["main_base_sha"], self.git(self.repo, "rev-parse", "main"))
        self.assertEqual(["delivery.txt"], outcome["core_changes"])
        self.assertEqual("PASS", outcome["review_verdict"])
        self.assertIn("[LLM]", stderr)

    def test_readonly_planner_summary_and_schema_cleanup(self):
        outcome, calls, _ = self.experiment(slices=None, plan_slices=self.slices("planned"))
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(["exec", "work", "review"], [call[0] for call in calls])
        self.assertFalse(Path(json.loads(self.state.read_text())["schema"]).exists())

    def test_partial_recovery_resumes_landing_then_rebases_at_advanced_target(self):
        outcome, calls, _ = self.experiment(slices=self.slices("first", "slow", "stage", "conflict"),
                                            work_mode="recover")
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(["work", "status", "land-batch", "status", "run", "reverify",
                          "run", "land-batch", "review"], [call[0] for call in calls])
        rid = outcome["run_ids"][0]
        self.assertEqual(calls[4], ["run", rid, "slow", "--continue", "--expect-round", "1", "--auto-stage"])
        self.assertEqual(calls[5], ["reverify", rid, "stage", "--auto-stage", "--expect-round", "1"])
        self.assertEqual(calls[6], ["run", rid, "conflict", "--rebase-target", "--auto-stage", "--expect-round", "1"])
        for index in (2, 7):
            self.assertEqual(calls[index], ["land-batch", rid, "--handoff"])

    def test_conflict_at_unchanged_target_hands_back_without_rebase(self):
        outcome, calls, _ = self.experiment(slices=self.slices("conflict"), work_mode="no_rebase")
        self.assertEqual("BATCH_INCOMPLETE", outcome["reason"])
        self.assertIs(outcome["landing"]["advanced"], False)
        self.assertEqual(["conflict"], outcome["landing"]["conflicted_slices"])
        self.assertEqual(["work", "status", "land-batch", "status", "land-batch", "status", "land-batch"],
                         [call[0] for call in calls])

    def test_continuation_timeout_allows_other_slices_to_land_before_retrying_latest_round(self):
        outcome, calls, _ = self.experiment(slices=self.slices("first", "slow", "stage", "conflict"),
                                            work_mode="recover", worker_timeouts={"slow": 1})
        self.assertTrue(outcome["ok"], outcome)
        rid = outcome["run_ids"][0]
        self.assertEqual(calls[1:], [
            ["status", rid],
            ["land-batch", rid, "--handoff"],
            ["status", rid],
            ["run", rid, "slow", "--continue", "--expect-round", "1", "--auto-stage"],
            ["reverify", rid, "stage", "--auto-stage", "--expect-round", "1"],
            ["run", rid, "conflict", "--rebase-target", "--auto-stage", "--expect-round", "1"],
            ["land-batch", rid, "--handoff"],
            ["status", rid],
            ["run", rid, "slow", "--continue", "--expect-round", "2", "--auto-stage"],
            ["land-batch", rid, "--handoff"],
            ["review", "--branch", "feat/spike"],
        ])

    def test_continuation_timeouts_exhaust_recovery_and_preserve_latest_receipt(self):
        outcome, calls, _ = self.experiment(slices=self.slices("first", "slow", "stage", "conflict"),
                                            work_mode="recover", worker_timeouts={"slow": 4})
        self.assertEqual("BATCH_INCOMPLETE", outcome["reason"])
        self.assertEqual(["slow"], outcome["landing"]["pending_slices"])
        timeout = outcome["recovery_timeouts"]["slow"]
        self.assertEqual(1, timeout["exit_code"])
        self.assertEqual("r4", timeout["receipt"]["round_id"])
        self.assertEqual(124, timeout["receipt"]["turn"]["exit_code"])
        self.assertEqual(["1", "2", "3"], [call[-2] for call in calls if "--continue" in call])
        self.assertEqual(["land-batch", timeout["receipt"]["run_id"], "--handoff"], calls[-1])

    def test_rebase_timeout_lands_other_slices_then_continues_on_new_base(self):
        outcome, calls, _ = self.experiment(slices=self.slices("first", "slow", "stage", "conflict"),
                                            work_mode="recover", worker_timeouts={"conflict": 1})
        self.assertTrue(outcome["ok"], outcome)
        rid = outcome["run_ids"][0]
        self.assertEqual(calls[6:], [
            ["run", rid, "conflict", "--rebase-target", "--auto-stage", "--expect-round", "1"],
            ["land-batch", rid, "--handoff"],
            ["status", rid],
            ["run", rid, "conflict", "--continue", "--expect-round", "2", "--auto-stage"],
            ["land-batch", rid, "--handoff"],
            ["review", "--branch", "feat/spike"],
        ])

    def test_outer_timeout_recovers_started_unrun_and_verified_slices_in_original_run(self):
        slices = self.slices("s1", "s2", "verified")
        slices[2]["scope"]["allowed"] = ["verified.txt"]
        outcome, calls, stderr = self.experiment(slices=slices, work_mode="outer_timeout")
        self.assertTrue(outcome["ok"], outcome)
        self.assertIn("BBX_TIMEOUT", stderr)
        rid = calls[0][4]
        self.assertEqual(calls[1], ["status", rid])
        self.assertEqual(calls[2], ["run", rid, "s1", "--continue", "--expect-round", "1", "--auto-stage"])
        self.assertEqual(calls[3], ["run", rid, "s2", "--auto-stage"])
        self.assertEqual(calls[4], ["reverify", rid, "verified", "--auto-stage", "--expect-round", "1"])
        self.assertEqual(calls[5:], [["land-batch", rid, "--handoff"], ["review", "--branch", "feat/spike"]])
        self.assertEqual(outcome["run_ids"], [rid])

    def test_startup_timeout_recovers_verified_slice_then_continues_latest_round(self):
        slices = self.slices("s1", "s2", "verified")
        slices[2]["scope"]["allowed"] = ["verified.txt"]
        outcome, calls, _ = self.experiment(slices=slices, work_mode="outer_timeout", worker_timeouts={"s2": 1})
        self.assertTrue(outcome["ok"], outcome)
        rid = outcome["run_ids"][0]
        self.assertEqual(calls[3:], [
            ["run", rid, "s2", "--auto-stage"],
            ["reverify", rid, "verified", "--auto-stage", "--expect-round", "1"],
            ["land-batch", rid, "--handoff"],
            ["status", rid],
            ["run", rid, "s2", "--continue", "--expect-round", "1", "--auto-stage"],
            ["land-batch", rid, "--handoff"],
            ["review", "--branch", "feat/spike"],
        ])

    def test_bad_output_and_zero_exit_no_progress_preserve_evidence(self):
        outcome, calls, _ = self.experiment(work_mode="bad_output")
        self.assertEqual(outcome["reason"], "BATCH_INCOMPLETE")
        self.assertIn("malformed {", outcome["work"]["stdout"])
        self.assertIs(outcome["landing"]["advanced"], False)
        self.assertEqual(["work", "status", "land-batch", "status", "land-batch", "status", "land-batch"],
                         [call[0] for call in calls])

    def test_round_conflict_is_bounded_and_preserves_original_worker_timeout(self):
        outcome, calls, _ = self.experiment(slices=self.slices("first", "slow", "stage", "conflict"),
                                            work_mode="recover", recovery_error="ROUND_CONFLICT")
        self.assertEqual(outcome["reason"], "ROUND_CONFLICT")
        self.assertEqual(outcome["bbx"]["receipt"]["error"], "original error")
        self.assertEqual(outcome["work"]["exit_code"], 1)
        self.assertEqual(outcome["work"]["receipt"]["results"][1]["turn"]["exit_code"], 124)
        self.assertEqual(calls[-1][0], "run")

    def test_main_drift_refreshes_review_without_work_or_merge(self):
        outcome, calls, stderr = self.experiment(reviews=["refresh", "pass"])
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(["work", "review", "review"], [call[0] for call in calls])
        self.assertNotIn("[DET] git merge ", stderr)

    def test_main_drift_merges_unprotected_changes_and_reuses_batch(self):
        outcome, calls, stderr = self.experiment(reviews=["diverge", "pass"])
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(["work", "review", "review"], [call[0] for call in calls])
        self.assertIn("[DET] git merge ", stderr)
        self.assertEqual(3, len(self.git(self.child, "rev-list", "--parents", "-n", "1", "HEAD").split()))
        self.assertEqual(outcome["reviewed_sha"], outcome["verified_sha"])

    def test_main_drift_hands_back_protected_paths(self):
        outcome, calls, stderr = self.experiment(reviews=["protect"], protect=["**/readme.md"])
        self.assertEqual("PROTECTED_MAIN_DRIFT", outcome["reason"])
        self.assertEqual(["README.md"], outcome["paths"])
        self.assertEqual(["work", "review"], [call[0] for call in calls])
        self.assertNotIn("[DET] git merge ", stderr)

    def test_main_drift_hands_back_literal_brackets_before_merge(self):
        outcome, calls, stderr = self.experiment(reviews=["protect"], protect=["data[1].txt"],
                                                protected_file="data[1].txt")
        self.assertEqual("PROTECTED_MAIN_DRIFT", outcome["reason"])
        self.assertEqual(["data[1].txt"], outcome["paths"])
        self.assertEqual(["work", "review"], [call[0] for call in calls])
        self.assertNotIn("[DET] git merge ", stderr)
        self.assertFalse((self.child / "data[1].txt").exists())

    def test_main_merge_conflict_is_aborted(self):
        outcome, calls, _ = self.experiment(reviews=["conflict"])
        self.assertEqual("MAIN_MERGE_FAILED", outcome["reason"])
        self.assertEqual(["work", "review"], [call[0] for call in calls])
        self.assertEqual("", self.git(self.child, "status", "--porcelain"))
        self.assertEqual(outcome["last_confirmed_head_sha"], self.git(self.child, "rev-parse", "HEAD"))

    def test_gate_failure_does_not_use_review_repair_budget(self):
        outcome, calls, _ = self.experiment(reviews=["gate", "issues", "issues", "pass"])
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(2, outcome["issue_repairs"])
        self.assertEqual(4, len(set(outcome["run_ids"])))
        self.assertEqual(["work", "review"] * 4, [call[0] for call in calls])
        self.assertIn("gate assertion", json.loads(calls[2][-1])[0]["spec"]["intent"])

    def test_same_gate_failure_hands_back_on_second_receipt(self):
        diagnostic = "FAIL: test_delivery\nAssertionError: wrong value\nRan 2 tests in {}s\nFAILED (failures=1)"
        gate_outputs = [diagnostic.format("0.016"), diagnostic.format("0.104")]
        outcome, calls, _ = self.experiment(reviews=["gate", "gate"], gate_outputs=gate_outputs)
        self.assertEqual("REVIEW_GATE_FAILED", outcome["reason"])
        self.assertEqual(0, outcome["issue_repairs"])
        self.assertEqual(["work", "review"] * 2, [call[0] for call in calls])
        self.assertEqual(gate_outputs[1], outcome["bbx"]["receipt"]["gate_result"]["output_tail"])

    def test_different_gate_failures_can_repair_before_repeating_an_earlier_diagnostic(self):
        outcome, calls, _ = self.experiment(reviews=["gate", "gate", "gate", "pass"],
                                            gate_outputs=["first failure", "second failure", "first failure"])
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(0, outcome["issue_repairs"])
        self.assertEqual(["work", "review"] * 4, [call[0] for call in calls])

    def test_gate_repairs_only_slice_covering_diagnostic_path(self):
        slices = self.slices("delivery", "elsewhere")
        slices[1]["scope"]["allowed"] = ["unrelated.txt"]
        outcome, calls, _ = self.experiment(
            slices=slices, reviews=["gate", "pass"], expect_gate_repair=True,
            gate_outputs=['File "/tmp/bbx-cow-x/work/delivery.txt", line 1\nAssertionError'],
        )
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(["work", "review"] * 2, [call[0] for call in calls])
        repair = json.loads(calls[2][-1])
        self.assertEqual(["delivery"], [row["slice_id"] for row in repair])
        self.assertEqual(slices[0]["scope"], repair[0]["spec"]["scope"])

    def test_gate_traceback_prioritizes_test_slice_then_falls_back_to_implementation(self):
        test_file = "test_delivery.py"
        (self.child / test_file).write_text("import unittest\n")
        self.git(self.child, "add", test_file)
        self.git(self.child, "commit", "-qm", "Add delivery test")
        slices = self.slices("implementation", "tests")
        slices[1]["scope"]["allowed"] = [test_file]
        outcome, calls, _ = self.experiment(
            slices=slices, gate_repair_files=["delivery.txt"],
            gate_outputs=[f'File "/tmp/bbx-cow-x/work/{test_file}", line 9\nAssertionError'],
        )

        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(["work", "review", "work", "status", "work", "review"], [call[0] for call in calls])
        for original, call in zip(reversed(slices), (calls[2], calls[4])):
            repair, = json.loads(call[-1])
            self.assertEqual(original["slice_id"], repair["slice_id"])
            self.assertEqual(original["scope"], repair["spec"]["scope"])
        self.assertEqual(outcome["run_ids"], [calls[0][4], calls[4][4]])
        self.assertEqual(0, outcome["issue_repairs"])

    def test_same_gate_failure_after_test_commit_dispatches_implementation(self):
        test_file = "test_delivery.py"
        (self.child / test_file).write_text("import unittest\n")
        self.git(self.child, "add", test_file)
        self.git(self.child, "commit", "-qm", "Add delivery test")
        slices = self.slices("implementation", "tests")
        slices[1]["scope"] = {"allowed": [test_file], "protected": ["delivery.txt"]}
        diagnostic = f'File "/tmp/bbx-cow-{{}}/work/{test_file}", line 9\nAssertionError'
        outcome, calls, _ = self.experiment(
            slices=slices, gate_repair_files=[test_file, "delivery.txt"],
            gate_outputs=[diagnostic.format("first"), diagnostic.format("second")],
        )

        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(["work", "review"] * 3, [call[0] for call in calls])
        self.assertEqual(0, outcome["issue_repairs"])
        self.assertEqual(outcome["run_ids"], [call[4] for call in calls[::2]])
        for original, call in zip(reversed(slices), calls[2::2]):
            repair, = json.loads(call[-1])
            self.assertEqual(original["slice_id"], repair["slice_id"])
            self.assertEqual(original["scope"], repair["spec"]["scope"])
            file, = original["scope"]["allowed"]
            self.assertEqual(call[4], (self.child / file).read_text())

    def test_unlocated_gate_failure_tries_original_scopes_after_clean_no_commits(self):
        slices = self.slices("delivery", "elsewhere")
        slices[0]["scope"]["protected"] = ["unrelated.txt"]
        slices[1]["scope"] = {"allowed": ["unrelated.txt"], "protected": ["delivery.txt"]}
        outcome, calls, _ = self.experiment(slices=slices, protect=["README.md"], expect_gate_repair=True,
                                            gate_repair_files=["unrelated.txt"])
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(["work", "review", "work", "status", "work", "review"], [call[0] for call in calls])
        for original, call in zip(slices, (calls[2], calls[4])):
            repair, = json.loads(call[-1])
            self.assertEqual(original["slice_id"], repair["slice_id"])
            self.assertEqual(original["scope"], repair["spec"]["scope"])
        self.assertEqual(outcome["run_ids"], [calls[0][4], calls[4][4]])

    def test_unlocated_gate_failure_repairs_both_scopes_before_review(self):
        slices = self.slices("delivery", "elsewhere")
        slices[0]["scope"]["protected"] = ["unrelated.txt"]
        slices[1]["scope"] = {"allowed": ["unrelated.txt"], "protected": ["delivery.txt"]}
        outcome, calls, _ = self.experiment(slices=slices, expect_gate_repair=True,
                                            gate_repair_files=["delivery.txt", "unrelated.txt"])
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(["work", "review", "work", "work", "review"], [call[0] for call in calls])
        self.assertEqual(0, outcome["issue_repairs"])
        self.assertEqual(outcome["run_ids"], [call[4] for call in (calls[0], calls[2], calls[3])])
        for original, call in zip(slices, calls[2:4]):
            repair, = json.loads(call[-1])
            self.assertEqual(original["slice_id"], repair["slice_id"])
            self.assertEqual(original["scope"], repair["spec"]["scope"])
            file, = original["scope"]["allowed"]
            self.assertEqual(call[4], (self.child / file).read_text())

    def test_gate_hands_back_after_all_candidates_report_clean_no_commits(self):
        outcome, calls, _ = self.experiment(slices=self.slices("first", "second"),
                                            gate_repair_files=["outside.txt"])
        self.assertEqual("REVIEW_GATE_FAILED", outcome["reason"])
        self.assertEqual(["work", "review", "work", "status", "work", "status"], [call[0] for call in calls])
        self.assertEqual(0, outcome["issue_repairs"])
        self.assertEqual(outcome["last_confirmed_head_sha"], outcome["head_sha"])

    def test_review_issue_limit(self):
        outcome, calls, _ = self.experiment(reviews=["issues", "issues", "issues"])
        self.assertEqual("REVIEW_REPAIR_LIMIT", outcome["reason"])
        self.assertEqual(2, outcome["issue_repairs"])
        self.assertEqual(["work", "review"] * 3, [call[0] for call in calls])
        self.assertEqual("ISSUES_FOUND", outcome["review"]["verdict"])
        self.assertIsNone(outcome["verified_sha"])

    def test_review_repairs_only_slices_covering_located_findings(self):
        slices = self.slices("delivery", "elsewhere")
        slices[1]["scope"] = {"allowed": ["**"], "protected": ["**/DELIVERY.TXT"]}
        outcome, calls, _ = self.experiment(slices=slices, reviews=["issues", "pass"], expect_gate_repair=True,
                                            issue_location="delivery.txt:1-2")
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(["work", "review"] * 2, [call[0] for call in calls])
        self.assertEqual(["delivery"], [row["slice_id"] for row in json.loads(calls[2][-1])])

    def test_review_hands_back_branch_protected_findings(self):
        slices = self.slices("s1")
        slices[0]["scope"]["allowed"].append("README.md")
        outcome, calls, _ = self.experiment(slices=slices, reviews=["issues"],
                                            protect=["**/README.md"], issue_location="README.md:1")
        self.assertEqual("REVIEW_REPAIR_OUT_OF_SCOPE", outcome["reason"])
        self.assertEqual(["work", "review"], [call[0] for call in calls])

    def test_dirty_worktree_stops_before_dispatch(self):
        (self.child / "dirty").write_text("untracked")
        outcome, calls, _ = self.experiment()
        self.assertEqual("DIRTY_CHILD_WORKTREE", outcome["reason"])
        self.assertEqual([], calls)

    def test_empty_plan_stops_before_dispatch(self):
        outcome, calls, _ = self.experiment(slices=None, plan_slices=[])
        self.assertEqual("INVALID_SLICES", outcome["reason"])
        self.assertEqual(["exec"], [call[0] for call in calls])

    def test_invalid_explicit_slices_stop_before_dispatch(self):
        outcome, calls, _ = self.experiment(slices=self.slices("dupe", "DUPE"))
        self.assertEqual("INVALID_SLICES", outcome["reason"])
        self.assertEqual([], calls)

    def test_stale_review_stops_without_repair(self):
        outcome, calls, _ = self.experiment(reviews=["stale"])
        self.assertEqual("STALE_REVIEW_RECEIPT", outcome["reason"])
        self.assertEqual(["work", "review"], [call[0] for call in calls])
        self.assertIsNone(outcome["verified_sha"])

    def test_pass_requires_intent_alignment(self):
        outcome, calls, _ = self.experiment(reviews=["misaligned"])
        self.assertEqual("REVIEW_INTENT_MISMATCH", outcome["reason"])
        self.assertEqual(["work", "review"], [call[0] for call in calls])
