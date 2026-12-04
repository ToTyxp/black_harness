#!/usr/bin/env python3
"""Compare coordinator-driven and automatic BBX workflows using local Git and a fake Codex pool."""

from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from assembly.bbx_cli import main as bbx_main
from assembly.container import build_runtime
from contracts.runner_contract import escalate_effort
from tests.assembly.fixtures import (
    SCORECARD_METRICS, SHARED_CONTENT, SHARED_FILE, LoopbackListener, git, init_repo,
)


def slice_spec(sid, intent, path, verify=None):
    return {
        "slice_id": sid,
        "intent": intent,
        "scope": {"allowed": [path]},
        "verify_cmd": verify or f"test -s {path}",
    }


class Trial:
    def __init__(self, runtime, root, name, slices, files=None):
        self.runtime = runtime
        self.repo = root / name
        self.run_id = name
        self.branch = f"feat/{name}"
        init_repo(self.repo, files)
        self.wakeups = 0
        self.slices = slices
        self.batches = []
        self.started = monotonic()

    def _remember_run(self, run):
        self.init = run
        self.child = Path(run["child_wt"])

    def begin_baseline(self):
        self.wakeups += 1
        initialized = self.runtime.occ.batch_init(
            self.repo, branch=self.branch, goal=self.run_id, run_id=self.run_id, slices=self.slices,
        )
        self._remember_run(initialized["run"])

    def baseline_run(self, sid, *, ok=True, **options):
        self.wakeups += 1
        result = self.runtime.occ.run_slice(self.repo, self.run_id, sid, **options)
        assert result["ok"] == ok, result
        if ok:
            self.wakeups += 1
            result = {**result, **self.runtime.occ.stage_slice(self.repo, self.run_id, sid)}
        return result

    def baseline_land(self):
        self.wakeups += 1
        return self.runtime.occ.land_batch(self.repo, self.run_id)

    def cli(self, command, *args, code=0, count=True):
        if count:
            self.wakeups += 1
        output = StringIO()
        argv = [command, str(self.repo), *args]
        with redirect_stdout(output):
            actual = bbx_main(argv, container=self.runtime)
        result = json.loads(output.getvalue())
        assert actual == code, (argv, actual, result)
        assert result["ok"] == (code == 0), (argv, result)
        return result

    def run(self, sid, *args, code=0):
        return self.cli("run", self.run_id, sid, "--auto-stage", *args, code=code)

    def work(self, *args, code=0, single=False):
        if single:
            [item] = self.slices
            scope = item["scope"]
            mode = (
                "--intent", item["intent"], "--verify-cmd", item["verify_cmd"], "--allow", json.dumps(scope["allowed"]),
            )
        else:
            mode = ("--slices", json.dumps(self.slices))
        scorecard = self.cli(
            "work", "--branch", self.branch, "--goal", self.run_id, "--run-id", self.run_id,
            "--head-start-sec", "0", *mode, *args, code=code,
        )
        self._remember_run(self.status())
        self.batches.append(scorecard)
        return scorecard

    def status(self):
        return self.cli("status", self.run_id, count=False)["run"]

    def merge_and_gc(self, tip, *, reclaimed):
        self.cli("merge-main", self.branch, tip)
        assert git(self.repo, "rev-parse", "HEAD").stdout.strip() == tip
        gc = self.cli("gc", "--apply")
        assert not gc.get("warnings"), gc
        if reclaimed:
            workers = {row["wt_real"] for row in self.init["slices"].values()}
            assert set(gc["removed_clones"]) == workers, gc
            assert not any(Path(worker).exists() for worker in workers), gc

    def result(self):
        wall_ms = round((monotonic() - self.started) * 1000)
        rounds = sum(len(row["rounds"]) for row in self.status()["slices"].values())
        return {"wakeups": self.wakeups, "rounds": rounds, "wall_ms": wall_ms}


def auto_heal(runtime, root):
    failures = {"dirty": "CLONE_DIRTY", "verify": "VERIFY_NONZERO_EXIT"}
    slices = []
    for sid, directive in (("dirty", "HEAL_DIRTY"), ("verify", "HEAL_VERIFY")):
        path = f"src/{sid}.txt"
        slices.append(slice_spec(
            sid, f"SLICE_TARGET={path} {directive}", path, f"grep -qx 'delivered {path}' {path}",
        ))
    old = Trial(runtime, root, "heal-old", slices)
    old.begin_baseline()
    for sid, failure in failures.items():
        first = old.baseline_run(sid, effort="medium", ok=False)
        assert first["reason"] == failure, first
        second = old.baseline_run(sid, continue_turn=True, effort=escalate_effort(first["turn"]["metrics"]["effort"]))
        assert second["staged"], second
    assert old.baseline_land()["advanced"]
    before = old.result()

    new = Trial(runtime, root, "heal-new", slices)
    batch = new.work("--max-attempts", "2", "--effort", "medium")
    assert batch["auto_healed_slices"] == 2, batch
    assert 0 < batch["critical_path_ms"] <= batch["batch_wall_ms"], batch
    assert batch["parallel_speedup_ratio"] > 1, batch
    assert all(row["staged"] and row["auto_healed"] for row in batch["results"]), batch
    for sid, row in new.status()["slices"].items():
        first, second = row["rounds"]
        assert (first["round_id"], first["reason"], second["round_id"]) == ("r1", failures[sid], "r2"), row
        assert json.loads(second["findings"])["reason"] == failures[sid], row
        assert first["turn"]["session_id"] and first["turn"]["session_id"] == second["turn"]["session_id"], row
        first_effort = first["turn"]["metrics"]["effort"]
        assert first_effort == "medium" and second["turn"]["metrics"]["effort"] == escalate_effort(first_effort), row
    after = new.result()
    assert before["rounds"] == after["rounds"] == 4 and after["wakeups"] < before["wakeups"]
    return before, after, new.batches


def shared_slices(right_line):
    return [
        slice_spec(sid, f"SLICE_EDIT={SHARED_FILE}:{line}:{sid}", SHARED_FILE)
        for sid, line in (("left", 2), ("right", right_line))
    ]


def disjoint(runtime, root):
    slices = shared_slices(30)
    files = {SHARED_FILE: SHARED_CONTENT}
    old = Trial(runtime, root, "disjoint-old", slices, files)
    old.begin_baseline()
    for sid in ("left", "right"):
        old.baseline_run(sid)
    old.merge_and_gc(old.baseline_land()["landed_oid"], reclaimed=True)
    before = old.result()

    new = Trial(runtime, root, "disjoint-new", slices, files)
    landed = new.work()["land"]
    assert landed["shared_paths_merged"] == [SHARED_FILE], landed
    assert landed["conflicted_slices"] == [] and not landed["partial"], landed
    new.merge_and_gc(landed["landed_oid"], reclaimed=True)
    after = new.result()
    for trial in (old, new):
        lines = (trial.repo / SHARED_FILE).read_text(encoding="utf-8").splitlines()
        assert (lines[2], lines[30]) == ("left", "right"), lines
    return before, after, new.batches


def prepare_target(child, packed):
    # An imported slice commit may already be packed. Commit target-only data to control
    # the representation of the exact rebase tip and the object count in the worker fetch.
    for index in range(120 if packed else 1):
        (child / f"target-{index}").write_text(f"Target content {index}\n", encoding="utf-8")
    git(child, "add", ".")
    git(child, "commit", "-m", "Advance the child with target-only data")
    if packed:
        git(child, "gc")
    tip = git(child, "rev-parse", "HEAD").stdout.strip()
    common = Path(git(child, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip())
    assert_object_storage(child, common, tip, packed)
    return tip


def assert_object_storage(repo, store, tip, packed):
    objects = store / "objects"
    loose = objects / tip[:2] / tip[2:]
    assert loose.is_file() == (not packed), (tip, loose)
    if packed:
        assert any(
            any(line.startswith(tip + " ") for line in git(repo, "verify-pack", "-v", str(idx)).stdout.splitlines())
            for idx in (objects / "pack").glob("*.idx")
        ), (tip, objects)


def collision(runtime, root, *, packed):
    mode = "packed" if packed else "loose"
    slices = shared_slices(2)
    files = {SHARED_FILE: SHARED_CONTENT}
    old = Trial(runtime, root, f"collision-{mode}-old", slices, files)
    old.begin_baseline()
    left, right = (old.baseline_run(sid) for sid in ("left", "right"))
    old.wakeups += 1
    git(old.child, "cherry-pick", left["staged_oid"])
    prepare_target(old.child, packed)
    old.wakeups += 1
    conflict = git(old.child, "cherry-pick", right["staged_oid"], check=False)
    assert conflict.returncode != 0 and "CONFLICT" in conflict.stdout, conflict
    old.wakeups += 1
    target = old.child / SHARED_FILE
    lines = SHARED_CONTENT.splitlines()
    lines[2] = "left+right"
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    git(old.child, "add", SHARED_FILE)
    git(old.child, "-c", "core.editor=true", "cherry-pick", "--continue")
    old.merge_and_gc(git(old.child, "rev-parse", "HEAD").stdout.strip(), reclaimed=False)
    before = old.result()

    new = Trial(runtime, root, f"collision-{mode}-new", slices, files)
    batch = new.work(code=1)
    original = batch["results"][1]
    handoff = batch["handoff"]
    assert handoff["partial"] and handoff["conflicted_slices"] == ["right"], handoff
    tip = prepare_target(new.child, packed)
    rebased = new.run("right", "--rebase-target")
    assert rebased["staged"] and rebased["fence_ok"] and rebased["base_sha"] == tip, rebased
    session = original["turn"]["session_id"]
    assert session and rebased["session_id"] == rebased["turn"]["session_id"] == session, rebased
    worker = Path(new.init["slices"]["right"]["wt_real"])
    patch_file = worker / ".task-tmp" / "prior-slice.patch"
    original_diff = git(new.repo, "diff", "--binary", "--full-index", original["base_sha"], original["head_sha"]).stdout
    assert "+right\n" in original_diff and patch_file.read_text(encoding="utf-8") == original_diff, patch_file
    assert_object_storage(worker, worker / ".task-tmp" / "step-repo.git", tip, packed)

    landed = new.cli("land-batch", new.run_id, "--handoff")
    assert not landed["partial"] and landed["conflicted_slices"] == [], landed
    assert set(landed["slice_heads"]) == {"left", "right"}, landed
    assert patch_file.read_text(encoding="utf-8") == original_diff
    new.merge_and_gc(landed["landed_oid"], reclaimed=True)
    after = new.result()
    for trial in (old, new):
        assert (trial.repo / SHARED_FILE).read_text(encoding="utf-8").splitlines() == lines
    return before, after, new.batches


def loop_breaker(runtime, root):
    repo_path = "src/unused.txt"
    old = Trial(runtime, root, "breaker-old", [slice_spec("loop", "REPEATED_FAILURES LEGACY_REPLAY", repo_path)])
    old.begin_baseline()
    legacy_failure = old.baseline_run("loop", ok=False)
    assert legacy_failure["reason"] == "turn_failed", legacy_failure
    before = old.result()

    new = Trial(runtime, root, "breaker-new", [slice_spec("loop", "REPEATED_FAILURES", repo_path)])
    batch = new.work(code=1)
    assert batch["loop_breakers_tripped"] == 1, batch
    result = batch["results"][0]
    assert result["reason"] == "turn_loop_breaker" and result["round_id"] == "r1", result
    turn = result["turn"]
    assert turn["metrics"]["step_count"] == 4 and turn["metrics"]["last_tool_kind"] == "commandExecution", turn
    cutoff_ms = round(turn["metrics"]["elapsed_sec"] * 1000)
    assert cutoff_ms < 1500 and legacy_failure["turn"]["metrics"]["elapsed_sec"] >= 2, (cutoff_ms, legacy_failure)
    after = new.result()
    assert after["wall_ms"] < before["wall_ms"], (before, after)
    return before, {**after, "cutoff_ms": cutoff_ms}, new.batches, turn["preflight_event_id"]


def race(runtime, root):
    path = "src/raced.txt"
    old = Trial(runtime, root, "race-old", [
        slice_spec(sid, f"SLICE_TARGET={path} {delay}", path)
        for sid, delay in (("slow-one", "TURN_DELAY=5"), ("slow-two", "TURN_DELAY=5"), ("fast", ""))
    ])
    old.begin_baseline()
    choices = [old.baseline_run(sid) for sid in old.init["planned_slices"]]
    fastest = min(choices, key=lambda row: row["turn"]["metrics"]["elapsed_sec"])
    assert fastest["slice_id"] == "fast", choices
    before = old.result()

    new = Trial(runtime, root, "race-new", [slice_spec("race", f"SLICE_TARGET={path} RACE_WORKERS", path)])
    cursor = runtime.ledger.current_tail_cursor()
    winner = new.work("--race", "3", single=True)["results"][0]
    assert winner["staged"] and winner["race_winner"] == 1, winner
    assert [(candidate["ok"], candidate["reason"]) for candidate in winner["race_candidates"]] == [
        (True, ""), (False, "turn_cancelled"), (False, "turn_cancelled"),
    ], winner
    after = new.result()
    assert after["wall_ms"] < 5000 and after["rounds"] == 1, after
    records, _ = runtime.ledger.read_outbound_allowlist_batch(since_cursor=cursor)
    assert sorted((row["action"], row["exit_code"], row["anomaly_type"])
                  for row in records if row["component"] == "codex_runner") == [
        ("turn_complete", 0, "NONE"), ("turn_failed", 130, "NONE"), ("turn_failed", 130, "NONE"),
    ], records
    assert runtime.ledger.summarize_recent(workspace=str(new.repo)).anomaly_count == 0
    return before, after, new.batches


def read_scorecards(config, logs, batches, breaker_event_id):
    ledger = build_runtime(config_dir=config, log_dir=logs).ledger
    records, _ = ledger.read_outbound_allowlist_batch()
    projected = {row["event_id"]: row for row in records}
    for result in batches:
        row = projected[result["preflight_event_id"]]
        assert row["component"] == "worktree_occ" and row["action"] in {"work", "other_tool"}, row
        assert row["duration_ms"] == result["batch_wall_ms"], row
        assert row["metrics"] == {key: result[key] for key in SCORECARD_METRICS}, row
        expected = (0, "NONE") if result["ok"] else (1, "VERIFY_CMD_FAILED")
        assert (row["exit_code"], row["anomaly_type"]) == expected, row
    breaker = projected[breaker_event_id]
    assert (breaker["action"], breaker["exit_code"], breaker["anomaly_type"]) == ("turn_failed", 1, "TURN_LOOP_BREAKER")
    assert breaker["metrics"]["step_count"] == 4 and breaker["metrics"]["last_tool_kind"] == "commandExecution", breaker
    assert all(row.get("metrics", {}).get("input_tokens", 0) == 0 for row in records), records
    assert all(row.get("metrics", {}).get("output_tokens", 0) == 0 for row in records), records
    return [projected[result["preflight_event_id"]]["metrics"] for result in batches]


def main():
    # A short path leaves room for the pool's Unix socket on macOS.
    with TemporaryDirectory(dir="/tmp", prefix="bbx-bench-") as scratch:
        root = Path(scratch).resolve()
        config, logs = root / "cfg", root / "logs"
        listener = LoopbackListener()
        try:
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "TMPDIR": str(root),
                "CODEX_HOME": str(config / "codex-home"),
                "CODEX_BIN": str(REPO_ROOT / "tests" / "assembly" / "fake_codex_server.py"),
                "BBX_PROXY_HOST": "127.0.0.1",
                "BBX_PROXY_PORT": str(listener.port),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
            }
            with patch.dict(os.environ, env, clear=True):
                runtime = build_runtime(config_dir=config, log_dir=logs)
                try:
                    warmup = root / "warmup"
                    init_repo(warmup)
                    prompt = root / "prompt"
                    prompt.write_text("Warm up the local pool.", encoding="utf-8")
                    with redirect_stdout(StringIO()) as output:
                        code = bbx_main(["exec", str(warmup), "--prompt", str(prompt)], container=runtime)
                    assert code == 0, output.getvalue()
                    scorecards = []
                    scenarios = {}
                    for name, exercise in (("Same-session auto-heal", auto_heal), ("Disjoint shared-file edits", disjoint)):
                        old, new, batches = exercise(runtime, root)
                        scenarios[name] = {"old": old, "new": new}
                        scorecards.extend(batches)
                    variants = {}
                    for packed in (False, True):
                        old, new, batches = collision(runtime, root, packed=packed)
                        variants["packed" if packed else "loose"] = {"old": old, "new": new}
                        scorecards.extend(batches)
                    scenarios["Same-line conflict handoff"] = variants
                    old, new, batches, breaker_id = loop_breaker(runtime, root)
                    scenarios["Repeated command failure"] = {"old": old, "new": new}
                    scorecards.extend(batches)
                    old, new, batches = race(runtime, root)
                    scorecards.extend(batches)
                    scenarios["Race with two slow branches"] = {"old": old, "new": new}
                finally:
                    drained = runtime.runner.drain_pool(10)
                assert drained, "The local fake Codex pool did not drain"
                projected = read_scorecards(config, logs, scorecards, breaker_id)
        finally:
            listener.close()

    print("Old replays coordinator-driven dispatch, retries and Git resolution using OCC primitives and Git.")
    print("Wakeups count coordinator commands or manual Git interventions. Rounds count persisted OCC rounds.")
    print("Wall time excludes repository setup and pool startup. All turns use the local fake app-server.\n")
    print("| Scenario | Old wakeups | New wakeups | Old rounds | New rounds | Old wall_ms | New wall_ms |")
    print("| --- | ---: | ---: | ---: | ---: | ---: | ---: |")
    for name, result in scenarios.items():
        variants = ((name, result),) if "old" in result else (
            (f"{name} ({mode})", values) for mode, values in result.items()
        )
        for label, values in variants:
            metrics = " | ".join(str(values[mode][key]) for key in ("wakeups", "rounds", "wall_ms") for mode in ("old", "new"))
            print(f"| {label} | {metrics} |")
    print("\n" + json.dumps({"scenarios": scenarios, "ledger_scorecards": projected}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
