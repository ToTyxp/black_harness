"""Exercise worktree batch promotion and release publishing in fixture repos."""

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import uuid

from .rehearsal_sandbox import SCRIPTS, private_bytes


BRANCH = "feat/rehearsal"
MODULES = ("mod_a", "mod_b")
VERIFY = ("python3", "-B", "-m", "unittest")


def modules_test(expected_a, expected_b):
    return ("import unittest\nfrom mods import a, b\n\n"
            "class TestModules(unittest.TestCase):\n"
            "    def test_values(self):\n"
            f"        self.assertEqual(a.VALUE, {expected_a})\n"
            f"        self.assertEqual(b.VALUE, {expected_b})\n")


BASE_FILES = {
    "mods/a.py": "VALUE = 1\n",
    "mods/b.py": "VALUE = 2\n",
    "tests/__init__.py": "",
    "tests/test_mods.py": modules_test(1, 2),
}


def run(argv, *, env, cwd, expected=0, timeout=45):
    result = subprocess.run(argv, cwd=cwd, env=env, text=True, capture_output=True, timeout=timeout)
    if result.returncode != expected:
        raise subprocess.CalledProcessError(result.returncode, argv, result.stdout, result.stderr)
    return result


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


def _private_copy(src, dest):
    data = src.read_bytes()
    private_bytes(dest, data)
    return json.loads(data)


class Worktree:
    def __init__(self, plugin_root, sandbox, env, record):
        self.plugin_root = plugin_root
        self.sandbox = sandbox
        self.env = env
        self.record = record
        self.repo = sandbox.root / "main"
        self.artifacts = sandbox.bundle / "artifacts"
        self.ledger = self.repo / ".git" / "gate-receipts"
        _init_main(self.repo, env)
        for name, content in BASE_FILES.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        self.base = _commit_main(self.repo, env)
        self.check_main(self.base)
        self.child = Path(self.command("child-create", BRANCH, self.base).stdout.strip())
        child_head = self.git(self.child, "rev-parse", "HEAD")
        self.event("child_create", branch=BRANCH, head_sha=child_head, path=str(self.child), exit_code=0)
        if child_head != self.base:
            raise RuntimeError("Child checkout moved from the rehearsal baseline")

    def event(self, name, **payload):
        self.record("worktree_promote", name, payload)

    def git(self, checkout, *args):
        return _git(checkout, self.env, *args)

    def command(self, action, *args, checkout=None):
        return run([self.plugin_root / "runtime" / "worktree.sh", action, checkout or self.repo, *args],
                   env=self.env, cwd=self.repo)

    def check_main(self, expected):
        branch = self.git(self.repo, "branch", "--show-current")
        head = self.git(self.repo, "rev-parse", "HEAD")
        clean = not self.git(self.repo, "status", "--porcelain", "--untracked-files=all")
        self.event("main_checkout_check", branch=branch, head_sha=head, clean=clean)
        if branch != "main" or head != expected or not clean:
            raise RuntimeError("Rehearsal main is dirty or differs from the expected SHA")

    def create_worker(self, run_id, module):
        result = self.command("create", run_id, module, self.base, "--target-branch", BRANCH,
                              checkout=self.child)
        clone = Path(result.stdout.strip())
        self.event("squad_create", module_id=module, run_id=run_id, branch=BRANCH,
                   base_sha=self.base, path=str(clone), exit_code=result.returncode)
        return clone

    def stage(self, module, clone):
        dest = self.artifacts / module
        dest.mkdir(mode=0o700)
        snapshot = {name: _private_copy(clone / ".task-tmp" / f"{name}.json", dest / f"{name}.json")
                    for name in ("scope", "dispatch", "receipt")}
        dispatch, receipt = snapshot["dispatch"], snapshot["receipt"]
        dispatch_id = dispatch["dispatch_id"]
        self.event("artifact_snapshot", stage="pre_cleanup", module_id=module, run_id=self.sandbox.run_id,
                   dispatch_id=dispatch_id, has_scope=True, has_dispatch=True, has_receipt=True, **snapshot)
        before = self.git(self.repo, "rev-parse", BRANCH)
        result = self.command("stage-agile", clone, dest / "dispatch.json", dest / "receipt.json", "--cleanup",
                              checkout=self.child)
        after = self.git(self.repo, "rev-parse", BRANCH)
        staged = self.git(self.repo, "rev-parse", f"refs/bbx/staged/{dispatch_id}")
        self.event("stage_agile", run_id=self.sandbox.run_id, module_id=module, dispatch_id=dispatch_id,
                   target_branch_before=before, target_branch_after=after, staged_sha=staged,
                   exit_code=result.returncode)
        if after != before or staged != receipt["head_sha"] or clone.exists():
            raise RuntimeError("Staging did not preserve the target branch or clean up the worker clone")

    def land(self):
        run_id = self.sandbox.run_id
        tickets = [json.loads(path.read_bytes()) for path in sorted((self.ledger / "staged").glob("*.json"))]
        staged = sorted(ticket["module_id"] for ticket in tickets if ticket["run_id"] == run_id)
        if staged != list(MODULES):
            raise RuntimeError("The rehearsal batch does not have two staged modules")
        before = self.git(self.repo, "rev-parse", BRANCH)
        result = self.command("land-batch", BRANCH, "--run-id", run_id, "--cleanup", checkout=self.child)
        landed = self.git(self.repo, "rev-parse", BRANCH)
        self.event("land_batch", run_id=run_id, expected_modules=list(MODULES), staged_modules_before=staged,
                   target_branch_before=before, target_branch_after=landed, landed_sha=landed,
                   exit_code=result.returncode)
        if before != self.base or before == landed or self.git(self.child, "rev-parse", "HEAD") != landed:
            raise RuntimeError("Landing did not advance the child checkout from the rehearsal baseline")
        self.check_main(self.base)

    def promote(self):
        sha = self.git(self.child, "rev-parse", "HEAD")
        verification = run([sys.executable, *VERIFY[1:]], env=self.env, cwd=self.child)
        self.event("verify_sha", branch=BRANCH, sha=sha, command=" ".join(VERIFY),
                   exit_code=verification.returncode, passed=True)
        self.event("human_approval", branch=BRANCH, sha=sha, approved=True, source="rehearsal_gate")
        before = self.git(self.repo, "rev-parse", "refs/heads/main")
        self.git(self.repo, "merge-base", "--is-ancestor", before, sha)
        result = self.command("child-merge", BRANCH, sha, "--cleanup", checkout=self.child)
        after = self.git(self.repo, "rev-parse", "refs/heads/main")
        self.event("child_merge", branch=BRANCH, verified_sha=sha, main_before=before, main_after=after,
                   fast_forward=before != after and after == sha, exit_code=result.returncode,
                   actor_role="coordinator")
        if after != sha or self.child.exists():
            raise RuntimeError("Child merge did not promote the verified SHA and clean up the checkout")
        self.check_main(sha)

    def archive_recovery(self, name, source):
        return _private_copy(source, self.artifacts / name)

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
        main_clean = not _git(repo, self.env, "status", "--porcelain", "--untracked-files=all")
        label = f"com.codex-blackbox.capture-test.{os.getpid()}.{uuid.uuid4().hex[:12]}"
        plist, releases, link = root / "LaunchAgents", root / "releases", root / "published-plugin"
        plist.mkdir(mode=0o700)
        result = run([publisher, "--gateway-label", label, "--plist-dir", plist,
                      "--releases-root", releases, "--plugin-link", link, sha], env=self.env, cwd=repo)
        snapshot = releases / sha
        locked = all(not path.lstat().st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)
                     for path in (snapshot, *snapshot.rglob("*")) if not path.is_symlink())
        rules = sorted(path.name for path in (snapshot / "rules").iterdir())
        exact = set(rules) == {"GEMINI.md", "WORKFLOWS.md", "REPO_HYGIENE.md"}
        matches = link.is_symlink() and link.resolve() == snapshot
        self.event("publish_release", gateway_label=label, plist_dir=str(plist), releases_root=str(releases),
                   plugin_link=str(link), snapshot_dir=str(snapshot), main_clean=main_clean,
                   readonly_locked=locked, rules_files=rules, rules_whitelist_exact=exact,
                   link_matches=matches, exit_code=result.returncode)
        return main_clean and locked and exact and matches and not any(plist.iterdir())
