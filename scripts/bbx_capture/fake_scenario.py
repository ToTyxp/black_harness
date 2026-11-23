"""Load and execute explicit offline rehearsal turns.

BBX_FAKE_SCENARIO accepts JSON or a JSON file with {"events": [...]}, or
{"turns": [{"events": [...]}, ...], "counter_file": "..."} to advance across
CLI processes. Without a counter file, turns advance within one CLI process.
The last turn repeats on exhaustion. Each turn can specify a string or JSON
"final". Structured worker turns can override "state", "summary", and
"assumptions" in the V9 receipt.

Events use "type": "commit" (files, summary, optional role), "approval"
(kind: command, fileChange, or permissions; command or params), "disconnect",
"network_error" (optional retries), "compact" (optional count and wait_interrupt), or
"review_write" (path, content; requires the read-only profile).
"""

from collections import deque
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess

if __package__:
    from .runtime_contract import git_fence, ledger
else:
    from runtime_contract import git_fence, ledger

APPROVAL_METHODS = {
    "command": "item/commandExecution/requestApproval",
    "fileChange": "item/fileChange/requestApproval",
    "permissions": "item/permissions/requestApproval",
}
ROLES = {"refactor-split": "refactor", "worker": "feat", "review-fix": "fix"}


_TASK_FIELDS = {"run_id", "slice_id", "round_id", "base_sha", "expected_head_sha", "spec_version"}
_SPEC_FIELDS = {"intent", "scope", "verify_cmd", "context_refs", "objective",
                "disambiguation", "tradeoff_bias", "acceptance"}


def embedded_task(prompt):
    decoder = json.JSONDecoder()
    for start in re.finditer(r"\{", prompt):
        try:
            value, _ = decoder.raw_decode(prompt, start.start())
        except ValueError:
            continue
        if isinstance(value, dict) and _TASK_FIELDS <= value.keys():
            spec, _ = ledger.validate_slice_spec(
                {key: value[key] for key in _SPEC_FIELDS & value.keys()}, require_runnable=True,
            )
            return {**value, **spec}
    return None


class Scenario:
    def __init__(self, settings, base):
        self.turns = settings.get("turns", [settings])
        if not self.turns:
            raise ValueError("A fake scenario must contain at least one turn")
        self.cursor = 0
        counter = settings.get("counter_file")
        self.counter = base / counter if counter else None

    @classmethod
    def load(cls):
        setting = os.environ.get("BBX_FAKE_SCENARIO")
        if not setting:
            return None
        if setting.lstrip().startswith("{"):
            return cls(json.loads(setting), Path.cwd())
        path = Path(setting).resolve()
        return cls(json.loads(path.read_text(encoding="utf-8")), path.parent)

    def next_turn(self, prompt, cwd, readonly):
        if self.counter:
            fd = os.open(self.counter, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "r+") as stream:
                fcntl.flock(stream, fcntl.LOCK_EX)
                index = int(stream.read().strip() or "0")
                stream.seek(0)
                stream.write(f"{index + 1}\n")
                stream.truncate()
        else:
            index = self.cursor
            self.cursor += 1
        return ScenarioTurn(self.turns[min(index, len(self.turns) - 1)], prompt, cwd, readonly)


def fixture_path(cwd, name):
    path = Path(name)
    if path.is_absolute() or not path.parts or any(
        part == ".." or part.casefold() in git_fence.HARD_PROTECTED_EXACT for part in path.parts
    ) or "\\" in name or name.startswith("~"):
        raise ValueError(f"Invalid rehearsal fixture path: {name!r}")
    target = cwd / path
    for parent in (target, *target.parents):
        if parent == cwd:
            break
        if parent.is_symlink():
            raise ValueError(f"Rehearsal path traverses a symlink: {name}")
    if target.exists():
        current = target.stat()
        if not stat.S_ISREG(current.st_mode) or current.st_nlink != 1:
            raise ValueError(f"Rehearsal path must be an ordinary file: {name}")
    return target


def write_fixture(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


class StepRepository:
    def __init__(self, cwd):
        scratch = cwd / ".task-tmp"
        repo = scratch / "step-repo.git"
        if scratch.is_symlink() or repo.is_symlink():
            raise ValueError("Step repository must be local to the rehearsal checkout")
        helper = scratch / "bbx-step-git"
        if helper.is_symlink() or not helper.is_file() or not os.access(helper, os.X_OK):
            raise ValueError("No V9 step wrapper in rehearsal checkout")
        self.command = [str(helper)]
        self.cwd = cwd

    def git(self, *args):
        return subprocess.check_output([*self.command, *args], cwd=self.cwd, text=True).strip()

    def commit(self, task, event):
        paths = {}
        scope = task["scope"]
        for name, content in event["files"].items():
            normalized = git_fence.normalize_rel_repo_path(name)
            allowed, reason = git_fence.check_path_scope(
                normalized, scope["allowed"], scope["protected"],
                allow_root_files=scope.get("allow_root_files", False),
            )
            if not allowed:
                raise ValueError(f"Rehearsal change outside scope: {reason}")
            paths[fixture_path(self.cwd, normalized)] = content
        if not paths or not all(isinstance(content, str) for content in paths.values()):
            raise ValueError("Commit events need at least one text file")
        role = event.get("role", "worker")
        summary = event.get("summary", "Apply rehearsal change")
        module = task["slice_id"]
        message = (
            f"{ROLES[role]}({module}): {summary}\n\n"
            "Intent: Apply the configured offline rehearsal change.\n"
            "Approach: Write the scoped fixture files and commit them.\n"
            "Verify: Offline fixture, acceptance checks are simulated.\n"
        )
        if role == "review-fix":
            message += f"Review-Delta: {event.get('review_delta', 'Apply the configured review fix.')}\n"
        message += f"\nBBX-Mode: agile\nBBX-Module: {module}\nBBX-Role: {role}"
        for path, content in paths.items():
            write_fixture(path, content)
        names = [str(path.relative_to(self.cwd)) for path in paths]
        self.git("add", "--", *names)
        self.git("commit", "-m", message, "--", *names)


class ScenarioTurn:
    def __init__(self, settings, prompt, cwd, readonly):
        self.settings = settings
        self.events = deque(settings.get("events", []))
        self.prompt = prompt
        self.cwd = Path(cwd).resolve()
        self.readonly = readonly
        self.task = embedded_task(prompt) if not readonly else None
        self.responses = []

    def change_files(self, event):
        if event["type"] == "commit":
            if self.readonly or self.task is None:
                raise ValueError("Step commits require a writable V9 task")
            StepRepository(self.cwd).commit(self.task, event)
        elif not self.readonly:
            raise ValueError("A review_write event requires the read-only profile")
        else:
            path = fixture_path(self.cwd, event.get("path", "review-write.txt"))
            write_fixture(path, event.get("content", "Rehearsal write from the read-only CLI\n"))

    def final(self):
        if self.task is not None:
            return json.dumps(self.receipt(), ensure_ascii=False)
        if "final" in self.settings:
            result = self.settings["final"]
        elif self.responses:
            result = self.responses
        elif self.readonly:
            result = {"status": "passed", "findings": []}
        else:
            result = "final " + self.prompt
        return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)

    def receipt(self):
        return {
            "state": self.settings.get("state", "completed"),
            "summary": self.settings.get("summary", "Offline rehearsal completed"),
            "assumptions": self.settings.get("assumptions", []),
        }
