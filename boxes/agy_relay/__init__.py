"""Run a single branch-bound AGY relay through the public CLI."""

from collections import Counter
from collections.abc import Sequence
from contextlib import ExitStack
import os
from pathlib import Path
import re
import selectors
import signal
import stat
import subprocess
from tempfile import TemporaryFile
from time import monotonic, sleep, time
from uuid import UUID

from contracts.policies.model_policy import LEAD_WALL_TIMEOUT_SEC
from contracts.ports.lead_contract import LeadPort, LeadReply, RELAY_AGENT, RELAY_RESUME, SQUAD_AGENT
from contracts.primitives.atomic_io import file_lock, try_lock_existing, write_json_atomic
from contracts.primitives.json_strict import dumps_strict, loads_strict
from contracts.primitives.runtime_env import (
    clean_git_env, lead_binding_keys, lead_binding_paths, resolve_canonical_path, resolve_primary_worktree,
)
from contracts.primitives.text_budget import clip_utf8, clip_utf8_edges
from contracts.ports.worktree_contract import BranchInstanceSnapshot
from vocab import BbxError, short_branch_name
from vocab.protocol import COLD_ARCHIVE_RETENTION_SEC


def _field(value: str) -> str:
    if any(c in value for c in "\r\n\x00"):
        raise BbxError("lead", "INVALID_LOCK_FIELD", "Line breaks are not valid in a branch lock.")
    for quote in ('"', "'"):
        if quote not in value:
            return quote + value + quote
    raise BbxError("lead", "INVALID_LOCK_FIELD", "Cannot quote this branch lock field.")


def _lock(repo: Path, snapshot: BranchInstanceSnapshot) -> str:
    branch = short_branch_name(snapshot.target_ref)
    protect = snapshot.contract.protect
    if any("," in item for item in protect):
        raise BbxError("lead", "INVALID_LOCK_FIELD", "A comma in a protection pattern is ambiguous.")
    extra = " protect=" + _field(",".join(protect)) if protect else ""
    return f"[SUBAGENT_LOCK role=squad_lead branch={branch} repo={_field(str(repo))}{extra}]"


def _report(response: str) -> str:
    # AGY joins progress text and the final JSON into one response on multi-step turns.
    body = response.strip().removesuffix("```").rstrip()
    for start in re.finditer(r"^[ \t]*\{", body, re.MULTILINE):
        try:
            data = loads_strict(body[start.start():])
        except ValueError:
            continue
        if isinstance(data, dict):
            return dumps_strict(data, ensure_ascii=False)
    raise BbxError("lead", "INVALID_LEAD_REPORT", "Missing final squad JSON.")


def _contact(step, request):
    if "recipient" in request:
        args = step.get("tool_info", {}).get("parameters", {})
        if (step.get("tool_name") == "send_message" and args.get("Recipient") == request["recipient"]
                and args.get("Message") == request["message"]):
            return request["recipient"]
    elif step.get("tool_name") == "invoke_subagent":
        leads = step.get("subagent_info", {}).get("subagents", [])
        if (len(leads) == 1 and leads[0]["type_name"] == SQUAD_AGENT
                and leads[0]["initial_prompt"] == request["lock"]):
            return str(UUID(leads[0]["conversation_id"]))
    raise BbxError("lead", "INVALID_LEAD_CONTACT", "AGY did not contact the requested squad.")


_EXIT_TIMEOUT = 5.0
_DIAGNOSTIC_BYTES = 512


def _remaining(deadline):
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise subprocess.TimeoutExpired("agy", LEAD_WALL_TIMEOUT_SEC)
    return remaining


def _lines(stdout, deadline):
    # Readiness may mean only part of a line or UTF-8 character is available.
    pending = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(stdout, selectors.EVENT_READ)
        while selector.select(_remaining(deadline)):
            chunk = stdout.read1(65536)
            if not chunk:
                if pending:
                    yield pending.decode("utf-8")
                return
            *lines, tail = chunk.split(b"\n")
            for line in lines:
                _remaining(deadline)
                pending.extend(line)
                yield pending.decode("utf-8")
                pending.clear()
            pending.extend(tail)
    raise subprocess.TimeoutExpired("agy", LEAD_WALL_TIMEOUT_SEC)


def _signal_group(proc, sig):
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        return False
    return True


def _cancel(proc):
    if _signal_group(proc, signal.SIGTERM):
        deadline = monotonic() + _EXIT_TIMEOUT
        try:
            proc.wait(timeout=_EXIT_TIMEOUT)
        except subprocess.TimeoutExpired:
            _signal_group(proc, signal.SIGKILL)
        else:
            # Descendants can outlive the group leader.
            if _signal_group(proc, 0):
                sleep(max(0, deadline - monotonic()))
                _signal_group(proc, signal.SIGKILL)
            return
    proc.wait(timeout=_EXIT_TIMEOUT)


def _stderr_preview(errors) -> str:
    errors.seek(0)
    first = errors.read(_DIAGNOSTIC_BYTES)
    last = first
    size, lines = len(first), first.count(b"\n")
    while chunk := errors.read(65536):
        size += len(chunk)
        lines += chunk.count(b"\n")
        last = (last + chunk)[-_DIAGNOSTIC_BYTES:]
    return clip_utf8_edges(first, last, size, lines, _DIAGNOSTIC_BYTES).strip()


def _run(repo, request, conversation, bind):
    argv = ["agy", "--agent", RELAY_AGENT, "--output-format", "stream-json"]
    if conversation:
        argv.extend(["--conversation", conversation])
    argv.extend(["-p", dumps_strict(request, ensure_ascii=False, separators=(",", ":"))])
    usage = Counter()
    result = recipient = session = None
    started = monotonic()
    deadline = started + LEAD_WALL_TIMEOUT_SEC
    env = clean_git_env()
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    with TemporaryFile() as errors:
        # Popen.__exit__ waits without a timeout, so close stdout explicitly.
        proc = subprocess.Popen(
            argv, cwd=repo, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=errors, start_new_session=True,
        )
        try:
            for line in _lines(proc.stdout, deadline):
                event = loads_strict(line)
                if event["event"] == "init":
                    session = str(UUID(event["conversation_id"]))
                    if event["init"]["agent"] != RELAY_AGENT or conversation and conversation != session:
                        raise BbxError("lead", "RELAY_SESSION_MISMATCH")
                elif event["event"] == "step_update":
                    step = event["step_update"]
                    if step.get("state") != "DONE" or step.get("conversation_id") != session:
                        continue
                    if "usage" in step:
                        usage.update({k: v for k, v in step["usage"].items() if type(v) is int})
                    if step.get("tool_name"):
                        if recipient or not session:
                            raise BbxError("lead", "UNEXPECTED_RELAY_TOOL", step["tool_name"])
                        recipient = _contact(step, request)
                        bind(session, recipient)
                elif event["event"] == "result":
                    result = event["result"]
            status = proc.wait(timeout=min(_EXIT_TIMEOUT, _remaining(deadline)))
            if status or not result or result.get("status") != "SUCCESS":
                raise BbxError("lead", "AGY_FAILED", _stderr_preview(errors)
                               or "AGY did not return a successful result.")
            if not recipient or result["conversation_id"] != session:
                detail = clip_utf8(str(result.get("response", "")), _DIAGNOSTIC_BYTES)
                raise BbxError("lead", "LEAD_NOT_CONTACTED", detail)
            return LeadReply(session, recipient, _report(result["response"]), tuple(usage.items()),
                             round(1000 * (monotonic() - started)))
        except BaseException:
            _cancel(proc)
            raise
        finally:
            proc.stdout.close()


def _read_binding(path: Path) -> dict:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, "rb") as state:
        binding = loads_strict(state.read())
    if not isinstance(binding, dict):
        raise ValueError("Expected a relay binding object.")
    return binding


def _cold_files(cutoff: float, *items: Path) -> tuple[Path, ...]:
    files = []
    for item in items:
        try:
            info = item.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_mtime > cutoff:
            return ()
        files.append(item)
    return tuple(files)


def _history(binding, key, primaries):
    primary = binding.get("primary_key")
    keys = binding.get("binding_keys")
    if (isinstance(primary, str) and primary in primaries and isinstance(keys, list)
            and key in keys and primary in keys
            and all(isinstance(k, str) and re.fullmatch(r"[0-9a-f]{64}", k) for k in keys)):
        return keys
    return ()


def _owned_mirror(path, primaries):
    try:
        return bool(_history(_read_binding(path), path.name, primaries))
    except (OSError, ValueError, RecursionError):
        return False


def _collect_binding(path: Path, cutoff: float, apply: bool, proof: set[str] | None) -> bool:
    lock = path.with_suffix(".lock")
    files = _cold_files(cutoff, path, lock)
    if not files or proof is not None and not _owned_mirror(path, proof):
        return False

    def unchanged(items):
        return files == _cold_files(cutoff, *items) and (proof is None or _owned_mirror(path, proof))

    if not apply:
        with try_lock_existing(lock) as state:
            return state != "busy" and unchanged((path, lock))

    # A missing sidecar needs an exclusive birth so its own fresh mtime is
    # distinguishable from a concurrent dispatch's lock.
    if lock not in files:
        try:
            lock.touch(mode=0o600, exist_ok=False)
        except FileExistsError:
            return False
        created = lock.lstat()
    else:
        created = None
    with try_lock_existing(lock) as state:
        if state != "acquired":
            return False
        if created is not None and not os.path.samestat(created, lock.lstat()):
            return False
        check = (path,) if created is not None else (path, lock)
        if not unchanged(check):
            return False
        if path in files:
            path.unlink()
        lock.unlink()
        return True


class AgyRelay(LeadPort):
    def __init__(self, config_dir: Path):
        self.directory = config_dir / "leads"

    def gc(self, *, apply: bool = False, sealed_keys: Sequence[str] = (),
           primary_keys: Sequence[str] = ()) -> dict:
        collected = []
        if not self.directory.is_symlink() and self.directory.is_dir():
            cutoff = time() - COLD_ARCHIVE_RETENTION_SEC
            known, primaries = set(sealed_keys), set(primary_keys)
            if not primaries <= known:
                raise ValueError("Unsealed primary binding key")
            if any(not re.fullmatch(r"[0-9a-f]{64}", key) for key in known):
                raise ValueError("Invalid sealed binding key")
            candidates = set()
            for path in self.directory.iterdir() if known else ():
                key = path.name.removesuffix(".lock")
                if key in known or primaries and re.fullmatch(r"[0-9a-f]{64}", path.name):
                    candidates.add(key)
            for key in sorted(candidates):
                proof = None if key in known else primaries
                if _collect_binding(self.directory / key, cutoff, apply, proof):
                    collected.append(key)
        return {"applied": apply, "bindings": collected}

    def dispatch(self, repo, snapshot, tier, *, conversation, action, on_bound=None):
        if snapshot.coordinator != "codex" or not snapshot.contract.gate.strip():
            raise BbxError("lead", "CODEX_BRANCH_REQUIRED", snapshot.target_ref)
        operand = repo
        repo = resolve_canonical_path(operand)
        request = {"bbx_relay": action or "start", "tier": tier, "lock": _lock(repo, snapshot)}
        binding = {}
        try:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            primary = resolve_primary_worktree(repo)
            paths_to_bind = (*lead_binding_paths(repo, primary), operand, operand.resolve())
            keys = lead_binding_keys(paths_to_bind, snapshot.instance_id)
            primary_key, = lead_binding_keys((primary,), snapshot.instance_id)
            history = set(keys)
            paths = tuple(self.directory / key for key in keys)
            with ExitStack() as stack:
                try:
                    for path in paths:
                        stack.enter_context(file_lock(path.with_suffix(".lock"), blocking=False))
                except BlockingIOError as exc:
                    raise BbxError("lead", "LEAD_BUSY", snapshot.target_ref) from exc
                for path in paths:
                    candidate = _read_binding(path)
                    history.update(_history(candidate, path.name, {primary_key}))
                    if candidate.get("contract_version") != snapshot.contract_version:
                        continue
                    session = {field: candidate[field] for field in
                               ("conversation", "recipient", "tier", "contract_version")}
                    if binding and binding != session:
                        raise BbxError("lead", "RELAY_SESSION_MISMATCH", "Conflicting relay bindings.")
                    binding = session
                if conversation:
                    if binding.get("conversation") != conversation or binding["tier"] != tier:
                        raise BbxError("lead", "RELAY_SESSION_MISMATCH", snapshot.target_ref)
                    request.update(recipient=binding["recipient"], message=RELAY_RESUME[action])
                elif binding:
                    raise BbxError("lead", "LEAD_ALREADY_BOUND", "Resume the existing squad.")

                def bind(session, recipient):
                    binding.update(conversation=session, recipient=recipient, tier=tier,
                                   contract_version=snapshot.contract_version)
                    record = dict(binding, primary_key=primary_key, binding_keys=sorted(history))
                    for path in paths:
                        write_json_atomic(path, record)
                    if on_bound is not None:
                        on_bound()

                return _run(repo, request, conversation, bind)
        except BbxError as exc:
            exc.details.update(binding)
            raise
        except subprocess.TimeoutExpired as exc:
            raise BbxError("lead", "AGY_FAILED", "AGY did not exit in time.", details=binding) from exc
        except FileNotFoundError as exc:
            raise BbxError("lead", "AGY_UNAVAILABLE", str(exc), details=binding) from exc
        except (AttributeError, KeyError, OSError, TypeError, ValueError) as exc:
            raise BbxError("lead", "AGY_PROTOCOL_ERROR", str(exc), details=binding) from exc
