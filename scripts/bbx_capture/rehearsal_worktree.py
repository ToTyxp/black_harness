"""Exercise worktree batch promotion and release publishing in fixture repos."""

from datetime import datetime, timezone
import json
import os
import shlex
from pathlib import Path
import shutil
import stat
import subprocess
import sys

from .auditor_input import jsonl, obj
from .rehearsal_sandbox import SCRIPTS, private_bytes
from .runtime_contract import git_fence
from guards.defaults import RELEASE_RULE_FILES


BRANCH = "feat/rehearsal"
MODULES = ("mod_a", "mod_b")
VERIFY = ("python3", "-B", "-m", "unittest")


def module_test(module, expected):
    return (f"import unittest\nfrom mods import {module}\n\n"
            "class TestModule(unittest.TestCase):\n"
            "    def test_value(self):\n"
            f"        self.assertEqual({module}.VALUE, {expected})\n")


BASE_FILES = {
    "mods/a.py": "VALUE = 1\n",
    "mods/b.py": "VALUE = 2\n",
    "tests/__init__.py": "",
    "tests/test_a.py": module_test("a", 1),
    "tests/test_b.py": module_test("b", 2),
}


def slice_spec(slice_id, module):
    paths = [f"mods/{module}.py", f"tests/test_{module}.py"]
    return {"slice_id": slice_id, "scope": {"allowed": paths, "protected": []},
            "context_refs": paths, "intent": f"Update isolated fixture for {slice_id}",
            "verify_cmd": shlex.join((*VERIFY, f"tests.test_{module}"))}


def run(argv, *, env, cwd, expected=0, timeout=45):
    result = subprocess.run(argv, cwd=cwd, env=env, text=True, capture_output=True, timeout=timeout)
    if result.returncode != expected:
        raise subprocess.CalledProcessError(result.returncode, argv, result.stdout, result.stderr)
    return result


def bbx_command(plugin_root, env, cwd, action, *args, expected=0, timeout=45):
    argv = [sys.executable, "-B", plugin_root / "runtime" / "bbx.py", action, *args]
    result = subprocess.run(argv, cwd=cwd, env=env, text=True, capture_output=True, timeout=timeout)
    try:
        response = json.loads(result.stdout)
    except ValueError as error:
        raise RuntimeError(f"bbx.py {action} exit {result.returncode} produced invalid JSON") from error
    if result.returncode != expected or response.get("ok") is not (expected == 0):
        raise RuntimeError(f"bbx.py {action} exit {result.returncode}: {response.get('reason', '')} "
                           f"{response.get('detail', '')}")
    return response


def _latest_pool_probe(events):
    for path in sorted(events.glob("*.jsonl"), reverse=True):
        latest = next(reversed([row for _, row, _ in jsonl(path)
                                if row is not None and row.get("action") == "pool_probe"]), None)
        if latest is not None:
            return latest
    return {}


def probe_closed_port(plugin_root, env, cwd, port):
    """Measure CLI failure and the telemetry written by this probe."""
    events = Path(env["CODEX_BLACKBOX_LOG_DIR"]) / "events"
    previous = _latest_pool_probe(events)
    argv = [sys.executable, "-B", plugin_root / "runtime" / "bbx.py", "probe"]
    result = subprocess.run(argv, cwd=cwd, env={**env, "BBX_PROXY_PORT": str(port)},
                            text=True, capture_output=True, timeout=45)
    try:
        response = obj(json.loads(result.stdout))
    except ValueError:
        response = {}
    latest = _latest_pool_probe(events)
    event_id = response.get("preflight_event_id")
    observed = latest != previous and (event_id is None or event_id == latest.get("event_id"))
    return {"port": port, "exit_code": result.returncode, "phase": response.get("phase"),
            "reason": response.get("reason"),
            "telemetry_exit_code": latest.get("exit_code") if observed else None}


def _git(repo, env, *args):
    return run(["git", *args], env=env, cwd=repo).stdout.strip()


def _init_main(repo, env):
    repo.mkdir(mode=0o700)
    _git(repo, env, "init", "--quiet", "-b", "main")
    _git(repo, env, "config", "user.name", "BBX Rehearsal")
    _git(repo, env, "config", "user.email", "bbx-rehearsal@example.invalid")


def _commit_main(repo, env):
    _git(repo, env, "add", "--all")
    _git(repo, env, "commit", "--quiet", "-m", "Seed capture rehearsal fixture")
    return _git(repo, env, "rev-parse", "refs/heads/main")


class Worktree:
    def __init__(self, plugin_root, sandbox, env, record):
        self.plugin_root = plugin_root
        self.sandbox = sandbox
        self.env = env
        self.record = record
        self.repo = sandbox.root / "main"
        self.artifacts = sandbox.bundle / "artifacts"
        self.ledgers = self.repo / ".git" / "bbx" / "runs"
        _init_main(self.repo, env)
        for name, content in BASE_FILES.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        self.base = _commit_main(self.repo, env)
        self.check_main(self.base)
        self.child = Path(self.command("child-create", BRANCH)["child_wt"])
        child_head = self.git(self.child, "rev-parse", "HEAD")
        self.event("child_create", branch=BRANCH, head_sha=child_head, worktree=str(self.child),
                   repo=str(self.repo), exit_code=0)
        if child_head != self.base:
            raise RuntimeError("Child checkout moved from the rehearsal baseline")

    def event(self, name, **payload):
        self.record("worktree_promote", name, payload)

    def git(self, checkout, *args):
        return _git(checkout, self.env, *args)

    def command(self, action, *args, checkout=None, expected=0, timeout=45):
        repository = [] if action == "probe" else [checkout or self.repo]
        return bbx_command(self.plugin_root, self.env, self.repo, action, *repository, *args,
                           expected=expected, timeout=timeout)

    def check_main(self, expected):
        branch = self.git(self.repo, "branch", "--show-current")
        head = self.git(self.repo, "rev-parse", "HEAD")
        clean = not self.git(self.repo, "status", "--porcelain", "--untracked-files=all")
        self.event("main_checkout_check", branch=branch, head_sha=head, clean=clean)
        if branch != "main" or head != expected or not clean:
            raise RuntimeError("Rehearsal main is dirty or differs from the expected SHA")

    def init_batch(self, run_id, slices):
        state = self.command("batch-init", "--branch", BRANCH, "--run-id", run_id, "--goal",
                             "Exercise isolated capture workers", "--slices", json.dumps(slices))["run"]
        self.event("batch_init", run_id=run_id, target_ref=state["target_ref"], repo=str(self.repo),
                   planned_slices=state["planned_slices"], exit_code=0)
        return {slice_id: Path(item["wt_real"]) for slice_id, item in state["slices"].items()}

    def status(self, run_id):
        return self.command("status", run_id)["run"]

    def worker(self, run_id, slice_id, *options, actor="coordinator", expected=0, handoff_id=None):
        before = self.git(self.repo, "rev-parse", BRANCH)
        result = self.command("run", run_id, slice_id, *options, expected=expected)
        self.event("bbx_run", run_id=run_id, slice_id=slice_id, round_id=result["round_id"],
                   pinned_oid=result["pinned_oid"], actor_role=actor, handoff_id=handoff_id,
                   repo=str(self.repo), exit_code=expected)
        if result["staged"]:
            self._check_stage(run_id, slice_id, result, before)
        return result

    def stage(self, run_id, slice_id):
        before = self.git(self.repo, "rev-parse", BRANCH)
        result = self.command("stage", run_id, slice_id, "--cleanup")
        self._check_stage(run_id, slice_id, result, before)

    def _check_stage(self, run_id, slice_id, result, before):
        after = self.git(self.repo, "rev-parse", BRANCH)
        state = self.status(run_id)["slices"][slice_id]
        self.event("slice_staged", run_id=run_id, slice_id=slice_id, round_id=result["round_id"],
                   target_branch_before=before, target_branch_after=after,
                   staged_oid=result["staged_oid"], exit_code=0)
        if after != before or state["staged_oid"] != result["staged_oid"] or Path(state["wt_real"]).exists():
            raise RuntimeError("Staging did not preserve the target branch or clean up the worker clone")

    def land(self, run_id):
        state = self.status(run_id)
        before = self.git(self.repo, "rev-parse", BRANCH)
        self.event("land_batch", run_id=run_id, target_ref=state["target_ref"])
        result = self.command("land-batch", run_id, "--cleanup")
        landed = self.git(self.repo, "rev-parse", BRANCH)
        self.event("batch_landed", **result, exit_code=0)
        if (before != result["current_tip"] or before == landed or result["landed_oid"] != landed
                or self.git(self.child, "rev-parse", "HEAD") != landed or result.get("warnings")):
            raise RuntimeError("Landing did not advance the child checkout to the ledger OID")
        self.check_main(self.base)

    def archive_ledgers(self):
        directory = self.artifacts / "runs"
        directory.mkdir(mode=0o700)
        for source in sorted(self.ledgers.glob("*.jsonl")):
            data = source.read_bytes()
            private_bytes(directory / source.name, data)
            self.event("ledger_archive", artifact=f"runs/{source.name}", run_id=source.stem)

    def check_trailers(self, run_id):
        state = self.status(run_id)
        landed = state["landed"]
        for slice_id, item in state["slices"].items():
            for turn in item["rounds"]:
                if turn.get("audit"):
                    delta = turn["audit"]["delta_commits"]
                elif (salvage := turn.get("salvage")) and salvage.get("salvaged_count"):
                    previous, head = salvage["previous_head_sha"], salvage["salvaged_head_sha"]
                    delta = self.git(self.repo, "rev-list", "--first-parent", f"{previous}..{head}").splitlines()
                else:
                    continue
                replayed = [row["landed_oid"] for row in landed["commit_map"]
                            if row["slice_id"] == slice_id and row["source_oid"] in delta]
                git_fence.verify_round_trailers(str(self.repo), [*delta, *replayed],
                                                run_id=run_id, slice_id=slice_id, round_id=turn["round_id"])
        self.event("commit_trailer_check", run_id=run_id, passed=True)

    def promote(self):
        sha = self.git(self.child, "rev-parse", "HEAD")
        verification = run([sys.executable, *VERIFY[1:]], env=self.env, cwd=self.child)
        self.event("verify_sha", branch=BRANCH, sha=sha, command=" ".join(VERIFY),
                   exit_code=verification.returncode, passed=True)
        self.event("human_approval", branch=BRANCH, sha=sha, approved=True, source="rehearsal_gate")
        before = self.git(self.repo, "rev-parse", "refs/heads/main")
        self.git(self.repo, "merge-base", "--is-ancestor", before, sha)
        result = self.command("merge-main", BRANCH, sha, "--cleanup")
        after = self.git(self.repo, "rev-parse", "refs/heads/main")
        self.event("merge_main", branch=BRANCH, verified_sha=sha, main_before=before, main_after=after,
                   fast_forward=before != after and after == sha, exit_code=0,
                   run_ids=result["run_ids"],
                   actor_role="coordinator")
        if after != sha or result["main_after"] != sha or self.child.exists():
            raise RuntimeError("Child merge did not promote the verified SHA and clean up the checkout")
        self.check_main(sha)

    def gc(self):
        result = self.command("gc", "--apply")
        self.event("bbx_gc", removed_refs=result["removed_refs"], removed_clones=result["removed_clones"])

    def publish(self):
        root = self.sandbox.root
        repo = root / "publisher"
        _init_main(repo, self.env)
        shutil.copytree(self.plugin_root, repo / "plugin", symlinks=True,
                        ignore=shutil.ignore_patterns("__pycache__", ".git", ".DS_Store"))
        scripts = repo / "scripts"
        scripts.mkdir(mode=0o700)
        publisher = scripts / "publish-plugin-release.sh"
        shutil.copy2(SCRIPTS / publisher.name, publisher)
        sha = _commit_main(repo, self.env)
        plugin_clean = not _git(repo, self.env, "status", "--porcelain", "--untracked-files=all", "--", "plugin")
        cleanliness = {"plugin_clean": plugin_clean, "plugin_dirty": not plugin_clean}
        plist, releases, link = root / "LaunchAgents", root / "releases", root / "published-plugin"
        plist.mkdir(mode=0o700)
        # Publishing probes launchd across user domains. Keep the fixture detached
        # from the host's service registry as well as its plist directory.
        commands = root / "publish-bin"
        commands.mkdir(mode=0o700)
        launchctl = commands / "launchctl"
        private_bytes(launchctl, b"#!/bin/sh\nexit 1\n")
        launchctl.chmod(0o700)
        env = {**self.env, "PATH": os.pathsep.join((str(commands), *os.get_exec_path(self.env)))}
        try:
            result = run([publisher, "--plist-dir", plist,
                          "--releases-root", releases, "--plugin-link", link, sha], env=env, cwd=repo)
        except subprocess.CalledProcessError as error:
            self.event("publish_release", **cleanliness, exit_code=error.returncode)
            raise
        main_oid = _git(repo, self.env, "rev-parse", "refs/heads/main")
        target = link.resolve() if link.is_symlink() else None
        observed_at = datetime.now(timezone.utc).isoformat()
        snapshot = releases / sha
        locked = all(not path.lstat().st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)
                     for path in (snapshot, *snapshot.rglob("*")) if not path.is_symlink())
        rules = sorted(path.name for path in (snapshot / "rules").iterdir())
        exact = set(rules) == set(RELEASE_RULE_FILES)
        matches = target == snapshot and main_oid == sha
        self.event("publish_release", plist_dir=str(plist), releases_root=str(releases),
                   plugin_link=str(link), snapshot_dir=str(snapshot), **cleanliness,
                   main_oid=main_oid, target_sha=target.name if target is not None else None, observed_at=observed_at,
                   readonly_locked=locked, rules_files=rules, rules_whitelist_exact=exact,
                   link_matches=matches, exit_code=result.returncode)
        return plugin_clean and locked and exact and matches and not any(plist.iterdir())
