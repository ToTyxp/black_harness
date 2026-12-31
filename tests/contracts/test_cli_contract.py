"""Exercise the shared CLI grammar and MCP translation without a runtime."""

from argparse import ArgumentParser
from contextlib import redirect_stderr
from io import StringIO
from inspect import signature
import json
from pathlib import Path
from typing import get_args
import unittest
from unittest.mock import patch

from contracts.cli.cli_contract import (
    BBX_SUBCOMMANDS,
    CLI_CONTRACT_VERSION,
    CONSULT_INLINE_TEXT_BYTES,
    MCP_PREVIEW_BYTES,
    build_bbx_parser,
    decode_bbx_namespace,
    mcp_args_to_cli_argv,
    parse_bbx_subcommand_args,
    parse_string_list_option,
    subcommand_from_mcp_tool,
    validate_bbx_decoded_options,
    validate_bbx_subcommand_options,
)
from contracts.ports.guard_contract import BranchWorktreeStatus
from contracts.policies.guard_policy import load_guard_policy
from contracts.policies.model_policy import (
    AUTO_ESCALATE_MAX_EFFORT, DEFAULT_WORKER_EFFORT, VALID_REASONING_EFFORTS,
    WORKER_REASONING_EFFORTS,
)
from contracts.policies.review_policy import REVIEW_MODES, ReviewMode, load_review_policy
from contracts.ports.runner_contract import escalate_effort, resolve_worker_effort
from contracts.ports.worktree_contract import (
    CONSULT_ARCHIVE_DIR, BranchContract, BranchInstanceSnapshot,
    BranchReviewRecord, BranchReviewSnapshot, MergedChildRecord, SliceSpec, VerifyResult, WorktreeOccPort,
)
from vocab import BranchRef, CommitOid


class CliContractTests(unittest.TestCase):
    def setUp(self):
        handlers = dict.fromkeys(BBX_SUBCOMMANDS, lambda _: None)
        self.parser = build_bbx_parser(ArgumentParser, handlers, description="BBX test")

    def test_lead_preserves_stable_operand_before_canonicalization(self):
        handlers = dict.fromkeys(BBX_SUBCOMMANDS, lambda _: None)
        parser = build_bbx_parser(ArgumentParser, handlers, description="BBX test", resolve_repo=False)
        parsed = parser.parse_args(["lead", "PROJECT", "--branch", "feat/test", "--tier", "flash"])
        canonical = Path("project").resolve()
        with patch("contracts.cli._cli_options.resolve_canonical_path", return_value=canonical):
            decoded = decode_bbx_namespace(parsed)
        self.assertEqual(decoded.repo, canonical)
        self.assertEqual(decoded.lead_repo, Path("PROJECT").resolve())

    def test_consolidated_subcommands(self):
        self.assertEqual(CLI_CONTRACT_VERSION, "16.0")
        self.assertEqual(set(BBX_SUBCOMMANDS), {
            "branch", "delegate", "lead", "submit", "wait", "abort", "review", "exec", "consult", "merge-main", "merge-branch", "status",
            "run", "reverify", "update-spec", "recast", "land-batch", "gc",
        })
        submit = self.parser.parse_args([
            "submit", "/repo", "--branch=feat/test", "--request-id=req-1", "--intent=Implement",
            "--verify-cmd=python3 -B -m unittest", "--max-attempts=2", "--run-id=run-1", "--agy-session=session-dir",
        ])
        self.assertEqual((submit.repo, submit.branch, submit.request_id, submit.intent),
                         (Path("/repo").resolve(), "feat/test", "req-1", "Implement"))
        self.assertEqual((submit.max_attempts, submit.run_id, submit.agy_session), ("2", "run-1", "session-dir"))
        wait = self.parser.parse_args(["wait", "/repo", "--branch=feat/test", "--timeout-sec=30"])
        self.assertEqual((wait.branch, wait.timeout_sec), ("feat/test", "30"))
        abort = self.parser.parse_args(["abort", "/repo", "--branch=feat/test", "--lease-id=lease-1", "--reason=cancel"])
        self.assertEqual((abort.branch, abort.lease_id, abort.reason), ("feat/test", "lease-1", "cancel"))
        status = self.parser.parse_args(["status", "--pool", "--probe", "--stats"])
        self.assertTrue(status.pool and status.probe and status.stats)
        self.assertIsNone(status.repo)

    def test_consult_is_limited_to_host_subagents_and_read_only_inputs(self):
        roles = load_guard_policy().host_roles
        self.assertEqual(roles.host_subagent_bbx, ("help", "status", "consult"))
        for commands in (roles.squad_lead_bbx, roles.deputy_bbx, roles.coordinator_extra_bbx, roles.codex_subagent_bbx):
            self.assertNotIn("consult", commands)
        self.assertEqual(CONSULT_ARCHIVE_DIR, "bbx-consults")
        self.assertEqual(CONSULT_INLINE_TEXT_BYTES, MCP_PREVIEW_BYTES)
        args = self.parser.parse_args(["consult", ".", "--prompt-text=question"])
        self.assertEqual(args.repo, Path.cwd())
        self.assertFalse(args.multi_agent)
        self.assertEqual(args.effort, self.parser.parse_args(["exec", ".", "--prompt-text=q"]).effort)
        self.assertEqual({opt.flag for opt in BBX_SUBCOMMANDS["consult"].options},
                         {"--prompt", "--prompt-text", "--effort", "--multi-agent"})
        for invalid in ([], ["--prompt=/q", "--prompt-text=q"], ["--prompt=/q", "--out=/out"]):
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                self.parser.parse_args(["consult", ".", *invalid])

    def test_retires_work_and_land_batch_options(self):
        for command, args in (
            ("work", ["/repo", "--branch=feat/test", "--verify-cmd=pytest"]),
            ("submit", ["/repo", "--branch=feat/test", "--request-id=req-1", "--goal=Deliver"]),
            ("submit", ["/repo", "--branch=feat/test", "--request-id=req-1", "--head-start-sec=0"]),
            ("land-batch", ["/repo", "run-1", "--cleanup"]),
        ):
            with self.subTest(command=command, args=args), redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                self.parser.parse_args([command, *args])
            self.assertEqual(parse_bbx_subcommand_args(command, args), (None, []))

    def test_review_default_and_overrides_through_mcp_and_cli(self):
        for effort in (None, *VALID_REASONING_EFFORTS):
            arguments = {"repo": "/repo", "branch": "feat/test"}
            if effort is not None:
                arguments["effort"] = effort
            argv, _ = mcp_args_to_cli_argv("review", arguments)
            self.assertEqual(self.parser.parse_args(argv).effort, effort or "high")
        submit = self.parser.parse_args(["submit", "/repo", "--branch=feat/test", "--request-id=req-1"])
        self.assertIsNone(submit.effort)

    def test_review_multi_agent_has_two_exclusive_flags_and_one_optional_mcp_boolean(self):
        base = {"repo": "/repo", "branch": "feat/test"}
        for value, flag in ((None, None), (True, "--multi-agent"), (False, "--no-multi-agent")):
            with self.subTest(value=value):
                args = base if value is None else {**base, "multi_agent": value}
                argv, _ = mcp_args_to_cli_argv("review", args)
                options, positionals = parse_bbx_subcommand_args("review", argv[1:])
                self.assertIsNone(validate_bbx_subcommand_options("review", options, positionals=positionals))
                self.assertEqual(set(options) - {"--branch"}, {flag} if flag else set())
                decoded = decode_bbx_namespace(self.parser.parse_args(argv))
                self.assertIs(decoded.multi_agent, value)
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            self.parser.parse_args(["review", "/repo", "--branch=test", "--multi-agent", "--no-multi-agent"])
        for invalid in ({"multi_agent": 0}, {"multi_agent": None}, {"no_multi_agent": True}):
            with self.assertRaises(ValueError):
                mcp_args_to_cli_argv("review", {**base, **invalid})
        argv, _ = mcp_args_to_cli_argv("exec", {"repo": "/repo", "prompt_text": "read", "multi_agent": False})
        self.assertNotIn("--no-multi-agent", argv)

    def test_effort_choices_apply_to_cli_and_mcp(self):
        self.assertEqual(WORKER_REASONING_EFFORTS, ("low", "medium", "high"))
        self.assertEqual(DEFAULT_WORKER_EFFORT, "medium")
        self.assertEqual(AUTO_ESCALATE_MAX_EFFORT, "high")
        self.assertEqual(resolve_worker_effort(), DEFAULT_WORKER_EFFORT)
        self.assertEqual(resolve_worker_effort("low", "high"), "low")
        self.assertEqual(resolve_worker_effort(None, "high"), "high")
        self.assertEqual(escalate_effort("low"), "medium")
        self.assertEqual(escalate_effort("medium"), "high")
        self.assertEqual(escalate_effort("high"), "high")
        with self.assertRaises(ValueError):
            escalate_effort("xhigh")
        for command, cli_args, mcp_args, allowed in (
            ("submit", ["--branch=feat/test", "--request-id=req-1"], {"branch": "feat/test", "request_id": "req-1"}, WORKER_REASONING_EFFORTS),
            ("review", ["--branch=feat/test"], {"branch": "feat/test"}, VALID_REASONING_EFFORTS),
            ("exec", ["--prompt-text=Inspect"], {"prompt_text": "Inspect"}, VALID_REASONING_EFFORTS),
            ("run", ["run-1", "slice-1"], {"run_id": "run-1", "slice_id": "slice-1"}, WORKER_REASONING_EFFORTS),
        ):
            with self.subTest(command=command):
                args = [command, "/repo", *cli_args]
                self.assertEqual(self.parser.parse_args([*args, "--effort=high"]).effort, "high")
                disallowed = [tier for tier in VALID_REASONING_EFFORTS if tier not in allowed]
                for bad in ("invalid", *disallowed):
                    with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                        self.parser.parse_args([*args, f"--effort={bad}"])
                    self.assertEqual(parse_bbx_subcommand_args(command, [*args[1:], f"--effort={bad}"]), (None, []))
                    with self.assertRaisesRegex(ValueError, "--effort"):
                        mcp_args_to_cli_argv(command, {**mcp_args, "repo": "/repo", "effort": bad})
                for tier in allowed:
                    self.assertEqual(self.parser.parse_args([*args, f"--effort={tier}"]).effort, tier)
        with self.assertRaisesRegex(ValueError, "effort"):
            mcp_args_to_cli_argv("update-spec", {
                "repo": "/repo", "run_id": "run-1", "slice_id": "s1", "patch": {"effort": "xhigh"},
            })
        with self.assertRaisesRegex(ValueError, "effort"):
            mcp_args_to_cli_argv("submit", {
                "repo": "/repo", "branch": "feat/test", "request_id": "req-1",
                "slices": [{"slice_id": "s1", "scope": {"allowed": ["a.py"]}, "effort": "xhigh"}],
            })

    def test_submit_option_rules(self):
        base = {"--branch": "feat/test", "--request-id": "req-1"}
        self.assertIn("--branch", validate_bbx_subcommand_options("submit", {"--request-id": "req-1", "--slices": "[]"}))
        self.assertIn("--request-id", validate_bbx_subcommand_options("submit", {"--branch": "feat/test", "--slices": "[]"}))
        self.assertIn("nonempty --request-id", validate_bbx_subcommand_options("submit", {"--branch": "feat/test", "--request-id": "   "}))
        self.assertIsNone(validate_bbx_subcommand_options("submit", base | {"--verify-cmd": "pytest"}))
        self.assertIn("at most one", validate_bbx_subcommand_options("submit", base | {
            "--slices-file": "/slices.json", "--slices": "[]",
        }))
        self.assertIsNone(validate_bbx_subcommand_options("submit", base | {
            "--intent": "Implement", "--verify-cmd": "pytest", "--allow": '["src/**"]', "--read-pins": '["contracts/a.py"]',
        }))
        for mode in ({"--slices": "[]"}, {"--slices-file": "/slices.json"}):
            with self.subTest(mode=mode):
                options = base | mode | {"--intent": "Wave", "--verify-cmd": "pytest", "--protect": '["docs/**"]'}
                self.assertIsNone(validate_bbx_subcommand_options("submit", options))
                for flag, value in (("--allow", '["src/**"]'), ("--context-refs", '["README.md"]'), ("--read-pins", '["contracts/a.py"]')):
                    with self.subTest(flag=flag):
                        error = validate_bbx_subcommand_options("submit", options | {flag: value})
                        self.assertIn(f"{flag} conflicts", error)
        self.assertIn("nonempty --lease-id", validate_bbx_subcommand_options("abort", {"--branch": "feat/test", "--lease-id": " "}))

    def test_submit_string_list_options(self):
        options = {"--branch": "feat/test", "--request-id": "req-1", "--intent": "Implement", "--verify-cmd": "pytest"}
        argv = ["/repo", *(f"{flag}={value}" for flag, value in options.items())]
        paths = ["docs/**", "README.md"]
        for flag in ("--allow", "--protect", "--context-refs", "--read-pins"):
            for raw, expected in (
                (paths, paths), (' ["docs/**", "README.md"] ', paths), (" docs/** , README.md ", paths),
                ("README.md", ["README.md"]), ("[]", []), ([], []),
            ):
                with self.subTest(flag=flag, raw=raw):
                    self.assertEqual(parse_string_list_option(flag, raw), expected)
                    self.assertIsNone(validate_bbx_subcommand_options("submit", options | {flag: raw}))
                    if isinstance(raw, str):
                        parsed, _ = parse_bbx_subcommand_args("submit", [*argv, f"{flag}={raw}"])
                        self.assertEqual(json.loads(parsed[flag]), expected)
            for raw in ("", "docs/**, ,README.md", "README.md,", " [broken", '[""]', "[1]", [" "], None):
                with self.subTest(flag=flag, raw=raw):
                    with self.assertRaisesRegex(ValueError, flag):
                        parse_string_list_option(flag, raw)
                    self.assertIn(flag, validate_bbx_subcommand_options("submit", options | {flag: raw}))
                    if isinstance(raw, str):
                        self.assertEqual(parse_bbx_subcommand_args("submit", [*argv, f"{flag}={raw}"]), (None, []))

    def test_recovery_and_status_option_rules(self):
        self.assertIn("Unknown", validate_bbx_subcommand_options("stage", {}))
        self.assertIsNone(validate_bbx_subcommand_options("run", {"--continue": ""}))
        self.assertIn("run_id", validate_bbx_subcommand_options("status", {}, positionals=("/repo", "", "slice")))
        self.assertIn("repo", validate_bbx_subcommand_options("status", {}, positionals=("", "run")))
        self.assertIsNone(validate_bbx_subcommand_options("status", {}, positionals=("/repo", "run", "slice")))

    def test_status_branch_and_history_round_trip(self):
        defaults = decode_bbx_namespace(self.parser.parse_args(["status", "."]))
        self.assertIsNone(defaults.branch)
        self.assertFalse(defaults.history)
        for arguments in (
            dict(repo="/repo", branch="feat/test"),
            dict(repo="/repo", branch="feat/test", history=True),
            dict(repo="/repo", run_id="run", history=True),
            dict(stats=True, history=True),
        ):
            with self.subTest(arguments=arguments):
                argv, stdin = mcp_args_to_cli_argv("status", arguments)
                self.assertIsNone(stdin)
                decoded = decode_bbx_namespace(self.parser.parse_args(argv))
                self.assertEqual(decoded.branch, arguments.get("branch"))
                self.assertIs(decoded.history, arguments.get("history", False))
                options, operands = parse_bbx_subcommand_args("status", argv[1:])
                self.assertIsNone(validate_bbx_subcommand_options("status", options, positionals=operands))

    def test_status_rejects_incompatible_selectors(self):
        for arguments, argv in (
            (dict(branch="feat/test"), ["--branch=feat/test"]),
            (dict(history=True), ["--history"]),
            (dict(probe=True, history=True), ["--probe", "--history"]),
            (dict(repo="/repo", branch="feat/test", run_id="run"), ["/repo", "run", "--branch=feat/test"]),
            (dict(repo="/repo", branch="feat/test", probe=True), ["/repo", "--branch=feat/test", "--probe"]),
            (dict(repo="/repo", branch="feat/test", stats=True), ["/repo", "--branch=feat/test", "--stats"]),
        ):
            with self.subTest(arguments=arguments):
                with self.assertRaises(ValueError):
                    mcp_args_to_cli_argv("status", arguments)
                with self.assertRaises(ValueError):
                    decode_bbx_namespace(self.parser.parse_args(["status", *argv]))

    def test_shared_parser_rejects_unknown_options_and_missing_values(self):
        for args in (["--unknown"], ["--sandbox"], ["--sandbox", "--multi-agent"], ["--sandbox=unknown"]):
            with self.subTest(args=args):
                self.assertEqual(parse_bbx_subcommand_args("exec", args), (None, []))

    def test_inline_json_rules(self):
        for command, options, flag in (
            ("run", {"--findings": "{"}, "--findings"),
            ("run", {"--findings": '["incorrect"]'}, "--findings"),
            ("update-spec", {"--patch": "[]"}, "--patch"),
            ("update-spec", {"--patch": '{"scope":{"allowed":[]}}'}, "--patch"),
            ("submit", {"--branch": "feat/test", "--request-id": "req-1", "--slices": "{}"}, "--slices"),
            ("submit", {"--branch": "feat/test", "--request-id": "req-1", "--slices": '[{"slice_id":"a","slice_id":"b"}]'}, "DUPLICATE_KEY"),
            ("submit", {"--branch": "feat/test", "--request-id": "req-1", "--intent": "Implement", "--verify-cmd": "pytest",
                        "--context-refs": "[1]"}, "--context-refs"),
        ):
            with self.subTest(command=command, options=options):
                self.assertIn(flag, validate_bbx_subcommand_options(command, options))
        self.assertIsNone(validate_bbx_subcommand_options("submit", {"--branch": "feat/test", "--request-id": "req-1", "--slices": "-"}))
        self.assertIsNone(validate_bbx_subcommand_options("update-spec", {"--patch": "-"}))

    def test_decode_parsed_cli_options_once(self):
        raw_slices = '[{"slice_id":"first"}]'
        parsed = self.parser.parse_args([
            "submit", "/repo", "--branch=feat/test", "--request-id=req-1", f"--slices={raw_slices}", "--protect=docs/**, README.md",
        ])
        with patch("json.loads", wraps=json.loads) as loads:
            decoded = decode_bbx_namespace(parsed)
        self.assertEqual(loads.call_count, 1)
        self.assertEqual(loads.call_args.args[0], raw_slices)
        self.assertEqual(decoded.slices, [{"slice_id": "first"}])
        self.assertEqual(decoded.protect, ["docs/**", "README.md"])
        self.assertEqual(decoded.repo, Path("/repo").resolve())
        self.assertIs(decoded.handler, parsed.handler)
        self.assertEqual((parsed.slices, parsed.protect), (raw_slices, "docs/**, README.md"))

        for extra, error in (
            ("--allow=src/**", "--allow conflicts"),
            ("--protect=[1]", "list of nonempty strings"),
            ("--slices={", "requires valid JSON"),
            ('--slices=[{"slice_id":"a","slice_id":"b"}]', "DUPLICATE_KEY"),
        ):
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, error):
                decode_bbx_namespace(self.parser.parse_args([
                    "submit", "/repo", "--branch=feat/test", "--request-id=req-1", "--slices=[]", extra,
                ]))

    def test_decode_status_before_resolving_repo(self):
        parser = build_bbx_parser(
            ArgumentParser, dict.fromkeys(BBX_SUBCOMMANDS, lambda _: None), description="BBX test", resolve_repo=False,
        )
        with self.assertRaisesRegex(ValueError, "run_id requires repo"):
            decode_bbx_namespace(parser.parse_args(["status", "", "run"]))
        self.assertEqual(decode_bbx_namespace(parser.parse_args(["status", "."])).repo, Path.cwd())

    def test_decode_run_preserves_validated_findings_text(self):
        argv = ["run", "/repo", "run", "slice"]
        findings = '[{ "code": "FAILED" }]'
        parsed = self.parser.parse_args([*argv, f"--findings={findings}", "--continue"])
        decoded = decode_bbx_namespace(parsed)
        self.assertEqual(decoded.findings, findings)
        self.assertTrue(decoded.continue_turn)
        with self.assertRaisesRegex(ValueError, "--findings requires a JSON array of objects"):
            decode_bbx_namespace(self.parser.parse_args([*argv, "--findings={}"]))

    def test_validate_decoded_stdin_patch(self):
        parsed = self.parser.parse_args(["update-spec", "/repo", "run", "slice", "--patch=-"])
        with patch("json.loads", side_effect=AssertionError("Unexpected JSON decode")):
            self.assertEqual(decode_bbx_namespace(parsed).patch, "-")
            valid = {"scope": {"allowed": ["src/**"], "protected": []}}
            self.assertIsNone(validate_bbx_decoded_options("update-spec", {"--patch": valid}))
            for payload, error in (("-", "JSON object"), ({"scope": {"allowed": []}}, "allowed and protected")):
                with self.subTest(payload=payload):
                    self.assertIn(error, validate_bbx_decoded_options("update-spec", {"--patch": payload}))

    def test_status_port_keyword_defaults(self):
        status = signature(WorktreeOccPort.status)
        self.assertEqual(tuple(status.parameters),
                         ("self", "repo", "run_id", "slice_id", "branch", "include_history"))
        arguments = status.bind(None, Path("/repo"))
        arguments.apply_defaults()
        self.assertIsNone(arguments.arguments["branch"])
        self.assertIs(arguments.arguments["include_history"], True)
        status.bind(None, Path("/repo"), branch="feat/test", include_history=False)
        with self.assertRaises(TypeError):
            status.bind(None, Path("/repo"), None, None, "feat/test")

    def test_worktree_port_defaults(self):
        arguments = signature(WorktreeOccPort.submit).bind(None, Path("/repo"), branch="feat/test", request_id="req-1",
                                                          slices=[{"slice_id": "s1"}])
        arguments.apply_defaults()
        self.assertIsNone(arguments.arguments["max_attempts"])
        self.assertIsNone(arguments.arguments["agy_session_dir"])
        self.assertIsNone(SliceSpec("Implement", "pytest").agy_session_dir)

    def test_gate_verification_contract(self):
        verify = signature(WorktreeOccPort.verify_checkout)
        policy = load_review_policy().preflight.gate_execution
        self.assertIsNone(verify.parameters["gate_policy"].default)
        verify.bind(None, Path("/repo"), "make check", gate_policy=policy)
        with self.assertRaises(TypeError):
            verify.bind(None, Path("/repo"), "make check", policy)
        args = (True, 0, "make check", "", "", False)
        self.assertEqual(VerifyResult(*args).queue_wait_ms, 0)
        self.assertEqual(VerifyResult(*args, queue_wait_ms=25).queue_wait_ms, 25)
        for invalid in (True, -1, 1.5, "1"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                VerifyResult(*args, queue_wait_ms=invalid)

    def test_review_modes_match_policy(self):
        modes = ("gate_only_skip", "incremental", "trunk_final")
        self.assertEqual(get_args(ReviewMode), modes)
        self.assertEqual(REVIEW_MODES, modes)
        self.assertEqual(tuple(load_review_policy().modes), modes)

    def test_plan_tree_snapshot_defaults(self):
        child = BranchRef("refs/heads/feat/tree--child")
        parent = BranchRef("refs/heads/feat/tree")
        before = CommitOid("a" * 40)
        after = CommitOid("b" * 40)
        repo = Path("/repo")
        contract = BranchContract()
        self.assertFalse(BranchContract(base_ref=parent).configured)
        instance = BranchInstanceSnapshot(child, "instance")
        review = BranchReviewSnapshot(
            "feat/tree--child", child, repo, repo, "instance", 1, contract, after, before, "", None, False,
        )
        record = BranchReviewRecord(1, 1, after, before, "", "/review.json", "PASS", True)
        for value in (contract, review, record, BranchWorktreeStatus(repo, True)):
            self.assertEqual(value.base_ref, "refs/heads/main")
        self.assertEqual(review.reviews, ())
        self.assertEqual(review.merged_children, ())
        self.assertFalse(review.merged_children_chain_valid)
        self.assertFalse(review.zero_overlap_sync_proven)
        self.assertIsNone(review.prior_reviewed_sha)
        self.assertIsNone(record.review_mode)
        self.assertEqual(instance.merged_children, ())
        merged = MergedChildRecord(child, "instance", after, before, after)
        self.assertEqual(vars(merged), {
            "child_ref": child, "instance_id": "instance", "verified_sha": after,
            "parent_before": before, "parent_after": after, "changed_files": (), "merge_parents": (),
        })
        self.assertNotIn("parent_objective", vars(review))
        retired = {"parent_instance_id", "parent_contract_version", "parent_plan_sha256"}
        self.assertTrue(retired.isdisjoint(vars(record)))
        merge = signature(WorktreeOccPort.merge_branch)
        self.assertFalse(merge.parameters["cleanup"].default)
        merge.bind(None, repo, child, after, cleanup=True)

    def test_plan_tree_mcp_cli_round_trip(self):
        branch = "feat/tree--child"
        branch_args = {"repo": "/repo", "branch": branch, "goal": "Deliver", "gate": "true"}
        for base in (None, "main", "feat/tree"):
            args = branch_args if base is None else {**branch_args, "base": base}
            argv, payload = mcp_args_to_cli_argv("branch", args)
            self.assertIsNone(payload)
            self.assertEqual(decode_bbx_namespace(self.parser.parse_args(argv)).base, base)

        sha = "b" * 40
        merge_args = {"repo": "/repo", "branch": branch, "verified_sha": sha}
        for extra in ({}, {"cleanup": True}):
            argv, payload = mcp_args_to_cli_argv("merge-branch", {**merge_args, **extra})
            self.assertIsNone(payload)
            parsed = self.parser.parse_args(argv)
            self.assertEqual((parsed.repo, parsed.branch, parsed.verified_sha), (Path("/repo").resolve(), branch, sha))
            self.assertEqual(parsed.cleanup, bool(extra))
            options, positionals = parse_bbx_subcommand_args("merge-branch", argv[1:])
            self.assertEqual(options, {"--cleanup": ""} if extra else {})
            self.assertEqual(positionals, ["/repo", branch, sha])
        with self.assertRaisesRegex(ValueError, "Unknown merge-branch MCP arguments: base"):
            mcp_args_to_cli_argv("merge-branch", {**merge_args, "base": "feat/tree"})
        self.assertEqual(subcommand_from_mcp_tool("bbx_merge_branch"), "merge-branch")

    def test_delegate_mcp_cli_rejects_reserved_parent(self):
        parent = "feat/plan"
        child = parent + "--dep-api"
        opening = dict(deputy_id="api", allow=["src/**"], goal="API", gate="true")
        for reserved in ("feat/plan--dep-update", "feat/plan--DEP-update"):
            with self.assertRaises(ValueError):
                mcp_args_to_cli_argv("delegate", dict(opening, repo="/repo", action="open", branch=reserved))
            with self.assertRaises(ValueError):
                mcp_args_to_cli_argv("delegate", dict(repo="/repo", action="abort", branch=reserved + "--dep-api"))
        for action, options in (("open", opening), ("shrink", {"allow": ["src/a"]}),
                                ("escalate", {}), ("takeover", {"draft_sha": "a" * 40}), ("abort", {})):
            with self.subTest(action=action):
                branch = parent if action == "open" else child
                args = dict(repo="/repo", action=action, branch=branch, **options)
                argv, payload = mcp_args_to_cli_argv("delegate", args)
                self.assertIsNone(payload)
                parsed = decode_bbx_namespace(self.parser.parse_args(argv))
                self.assertEqual((parsed.action, parsed.branch), (action, branch))
                flags, operands = parse_bbx_subcommand_args("delegate", argv[1:])
                self.assertIsNone(validate_bbx_subcommand_options("delegate", flags, positionals=operands))
        with self.assertRaises(ValueError):
            mcp_args_to_cli_argv("delegate", dict(opening, repo="/repo", action="open", branch=parent,
                                                  deputy_id="api--dep-nested"))
        for invalid in ("feat/plan", parent + "--dep-", parent + "--dep-api/sub"):
            with self.assertRaises(ValueError):
                mcp_args_to_cli_argv("delegate", dict(repo="/repo", action="abort", branch=invalid))


if __name__ == "__main__":
    unittest.main()
