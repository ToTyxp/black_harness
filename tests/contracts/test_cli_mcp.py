"""MCP argument transport and cancellation margins."""

from dataclasses import replace
import json
from math import ceil
from unittest import TestCase

from contracts.cli.cli_contract import (
    MCP_CHILD_TERM_GRACE_SEC, MCP_SHUTDOWN_GRACE_SEC, derive_mcp_timeouts,
    extract_mcp_host_path_access, mcp_args_to_cli_argv,
)
from contracts.policies.model_policy import DETACH_TIMEOUT_SEC, STALLED_DETACH_TIMEOUT_SEC, get_worker_context_policy
from contracts.policies.review_policy import GateExecutionPolicy, get_gate_execution_policy
from contracts.ports.worktree_contract import VERIFY_TIMEOUT_SEC


class McpTransportTests(TestCase):
    def test_wait_preserves_omitted_and_explicit_timeouts(self):
        args = {"repo": "/repo", "branch": "feat/test"}
        self.assertEqual(mcp_args_to_cli_argv("wait", args),
                         (["wait", "--branch=feat/test", "--", "/repo"], None))
        for value in (30, 30.5, "12.50"):
            with self.subTest(value=value):
                argv, payload = mcp_args_to_cli_argv("wait", {**args, "timeout_sec": value})
                self.assertEqual(argv, ["wait", "--branch=feat/test", f"--timeout-sec={value}", "--", "/repo"])
                self.assertIsNone(payload)

    def test_consult_default_repo_and_prompt_transport(self):
        for args in ({"prompt_text": "问"}, {"prompt_text": "问", "repo": "."}):
            self.assertEqual(mcp_args_to_cli_argv("consult", args, stdin_threshold_bytes=2),
                             (["consult", "--prompt-text=-", "--", "."], "问"))
            self.assertEqual(extract_mcp_host_path_access("consult", args), [(".", False)])
        args = {"repo": "/repo", "prompt": "/q", "multi_agent": True}
        self.assertEqual(mcp_args_to_cli_argv("consult", args),
                         (["consult", "--prompt=/q", "--multi-agent", "--", "/repo"], None))
        self.assertEqual(extract_mcp_host_path_access("consult", args), [("/repo", False), ("/q", False)])
        for invalid in ({}, {"prompt": "relative"}, {**args, "prompt_text": "q"}, {**args, "effort": "bad"},
                        {**args, "model": "override"}, {**args, "out": "/out"}, {**args, "repo": "relative"}):
            with self.subTest(args=invalid), self.assertRaises(ValueError):
                mcp_args_to_cli_argv("consult", invalid)

    def test_large_patch_stays_off_argv(self):
        patch = {"context_refs": [f"目录/{i}.py" for i in range(12000)]}
        arguments = {
            "repo": "/repo", "run_id": "run", "slice_id": "slice", "patch": patch,
        }
        argv, stdin = mcp_args_to_cli_argv("update-spec", arguments)
        self.assertEqual(argv, ["update-spec", "--patch=-", "--", "/repo", "run", "slice"])
        self.assertEqual(json.loads(stdin), patch)

        size = len(stdin.encode("utf-8"))
        inline, payload = mcp_args_to_cli_argv("update-spec", arguments, stdin_threshold_bytes=size)
        self.assertIsNone(payload)
        self.assertIn(f"--patch={stdin}", inline)
        self.assertEqual(
            mcp_args_to_cli_argv("update-spec", arguments, stdin_threshold_bytes=size - 1),
            (argv, stdin),
        )


class McpDeadlineTests(TestCase):
    def test_serial_deadlines_and_snapshot_call(self):
        call = 601 + VERIFY_TIMEOUT_SEC + 25 + 10 + 5 + 30
        self.assertEqual(derive_mcp_timeouts(600.01, worker_context=None, gate_policy=None), (call, call + 30))
        self.assertEqual(derive_mcp_timeouts(
            600, 300, worker_context=None, gate_policy=None, startup_sec=1.5, catalog_sec=2, detach_sec=3,
        ), (937, 967))
        for key in ("startup_sec", "catalog_sec", "detach_sec"):
            for bad in (False, 0, -1, float("nan"), float("inf")):
                with self.subTest(key=key, bad=bad), self.assertRaises(ValueError):
                    derive_mcp_timeouts(**{key: bad})

    def test_worker_conversation_deadline(self):
        call = 5 * (1200 + 25 + 10 + 5) + VERIFY_TIMEOUT_SEC + 30
        self.assertEqual(derive_mcp_timeouts(), (call, call + 30))
        context = replace(get_worker_context_policy(), max_context_rounds=2)
        self.assertEqual(derive_mcp_timeouts(
            600, 300, worker_turn_sec=601, worker_context=context, gate_policy=None,
        ), (2253, 2283))
        self.assertEqual(derive_mcp_timeouts(600, 300, worker_turn_sec=601, worker_context=context),
                         (3670, 3700))
        for invalid in (-1, True, 1.5):
            with self.assertRaises(ValueError):
                derive_mcp_timeouts(worker_context=replace(context, max_context_rounds=invalid))

    def test_gate_budget_can_exceed_worker_conversation(self):
        gate = GateExecutionPolicy(10, 5000, 4000, 2)
        self.assertEqual(derive_mcp_timeouts(600.01, gate_policy=gate), (9671, 9701))
        self.assertEqual(derive_mcp_timeouts(600, 9500, worker_context=None, gate_policy=gate),
                         (10170, 10200))

    def test_invalid_gate_policy(self):
        gate = get_gate_execution_policy()
        for invalid in (False, {}, replace(gate, idle_timeout_sec=gate.wall_timeout_sec + 1)):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                derive_mcp_timeouts(gate_policy=invalid)
        for key in vars(gate):
            for value in (True, 0, -1, 1.5, "2"):
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    derive_mcp_timeouts(gate_policy=replace(gate, **{key: value}))

    def test_shutdown_allows_child_to_finish_detach(self):
        self.assertEqual((DETACH_TIMEOUT_SEC, STALLED_DETACH_TIMEOUT_SEC), (5.0, 30.0))
        self.assertEqual(MCP_CHILD_TERM_GRACE_SEC, DETACH_TIMEOUT_SEC + 4.0)
        self.assertEqual(MCP_SHUTDOWN_GRACE_SEC, ceil(MCP_CHILD_TERM_GRACE_SEC) + 5)
