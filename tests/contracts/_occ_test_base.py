"""Shared real-Git fixtures for the worktree OCC contract tests."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from boxes.worktree_occ import _git, _verify
from boxes.worktree_occ.hooks.rules import body_lines
from contracts.runner_contract import TurnResult
from contracts.worktree_contract import BranchContract


DEFAULT_VERIFY_CMD = "test -f base.txt"
_real_execute = _verify._execute


def command(repo, *args, check=True):
    return subprocess.run(["git", "-C", str(repo), *args], env=_git.git_env(),
                          capture_output=True, text=True, check=check)


def commit_paths(repo, title, *paths):
    command(repo, "add", "--", *paths)
    command(repo, "commit", "-m", title)


def parsed_prompt(request):
    return json.loads(request.prompt)


def message(sid):
    return f"feat({sid}): Add sample\n\nIntent: Exercise Git\nApproach: Write a file\nVerify: Use contract exams"


def complete():
    return TurnResult(True, 0, worker_state="completed", summary="Committed")


class OccTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        scratch = tempfile.TemporaryDirectory(prefix="bbx-occ-template-")
        cls.addClassCleanup(scratch.cleanup)
        cls.template = Path(scratch.name).resolve() / "main"
        cls.template.mkdir()
        command(cls.template, "init", "-q", "--initial-branch=main", "--template=")
        (cls.template / "base.txt").write_text("base\n", encoding="utf-8")
        (cls.template / "src").mkdir()
        (cls.template / "src" / "protected.txt").write_text("contract\n", encoding="utf-8")
        # Imports into short-lived test repositories do not need automatic maintenance.
        with (cls.template / ".git/config").open("a", encoding="utf-8") as config:
            config.write("[user]\n\tname = OCC Exam\n\temail = exam@localhost\n"
                         "[maintenance]\n\tauto = false\n[gc]\n\tauto = 0\n")
        commit_paths(cls.template, "Base", ".")
        cls.base = command(cls.template, "rev-parse", "HEAD").stdout.strip()

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="bbx-occ-exam-"))).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home)))
        self.enterContext(patch.object(_verify, "_execute", new=self._execute_fixture))
        self.repo = self.root / "main"
        # Copy the object store and writable Git metadata along with the checkout.
        shutil.copytree(self.template, self.repo)

    def init(self, engine, *sids, run_id="batch", command_line=DEFAULT_VERIFY_CMD):
        return engine.batch_init(
            self.repo, branch="feat/delivery", goal="Exam", run_id=run_id,
            slices=[{"slice_id": sid, "spec": {"intent": "Write a file", "verify_cmd": command_line,
                     "scope": {"allowed": ["src/**"], "protected": ["src/protected.txt"]},
                     "context_refs": ["base.txt"]}} for sid in sids],
        )["run"]

    @property
    def repo_state(self):
        return _git.repository(self.repo)[1]

    def approve_delivery(self, engine, branch="delivery"):
        snapshot = engine.active_branch(self.repo, branch)
        if not snapshot.contract.gate:
            engine.branch_configure(self.repo, branch, BranchContract(
                goal="Deliver", gate=DEFAULT_VERIFY_CMD, agy_session_dir=str(self.root),
            ))
        with engine.open_branch_review(self.repo, branch) as review:
            return engine.commit_branch_review(self.repo, review, {"verdict": "PASS", "intent_aligned": True},
                                               frozen_objective_reviewed=True, agy_session_dir=str(self.root))

    def run_and_stage(self, engine, sid, *, run_id="batch"):
        result = engine.run_slice(self.repo, run_id, sid, auto_stage=True)
        self.assertTrue(result["staged"], result)
        return result

    def interrupt_after_advance(self):
        advance = _git.advance

        def interrupt(*args, **kwargs):
            advance(*args, **kwargs)
            raise KeyboardInterrupt

        return patch.object(_git, "advance", side_effect=interrupt)

    def interrupt_after_checkout(self, child):
        git = _git.git

        def interrupt(repo, *args, **kwargs):
            result = git(repo, *args, **kwargs)
            if repo == child and args[:3] == ("read-tree", "-m", "-u"):
                raise KeyboardInterrupt
            return result

        return patch.object(_git, "git", side_effect=interrupt)

    def unexpected_worker(self, _request):
        self.fail("Unexpected worker dispatch")

    def commit_worker(self, request):
        self.commit(request)
        return complete()

    def commit(self, request, *, destination=None, use_step_git=False):
        prompt = parsed_prompt(request)
        sid = prompt["slice_id"]
        self._commit_content(request.cwd, prompt, destination or f"src/{sid}.txt", f"{sid}\n".encode(),
                             use_step_git=use_step_git)

    def commit_content(self, request, path, content, *, use_step_git=False):
        self._commit_content(request.cwd, parsed_prompt(request), path, content, use_step_git=use_step_git)

    def _commit_content(self, cwd, prompt, path, content, *, use_step_git):
        sid = prompt["slice_id"]
        wt = Path(cwd)
        (wt / path).write_bytes(content)
        if use_step_git:
            step = wt / ".task-tmp" / "bbx-step-git"
            subprocess.run([step, "add", "--", path], env=_git.git_env(), check=True, capture_output=True)
            subprocess.run([step, "commit", "-m", message(sid)], env=_git.git_env(), check=True, capture_output=True)
        else:
            # Seed the same stamped commit for tests that exercise host-side OCC.
            identity = (prompt["run_id"], sid, prompt["round_id"])
            stamped = "\n".join(body_lines(message(sid), identity, stamp=True))
            command(wt, "add", "--", path)
            _git.git(wt, "commit", "-m", stamped)

    def _execute_fixture(self, checkout, writable, frozen, log):
        if frozen == DEFAULT_VERIFY_CMD:
            return 0 if (checkout / "base.txt").is_file() else 1
        return _real_execute(checkout, writable, frozen, log)

    def verify_output(self, checkout, writable, frozen, log):
        self.assertTrue((checkout / "base.txt").is_file())
        self.assertFalse((checkout / ".git").exists())
        self.assertTrue(writable.is_dir())
        self.assertEqual(frozen, DEFAULT_VERIFY_CMD)
        log.write(b"verified candidate\n")
        return 0

    def verifier(self, **kwargs):
        return patch.object(_verify, "_execute", **kwargs)
