import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch


RUNTIME = Path(__file__).resolve().parents[1] / "plugin" / "runtime"
WORKTREE = RUNTIME / "worktree.sh"
TARGET = "refs/heads/feat/parallel"
CONFLICT = f"LAND_AGILE_CONFLICT: Overlapping files with advanced {TARGET}: "


def write_worktree_fixture(root, code):
    plugin = root / "plugin"
    runtime = plugin / "runtime"
    runtime.mkdir(parents=True)
    (plugin / "scripts").symlink_to(RUNTIME.parent / "scripts", target_is_directory=True)
    if (RUNTIME.parent / "guards").is_dir():
        (plugin / "guards").symlink_to(RUNTIME.parent / "guards", target_is_directory=True)
    (runtime / "bbx-step-git.sh").symlink_to(RUNTIME / "bbx-step-git.sh")
    (runtime / "bbx_pool_home.py").symlink_to(RUNTIME / "bbx_pool_home.py")
    if (RUNTIME / "hooks").is_dir():
        (runtime / "hooks").symlink_to(RUNTIME / "hooks", target_is_directory=True)
    target = runtime / WORKTREE.name
    target.write_text(code, encoding="utf-8")
    return target


def prepare_worktree_script(root, env):
    return WORKTREE


class RuntimeTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="bbx-parallel-land-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.config = self.root / "config"
        self.env = dict(
            os.environ,
            HOME=str(self.home),
            CODEX_BLACKBOX_CONFIG_DIR=str(self.config),
            TMPDIR=str(self.root),
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_AUTHOR_NAME="BBX Astra",
            GIT_AUTHOR_EMAIL="astra@bbx.local",
            GIT_AUTHOR_DATE="2025-03-17T07:12:00+05:30",
            GIT_COMMITTER_NAME="Test Sender",
            GIT_COMMITTER_EMAIL="sender@bbx.local",
            GIT_COMMITTER_DATE="2025-03-18T13:09:00-04:00",
            BBX_WORKER_GIT_NAME="BBX Sol",
            BBX_WORKER_GIT_EMAIL="sol@bbx.local",
        )

    def run_command(self, *args, text=True, **kwargs):
        return subprocess.run(args, env=self.env, capture_output=True, timeout=30, text=text, **kwargs)

    def assert_success(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def write_json(self, path, payload):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path


class ParallelLandTestCase(RuntimeTestCase):
    def setUp(self):
        super().setUp()
        self.worktree_script = prepare_worktree_script(self.root, self.env)
        self.repo = self.root / "host"
        self.repo.mkdir()
        self.ledger = self.repo / ".git" / "gate-receipts"
        self.git("init", "--quiet", "-b", "main")
        (self.repo / "baseline.txt").write_text("Base\n", encoding="utf-8")
        self.git("add", "--", "baseline.txt")
        self.git("commit", "--quiet", "-m", "Initial main")
        self.base = self.git("rev-parse", "HEAD").strip()
        self.child = Path(self.assert_success(self.worktree("child-create", TARGET)).strip())

    def git(self, *args, repo=None, **kwargs):
        return self.assert_success(self.run_command("git", "-C", repo or self.repo, *args, **kwargs))

    def worktree(self, action, *args, repo=None):
        return self.run_command("sh", self.worktree_script, action, repo or self.repo, *args)

    def create(self, module, *opts):
        result = self.worktree("create", "parallel", module, self.base, *opts, repo=self.child)
        return Path(self.assert_success(result).strip())

    def registrations(self, wt):
        name = hashlib.sha1(os.fsencode(wt)).hexdigest() + ".json"
        return self.ledger / "worktrees" / name, self.config / "wt-index" / name

    def update_registration(self, wt, **fields):
        for path in self.registrations(wt):
            if path.is_file():
                self.write_json(path, {**json.loads(path.read_text()), **fields})

    def assert_archived_receipt(self, files):
        archive = self.ledger / "receipts" / files[2].name
        self.assertEqual(archive.read_bytes(), files[1].read_bytes())
        self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o600)

    def step(self, wt, *args):
        return self.assert_success(self.run_command(wt / ".task-tmp" / "bbx-step-git", *args, cwd=wt))

    def commit_step(self, wt, module, path, text):
        if "/" not in path:
            scope_path = wt / ".task-tmp" / "scope.json"
            scope = json.loads(scope_path.read_text())
            scope["allowed"].append(path)
            self.write_json(scope_path, scope)
        target = wt / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        message = (
            f"feat({module}): update {path}\n\n"
            "Intent: Add content for the landing fixture.\n"
            "Approach: Record an independent atomic step.\n"
            "Verify: Check the landed file.\n\n"
            f"BBX-Mode: agile\nBBX-Module: {module}\nBBX-Role: worker"
        )
        self.step(wt, "add", "--", path)
        self.step(wt, "commit", "--quiet", "-m", message)
        return self.step(wt, "rev-parse", "HEAD").strip()

    def landing_files(self, module, commits, paths):
        dispatch_id = str(uuid.uuid4())
        dispatch = {
            "schema": "bbx.dispatch.v1",
            "dispatch_id": dispatch_id,
            "task_id": module,
            "module_id": module,
            "codex_session_id": None,
            "kind": "initial",
            "mode": "agile",
            "base_sha": self.base,
            "expected_head_sha": self.base,
            "scope": {"allowed": paths, "protected": []},
            "intent": "Verify agile landing in an isolated repository.",
            "context_refs": [],
            "acceptance_checks": [],
            "findings": [],
        }
        receipt = {
            "schema": "bbx.receipt.v1",
            "dispatch_id": dispatch_id,
            "module_id": module,
            "base_sha": self.base,
            "head_sha": commits[-1],
            "state": "completed",
            "reason_code": "NONE",
            "commits": [{"sha": oid, "role": "worker", "summary": "Add fixture content"} for oid in commits],
            "regression_tests": [],
            "verification": {"executed": True, "command": "test", "exit_code": 0, "checks": []},
            "evidence": "",
            "assumptions": [],
        }
        return (
            self.write_json(self.root / f"{module}-dispatch.json", dispatch),
            self.write_json(self.root / f"{module}-receipt.json", receipt),
            self.ledger / "landed" / f"{dispatch_id}.json",
        )


class TestParallelLand(ParallelLandTestCase):
    def land(self, wt, files):
        return self.worktree("land-agile", wt, *files[:2], repo=self.child)

    def parallel_steps(self, first_path, second_path):
        first = self.create("first")
        second = self.create("second")
        first_oid = self.commit_step(first, "first", first_path, "First\n")
        second_oid = self.commit_step(second, "second", second_path, "Second\n")
        first_files = self.landing_files("first", [first_oid], [first_path])
        self.assertEqual(self.assert_success(self.land(first, first_files)), f"LANDED_AGILE={first_oid}\n")
        return first_oid, second, second_oid

    def test_child_slugs_are_safe_and_distinct(self):
        branches = ("feat/x", "feat/a/b", "feat/a-b", "feat/a%b", "fix/bug")
        paths = []
        for branch in branches:
            path = Path(self.assert_success(self.worktree("child-create", branch)).strip())
            with self.subTest(branch=branch):
                self.assertRegex(path.name, r"^[A-Za-z0-9._-]+$")
                self.assertEqual(self.git("branch", "--show-current", repo=path).strip(), branch)
            paths.append(path)
        self.assertEqual(paths[0].name, "x")
        self.assertEqual(paths[2].name, "a-b")
        alias = Path(self.assert_success(self.worktree("child-create", f"feat/{paths[1].name}")).strip())
        self.assertEqual(len({path.name.casefold() for path in [*paths, alias]}), len(paths) + 1)

    def test_child_create_moves_existing_checkout_to_safe_path(self):
        legacy = self.child.parent / "nested%2Fchild"
        self.git("worktree", "add", "--quiet", "-b", "feat/nested/child", str(legacy), self.base)
        (legacy / "notes.txt").write_text("Keep this work\n", encoding="utf-8")
        child = Path(self.assert_success(self.worktree("child-create", "feat/nested/child", repo=legacy)).strip())
        self.assertRegex(child.name, r"^[A-Za-z0-9._-]+$")
        self.assertEqual((child / "notes.txt").read_text(), "Keep this work\n")
        self.assertFalse(legacy.exists())

    def test_create_resolves_and_freezes_target_and_denies_main(self):
        self.assertEqual(self.git("branch", "--show-current").strip(), "main")
        self.assertEqual(self.assert_success(self.worktree("child-create", "feat/parallel", repo=self.child)).strip(),
                         str(self.child))
        for name in ("main", "refs/heads/main", "bad..branch"):
            with self.subTest(name=name):
                self.assertEqual(self.worktree("child-create", name).returncode, 64)
                target = self.worktree("create", "parallel", "bad", self.base, "--target-branch", name)
                self.assertEqual(target.returncode, 64, target.stderr)
        self.assertEqual(self.worktree("create", "parallel", "implicit", self.base).returncode, 64)
        self.assertEqual(self.worktree("create", "parallel", "bad-mode", self.base, "--target-branch",
                                      TARGET, "--mode", "strict").returncode, 64)
        self.git("switch", "--quiet", "--detach", self.base)
        self.assertEqual(self.worktree("create", "parallel", "detached", self.base).returncode, 64)
        wt = self.create("default")
        self.assertEqual(self.git("branch", "--show-current", repo=wt).strip(), "work/parallel/default")
        for path in self.registrations(wt):
            meta = json.loads(path.read_text())
            self.assertEqual((meta["target_ref"], meta["repo_real"]), (TARGET, str(self.repo)))
        new = "refs/heads/feat/not-checked-out"
        explicit = self.create("explicit", "--target-branch", new, "--mode", "agile")
        self.assertEqual(self.git("rev-parse", new).strip(), self.base)
        oid = self.commit_step(explicit, "explicit", "src/cas.py", "CAS\n")
        files = self.landing_files("explicit", [oid], ["src/cas.py"])
        self.assert_success(self.land(explicit, files))
        self.assertEqual(self.git("rev-parse", new).strip(), oid)
        self.assertEqual(self.git("rev-parse", "main").strip(), self.base)
        self.assertFalse((self.child / "src/cas.py").exists())

    def test_step_object_clone_uses_clean_metadata_and_falls_back_on_failure(self):
        source = self.worktree_script.read_text(encoding="utf-8")
        self.git("branch", "fixture-branch", self.base)
        for outcome, command in (
            ("copy", 'exec /bin/cp "$2" "$3"'),
            ("failure", 'touch "$3.partial"\nexit 1'),
            ("hardlink", 'exec ln "$2" "$3"'),
        ):
            with self.subTest(outcome=outcome):
                cp = self.root / f"cp-{outcome}"
                cp.write_text(f'#!/bin/sh\n[ "$1" = "-c" ] || exit 2\n{command}\n', encoding="utf-8")
                cp.chmod(0o700)
                code = source.replace('sys.platform == "darwin"', "True").replace('"/bin/cp"', repr(str(cp)))
                self.worktree_script = write_worktree_fixture(self.root / outcome, code)
                wt = self.create(outcome)
                step = wt / ".task-tmp" / "step-repo.git"
                objects = step / "objects"
                self.assertEqual(self.step(wt, "rev-parse", "HEAD").strip(), self.base)
                self.assertFalse((objects / "info/alternates").exists())
                files = [path for path in objects.rglob("*") if path.is_file()]
                self.assertTrue(files)
                self.assertTrue(all(path.stat().st_nlink == 1 for path in files))
                self.assertFalse(list(objects.rglob("*.partial")))
                refs = self.git("for-each-ref", "--format=%(refname)", "refs/heads", repo=step).splitlines()
                if outcome == "copy":
                    self.assertEqual(refs, ["refs/heads/step"])
                    self.assertFalse((step / "worktrees").exists())
                    self.assertEqual(self.run_command("git", "-C", step, "config", "--local", "--get",
                                                      "remote.origin.url").returncode, 1)
                else:
                    self.assertIn("refs/heads/fixture-branch", refs)

    def test_step_path_commit_validates_its_temporary_index_and_module(self):
        module = "path-commit"
        wt = self.create(module)
        self.assertEqual(self.step(wt, "config", "--local", "--get", "core.hooksPath").strip(),
                         str((RUNTIME / "hooks").resolve()))
        for key, value in {"user.name": "BBX Sol", "user.email": "sol@bbx.local",
                           "commit.gpgsign": "false", "maintenance.auto": "false"}.items():
            self.assertEqual(self.git("config", "--local", "--get", key, repo=wt).strip(), value)
        self.step(wt, "config", "--local", "--unset", "bbx.mode")

        path, protected = "baseline.txt", "src/protected.py"
        self.write_json(wt / ".task-tmp" / "scope.json", {
            "allowed": [path, "src/**"], "protected": [protected],
        })
        (wt / protected).parent.mkdir()
        (wt / protected).write_text("Keep staged\n", encoding="utf-8")
        self.step(wt, "add", "--", protected)
        (wt / path).write_text("Updated\n", encoding="utf-8")
        message = (
            f"feat({module}): update tracked path\n\n"
            "Intent: Commit one selected file.\n"
            "Approach: Use Git's path-limited commit.\n"
            "Verify: Check the commit and remaining staged path.\n\n"
            f"BBX-Module: {module}\nBBX-Role: worker"
        )
        rejected = self.run_command(wt / ".task-tmp" / "bbx-step-git", "commit", "-m",
                                    message.replace(f"feat({module})", "feat(other)"), "--", path, cwd=wt)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("COMMIT_SCOPE_MISMATCH", rejected.stderr)
        self.assertEqual(self.step(wt, "rev-parse", "HEAD").strip(), self.base)
        self.step(wt, "commit", "--quiet", "-m", message, "--", path)
        self.assertEqual(self.step(wt, "show", f"HEAD:{path}"), "Updated\n")
        self.assertEqual(self.step(wt, "diff", "--cached", "--name-only").splitlines(), [protected])

    def test_recast_preserves_scope_notes_and_registration_and_archives_step(self):
        goal = "统一极简看板与多编队并行"
        wt = self.create("goal", "--goal", goal)
        long_wt = self.create("long", "--goal", "目\r\n标" + "进" * 300)
        self.assertEqual(json.loads(self.registrations(long_wt)[0].read_text())["goal"], "目标" + "进" * 238)
        attempt = self.commit_step(wt, "goal", "src/attempt.py", "Discarded\n")
        scope_path = self.write_json(wt / ".task-tmp" / "scope.json", {
            "allowed": ["**"], "protected": ["src/protected.py"],
            "allow_root_files": True, "allow_large_assets": ["assets/**"],
        })
        scope = scope_path.read_bytes()
        for path in self.registrations(wt):
            meta = json.loads(path.read_text())
            meta.update(expected_head_sha=attempt, codex_session_id=str(uuid.uuid4()), active_dispatch_id=str(uuid.uuid4()))
            self.write_json(path, meta)
        notes = [wt / rel for rel in ("src/recast-notes.md", "recast-notes.md", ".task-tmp/recast-notes.md")]
        for note in notes:
            note.write_text("Keep this note\n", encoding="utf-8")
        self.assertFalse((wt / "tasks.md").exists())
        self.assertEqual(self.worktree("recast", wt, self.base, "tasks.md").returncode, 64)
        self.write_json(scope_path, {"allowed": []})
        self.assertNotEqual(self.worktree("recast", wt, self.base, repo=self.child).returncode, 0)
        self.assertEqual(self.step(wt, "rev-parse", "HEAD").strip(), attempt)
        scope_path.write_bytes(scope)
        self.assert_success(self.worktree("recast", wt, self.base, repo=self.child))
        self.assertEqual(self.step(wt, "rev-parse", "HEAD").strip(), self.base)
        self.assertEqual(self.git("rev-parse", "HEAD", repo=wt).strip(), self.base)
        self.assertEqual(scope_path.read_bytes(), scope)
        self.assertFalse((wt / "src/attempt.py").exists())
        self.assertEqual([note.read_text() for note in notes], ["Keep this note\n"] * 3)
        self.assertEqual(self.git("for-each-ref", "--format=%(objectname)",
                                  "refs/bbx/recast-archive/goal/").splitlines(), [attempt])
        for path in self.registrations(wt):
            meta = json.loads(path.read_text())
            self.assertEqual((meta["target_ref"], meta["goal"], meta["expected_head_sha"]), (TARGET, goal, self.base))
            self.assertIsNone(meta["codex_session_id"])
            self.assertIsNone(meta["active_dispatch_id"])

    def test_empty_step_import_rejects_but_recast_restores_notes(self):
        wt = self.create("empty")
        note = wt / ".task-tmp" / "recast-notes.md"
        note.write_text("Keep this note\n", encoding="utf-8")
        result = self.worktree("import-steps", wt)
        self.assertEqual(result.returncode, 66, result.stderr)
        self.assertTrue(result.stderr.startswith("EMPTY_STEP_DELTA:"))
        self.assert_success(self.worktree("recast", wt, self.base))
        self.assertEqual(note.read_text(), "Keep this note\n")
        self.assertEqual(self.step(wt, "rev-parse", "HEAD").strip(), self.base)
        self.assertEqual(self.git("for-each-ref", "refs/bbx/"), "")

    def test_step_bundle_exports_incrementally_with_an_optional_base(self):
        wt = self.create("bundle")
        tip = self.commit_step(wt, "bundle", "src/bundle.py", "Bundle\n")
        full = Path(self.step(wt, "export-bundle").strip())
        incremental = self.root / "incremental.bundle"
        self.assertEqual(self.step(wt, "export-bundle", incremental, self.base).strip(), str(incremental))
        self.assertIn(f"{tip} HEAD\n", self.git("bundle", "list-heads", full))
        self.assertEqual(self.git("bundle", "list-heads", incremental), f"{tip} refs/heads/step\n")
        receiver = self.root / "empty.git"
        self.git("init", "--bare", "--quiet", receiver)
        self.git("bundle", "verify", full, repo=receiver)
        missing = self.run_command("git", "-C", receiver, "bundle", "verify", incremental)
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn(self.base, missing.stderr)
        self.assertEqual(self.assert_success(self.worktree("import-steps", wt, self.base)).strip(), tip)

    def test_import_waits_for_the_step_lock_before_pinning(self):
        wt = self.create("locked-import")
        lock_path = wt / ".task-tmp" / "step-repo.git" / ".bbx-step.lock"
        tip = self.commit_step(wt, "locked-import", "src/locked.py", "Locked\n")
        command = ["sh", self.worktree_script, "import-steps", self.repo, wt, self.base]
        with lock_path.open("r+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with subprocess.Popen(command, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True) as process:
                try:
                    with self.assertRaises(subprocess.TimeoutExpired):
                        process.communicate(timeout=0.5)
                    self.assertEqual(self.git("for-each-ref", "refs/bbx/imported/"), "")
                finally:
                    fcntl.flock(lock, fcntl.LOCK_UN)
                stdout, stderr = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 0, stderr)
        self.assertEqual(stdout.strip(), tip)
        self.assertEqual(stderr, "")

    def test_import_maps_rogue_fork_missing_commit_and_fetch_failure(self):
        module = "import-rejections"
        wt = self.create(module)
        expected = self.commit_step(wt, module, "src/expected.py", "Expected\n")
        self.step(wt, "reset", "--hard", self.base)
        pinned = self.commit_step(wt, module, "src/fork.py", "Fork\n")
        blob = self.step(wt, "rev-parse", f"{pinned}:src/fork.py").strip()

        for oid, status in ((expected, 71), ("0" * 40, 70), (blob, 70), ("invalid", 70)):
            with self.subTest(oid=oid):
                result = self.worktree("import-steps", wt, oid)
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertTrue(result.stderr.startswith("IMPORT_REJECT:"), result.stderr)

        with patch.dict(self.env, GIT_ALLOW_PROTOCOL=""):
            result = self.worktree("import-steps", wt, self.base)
        self.assertEqual(result.returncode, 70, result.stderr)
        self.assertTrue(result.stderr.startswith("IMPORT_REJECT:"), result.stderr)
        self.assertEqual(self.git("for-each-ref", "refs/bbx/imported/"), "")
        self.assertNotEqual(self.run_command("git", "-C", self.repo, "cat-file", "-e", pinned).returncode, 0)

    def salvage(self, wt, dispatch, *, count=0, previous=None, tip=None, reason=""):
        stdout = self.assert_success(self.worktree("salvage-steps", wt, dispatch))
        self.assertEqual(len(stdout.splitlines()), 1)
        self.assertEqual(json.loads(stdout), {
            "salvaged_count": count, "previous_head_sha": previous or self.base,
            "salvaged_head_sha": tip or previous or self.base, "rejected_reason": reason,
        })

    def test_salvage_reports_empty_busy_and_unsafe_step_repositories(self):
        wt = self.create("salvage-lock")
        dispatch, _, _ = self.landing_files("salvage-lock", [self.base], ["src/**"])
        self.salvage(wt, dispatch)
        step_git = wt / ".task-tmp" / "step-repo.git"
        with (step_git / ".bbx-step.lock").open("r+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.salvage(wt, dispatch, reason="step_repo_busy_or_missing")
        moved = step_git.with_name("step-backup.git")
        step_git.rename(moved)
        self.salvage(wt, dispatch, reason="step_repo_busy_or_missing")
        step_git.write_text("not a repository\n")
        self.salvage(wt, dispatch, reason="step_repo_busy_or_missing")
        step_git.unlink()
        step_git.symlink_to(moved, target_is_directory=True)
        self.salvage(wt, dispatch, reason="step_repo_busy_or_missing")
        self.assertEqual(self.git("for-each-ref", "refs/bbx/"), "")

    def test_salvage_audits_the_entire_chain_before_host_publication(self):
        for mode, path, contents, scope, reason in (
            ("outside", "src/blocked.py", "Blocked\n", ["src/allowed.py"], "SCOPE_AUDIT_REJECT"),
            ("smell", "src/smell.py", "debug" "ger\n", ["src/**"], "SCOPE_AUDIT_REJECT"),
            ("author", "src/author.py", "Author\n", ["src/**"], "PERSONAL_AUTHOR_FORBIDDEN"),
            ("module", "src/module.py", "Module\n", ["src/**"], "COMMIT_SCOPE_MISMATCH"),
            ("parents", "src/parents.py", "Parents\n", ["src/**"], "NON_LINEAR_COMMIT"),
        ):
            with self.subTest(mode=mode):
                wt = self.create(mode)
                author = self.env["GIT_AUTHOR_EMAIL"]
                if mode == "author":
                    self.env["GIT_AUTHOR_EMAIL"] = "personal@example.com"
                try:
                    tip = self.commit_step(wt, mode, path, contents)
                finally:
                    self.env["GIT_AUTHOR_EMAIL"] = author
                if mode == "module":
                    self.step(wt, "commit", "--amend", "--no-verify", "--quiet", "-m", "feat(other): Change module")
                    tip = self.step(wt, "rev-parse", "HEAD").strip()
                if mode == "parents":
                    tree = self.step(wt, "rev-parse", f"{tip}^{{tree}}").strip()
                    message = self.step(wt, "log", "-1", "--format=%B", tip)
                    tip = self.step(wt, "commit-tree", tree, "-p", tip, "-p", self.base, "-m", message).strip()
                    self.step(wt, "update-ref", "refs/heads/step", tip)
                dispatch, _, _ = self.landing_files(mode, [tip], scope)
                before = [p.read_bytes() for p in self.registrations(wt)]
                self.salvage(wt, dispatch, reason=reason)
                self.assertEqual([p.read_bytes() for p in self.registrations(wt)], before)
                self.assertEqual(self.git("for-each-ref", "refs/bbx/"), "")
                self.assertNotEqual(self.run_command("git", "-C", self.repo, "cat-file", "-e", tip).returncode, 0)

    def test_salvage_advances_both_registrations_after_auditing_incremental_steps(self):
        module = "salvaged"
        wt = self.create(module)
        first = self.commit_step(wt, module, "src/first.py", "First\n")
        dispatch, _, _ = self.landing_files(module, [first], ["src/**"])
        ref = f"refs/bbx/imported/parallel/{module}"
        self.salvage(wt, dispatch, count=1, tip=first)
        self.assertEqual(self.git("rev-parse", ref).strip(), first)
        followup = json.loads(dispatch.read_text())
        followup.update(kind="continuation", expected_head_sha=first, dispatch_id=str(uuid.uuid4()),
                        codex_session_id=str(uuid.uuid4()))
        followup["scope"] = {"allowed": ["**"], "protected": [], "allow_root_files": True}
        second = self.commit_step(wt, module, "second.txt", "Second\n")
        self.salvage(wt, dispatch, reason="WT_VERIFY_REJECT")
        self.salvage(wt, self.write_json(dispatch, followup), previous=first, tip=second, count=1)
        self.assertEqual(self.git("rev-parse", ref).strip(), second)
        for path in self.registrations(wt):
            self.assertEqual(json.loads(path.read_text())["expected_head_sha"], second)

        files = self.landing_files(module, [second], ["second.txt"])
        resumed = {**followup, "dispatch_id": files[2].stem}
        self.write_json(files[0], {**resumed, "scope": {"allowed": ["second.txt"], "protected": []}})
        rejected = self.land(wt, files)
        self.assertEqual(rejected.returncode, 74, rejected.stderr)
        self.assertIn("src/first.py", rejected.stderr)
        self.assertFalse(files[2].exists())
        self.write_json(files[0], resumed)
        self.assertEqual(self.assert_success(self.land(wt, files)), f"LANDED_AGILE={second}\n")

    def test_salvage_keeps_both_baselines_when_the_imported_ref_update_fails(self):
        module = "salvage-rollback"
        wt = self.create(module)
        tip = self.commit_step(wt, module, "src/salvage_rollback.py", "Recoverable\n")
        dispatch, _, _ = self.landing_files(module, [tip], ["src/**"])
        ref = f"refs/bbx/imported/parallel/{module}"
        lock = self.repo / ".git" / f"{ref}.lock"
        lock.parent.mkdir(parents=True)
        lock.touch()
        original = [path.read_bytes() for path in self.registrations(wt)]
        self.salvage(wt, dispatch, reason="IMPORT_REJECT")
        self.assertEqual(self.git("for-each-ref", "refs/bbx/imported/"), "")
        self.assertEqual([path.read_bytes() for path in self.registrations(wt)], original)
        lock.unlink()
        self.salvage(wt, dispatch, count=1, tip=tip)

    def test_zero_delta_continuation_requires_host_pin_and_reaudits_the_full_chain(self):
        module = "zero-resume"
        wt = self.create(module)
        tip = self.commit_step(wt, module, "src/resume.py", "Resumed\n")
        initial, _, _ = self.landing_files(module, [tip], ["src/**"])
        first_dispatch = initial.rename(self.root / "before-salvage.json")
        files = self.landing_files(module, [tip], ["src/**"])
        dispatch = json.loads(files[0].read_text())
        dispatch.update(kind="continuation", codex_session_id=str(uuid.uuid4()), expected_head_sha=tip)
        receipt = json.loads(files[1].read_text())
        self.write_json(files[0], dispatch)
        self.write_json(files[1], {**receipt, "commits": []})
        missing = self.land(wt, files)
        self.assertEqual(missing.returncode, 66, missing.stderr)
        self.assertTrue(missing.stderr.startswith("EMPTY_STEP_DELTA:"))
        self.salvage(wt, first_dispatch, count=1, tip=tip)
        self.write_json(files[1], receipt)
        self.assertEqual(self.land(wt, files).returncode, 66)
        self.write_json(files[1], {**receipt, "commits": []})
        self.write_json(files[0], {**dispatch, "scope": {"allowed": ["src/other.py"], "protected": []}})
        rejected = self.land(wt, files)
        self.assertEqual(rejected.returncode, 74, rejected.stderr)
        self.assertEqual(self.git("rev-parse", TARGET).strip(), self.base)
        self.assertFalse(files[2].exists())
        self.write_json(files[0], dispatch)
        self.assertEqual(self.assert_success(self.land(wt, files)), f"LANDED_AGILE={tip}\n")
        self.assertEqual(self.git("rev-parse", TARGET).strip(), tip)
        self.assertEqual(self.git("for-each-ref", "refs/bbx/candidates/"), "")
        review = json.loads((self.ledger / "reviews" / f"{tip}.json").read_text())
        self.assertEqual(review["commits"], [tip])

    def test_landing_and_retries_clean_only_refs_at_the_landed_step_tip(self):
        module = "self-clean"
        wt = self.create(module)
        sibling = self.create("sibling")
        tip = self.commit_step(wt, module, "src/self_clean.py", "Delivery\n")
        files = self.landing_files(module, [tip], ["src/**"])
        imported = f"refs/bbx/imported/parallel/{module}"
        candidate = f"refs/bbx/candidates/{files[2].stem}"
        self.assert_success(self.worktree("import-steps", wt))
        self.assert_success(self.land(wt, files))
        self.assertEqual(self.git("for-each-ref", "refs/bbx/"), "")
        for kept, obsolete in ((candidate, imported), (imported, candidate)):
            self.git("update-ref", kept, self.base)
            self.git("update-ref", obsolete, tip)
            self.assert_success(self.land(wt, files))
            self.assertEqual(self.git("for-each-ref", "--format=%(refname) %(objectname)", "refs/bbx/"),
                             f"{kept} {self.base}\n")

        self.assert_success(self.worktree("land-agile", wt, *files[:2], "--cleanup"))
        self.assertFalse(wt.exists())
        self.assertTrue(sibling.exists())
        self.assert_success(self.worktree("cleanup", sibling))
        self.assertFalse(wt.parent.exists())

    def gc_inventory(self, *options):
        result = json.loads(self.assert_success(self.worktree("gc", *options)))
        self.assertEqual(result.keys(), {"clones", "refs", "removed_clones", "removed_refs"})
        return result

    def test_gc_only_removes_clean_live_deliveries_and_safe_refs(self):
        first, replay, source = self.parallel_steps("src/gc_first.py", "src/gc_second.py")
        landed_wt = replay.parent / "wt-first"
        files = self.landing_files("second", [source], ["src/gc_second.py"])
        self.assert_success(self.land(replay, files))
        self.assertNotEqual(self.git("rev-parse", TARGET).strip(), source)
        (landed_wt / ".task-tmp" / "fixture.log").write_text("Internal metadata\n")
        fresh = self.create("fresh")
        at_landed_tip = Path(self.assert_success(
            self.worktree("create", "parallel", "at-landed-tip", first, repo=self.child),
        ).strip())
        pending = self.create("pending")
        pending_oid = self.commit_step(pending, "pending", "src/pending.py", "Pending\n")
        self.assert_success(self.worktree("import-steps", pending))

        retired_branch = "refs/heads/feat/retired"
        retired = self.create("retired", "--target-branch", retired_branch)
        retired_oid = self.commit_step(retired, "retired", "src/retired.py", "Retired\n")
        self.assert_success(self.land(retired, self.landing_files("retired", [retired_oid], ["src/retired.py"])))
        self.git("update-ref", "-d", retired_branch, retired_oid)
        merged = {"refs/bbx/imported/gc/merged": first, "refs/bbx/candidates/gc-replayed": source}
        kept = {
            "refs/bbx/imported/parallel/pending": pending_oid,
            "refs/bbx/candidates/gc-retired": retired_oid,
            "refs/bbx/ready/gc": first,
            "refs/bbx/recast-archive/gc": first,
        }
        for ref, oid in {**merged, **kept}.items():
            self.git("update-ref", ref, oid)
        before = self.gc_inventory()
        self.assertEqual({row["wt_real"] for row in before["clones"] if row["reclaimable"]},
                         {str(landed_wt), str(replay)})
        self.assertEqual({row["ref"] for row in before["refs"] if row["reclaimable"]}, set(merged))
        self.assertEqual(before["removed_clones"], [])
        self.assertEqual(before["removed_refs"], [])
        self.assertFalse((self.config / "wt-locks").exists())
        retained = (fresh, at_landed_tip, pending, retired)
        self.assertTrue(all(wt.exists() for wt in (landed_wt, replay, *retained)))

        after = self.gc_inventory("--apply")
        self.assertEqual(set(after["removed_clones"]), {str(landed_wt), str(replay)})
        self.assertEqual(set(after["removed_refs"]), set(merged))
        for wt in (landed_wt, replay):
            self.assertFalse(wt.exists())
            self.assertTrue(all(not path.exists() for path in self.registrations(wt)))
        self.assertTrue(all(wt.exists() for wt in retained))
        self.assertEqual(set(self.git("for-each-ref", "--format=%(refname)", "refs/bbx/").splitlines()), kept.keys())

    def test_gc_preserves_landed_workers_with_staging_dirt_or_locks(self):
        module = "gc-locked"
        wt = self.create(module)
        tip = self.commit_step(wt, module, "src/gc_locked.py", "Landed\n")
        self.assert_success(self.land(wt, self.landing_files(module, [tip], ["src/**"])))
        locks = self.config / "wt-locks"
        locks.mkdir()
        bridge_lock = locks / f"{hashlib.sha1(os.fsencode(wt)).hexdigest()}.lock"
        step_lock = wt / ".task-tmp" / "step-repo.git" / ".bbx-step.lock"

        def preserved():
            result = self.gc_inventory("--apply")
            self.assertEqual(result["clones"], [{"wt_real": str(wt), "reclaimable": False}])
            self.assertEqual(result["removed_clones"], [])
            self.assertTrue(wt.exists())

        for path in (bridge_lock, step_lock):
            with self.subTest(lock=path.name), path.open("a+b") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                preserved()
        dirty = wt / "baseline.txt"
        clean = dirty.read_bytes()
        dirty.write_text("Uncommitted edit\n")
        preserved()
        self.step(wt, "add", "baseline.txt")
        dirty.write_bytes(clean)
        preserved()
        self.step(wt, "reset", "--", "baseline.txt")
        note = wt / "user-note.txt"
        note.write_text("Untracked business file\n")
        preserved()
        note.unlink()
        later = self.commit_step(wt, module, "src/gc_later.py", "Unlanded step\n")
        preserved()
        self.step(wt, "update-ref", "refs/stash", later)
        self.step(wt, "reset", "--hard", tip)
        preserved()
        self.step(wt, "update-ref", "-d", "refs/stash", later)
        self.assertEqual(self.gc_inventory("--apply")["removed_clones"], [str(wt)])
        self.assertFalse(wt.parent.exists())

    def test_recast_keeps_notes_when_baseline_prevents_restoring_their_path(self):
        wt = self.create("notes-path")
        directory = wt / "baseline.txt"
        directory.unlink()
        directory.mkdir()
        note = directory / "recast-notes.md"
        note.write_text("Preserve this work\n", encoding="utf-8")
        result = self.worktree("recast", wt, self.base, repo=self.child)
        self.assertEqual(result.returncode, 66, result.stderr)
        self.assertIn("RECAST_NOTES_DENY", result.stderr)
        self.assertEqual(note.read_text(), "Preserve this work\n")

    def test_disjoint_steps_replay_linearly_and_sync_child_with_both_retry_oids(self):
        (self.repo / "baseline.txt").write_text("Host edit\n", encoding="utf-8")
        self.git("add", "baseline.txt")
        index = (self.repo / ".git" / "index").read_bytes()

        first_path, second_path, third_path = "src/mod_a.py", "src/mod_b.py", "src/mod_b_extra.py"
        first_oid, second, source_first = self.parallel_steps(first_path, second_path)
        source_oid = self.commit_step(second, "second", third_path, "Third\n")
        files = self.landing_files("second", [source_first, source_oid], [second_path, third_path])
        marker_path = files[2]
        trace = self.root / "landing-trace.jsonl"
        with patch.dict(self.env, GIT_TRACE2_EVENT=str(trace)):
            landed = self.assert_success(self.land(second, files))
        chain_ranges = []
        for line in trace.read_text(encoding="utf-8").splitlines():
            event = json.loads(line)
            if event["event"] == "start":
                argv = event["argv"]
                if "rev-list" in argv and "--first-parent" in argv and "--parents" in argv:
                    chain_ranges.append(argv[-1])
        self.assertEqual(chain_ranges, [f"{self.base}..{source_oid}"])
        tip = self.git("rev-parse", TARGET).strip()
        self.assertEqual(landed, f"LANDED_AGILE={tip}\n")
        self.assertNotEqual(tip, source_oid)
        chain = [line.split() for line in self.git("rev-list", "--reverse", "--parents", f"{first_oid}..{tip}").splitlines()]
        self.assertEqual(len(chain), 2)
        self.assertEqual(chain, [[chain[0][0], first_oid], [tip, chain[0][0]]])

        def author_and_message(oid):
            header, message = self.git("cat-file", "commit", oid, text=False).split(b"\n\n", 1)
            author = next(line for line in header.splitlines() if line.startswith(b"author "))
            return author, message

        for (replayed, _), source in zip(chain, (source_first, source_oid)):
            self.assertEqual(author_and_message(replayed), author_and_message(source))
            self.assertEqual(self.git("show", "-s", "--format=%cn <%ce>", replayed), "BBX Sol <sol@bbx.local>\n")

        for path, content in zip((first_path, second_path, third_path), ("First\n", "Second\n", "Third\n")):
            self.assertEqual(self.git("show", f"{TARGET}:{path}"), content)
            self.assertEqual((self.child / path).read_text(), content)
            self.assertFalse((self.repo / path).exists())
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.base)
        self.assertEqual((self.repo / "baseline.txt").read_text(), "Host edit\n")
        self.assertEqual((self.repo / ".git" / "index").read_bytes(), index)

        marker = json.loads(marker_path.read_text())
        self.assertEqual(marker, {
            "dispatch_id": marker_path.stem, "landed_oid": tip, "source_oid": source_oid,
            "base_sha": self.base, "rebased_onto": first_oid, "target_ref": TARGET,
            "module_id": "second", "goal": "", "codex_session_id": None,
        })
        review = json.loads((self.ledger / "reviews" / f"{tip}.json").read_text())
        self.assertEqual((review["b0_sha"], review["module_sha"], review["commits"], review["verdict"]),
                         (first_oid, tip, [oid for oid, _ in chain], "PASS"))
        self.assertEqual(self.assert_success(self.land(second, files)), landed)
        self.step(second, "fetch", "--quiet", "--update-head-ok", self.repo, f"+{TARGET}:refs/heads/step")
        self.assertEqual(self.assert_success(self.land(second, files)), landed)
        self.assertEqual(self.git("rev-parse", TARGET).strip(), tip)
        self.assertEqual(json.loads(marker_path.read_text()), marker)

    def assert_conflict(self, wt, files, main, detail=""):
        result = self.land(wt, files)
        self.assertEqual(result.returncode, 77, result.stderr)
        self.assertIn(CONFLICT + detail, result.stderr)
        self.assertEqual(self.git("rev-parse", TARGET).strip(), main)
        self.assertEqual(self.git("rev-parse", "main").strip(), self.base)
        self.assertFalse(files[2].exists())

    def test_overlapping_paths_conflict(self):
        path = "src/shared.py"
        main, second, source = self.parallel_steps(path, path)
        files = self.landing_files("second", [source], [path])
        self.assert_conflict(second, files, main, path)

    def test_merge_tree_file_directory_conflict(self):
        main, second, source = self.parallel_steps("data", "data/file.txt")
        files = self.landing_files("second", [source], ["data/file.txt"])
        self.assert_conflict(second, files, main)

    def test_non_ancestor_target_conflicts(self):
        second = self.create("second")
        source = self.commit_step(second, "second", "second.txt", "Second\n")
        files = self.landing_files("second", [source], ["second.txt"])
        unrelated = self.git("commit-tree", f"{self.base}^{{tree}}", "-m", "Recreated child").strip()
        self.git("reset", "--hard", unrelated, repo=self.child)
        self.assert_conflict(second, files, unrelated, f"base {self.base} is not an ancestor")

    def test_conflicting_untracked_file_stages_replay_but_unrelated_file_is_preserved(self):
        main, second, source = self.parallel_steps("first.txt", "second.txt")
        files = self.landing_files("second", [source], ["second.txt"])
        blocker = self.child / "second.txt"
        blocker.write_text("Untracked content\n", encoding="utf-8")
        unrelated = self.child / "notes.txt"
        unrelated.write_text("Unrelated content\n", encoding="utf-8")
        result = self.land(second, files)
        self.assertEqual(result.returncode, 78, result.stderr)
        tip = result.stderr.strip().split("refs/bbx/ready/")[-1]
        self.assertEqual(self.git("rev-parse", f"refs/bbx/ready/{tip}").strip(), tip)
        self.assertEqual(self.git("rev-parse", f"{tip}^").strip(), main)
        self.assertEqual(self.git("rev-parse", TARGET).strip(), main)
        self.assertEqual(self.git("rev-parse", "main").strip(), self.base)
        self.assertEqual(blocker.read_text(), "Untracked content\n")
        self.assertFalse(files[2].exists())
        blocker.unlink()
        self.assertEqual(self.assert_success(self.land(second, files)), f"LANDED_AGILE={tip}\n")
        self.assertEqual(blocker.read_text(), "Second\n")
        self.assertEqual(unrelated.read_text(), "Unrelated content\n")

    def test_landing_rejects_missing_and_main_registrations(self):
        wt = self.create("wrong-target")
        oid = self.commit_step(wt, "wrong-target", "src/change.py", "Change\n")
        files = self.landing_files("wrong-target", [oid], ["src/change.py"])
        path = self.registrations(wt)[0]
        meta = json.loads(path.read_text())
        meta.pop("target_ref")
        self.write_json(path, meta)
        self.assertNotEqual(self.land(wt, files).returncode, 0)
        self.write_json(path, {**meta, "target_ref": "refs/heads/main"})
        self.assertNotEqual(self.land(wt, files).returncode, 0)
        self.assertEqual(self.git("rev-parse", "main").strip(), self.base)
        self.assertEqual(self.git("rev-parse", TARGET).strip(), self.base)

    def test_symbolic_target_to_main_is_rejected(self):
        alias = "refs/heads/feat/alias"
        wt = self.create("alias", "--target-branch", alias)
        oid = self.commit_step(wt, "alias", "src/change.py", "Change\n")
        files = self.landing_files("alias", [oid], ["src/change.py"])
        self.git("symbolic-ref", alias, "refs/heads/main")
        create = self.worktree("create", "parallel", "alias-retry", self.base, "--target-branch", alias)
        self.assertEqual(create.returncode, 64, create.stderr)
        result = self.land(wt, files)
        self.assertEqual(result.returncode, 64, result.stderr)
        self.assertEqual(self.git("rev-parse", "main").strip(), self.base)

    def test_landing_stages_when_child_has_tracked_edits(self):
        wt = self.create("dirty-child")
        oid = self.commit_step(wt, "dirty-child", "src/change.py", "Change\n")
        files = self.landing_files("dirty-child", [oid], ["src/change.py"])
        tracked = self.child / "baseline.txt"
        tracked.write_text("Keep my edits\n", encoding="utf-8")
        result = self.land(wt, files)
        self.assertEqual(result.returncode, 78, result.stderr)
        self.assertIn(f"refs/bbx/ready/{oid}", result.stderr)
        self.assertEqual(self.git("rev-parse", TARGET).strip(), self.base)
        self.assertEqual(tracked.read_text(), "Keep my edits\n")

    def test_child_merge_rejects_moved_tip_and_does_not_discard_main_edits(self):
        wt = self.create("merge")
        oid = self.commit_step(wt, "merge", "src/change.py", "Change\n")
        self.assert_success(self.land(wt, self.landing_files("merge", [oid], ["src/change.py"])))
        for wrong in (self.base, oid.upper()):
            self.assertNotEqual(self.worktree("child-merge", TARGET, wrong).returncode, 0)
        self.assertNotEqual(self.worktree("child-merge", "main", oid).returncode, 0)
        self.assertNotEqual(self.worktree("child-cleanup", "refs/heads/main").returncode, 0)
        tracked = self.repo / "baseline.txt"
        tracked.write_text("Main edit\n", encoding="utf-8")
        self.assertNotEqual(self.worktree("child-merge", TARGET, oid).returncode, 0)
        self.assertEqual(tracked.read_text(), "Main edit\n")
        self.git("restore", "baseline.txt")
        blocker = self.repo / "src/change.py"
        blocker.parent.mkdir()
        blocker.write_text("Untracked main edit\n", encoding="utf-8")
        self.assertNotEqual(self.worktree("child-merge", TARGET, oid).returncode, 0)
        self.assertEqual(blocker.read_text(), "Untracked main edit\n")
        self.assertEqual(self.git("rev-parse", "main").strip(), self.base)
        blocker.unlink()
        self.assertEqual(self.assert_success(self.worktree("child-merge", TARGET, oid, "--cleanup", repo=self.child)),
                         f"MERGED_MAIN={oid}\n")
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), oid)
        self.assertEqual(blocker.read_text(), "Change\n")
        self.assertFalse(self.child.exists())
        self.assertNotIn("feat/parallel", self.git("branch", "--list"))
        merge = self.ledger / "merges" / f"{oid}.json"
        self.assertEqual(stat.S_IMODE(merge.stat().st_mode), 0o600)
        record = json.loads(merge.read_text())
        merged_at = dt.datetime.fromisoformat(record.pop("merged_at"))
        self.assertEqual(merged_at.utcoffset(), dt.timedelta(0))
        self.assertEqual(record, {"branch_ref": TARGET, "base_sha": self.base, "verified_sha": oid})

    def test_child_merge_rejects_main_advancing_past_verified_ancestry(self):
        wt = self.create("late")
        oid = self.commit_step(wt, "late", "src/change.py", "Change\n")
        self.assert_success(self.land(wt, self.landing_files("late", [oid], ["src/change.py"])))
        self.git("commit", "--allow-empty", "-qm", "Concurrent main change")
        main = self.git("rev-parse", "HEAD").strip()
        result = self.worktree("child-merge", TARGET, oid)
        self.assertEqual(result.returncode, 77, result.stderr)
        self.assertIn("Rebase and verify again", result.stderr)
        self.assertEqual(self.git("rev-parse", "main").strip(), main)
        self.assertFalse((self.ledger / "merges" / f"{oid}.json").exists())
        self.assert_success(self.worktree("child-cleanup", TARGET, repo=self.child))
        self.assertFalse(self.child.exists())

    def test_child_merge_finds_main_in_another_linked_worktree(self):
        self.git("switch", "--quiet", "-c", "observer")
        linked_main = self.root / "linked-main"
        self.git("worktree", "add", "--quiet", str(linked_main), "main")
        wt = self.create("linked-main")
        oid = self.commit_step(wt, "linked-main", "src/change.py", "Change\n")
        self.assert_success(self.land(wt, self.landing_files("linked-main", [oid], ["src/change.py"])))
        self.assert_success(self.worktree("child-merge", TARGET, oid))
        merge = self.ledger / "merges" / f"{oid}.json"
        before_retry = merge.read_bytes()
        self.assertEqual(self.assert_success(self.worktree("child-merge", TARGET, oid)), f"MERGED_MAIN={oid}\n")
        self.assertEqual(merge.read_bytes(), before_retry)
        self.assertEqual((linked_main / "src/change.py").read_text(), "Change\n")
        self.assertFalse((self.repo / "src/change.py").exists())
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.base)


class TestBatchLand(ParallelLandTestCase):
    def make_slice(self, module, *paths):
        wt = self.create(module)
        commits = [self.commit_step(wt, module, path, module + "\n") for path in paths]
        return wt, commits, self.landing_files(module, commits, list(paths))

    def stage(self, wt, files, *options):
        return self.worktree("stage-agile", wt, *files[:2], *options, repo=self.child)

    def batch(self, *options):
        return self.worktree("land-batch", "feat/parallel", "--run-id", "parallel", *options, repo=self.child)

    def staged(self, files):
        return self.ledger / "staged" / files[2].name, f"refs/bbx/staged/{files[2].stem}"

    def target_head(self):
        return self.git("rev-parse", "HEAD", repo=self.child).strip()

    def test_staged_cleanup_keeps_cohort_and_batch_advances_child_once(self):
        staged = []
        for module in ("charlie", "alpha", "bravo"):
            path = f"src/{module}.py"
            wt, commits, files = self.make_slice(module, path)
            staged.append((wt, path, commits[-1], files))
            self.assert_success(self.worktree("import-steps", wt))
            stdout = f"STAGED_AGILE={commits[-1]}\n"
            self.assertEqual(self.assert_success(self.stage(wt, files, "--cleanup")), stdout)
            self.assertEqual(self.assert_success(self.stage(wt, files, "--cleanup")), stdout)
            registration, index = self.registrations(wt)
            ticket, ref = self.staged(files)
            doc = json.loads(ticket.read_text())
            self.assertEqual(
                (doc["run_id"], doc["module_id"], doc["wt_real"], doc["wt_key"], doc["base_sha"],
                 doc["target_ref"], doc["pinned_oid"], doc["commits"], doc["touched_paths"]),
                ("parallel", module, str(wt), registration.stem, self.base, TARGET, commits[-1], commits, [path]),
            )
            self.assertEqual(self.git("rev-parse", ref).strip(), commits[-1])
            self.assertTrue((self.ledger / "dispatches" / files[2].name).is_file())
            self.assertTrue(registration.is_file())
            self.assertFalse(index.exists())
            self.assertFalse(wt.exists())
            self.assertFalse(files[2].exists())
            self.assertFalse((self.child / path).exists())
            self.assertEqual(self.target_head(), self.base)
            self.assertEqual(self.git("for-each-ref", "refs/bbx/imported/"), "")
        self.assertFalse(staged[0][0].parent.exists())

        result = self.assert_success(self.batch())
        tip = self.target_head()
        self.assertEqual(result, f"LANDED_BATCH={tip}\n")
        self.assertEqual(self.git("reflog", "show", "--format=%H", TARGET).splitlines(), [tip, self.base])
        self.assertEqual(self.git("rev-parse", "main").strip(), self.base)
        self.assertEqual(self.git("for-each-ref", "refs/bbx/staged/"), "")
        for wt, path, pinned, files in staged:
            self.assertEqual((self.child / path).read_text(), Path(path).stem + "\n")
            self.assertFalse(self.registrations(wt)[0].exists())
            self.assertFalse(self.staged(files)[0].exists())
            self.assertEqual(self.assert_success(self.stage(wt, files)), f"STAGED_AGILE={pinned}\n")

    def test_batch_cleanup_retains_staged_receipts_and_worker_context(self):
        staged = {}
        for module in ("alpha", "bravo", "charlie"):
            goal, session = f"总目标 {module}", str(uuid.uuid4())
            wt = self.create(module, "--goal", goal)
            self.update_registration(wt, codex_session_id=session)
            path = f"src/{module}.py"
            pinned = self.commit_step(wt, module, path, "Batch fixture\n")
            files = self.landing_files(module, [pinned], [path])
            worker_receipt = wt / ".task-tmp" / "receipt.json"
            worker_receipt.write_bytes(files[1].read_bytes())
            opts = ("--cleanup",) if module == "alpha" else ()
            self.assertEqual(self.assert_success(self.stage(wt, (files[0], worker_receipt), *opts)),
                             f"STAGED_AGILE={pinned}\n")
            ticket, _ = self.staged(files)
            doc = json.loads(ticket.read_text())
            self.assertEqual((doc["goal"], doc["codex_session_id"]), (goal, session))
            if module == "alpha":
                self.assertFalse(worker_receipt.exists())
                self.update_registration(wt, goal="Later goal", codex_session_id=str(uuid.uuid4()))
            else:
                if module == "bravo":
                    doc.update(goal="", codex_session_id=None)
                else:
                    del doc["goal"], doc["codex_session_id"]
                self.write_json(ticket, doc)
            self.assert_archived_receipt(files)
            staged[module] = (wt, files, goal, session)

        stdout = self.assert_success(self.batch("--cleanup"))
        self.assertEqual(stdout, f"LANDED_BATCH={self.target_head()}\n")
        batch_path, = (self.ledger / "batches").glob("parallel__*.json")
        members = json.loads(batch_path.read_text())["members"]
        self.assertEqual([member["module_id"] for member in members], list(staged))
        for member in members:
            wt, files, goal, session = staged[member["module_id"]]
            with self.subTest(module=member["module_id"]):
                landed = json.loads(files[2].read_text())
                for record in (member, landed):
                    self.assertEqual((record["goal"], record["codex_session_id"]), (goal, session))
                self.assertFalse(wt.exists())
                self.assertFalse(self.registrations(wt)[0].exists())
                self.assertFalse(self.staged(files)[0].exists())
                self.assert_archived_receipt(files)

    def test_batch_waits_for_unstaged_worker_even_after_its_clone_is_removed(self):
        wt, _, files = self.make_slice("alpha", "src/alpha.py")
        sibling = self.create("bravo")
        self.assert_success(self.stage(wt, files, "--cleanup"))
        self.assert_success(self.worktree("cleanup", sibling))
        self.assertFalse(sibling.exists())
        self.assertTrue(self.registrations(sibling)[0].is_file())
        result = self.batch()
        self.assertEqual(result.returncode, 76, result.stderr)
        self.assertTrue(result.stderr.startswith("BATCH_INCOMPLETE:"))
        self.assertIn("bravo", result.stderr)
        self.assertEqual(self.target_head(), self.base)
        self.assertTrue(self.staged(files)[0].is_file())
        self.assertFalse(files[2].exists())

    def test_batch_rejects_registration_without_a_common_base(self):
        wt, _, files = self.make_slice("alpha", "src/alpha.py")
        self.assert_success(self.stage(wt, files))
        sibling = self.create("bravo")
        registration, _ = self.registrations(sibling)
        meta = json.loads(registration.read_text())
        for bad_base in (None, "1" * 40):
            with self.subTest(base=bad_base):
                self.write_json(registration, {**meta, "k_sha": bad_base})
                result = self.batch()
                self.assertEqual(result.returncode, 69, result.stderr)
                self.assertEqual(self.target_head(), self.base)

    def test_batch_requires_the_staged_ref_to_match_the_ticket(self):
        wt, _, files = self.make_slice("alpha", "src/alpha.py")
        self.assert_success(self.stage(wt, files))
        _, ref = self.staged(files)
        self.git("update-ref", ref, self.base)
        result = self.batch()
        self.assertEqual(result.returncode, 76, result.stderr)
        self.assertIn("alpha", result.stderr)
        self.assertEqual(self.target_head(), self.base)

    def test_batch_publishes_reviews_for_every_replayed_segment(self):
        deliveries = {}
        for module in ("bravo", "charlie", "alpha"):
            paths = [f"src/{module}.py"]
            if module == "bravo":
                paths.append("src/extra.py")
            wt, commits, files = self.make_slice(module, *paths)
            self.assert_success(self.stage(wt, files))
            deliveries[module] = commits, files[2]

        self.assert_success(self.batch())
        previous = self.base
        for module in sorted(deliveries):
            commits, marker_path = deliveries[module]
            marker = json.loads(marker_path.read_text())
            landed = marker["landed_oid"]
            review = json.loads((self.ledger / "reviews" / f"{landed}.json").read_text())
            replayed = self.git("rev-list", "--reverse", "--first-parent", f"{previous}..{landed}").splitlines()
            self.assertEqual((marker["source_oid"], marker["base_sha"], marker["target_ref"]),
                             (commits[-1], self.base, TARGET))
            if previous == self.base:
                self.assertEqual(replayed, commits)
                self.assertNotIn("rebased_onto", marker)
            else:
                self.assertEqual(marker["rebased_onto"], previous)
                self.assertNotEqual(landed, commits[-1])
            self.assertEqual(len(replayed), len(commits))
            self.assertEqual((review["dispatch_id"], review["b0_sha"], review["commits"], review["verdict"]),
                             (marker_path.stem, previous, replayed, "PASS"))
            self.assertEqual(self.git("rev-parse", f"{replayed[0]}^").strip(), previous)
            previous = landed
        self.assertEqual(previous, self.target_head())

    def test_batch_recovers_after_branch_advance_before_first_landed_receipt(self):
        workers = [self.make_slice(module, f"src/{module}.py") for module in ("alpha", "bravo")]
        contexts = {}
        for wt, _, files in workers:
            context = {"goal": f"总目标 {wt.name}", "codex_session_id": str(uuid.uuid4())}
            contexts[files[2].stem] = context
            self.update_registration(wt, **context)
            self.assert_success(self.stage(wt, files))
        script = self.worktree_script.read_text(encoding="utf-8")
        crash = """
write_ledger = schema._atomic_write_json
def crash_before_landed(path, payload):
    if Path(path).parent.name == "landed":
        os._exit(95)
    write_ledger(path, payload)
schema._atomic_write_json = crash_before_landed
"""
        fixture = write_worktree_fixture(self.root / "crash", script.replace(
            "import bbx_schema as schema", "import bbx_schema as schema\n" + crash,
        ))
        with patch.object(self, "worktree_script", fixture):
            result = self.batch("--cleanup")
        self.assertEqual(result.returncode, 95, result.stderr)
        tip = self.target_head()
        self.assertNotEqual(tip, self.base)
        batch_path, = (self.ledger / "batches").glob("parallel__*.json")
        doc = json.loads(batch_path.read_text())
        self.assertEqual((doc["previous_head"], doc["final_tip"]), (self.base, tip))
        # Recreate the old batch intent that a resumed landing would find on disk.
        for member in doc["members"]:
            del member["codex_session_id"]
            if member["module_id"] == "alpha":
                del member["goal"]
        self.write_json(batch_path, doc)
        for wt, _, files in workers:
            self.assertTrue(wt.exists())
            ticket = self.staged(files)[0]
            self.assertTrue(ticket.is_file())
            if wt.name == "wt-alpha":
                self.update_registration(wt, goal="Later goal", codex_session_id=str(uuid.uuid4()))
            else:
                self.update_registration(wt, goal="Later goal")
                legacy_ticket = json.loads(ticket.read_text())
                del legacy_ticket["codex_session_id"]
                self.write_json(ticket, legacy_ticket)
            self.assertFalse(files[2].exists())

        expected = f"LANDED_BATCH={tip}\n"
        self.assertEqual(self.assert_success(self.batch("--cleanup")), expected)
        repaired_batch = batch_path.read_bytes()
        self.write_json(batch_path, doc)
        self.assertEqual(self.assert_success(self.batch("--cleanup")), expected)
        self.assertEqual(batch_path.read_bytes(), repaired_batch)
        self.assertEqual(self.git("reflog", "show", "--format=%H", TARGET).splitlines(), [tip, self.base])
        self.assertEqual(self.git("for-each-ref", "refs/bbx/staged/"), "")
        recovered = {member["dispatch_id"]: member for member in json.loads(batch_path.read_text())["members"]}
        for wt, commits, files in workers:
            self.assertFalse(wt.exists())
            self.assertFalse(any(path.exists() for path in self.registrations(wt)))
            self.assertFalse(self.staged(files)[0].exists())
            landed = json.loads(files[2].read_text())
            self.assertEqual(landed["source_oid"], commits[-1])
            context = contexts[files[2].stem]
            for record in (recovered[files[2].stem], landed):
                self.assertEqual({key: record.get(key) for key in context}, context)

    def assert_casefold_conflict(self, first, second):
        self.git("config", "core.ignorecase", "true")
        for module, path in (("alpha", first), ("bravo", second)):
            wt, _, files = self.make_slice(module, path)
            self.assert_success(self.stage(wt, files))
        result = self.batch()
        self.assertEqual(result.returncode, 77, result.stderr)
        self.assertTrue(result.stderr.startswith(CONFLICT))
        self.assertEqual(self.target_head(), self.base)
        self.assertEqual(self.git("status", "--porcelain", repo=self.child), "")
        self.assertFalse((self.ledger / "batches").exists())

    def test_batch_rejects_casefold_path_overlap(self):
        self.assert_casefold_conflict("src/Item.py", "src/item.py")

    def test_batch_rejects_casefold_directory_collision_in_final_tree(self):
        self.assert_casefold_conflict("src/Folder/one.py", "src/folder/two.py")

    def test_batch_rejects_casefold_overlap_with_advanced_head(self):
        self.git("config", "core.ignorecase", "true")
        wt, _, files = self.make_slice("alpha", "src/Item.py")
        self.assert_success(self.stage(wt, files))
        path = self.child / "src/item.py"
        path.parent.mkdir()
        path.write_text("Target update\n")
        self.git("add", "src/item.py", repo=self.child)
        self.git("commit", "-qm", "Advance the target", repo=self.child)
        current = self.target_head()
        result = self.batch()
        self.assertEqual(result.returncode, 77, result.stderr)
        self.assertIn(CONFLICT + "src/Item.py", result.stderr)
        self.assertEqual(self.target_head(), current)
        self.assertEqual(path.read_text(), "Target update\n")

    def test_batch_keeps_ready_tip_when_child_cannot_advance(self):
        wt, commits, files = self.make_slice("alpha", "src/alpha.py")
        self.assert_success(self.stage(wt, files))
        baseline = self.child / "baseline.txt"
        baseline.write_text("Keep my edits\n")
        result = self.batch()
        self.assertEqual(result.returncode, 78, result.stderr)
        tip = commits[-1]
        ready = f"refs/bbx/ready/{tip}"
        self.assertIn(ready, result.stderr)
        self.assertEqual(self.git("rev-parse", ready).strip(), tip)
        self.assertEqual(self.target_head(), self.base)
        self.assertTrue(self.staged(files)[0].is_file())
        self.assertFalse(files[2].exists())
        self.git("restore", "baseline.txt", repo=self.child)
        self.assertEqual(self.assert_success(self.batch()), f"LANDED_BATCH={tip}\n")
        self.assertEqual(self.target_head(), tip)

    def test_gc_protects_pending_stage_and_reclaims_unclaimed_live_or_landed_refs(self):
        alpha = self.make_slice("alpha", "src/alpha.py")
        bravo = self.make_slice("bravo", "src/bravo.py")
        for wt, _, files in (alpha, bravo):
            self.assert_success(self.stage(wt, files))
        _, ref = self.staged(alpha[2])
        _, replayed_ref = self.staged(bravo[2])
        live, source = alpha[1][-1], bravo[1][-1]
        orphan = f"refs/bbx/staged/{uuid.uuid4()}"
        self.git("branch", "gc-live", live)
        self.git("update-ref", orphan, live)
        inventory = json.loads(self.assert_success(self.worktree("gc", "--apply")))
        self.assertEqual(inventory["removed_refs"], [orphan])
        self.assertEqual(self.git("rev-parse", ref).strip(), live)
        self.assertEqual(self.git("rev-parse", replayed_ref).strip(), source)

        self.assert_success(self.batch())
        self.git("update-ref", replayed_ref, source)
        inventory = json.loads(self.assert_success(self.worktree("gc", "--apply")))
        self.assertEqual(inventory["removed_refs"], [replayed_ref])

    def test_stage_zero_delta_continuation_keeps_pin_and_freezes_dispatch(self):
        wt, commits, files = self.make_slice("alpha", "src/alpha.py")
        tip = commits[-1]
        self.assert_success(self.worktree("import-steps", wt))
        dispatch = json.loads(files[0].read_text())
        dispatch.update(kind="continuation", codex_session_id=str(uuid.uuid4()), expected_head_sha=tip)
        self.write_json(files[0], dispatch)
        receipt = json.loads(files[1].read_text())
        self.write_json(files[1], {**receipt, "commits": []})
        self.assertEqual(self.assert_success(self.stage(wt, files)), f"STAGED_AGILE={tip}\n")
        ticket, ref = self.staged(files)
        self.assertEqual(json.loads(ticket.read_text())["commits"], [tip])
        self.assertEqual(self.git("rev-parse", ref).strip(), tip)
        frozen = json.loads((self.ledger / "dispatches" / files[2].name).read_text())
        self.assertEqual(frozen["expected_head_sha"], tip)
        self.commit_step(wt, "alpha", "src/later.py", "Later\n")
        self.assertEqual(self.stage(wt, files).returncode, 71)
        self.assertEqual(self.git("rev-parse", ref).strip(), tip)
        self.assertEqual(self.target_head(), self.base)

    def test_stage_retry_freezes_dispatch_previously_landed_by_land_agile(self):
        goal, session = "保留总目标", str(uuid.uuid4())
        wt = self.create("alpha", "--goal", goal)
        self.update_registration(wt, codex_session_id=session)
        path = "src/alpha.py"
        pinned = self.commit_step(wt, "alpha", path, "Agile fixture\n")
        files = self.landing_files("alpha", [pinned], [path])
        worker_receipt = wt / ".task-tmp" / "receipt.json"
        worker_receipt.write_bytes(files[1].read_bytes())
        self.assertEqual(self.assert_success(self.worktree("land-agile", wt, files[0], worker_receipt, "--cleanup")),
                         f"LANDED_AGILE={pinned}\n")
        marker = json.loads(files[2].read_text())
        self.assertEqual((marker["module_id"], marker["goal"], marker["codex_session_id"]), ("alpha", goal, session))
        self.assertFalse(worker_receipt.exists())
        self.assert_archived_receipt(files)
        frozen = self.ledger / "dispatches" / files[2].name
        self.assertFalse(frozen.exists())
        self.assertFalse(wt.exists())
        self.assertEqual(self.assert_success(self.stage(wt, files)), f"STAGED_AGILE={pinned}\n")
        self.assertTrue(frozen.is_file())
        self.assertFalse(self.staged(files)[0].exists())
        self.assertEqual(self.git("for-each-ref", "refs/bbx/staged/"), "")
        self.assertEqual(self.target_head(), pinned)


class TestThinBridge(RuntimeTestCase):
    def test_shell_delegates_receipt_and_prepends_neutral_plan_header(self):
        bridge = (RUNTIME / "codex-bridge.sh").read_text(encoding="utf-8")
        self.assertNotIn("PY_RECEIPT", bridge)
        self.assertIn('python3 -B "$POOL_BRIDGE" render-receipt', bridge)
        self.assertIn('printf \'%s\\n\\n\' "# Target Plan Document for Review"\n        cat "$PROMPT_FILE"', bridge)
        self.assertLessEqual(len((RUNTIME / "bbx_pool_bridge.py").read_text().splitlines()), 300)

    def test_render_receipt_preserves_bytes_and_optional_output(self):
        raw_path = self.write_json(self.root / "raw.json", {
            "state": "completed", "head_sha": "a" * 40,
            "commits": [{"summary": "One step"}],
            "verification": {"command": "test", "exit_code": 0},
            "risks": ["Hint"],
        })
        receipt_path = self.root / "task" / "receipt.json"
        receipt_path.parent.mkdir()
        sid_file = self.root / "session"
        sid = str(uuid.uuid4())
        sid_file.write_text(sid + "\n", encoding="utf-8")
        out = self.root / "output.json"
        dispatch_path = self.write_json(self.root / "dispatch.json", {})
        for output in ("", str(out)):
            with self.subTest(output=output):
                result = self.run_command(
                    sys.executable, "-B", RUNTIME / "bbx_pool_bridge.py", "render-receipt",
                    "--wt-meta", "{}", "--dispatch", dispatch_path, "--raw-receipt", raw_path,
                    "--receipt-out", receipt_path, "--out-file", output, "--sid-file", sid_file,
                )
                self.assertEqual(json.loads(self.assert_success(result)), {
                    "status": "completed", "head_sha": "a" * 40, "session_id": sid,
                    "git_stat": "0 files changed", "evidence": "", "assumptions": ["Hint"],
                    "board": (
                        "🎯 发信冻结: [无]\n"
                        "📦 Git 真值: 0 files changed | resolved_tier=unknown spawn_ms=- "
                        "tok_per_sec=- compaction_count=- suppressed_output_bytes=-\n"
                        "⚠️ 中文暗礁: Hint"
                    ),
                })
                self.assertEqual(receipt_path.read_bytes(), raw_path.read_bytes())
                self.assertEqual(out.exists(), bool(output))
                if output:
                    self.assertEqual(out.read_bytes(), raw_path.read_bytes())


if __name__ == "__main__":
    unittest.main()
