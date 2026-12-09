"""Shared real-Git fixtures for the worktree OCC contract tests."""

from contextlib import contextmanager
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from boxes.worktree_occ import _git, _verify
from boxes.worktree_occ.hooks.rules import body_lines
from contracts.runner_contract import TurnResult


def command(repo, *args, check=True):
    return subprocess.run(["git", "-C", str(repo), *args], env=_git.git_env(),
                          capture_output=True, text=True, check=check)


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
        command(cls.template, "add", ".")
        command(cls.template, "commit", "-m", "Base")
        cls.base = command(cls.template, "rev-parse", "HEAD").stdout.strip()

    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="bbx-occ-exam-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.repo = self.root / "main"
        # Copy the object store and writable Git metadata along with the checkout.
        shutil.copytree(self.template, self.repo)

    def init(self, engine, *sids, run_id="batch", command_line="test -f base.txt"):
        return engine.batch_init(
            self.repo, branch="feat/delivery", goal="Exam", run_id=run_id,
            slices=[{"slice_id": sid, "spec": {"intent": "Write a file", "verify_cmd": command_line,
                     "scope": {"allowed": ["src/**"], "protected": ["src/protected.txt"]},
                     "context_refs": ["base.txt"]}} for sid in sids],
        )["run"]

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

    def verify_output(self, checkout, writable, frozen, log):
        self.assertTrue((checkout / "base.txt").is_file())
        self.assertFalse((checkout / ".git").exists())
        self.assertTrue(writable.is_dir())
        self.assertEqual(frozen, "test -f base.txt")
        log.write(b"verified candidate\n")
        return 0

    @contextmanager
    def verifier(self, **kwargs):
        with patch.object(_verify, "_execute", **kwargs) as execute:
            yield execute
