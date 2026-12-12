"""Run a single branch-bound AGY relay through the public CLI."""

from collections import Counter
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryFile
from time import monotonic
from uuid import UUID

from contracts.lead_contract import LeadPort, LeadReply, RELAY_AGENT, RELAY_RESUME, SQUAD_AGENT
from contracts.worktree_contract import BranchInstanceSnapshot
from vocab import BbxError


def _field(value: str) -> str:
    if any(c in value for c in "\r\n\x00"):
        raise BbxError("lead", "INVALID_LOCK_FIELD", "Line breaks are not valid in a branch lock.")
    for quote in ('"', "'"):
        if quote not in value:
            return quote + value + quote
    raise BbxError("lead", "INVALID_LOCK_FIELD", "Cannot quote this branch lock field.")


def _lock(repo: Path, snapshot: BranchInstanceSnapshot) -> str:
    branch = snapshot.target_ref.removeprefix("refs/heads/")
    protect = snapshot.contract.protect
    if any("," in item for item in protect):
        raise BbxError("lead", "INVALID_LOCK_FIELD", "A comma in a protection pattern is ambiguous.")
    extra = " protect=" + _field(",".join(protect)) if protect else ""
    return f"[SUBAGENT_LOCK role=squad_lead branch={branch} repo={_field(str(repo))}{extra}]"


def _report(response: str) -> str:
    # AGY joins progress text and the final JSON into one response on multi-step turns.
    body = response.strip().removesuffix("```").rstrip()
    for i, char in enumerate(body):
        if char == "{" and (not i or body[i - 1] == "\n"):
            try:
                data = json.loads(body[i:])
            except ValueError:
                continue
            if isinstance(data, dict):
                return json.dumps(data, ensure_ascii=False)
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


def _run(repo, request, conversation, bind):
    argv = ["agy", "--agent", RELAY_AGENT, "--output-format", "stream-json"]
    if conversation:
        argv.extend(["--conversation", conversation])
    argv.extend(["-p", json.dumps(request, ensure_ascii=False, separators=(",", ":"))])
    usage = Counter()
    result = recipient = session = None
    started = monotonic()
    with TemporaryFile() as errors, subprocess.Popen(
        argv, cwd=repo, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors, text=True,
    ) as proc:
        try:
            for line in proc.stdout:
                event = json.loads(line)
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
        except BaseException:
            proc.kill()
            raise
        if proc.wait() or not result or result.get("status") != "SUCCESS":
            errors.seek(0)
            raise BbxError("lead", "AGY_FAILED", errors.read(512).decode(errors="replace").strip()
                           or "AGY did not return a successful result.")
    if not recipient or result["conversation_id"] != session:
        raise BbxError("lead", "LEAD_NOT_CONTACTED", str(result.get("response", ""))[:512])
    return LeadReply(session, recipient, _report(result["response"]), tuple(usage.items()),
                     round(1000 * (monotonic() - started)))


class AgyRelay(LeadPort):
    def __init__(self, config_dir: Path):
        self.directory = config_dir / "leads"

    def dispatch(self, repo, snapshot, tier, *, conversation, action):
        if snapshot.coordinator != "codex" or not snapshot.contract.gate.strip():
            raise BbxError("lead", "CODEX_BRANCH_REQUIRED", snapshot.target_ref)
        request = {"bbx_relay": action or "start", "tier": tier, "lock": _lock(repo, snapshot)}
        key = sha256(f"{repo}\0{snapshot.instance_id}".encode()).hexdigest()
        binding = {}
        try:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(self.directory / key, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "r+") as state:
                try:
                    fcntl.flock(state, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise BbxError("lead", "LEAD_BUSY", snapshot.target_ref) from exc
                previous = state.read()
                if previous:
                    binding = json.loads(previous)
                if conversation:
                    if (binding.get("conversation") != conversation or binding["tier"] != tier
                            or binding["contract_version"] != snapshot.contract_version):
                        raise BbxError("lead", "RELAY_SESSION_MISMATCH", snapshot.target_ref)
                    request.update(recipient=binding["recipient"], message=RELAY_RESUME[action])
                elif binding.get("contract_version") == snapshot.contract_version:
                    raise BbxError("lead", "LEAD_ALREADY_BOUND", "Resume the existing squad.")

                def bind(session, recipient):
                    binding.update(conversation=session, recipient=recipient, tier=tier,
                                   contract_version=snapshot.contract_version)
                    state.seek(0)
                    json.dump(binding, state)
                    state.truncate()
                    state.flush()

                return _run(repo, request, conversation, bind)
        except BbxError as exc:
            exc.details.update(binding)
            raise
        except FileNotFoundError as exc:
            raise BbxError("lead", "AGY_UNAVAILABLE", str(exc), details=binding) from exc
        except (AttributeError, KeyError, OSError, TypeError, ValueError) as exc:
            raise BbxError("lead", "AGY_PROTOCOL_ERROR", str(exc), details=binding) from exc
