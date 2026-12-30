"""Exercise MCP schemas and CLI translation without a runtime."""

from argparse import ArgumentParser
from inspect import signature
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from contracts.cli.cli_contract import (
    BBX_SUBCOMMANDS,
    MCP_CALL_TIMEOUT_SEC,
    MCP_CHILD_TERM_GRACE_SEC,
    MCP_CORE_SUBCOMMANDS,
    MCP_HOST_TIMEOUT_SEC,
    MCP_RECOVERY_SUBCOMMANDS,
    MCP_SHUTDOWN_GRACE_SEC,
    build_bbx_parser,
    build_mcp_tool_schemas,
    derive_mcp_timeouts,
    extract_mcp_host_path_access,
    extract_mcp_verify_cmds,
    mcp_args_to_cli_argv,
    mcp_tool_name,
    normalize_host_mcp_tool,
    parse_bbx_subcommand_args,
    parse_string_list_option,
    subcommand_from_mcp_tool,
    validate_bbx_decoded_options,
    validate_bbx_subcommand_options,
)
from contracts.policies.model_policy import MAX_TURN_TIMEOUT_SEC, VALID_REASONING_EFFORTS, WORKER_REASONING_EFFORTS
from contracts.policies.review_policy import load_review_policy
from contracts.ports.worktree_contract import DEFAULT_WAIT_TIMEOUT_SEC, VERIFY_TIMEOUT_SEC, WorktreeOccPort
from scripts.checks import check_mcp_schemas


class McpContractTests(unittest.TestCase):
    def test_timeout_derivation(self):
        self.assertEqual(derive_mcp_timeouts(), derive_mcp_timeouts(MAX_TURN_TIMEOUT_SEC))
        self.assertEqual((MCP_CALL_TIMEOUT_SEC, MCP_HOST_TIMEOUT_SEC), derive_mcp_timeouts())
        self.assertEqual(derive_mcp_timeouts(600, 300, worker_context=None, gate_policy=None), (970, 1000))
        self.assertEqual(derive_mcp_timeouts(600.01, worker_context=None, gate_policy=None), (971, 1001))
        self.assertEqual(derive_mcp_timeouts(1, 2, worker_context=None, gate_policy=None), (73, 103))
        self.assertEqual(derive_mcp_timeouts(600, worker_context=None), (3670, 3700))
        for turn, verify in ((True, 300), (0, 300), (float("inf"), 300), (600, False)):
            with self.assertRaises(ValueError):
                derive_mcp_timeouts(turn, verify)

    def test_wait_timeout_description_matches_port_default(self):
        default = signature(WorktreeOccPort.wait_any).parameters["timeout_sec"].default
        self.assertEqual(default, DEFAULT_WAIT_TIMEOUT_SEC)
        wait = next(tool for tool in build_mcp_tool_schemas() if tool["name"] == "bbx_wait")
        timeout = wait["inputSchema"]["properties"]["timeout_sec"]
        self.assertIn(f"default {default:g}s", timeout["description"])

    def test_bridge_budget_fits_one_serial_round(self):
        # Review runs a gate and a model turn. Wait reserves time for merged-tree verification.
        self.assertEqual(VERIFY_TIMEOUT_SEC, 300)
        gate = load_review_policy().preflight.gate_execution
        self.assertLess(MAX_TURN_TIMEOUT_SEC + gate.queue_timeout_sec + gate.wall_timeout_sec, MCP_CALL_TIMEOUT_SEC)
        self.assertEqual(DEFAULT_WAIT_TIMEOUT_SEC, 540)
        self.assertLess(MAX_TURN_TIMEOUT_SEC + VERIFY_TIMEOUT_SEC, MCP_CALL_TIMEOUT_SEC)
        self.assertLess(DEFAULT_WAIT_TIMEOUT_SEC + VERIFY_TIMEOUT_SEC, MCP_CALL_TIMEOUT_SEC)

    def test_host_budget_leaves_bridge_shutdown_headroom(self):
        host_headroom = MCP_HOST_TIMEOUT_SEC - MCP_CALL_TIMEOUT_SEC
        self.assertEqual(host_headroom, 30)
        self.assertGreater(MCP_SHUTDOWN_GRACE_SEC, MCP_CHILD_TERM_GRACE_SEC)
        self.assertLess(MCP_SHUTDOWN_GRACE_SEC, host_headroom)

    def test_tool_schemas(self):
        self.assertEqual(MCP_CORE_SUBCOMMANDS, ("branch", "delegate", "submit", "wait", "abort", "review", "exec", "consult", "merge-main", "merge-branch", "status"))
        self.assertEqual(MCP_RECOVERY_SUBCOMMANDS, ("run", "land-batch", "update-spec", "reverify"))
        tools = json.loads(json.dumps(build_mcp_tool_schemas()))
        self.assertEqual(len(tools), 15)
        schemas = {subcommand_from_mcp_tool(tool["name"]): tool["inputSchema"] for tool in tools}
        self.assertEqual(tuple(schemas), MCP_CORE_SUBCOMMANDS + MCP_RECOVERY_SUBCOMMANDS)
        for schema in schemas.values():
            self.assertEqual(schema["type"], "object")
            self.assertLessEqual(set(schema["required"]), set(schema["properties"]))
        for name, required, fields in (
            ("branch", ["repo", "branch", "gate"], "repo branch coordinator base plan goal gate protect agy_session frozen_model max_effort max_attempts max_parallel deadline_ts reset"),
            ("delegate", ["repo", "action", "branch"], "repo action branch deputy_id allow read_pins protect goal gate max_attempts max_parallel deadline_ts max_effort draft_sha reason"),
            ("submit", ["repo", "branch", "request_id"], "repo branch request_id verify_cmd slices intent allow read_pins protect context_refs plan prior_review agy_session model effort max_attempts run_id"),
            ("wait", ["repo", "branch"], "repo branch lease_ids timeout_sec"),
            ("abort", ["repo", "branch", "lease_id"], "repo branch lease_id reason"),
            ("run", ["repo", "run_id", "slice_id"], "repo run_id slice_id model effort auto_stage continue note findings expect_round max_attempts fresh_session rebase_target"),
            ("review", ["repo", "branch"], "repo branch focus multi_agent gate plan prior_review protect out agy_session effort model"),
            ("exec", ["repo"], "repo prompt prompt_text instructions schema out sandbox effort model session agy_session multi_agent"),
            ("consult", [], "repo prompt prompt_text effort multi_agent"),
            ("merge-branch", ["repo", "branch", "verified_sha"], "repo branch verified_sha cleanup"),
            ("land-batch", ["repo", "run_id"], "repo run_id handoff"),
        ):
            self.assertFalse(schemas[name]["additionalProperties"])
            self.assertEqual(schemas[name]["required"], required)
            self.assertEqual(set(schemas[name]["properties"]), set(fields.split()))
        self.assertEqual(schemas["delegate"]["properties"]["action"]["enum"],
                         ["open", "shrink", "escalate", "takeover", "abort"])
        self.assertEqual(schemas["branch"]["allOf"], [{"anyOf": [{"required": ["plan"]}, {"required": ["goal"]}]}])
        self.assertEqual(schemas["exec"]["allOf"], [{"oneOf": [{"required": ["prompt"]}, {"required": ["prompt_text"]}]}])
        self.assertEqual(schemas["consult"]["allOf"], schemas["exec"]["allOf"])
        consult = schemas["consult"]["properties"]
        self.assertEqual(consult["repo"]["default"], ".")
        self.assertEqual({key: value for key, value in consult["effort"].items() if key != "description"},
                         schemas["exec"]["properties"]["effort"])
        self.assertNotIn("allOf", schemas["submit"])
        self.assertNotIn("allOf", schemas["review"])
        self.assertEqual(schemas["review"]["properties"]["effort"]["default"], "high")
        for name in ("submit", "run"):
            self.assertEqual(schemas[name]["properties"]["effort"]["enum"], list(WORKER_REASONING_EFFORTS))
        for name in ("review", "exec"):
            self.assertEqual(schemas[name]["properties"]["effort"]["enum"], list(VALID_REASONING_EFFORTS))
        self.assertEqual(
            schemas["update-spec"]["properties"]["patch"]["properties"]["effort"]["enum"],
            list(WORKER_REASONING_EFFORTS),
        )
        for name in ("expect_round", "max_attempts"):
            self.assertEqual(schemas["run"]["properties"][name], {"type": ["string", "integer"]})
        submit = schemas["submit"]["properties"]
        string = {"type": "string"}
        string_array = {"type": "array", "items": string}
        for name in ("allow", "protect", "context_refs", "read_pins"):
            self.assertEqual({k: v for k, v in submit[name].items() if k != "description"}, string_array)

        description = submit["slices"]["description"]
        self.assertIn("exclusive write lease (X)", description)
        self.assertIn("disjoint write scopes", description)
        slice_item = submit["slices"]["items"]
        self.assertEqual(submit["slices"]["type"], "array")
        self.assertEqual(slice_item["type"], "object")
        self.assertEqual(slice_item["required"], ["slice_id", "scope"])
        self.assertFalse(slice_item["additionalProperties"])
        description = submit["verify_cmd"]["description"]
        self.assertEqual(submit["verify_cmd"]["type"], "string")
        for guidance in (
            "minimal private .git", "only the candidate commit", "detached HEAD and index are pinned",
            "No parent history, host refs", ".git/info/exclude", "untracked .env",
            "focused offline unit tests, contract tests, or syntax checks",
            "Changes to tracked files, HEAD or the index fail verification",
        ):
            with self.subTest(guidance=guidance):
                self.assertIn(guidance, description)

        scope = {
            "type": "object",
            "additionalProperties": False,
            "required": ["allowed"],
            "properties": {"allowed": string_array, "protected": string_array},
        }
        fields = {"intent", "verify_cmd", "scope", "context_refs", "effort", "edits"}
        self.assertEqual(set(slice_item["properties"]), fields | {"slice_id", "read_pins"})
        self.assertEqual(slice_item["properties"]["scope"], scope)
        self.assertEqual(slice_item["properties"]["verify_cmd"]["description"],
                         "Omit to inherit top-level verify_cmd. " + description)
        self.assertEqual(slice_item["properties"]["effort"]["enum"], list(WORKER_REASONING_EFFORTS))
        self.assertIn("Omit by default", submit["intent"]["description"])
        patch = schemas["update-spec"]["properties"]["patch"]
        self.assertFalse(patch["additionalProperties"])
        self.assertEqual(set(patch["properties"]), fields)
        self.assertEqual(patch["properties"]["verify_cmd"], submit["verify_cmd"])
        self.assertEqual(patch["properties"]["scope"], {**scope, "required": ["allowed", "protected"]})
        self.assertEqual(schemas["run"]["properties"]["findings"], {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["code", "summary", "action"],
                "properties": {"code": string, "summary": string, "action": string},
            },
        })

    def test_inline_edits_and_context_ranges_share_cli_validation(self):
        options = {"--branch": "feat/test", "--request-id": "req-1"}
        valid = {"edits": [{"op": "create", "path": "a", "new": ""}], "context_refs": ["src/a:2-3"]}
        for command, flags, flag in (("submit", options, "--slices"), ("update-spec", {}, "--patch")):
            for patch in (valid, {"edits": None}, {"edits": []}, {"context_refs": ["src/a:3-2"]},
                          {"edits": [{"op": "edit", "path": "a", "old": "", "new": "x"}]}):
                value = patch if flag == "--patch" else [{"slice_id": "a", "scope": {"allowed": ["a"]}, **patch}]
                with self.subTest(command=command, patch=patch):
                    decoded = validate_bbx_decoded_options(command, flags | {flag: value})
                    self.assertEqual(decoded, validate_bbx_subcommand_options(command, flags | {flag: json.dumps(value)}))
                    self.assertEqual(decoded is None, patch == valid)
                    if flag == "--slices":
                        nested = flags | {flag: [{"slice_id": "a", "spec": patch}]}
                        self.assertEqual(validate_bbx_decoded_options(command, nested) is None, patch == valid)
        self.assertEqual(parse_string_list_option("--context-refs", "src/a:1-2,docs/**"), ["src/a:1-2", "docs/**"])
        with self.assertRaisesRegex(ValueError, "--context-refs"):
            parse_string_list_option("--context-refs", "a:0-2")

    def test_submit_slice_shapes_round_trip(self):
        spec = {"intent": "Implement", "scope": {"allowed": ["src/**"]}, "context_refs": ["README.md"]}
        slices = [{"slice_id": "flat", "read_pins": ["api.py"], **spec}, {"slice_id": "inherit", "scope": {"allowed": ["tests/**"]}}]
        argv, payload = mcp_args_to_cli_argv("submit", {
            "repo": "/repo", "branch": "feat/test", "request_id": "req-1",
            "verify_cmd": "python3 -B -m unittest test_feature", "slices": slices,
        })
        options, _ = parse_bbx_subcommand_args(argv[0], argv[1:])
        self.assertIsNone(payload)
        self.assertEqual(json.loads(options["--slices"]), slices)

        for bad in (
            {"slice_id": "legacy", "scope": spec["scope"], "spec": spec},
            {"slice_id": "legacy", **spec, "disambiguation": "Keep the public API"},
            {"slice_id": "no-scope"},
            {"slice_id": "bad-scope", "scope": {"allowed": [], "other": []}},
        ):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "--slices"):
                mcp_args_to_cli_argv("submit", {"repo": "/repo", "branch": "feat/test", "request_id": "req-1", "slices": [bad]})

    def test_batch_submit_protect(self):
        args = {"repo": "/repo", "branch": "feat/test", "request_id": "req-1", "protect": ["docs/**"], "run_id": "retry",
                "slices": [{"slice_id": "s1", "scope": {"allowed": ["src/**"]}}]}
        argv, payload = mcp_args_to_cli_argv("submit", args)
        self.assertIsNone(payload)
        options, _ = parse_bbx_subcommand_args("submit", argv[1:])
        self.assertEqual(json.loads(options["--slices"]), args["slices"])
        self.assertEqual(json.loads(options["--protect"]), args["protect"])
        self.assertEqual(options["--run-id"], args["run_id"])
        for key, value in (("allow", ["src/**"]), ("context_refs", ["README.md"]), ("read_pins", ["contracts/a.py"])):
            flag = "--" + key.replace("_", "-")
            with self.subTest(flag=flag), self.assertRaisesRegex(ValueError, f"{flag} conflicts"):
                mcp_args_to_cli_argv("submit", args | {key: value})
        for key in ("slices_file", "goal", "head_start_sec"):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, f"Unknown submit MCP arguments: {key}"):
                mcp_args_to_cli_argv("submit", args | {key: "cli-only"})
        argv_attempts, _ = mcp_args_to_cli_argv("submit", args | {"max_attempts": 1})
        self.assertIn("--max-attempts=1", argv_attempts)
        argv_branch, _ = mcp_args_to_cli_argv(
            "branch",
            {
                "repo": "/repo", "branch": "feat/budget", "goal": "Frozen", "gate": "make check",
                "frozen_model": "gpt-5.4", "max_effort": "medium", "max_attempts": 1, "max_parallel": 2,
                "deadline_ts": 1797211200.5,
            },
        )
        for expected in (
            "--frozen-model=gpt-5.4", "--max-effort=medium", "--max-attempts=1",
            "--max-parallel=2", "--deadline-ts=1797211200.5",
        ):
            self.assertIn(expected, argv_branch)

    def test_mcp_encoding_does_not_decode_json(self):
        args = {
            "repo": "/repo", "branch": "feat/test", "request_id": "req-1", "protect": ["docs/**"],
            "slices": [{"slice_id": "s1", "scope": {"allowed": ["src/**"]}}],
        }
        with patch("json.loads", side_effect=AssertionError("Unexpected JSON decode")):
            argv, payload = mcp_args_to_cli_argv("submit", args)
            with self.assertRaisesRegex(ValueError, "--protect requires a list of nonempty strings"):
                mcp_args_to_cli_argv("submit", args | {"protect": [" "]})
        self.assertIsNone(payload)
        self.assertIn(f"--slices={json.dumps(args['slices'])}", argv)
        self.assertIn(f"--protect={json.dumps(args['protect'])}", argv)

    def test_normalize_lazy_and_eager_names(self):
        arguments = {"repo": "/repo", "branch": "feat/test", "verified_sha": "sha"}
        name = mcp_tool_name("merge-main")
        self.assertEqual(name, "bbx_merge_main")
        for variant in (name, f"bbx_{name}", f"bbx-runtime_bbx_{name}", f"custom_bbx_{name}"):
            with self.subTest(variant=variant):
                self.assertEqual(normalize_host_mcp_tool(variant, arguments), ("merge-main", arguments))
        for payload in (
            {"ServerName": "bbx", "ToolName": name, "Arguments": arguments},
            {"serverName": "bbx-runtime_bbx", "toolName": name, "arguments": json.dumps(arguments)},
            {"ServerName": "custom_bbx", "ToolName": name, "Arguments": arguments},
        ):
            self.assertEqual(normalize_host_mcp_tool("call_mcp_tool", payload), ("merge-main", arguments))
        self.assertIsNone(normalize_host_mcp_tool("call_mcp_tool", {"ServerName": "other", "ToolName": name}))
        self.assertIsNone(normalize_host_mcp_tool("call_mcp_tool", {"ServerName": "bbx", "ToolName": "bbx_gc"}))
        self.assertIsNone(normalize_host_mcp_tool(f"other_{name}", arguments))
        self.assertIsNone(normalize_host_mcp_tool("bbx-runtime_bbx_bbx_recast", arguments))

    def test_literal_argv_round_trips_through_both_parsers(self):
        prompt = "--leading 'single' and \"double\"\nsecond line"
        repo = "/repo with spaces"
        argv, payload = mcp_args_to_cli_argv("exec", {"repo": repo, "prompt_text": prompt, "multi_agent": True})
        self.assertEqual(argv, ["exec", f"--prompt-text={prompt}", "--multi-agent", "--", repo])
        self.assertIsNone(payload)
        options, positionals = parse_bbx_subcommand_args(argv[0], argv[1:])
        self.assertEqual(options, {"--prompt-text": prompt, "--multi-agent": ""})
        self.assertEqual(positionals, [repo])
        parser = build_bbx_parser(ArgumentParser, dict.fromkeys(BBX_SUBCOMMANDS, lambda _: None), description="BBX test")
        parsed, unknown = parser.parse_known_args([*argv[:1], "--sand=cow", *argv[1:]])
        self.assertEqual(parsed.prompt_text, prompt)
        self.assertEqual(parsed.repo, Path(repo).resolve())
        self.assertEqual(parsed.sandbox, "readonly")
        self.assertEqual(unknown, ["--sand=cow"])
        argv, _ = mcp_args_to_cli_argv("status", {"repo": repo, "run_id": "--run", "slice_id": "-slice"})
        parsed = parser.parse_args(argv)
        self.assertEqual((parsed.run_id, parsed.slice_id), ("--run", "-slice"))

    def test_requires_absolute_top_level_host_paths(self):
        for command, args in (
            ("status", {"repo": "~/repo"}),
            ("exec", {"repo": "repo", "prompt": "/prompt.txt"}),
            ("exec", {"repo": "/repo", "prompt": "prompt.txt"}),
            ("exec", {"repo": "/repo", "prompt_text": "Review", "instructions": "~/instructions"}),
            ("exec", {"repo": "/repo", "prompt_text": "Review", "schema": "schema.json"}),
            ("exec", {"repo": "/repo", "prompt_text": "Review", "out": "out.json"}),
            ("branch", {"repo": "/repo", "branch": "feat/test", "plan": "plan.md", "gate": "true"}),
            ("review", {"repo": "/repo", "branch": "feat/test", "prior_review": "r1.json"}),
        ):
            with self.subTest(command=command, args=args), self.assertRaisesRegex(ValueError, "absolute"):
                mcp_args_to_cli_argv(command, args)

    def test_structured_options_and_validation(self):
        slice_args = {"repo": "/repo", "run_id": "r", "slice_id": "s"}
        argv, _ = mcp_args_to_cli_argv("run", {**slice_args, "max_attempts": 2, "findings": []})
        self.assertEqual(argv, ["run", "--max-attempts=2", "--", "/repo", "r", "s"])
        findings = [{"code": "FAILED"}]
        argv, _ = mcp_args_to_cli_argv("run", {**slice_args, "findings": findings})
        self.assertEqual(json.loads(argv[1].removeprefix("--findings=")), findings)
        for findings in ({}, ["bad"]):
            with self.subTest(findings=findings), self.assertRaisesRegex(ValueError, "--findings"):
                mcp_args_to_cli_argv("run", {**slice_args, "findings": findings})
        with self.assertRaisesRegex(ValueError, "allowed and protected"):
            mcp_args_to_cli_argv("update-spec", {**slice_args, "patch": {"scope": {"allowed": []}}})
        with self.assertRaisesRegex(ValueError, "--patch.*read_pins"):
            mcp_args_to_cli_argv("update-spec", {**slice_args, "patch": {"read_pins": ["api.py"]}})
        patch = {"scope": {"allowed": ["src/**"], "protected": []}}
        argv, stdin = mcp_args_to_cli_argv("update-spec", {**slice_args, "patch": patch})
        self.assertEqual(argv[1], "--patch=-")
        self.assertEqual(json.loads(stdin), patch)
        submit_args = {"repo": "/repo", "branch": "feat/test", "request_id": "req-1"}
        with self.assertRaisesRegex(ValueError, "--patch"):
            mcp_args_to_cli_argv("update-spec", {**slice_args, "patch": {"tradeoff_bias": "prefer X"}})
        with self.assertRaisesRegex(ValueError, "--plan or --goal"):
            mcp_args_to_cli_argv("branch", {"repo": "/repo", "branch": "feat/test", "gate": "true"})
        review_argv, _ = mcp_args_to_cli_argv("review", {"repo": "/repo", "branch": "feat/test"})
        self.assertEqual(review_argv, ["review", "--branch=feat/test", "--", "/repo"])
        with self.assertRaisesRegex(ValueError, "--slices"):
            mcp_args_to_cli_argv("submit", {**submit_args, "slices": "[]"})
        with self.assertRaisesRegex(ValueError, "--allow"):
            mcp_args_to_cli_argv("submit", {**submit_args, "intent": "Implement", "verify_cmd": "pytest", "allow": [1]})
        argv, _ = mcp_args_to_cli_argv("submit", {
            **submit_args, "intent": "Implement", "verify_cmd": "pytest", "allow": ["src/**"],
            "protect": [], "context_refs": ["README.md"], "read_pins": ["contracts/a.py"],
        })
        options, _ = parse_bbx_subcommand_args(argv[0], argv[1:])
        self.assertEqual([json.loads(options[flag]) for flag in ("--allow", "--protect", "--context-refs", "--read-pins")],
                         [["src/**"], [], ["README.md"], ["contracts/a.py"]])
        argv_wait, _ = mcp_args_to_cli_argv("wait", {"repo": "/repo", "branch": "feat/test", "lease_ids": ["l1"], "timeout_sec": 30.5})
        self.assertIn("--timeout-sec=30.5", argv_wait)
        argv_abort, _ = mcp_args_to_cli_argv("abort", {"repo": "/repo", "branch": "feat/test", "lease_id": "l1", "reason": "stop"})
        self.assertIn("--lease-id=l1", argv_abort)
        with self.assertRaisesRegex(ValueError, "DUPLICATE_KEY"):
            normalize_host_mcp_tool("call_mcp_tool", {
                "ServerName": "bbx", "ToolName": "bbx_status", "Arguments": '{"repo":"/a","repo":"/b"}',
            })
        with self.assertRaisesRegex(ValueError, "slice_id requires run_id"):
            mcp_args_to_cli_argv("status", {"repo": "/repo", "slice_id": "s"})

    def test_stdin_threshold_counts_utf8_bytes(self):
        prompt = "é" * 32768
        args = {"repo": "/repo", "prompt_text": prompt}
        argv, payload = mcp_args_to_cli_argv("exec", args)
        self.assertEqual(argv[1], f"--prompt-text={prompt}")
        self.assertIsNone(payload)
        argv, payload = mcp_args_to_cli_argv("exec", {**args, "prompt_text": prompt + "\n"})
        self.assertEqual(argv, ["exec", "--prompt-text=-", "--", "/repo"])
        self.assertEqual(payload, prompt + "\n")
        slices = [{"slice_id": "s1", "intent": prompt, "scope": {"allowed": ["README.md"]}}]
        argv, payload = mcp_args_to_cli_argv("submit", {"repo": "/repo", "branch": "feat/test", "request_id": "req-1", "slices": slices})
        self.assertEqual(argv, ["submit", "--branch=feat/test", "--request-id=req-1", "--slices=-", "--", "/repo"])
        self.assertEqual(json.loads(payload), slices)

    def test_extract_guard_operands(self):
        exec_args = {
            "repo": "/repo", "prompt": "/prompt", "instructions": "/instructions", "schema": "/schema", "out": "/out",
            "agy_session": "session-dir",
        }
        submit_args = {"repo": "/repo", "slices_file": "/slices.json", "context_refs": ["README.md"]}
        self.assertEqual(extract_mcp_host_path_access("exec", exec_args), [
            ("/repo", False), ("/prompt", False), ("/instructions", False), ("/schema", False), ("/out", True),
            ("/out.partial", True),
        ])
        self.assertEqual(extract_mcp_host_path_access("exec", {"out": " "}), [(" ", True)])
        self.assertEqual(extract_mcp_host_path_access("submit", {"slices": [
            None, {"plan": "outer", "prior_review": "", "spec": {"plan": "inner", "prior_review": "review"}},
            {"spec": None, "plan": " "},
        ]}), [("outer", False), ("", False), ("inner", False), ("review", False), (" ", False)])
        self.assertEqual(extract_mcp_host_path_access("update-spec", {
            "patch": {"plan": " ", "prior_review": "review"},
        }), [(" ", False), ("review", False)])
        self.assertEqual(extract_mcp_host_path_access("status", {"repo": "/repo"}), [("/repo", False)])
        self.assertEqual(extract_mcp_host_path_access("submit", submit_args), [("/repo", False), ("/slices.json", False)])
        self.assertEqual(extract_mcp_verify_cmds("submit", {
            "verify_cmd": "pytest", "slices": [{"verify_cmd": "make check"}, {"spec": {"verify_cmd": "make test"}}],
        }), ["pytest", "make check", "make test"])
        self.assertEqual(extract_mcp_verify_cmds("update-spec", {"patch": {"verify_cmd": "make verify"}}),
                         ["make verify"])
        for command in ("branch", "review"):
            self.assertEqual(extract_mcp_verify_cmds(command, {"gate": "make check"}), ["make check"])

    def test_blank_submit_slice_verify_commands_inherit_batch_command(self):
        self.assertEqual(extract_mcp_verify_cmds("submit", {
            "verify_cmd": "true", "slices": [{"verify_cmd": " "}, {"spec": {"verify_cmd": "\t\n"}}],
        }), ["true"])

    def test_mcp_schema_gate_rejects_patch_read_pins(self):
        tools = build_mcp_tool_schemas()
        update = next(tool for tool in tools if tool["name"] == "bbx_update_spec")
        update["inputSchema"]["properties"]["patch"]["properties"]["read_pins"] = {"type": "array"}
        finding, = check_mcp_schemas.check_tool_schemas(tools)
        self.assertIn("read_pins", finding.format())

    def test_mcp_schema_regex_compatibility_gate(self):
        self.assertEqual(check_mcp_schemas.check_tool_schemas(build_mcp_tool_schemas()), [])

        for valid in (
            r"^feat/[a-z0-9._-]+$",
            r"^(?:foo|bar)[0-9]{1,4}$",
            r"^[a-zA-Z0-9_]+(?:-[a-zA-Z0-9_]+)*$",
            r"^[(?!)]+$",
            r"^[]?!]+$",
            r"^(?i:abc)$",
            r"(?i)^abc$",
            r"^(?P<slug>[a-z]+)$",
        ):
            with self.subTest(valid=valid):
                self.assertEqual(check_mcp_schemas.check_regex_compatibility(valid), [])

        for bad, expected in (
            (r"^(?!\s*$).+", "negative lookahead"),
            (r"\\(?!foo)bar", "negative lookahead"),
            (r"^(?=.*[a-z]).+$", "positive lookahead"),
            (r"(?<=foo)bar", "positive lookbehind"),
            (r"(?<!foo)bar", "negative lookbehind"),
            (r"(?>a+)b", "atomic group"),
            (r"([a-z]+)-\1", "backreference"),
            (r"(?P<x>[a-z]+)-(?P=x)", "named backreference"),
            (r"a++", "possessive quantifier"),
            (r"a{1,3}+", "possessive quantifier"),
            (r"(?#comment)abc", "inline comment"),
            (r"[unclosed", "invalid regular expression"),
        ):
            with self.subTest(bad=bad):
                reasons = check_mcp_schemas.check_regex_compatibility(bad)
                self.assertTrue(any(expected in reason for reason in reasons), reasons)

        bad_tools = [{
            "name": "sample_tool",
            "description": "Sample tool.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "cwd": {"type": "string", "pattern": r"^(?!\s*$).+"},
                    "nested": {
                        "type": "object",
                        "patternProperties": {r"^(?<=a)b$": {"type": "string"}},
                    },
                },
                "allOf": [{"properties": {"repo_key": {"type": "string", "pattern": r"([a-z]+)\1"}}}],
            },
        }]
        findings = check_mcp_schemas.check_tool_schemas(bad_tools)
        locations = {item.location for item in findings}
        self.assertEqual(locations, {
            "sample_tool.inputSchema.properties.cwd.pattern",
            "sample_tool.inputSchema.properties.nested.patternProperties['^(?<=a)b$']",
            "sample_tool.inputSchema.allOf[0].properties.repo_key.pattern",
        })


if __name__ == "__main__":
    unittest.main()
