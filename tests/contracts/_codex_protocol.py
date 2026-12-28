"""Check the runner's wire traffic against both local Codex schema exports."""

import asyncio
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, patch

from boxes.codex_runner.app_server import AppServer
from boxes.codex_runner.turn import Turn
from boxes.codex_runner.wire import APPROVAL_METHODS, approval_payload, decode, encode
from contracts.ports.guard_contract import (
    RPC_COMMAND_APPROVAL, RPC_FILE_CHANGE_APPROVAL, RPC_PERMISSIONS_APPROVAL, RpcApprovalDecision, TurnSandboxRequest,
)
from contracts.ports.runner_contract import WORKER_RECEIPT_SCHEMA
from tests._support.fake_codex_server import AssemblyFakeCodex
from tests.contracts._codex_runner_test_base import sandbox_policy


JSON_TYPES = {
    str: "string", int: "integer", float: "number", bool: "boolean",
    list: "array", dict: "object", type(None): "null",
}


def validate(value, schema, definitions, path):
    """Check the draft-07 subset used by the sampled Codex messages."""
    if "$ref" in schema:
        name = schema["$ref"].removeprefix("#/definitions/")
        return validate(value, definitions[name], definitions, path)
    for part in schema.get("allOf", []):
        validate(value, part, definitions, path)
    for keyword in ("oneOf", "anyOf"):
        if keyword not in schema:
            continue
        matches = 0
        errors = []
        for part in schema[keyword]:
            try:
                validate(value, part, definitions, path)
            except AssertionError as exc:
                errors.append(str(exc))
            else:
                matches += 1
        if not matches or (keyword == "oneOf" and matches != 1):
            raise AssertionError(f"{path}: {keyword} matched {matches} branches: {errors}")
    types = schema.get("type", [])
    if isinstance(types, str):
        types = [types]
    kind = JSON_TYPES[type(value)]
    if types and kind not in types and not (kind == "integer" and "number" in types):
        raise AssertionError(f"{path}: expected {types}, got {kind}")
    if "enum" in schema and value not in schema["enum"]:
        raise AssertionError(f"{path}: unexpected {value!r}")
    if isinstance(value, dict):
        if missing := set(schema.get("required", [])) - value.keys():
            raise AssertionError(f"{path}: missing {sorted(missing)}")
        fields = schema.get("properties", {})
        extra = schema.get("additionalProperties", True)
        for key, child in value.items():
            rule = fields.get(key, extra)
            if rule is False:
                raise AssertionError(f"{path}: unknown field {key}")
            if rule is not True:
                validate(child, rule, definitions, f"{path}.{key}")
    if isinstance(value, list) and "items" in schema:
        for index, child in enumerate(value):
            validate(child, schema["items"], definitions, f"{path}[{index}]")


APPROVAL_RESPONSES = {
    RPC_COMMAND_APPROVAL: "CommandExecutionRequestApprovalResponse",
    RPC_FILE_CHANGE_APPROVAL: "FileChangeRequestApprovalResponse",
    RPC_PERMISSIONS_APPROVAL: "PermissionsRequestApprovalResponse",
}


RESPONSES = {
    "initialize": "v1/InitializeResponse",
    "thread/start": "v2/ThreadStartResponse",
    "thread/resume": "v2/ThreadResumeResponse",
    "turn/start": "v2/TurnStartResponse",
    "thread/turns/list": "v2/ThreadTurnsListResponse",
    "thread/backgroundTerminals/clean": "v2/ThreadBackgroundTerminalsCleanResponse",
    "thread/unsubscribe": "v2/ThreadUnsubscribeResponse",
}


async def exchange(case: unittest.TestCase, home):
    loop = asyncio.get_running_loop()
    stdout = asyncio.StreamReader()
    frames = []
    pending = {}
    approvals = {}

    def emit(message):
        if "id" in message and "method" in message:
            approvals[message["id"]] = message["method"]
            frames.append(("ServerRequest", message))
        elif "id" in message:
            frames.append((RESPONSES[pending.pop(message["id"])], message["result"]))
        else:
            frames.append(("ServerNotification", message))
        loop.call_soon_threadsafe(stdout.feed_data, encode(message))

    peer = AssemblyFakeCodex(emit)

    def write(line):
        message = decode(line)
        if "id" in message and "method" not in message:
            method = approvals.pop(message["id"])
            frames.append((APPROVAL_RESPONSES[method], message["result"]))
            return
        if "id" in message:
            pending[message["id"]] = message["method"]
            frames.append(("ClientRequest", message))
        else:
            frames.append(("ClientNotification", message))
        if message["method"] == "turn/start" and message["params"]["outputSchema"] != WORKER_RECEIPT_SCHEMA:
            original = peer.reply

            def reply(request_id, result):
                original(request_id, result)
                for method in sorted(APPROVAL_METHODS):
                    params = dict(threadId=message["params"]["threadId"], turnId=result["turn"]["id"],
                                  itemId="approval", startedAtMs=1)
                    if method == RPC_PERMISSIONS_APPROVAL:
                        params.update(cwd=str(home), permissions={"network": {"enabled": True}})
                    emit(dict(id=method, method=method, params=params))

            with patch.object(peer, "reply", reply):
                peer.dispatch(message)
        else:
            peer.dispatch(message)

    stdin = Mock(write=write, drain=AsyncMock(), is_closing=Mock(return_value=False))
    app = AppServer()
    app.config = home
    app.instance = "schema"
    stderr = asyncio.StreamReader()
    stderr.feed_eof()
    process = Mock(pid=123, stdin=stdin, stdout=stdout, stderr=stderr)
    with patch("asyncio.create_subprocess_exec", return_value=process):
        await app.start("codex", home, {})
    try:
        cwd = str(home)
        sid = None
        receipt = json.dumps(dict(state="need_context", summary="", assumptions=[], edits=[],
                                  reads=[dict(path="file", start_line=1, end_line=1)]))
        for role, prompt in (("exec", "METERED SCHEMA_ITEMS"), ("exec", "TIER_RETRY"), ("worker", "ECHO_INSTRUCTIONS")):
            if role == "worker":
                sid = None
            policy = sandbox_policy(TurnSandboxRequest(role, "readonly", cwd, cwd, profile_name="bbx_schema"))
            request = {
                "role": role, "sandbox": "readonly", "cwd": cwd, "repo": cwd,
                "sandbox_policy": policy.to_dict(), "session_id": sid,
                "instructions": receipt if role == "worker" else "",
                "prompt": prompt, "model": "fake", "effort": "medium", "multi_agent": True,
                "output_schema": WORKER_RECEIPT_SCHEMA if role == "worker" else {"type": "object"},
                "timeout_sec": 5,
            }

            async def approve(method, params):
                accepted = (sid is None) == (method == RPC_FILE_CHANGE_APPROVAL)
                return approval_payload(method, params, RpcApprovalDecision(accepted)), accepted, ""

            turn = Turn(app, request, approve, tier_candidates=("ultrafast",))
            result = await turn.run()
            if role == "worker":
                case.assertEqual(result["status"], 0, result)
                case.assertEqual(result["final"], receipt)
                case.assertEqual(result["metrics"]["subagent_spawns"], 0)
            elif sid is None:
                case.assertEqual(result["status"], 0, result)
                case.assertEqual(result["final"], "READONLY_EXEC_OK")
                case.assertEqual(result["metrics"]["last_tool_kind"], "fileChange")
                case.assertEqual(result["metrics"]["input_tokens"], 100)
                case.assertEqual(result["metrics"]["subagent_spawns"], 1)
                sid = result["session_id"]
            else:
                case.assertEqual(result["reason"], "turn_failed", result)
                case.assertIn("ultrafast", result["detail"])
            await asyncio.wait_for(turn.detach(), 2)
        case.assertFalse(pending or approvals)
        case.assertEqual(set(APPROVAL_RESPONSES), APPROVAL_METHODS)
        case.assertTrue(set(APPROVAL_RESPONSES.values()) <= {name for name, _ in frames})
        case.assertTrue(set(RESPONSES.values()) <= {name for name, _ in frames})
        return frames
    finally:
        stdout.feed_eof()
        await app.reader


def verify_codex_protocol_schemas(case: unittest.TestCase):
    with TemporaryDirectory() as directory:
        home = Path(directory)
        frames = asyncio.run(exchange(case, home))
        for flags in ([], ["--experimental"]):
            out = home / ("experimental" if flags else "default")
            subprocess.run(["codex", "app-server", "generate-json-schema", "--out", str(out), *flags],
                           check=True, timeout=30)
            # Background terminal cleanup is an experimental app-server method.
            exported = [(name, msg) for name, msg in frames if flags or (
                name != RESPONSES["thread/backgroundTerminals/clean"]
                and msg.get("method") != "thread/backgroundTerminals/clean")]
            schemas = {name: json.loads((out / f"{name}.json").read_text(encoding="utf-8"))
                       for name in {name for name, _ in exported}}
            for name, message in exported:
                method = message.get("method")
                with case.subTest(export=out.name, schema=name, method=method):
                    root = schema = schemas[name]
                    if method:
                        schema, = [s for s in root["oneOf"] if method in s["properties"]["method"]["enum"]]
                    validate(message, schema, root.get("definitions", {}), method or name)
                    if name in ("ClientRequest", "ServerRequest"):
                        ref = schema["properties"]["params"]["$ref"]
                        params = root["definitions"][ref.removeprefix("#/definitions/")]
                        case.assertEqual(message["params"].keys() - params["properties"].keys(), set())
