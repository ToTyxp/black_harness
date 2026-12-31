"""Subprocess checks for hook bootstrap, parser output ownership and operator guidance."""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

from assembly import egress
from contracts.cli import cli_contract as cli
from contracts.primitives.json_strict import loads_strict


ROOT = Path(__file__).resolve().parents[2]
POLICIES = ('guard-policy.json', 'model-policy.json', 'review-policy.json')

# MCP deliberately sends argparse text through the diagnostic port. Check the
# actual writer in the child so identical text from argparse itself fails too.
_CHECK_WRITERS = '''
import importlib
import sys

class CheckedStream:
    def __init__(self, stream, port):
        self.stream = stream
        self.port = port

    def __getattr__(self, name):
        return getattr(self.stream, name)

    def write(self, text):
        caller = sys._getframe(1)
        writer = (caller.f_globals['__name__'], caller.f_code.co_name)
        if writer != ('assembly.egress', self.port):
            raise AssertionError(('unexpected stream writer', writer, self.port))
        return self.stream.write(text)

entry, port = sys.argv[1:3]
sys.argv = [entry, *sys.argv[3:]]
sys.stdout = CheckedStream(sys.stdout, port)
sys.stderr = CheckedStream(sys.stderr, port)
raise SystemExit(importlib.import_module('assembly.' + entry).main())
'''


class FailClosedTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.env = {
            'HOME': str(self.home), 'PATH': os.defpath,
            'BBX_CONFIG_DIR': str(self.home / 'config'),
            'BBX_LOG_DIR': str(self.home / 'logs'),
            'PYTHONUTF8': '1', 'LC_ALL': 'C',
        }

    def _run(self, root, *args, stdin=b''):
        return subprocess.run(
            [sys.executable, '-B', '-s', *args], cwd=root, env=self.env,
            input=stdin, capture_output=True, timeout=30, check=False,
        )

    def _frame(self, data):
        self.assertTrue(data.endswith(b'\n'), data)
        self.assertEqual(data.count(b'\n'), 1, data)
        frame = loads_strict(data)
        self.assertIsInstance(frame, dict)
        return frame

    def _deny(self, result):
        self.assertEqual(result.stderr, b'')
        self.assertEqual(result.returncode, 0)
        self.assertTrue(result.stdout.isascii(), result.stdout)
        frame = self._frame(result.stdout)
        self.assertEqual(frame['decision'], 'deny')
        self.assertTrue(frame['reason'].startswith('HOOK_FAIL_CLOSED: '), frame)
        return frame['reason']

    def test_pre_tool_use_denies_corrupt_policy_snapshots(self):
        snapshot = self.home / '快照'
        for package in ('assembly', 'boxes', 'contracts', 'vocab'):
            shutil.copytree(ROOT / package, snapshot / package,
                            ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        originals = {name: (ROOT / name).read_bytes() for name in POLICIES}
        for name, content in originals.items():
            (snapshot / name).write_bytes(content)

        def pre_tool_use(data):
            return self._run(snapshot, 'assembly/runtime_hook.py', '--event', 'PreToolUse', stdin=data)

        # A complete snapshot reaches request validation. Missing imports or
        # unrelated construction failures must not satisfy the corruption cases.
        self.assertIn('Missing toolCall', self._deny(pre_tool_use(b'{}')))
        request = b'{"toolCall":{"name":"read_file","args":{"AbsolutePath":"/tmp/example"}}}'
        for broken in [*((name,) for name in POLICIES), POLICIES]:
            with self.subTest(broken=broken):
                for name, content in originals.items():
                    (snapshot / name).write_bytes(b'{"invalid":' if name in broken else content)
                reason = self._deny(pre_tool_use(request))
                self.assertRegex(reason, r'^HOOK_FAIL_CLOSED: (runtime import|PreToolUse) failed \(')

    def test_invalid_arguments_use_only_the_designated_port(self):
        invalid = '--invalid-参数'
        cases = (
            ('bbx_cli', 'emit_cli_receipt', ('status', invalid)),
            ('bbx_mcp', 'emit_diag_stderr', ('--protocol-version', 'unsupported-version')),
            ('runtime_hook', 'emit_hook_json', ('--event', 'PreToolUse', invalid)),
            ('codex_hook', 'emit_hook_json', ('--event', 'PreToolUse', '--repo', str(self.home), invalid)),
            ('codex_project', 'emit_diag_stderr', ('invalid-action', str(self.home))),
            ('bbx_job_host', 'emit_diag_stderr', (str(self.home), 'private-receipt', invalid)),
        )
        for entry, port, argv in cases:
            with self.subTest(entry=entry):
                result = self._run(ROOT, '-c', _CHECK_WRITERS, entry, port, *argv)
                if entry == 'runtime_hook':
                    self.assertIn(invalid, self._deny(result))
                    continue
                self.assertEqual(result.returncode, 0 if entry == 'codex_hook' else 2,
                                 (result.stdout, result.stderr))
                if port == 'emit_diag_stderr':
                    self.assertEqual(result.stdout, b'')
                    if entry == 'bbx_mcp':
                        self.assertIn(b'unsupported-version', result.stderr)
                        self.assertNotIn(b'Traceback', result.stderr)
                        continue
                    diag = self._frame(result.stderr)
                    if entry == 'bbx_job_host':
                        self.assertEqual(diag, {'code': 'INVALID_ARGUMENTS', 'lease_id': 'REDACTED'})
                    else:
                        self.assertIs(diag['ok'], False)
                        self.assertIn('invalid-action', diag['error'])
                else:
                    self.assertEqual(result.stderr, b'')
                    frame = self._frame(result.stdout)
                    if entry == 'codex_hook':
                        hook = frame['hookSpecificOutput']
                        self.assertEqual(hook['hookEventName'], 'PreToolUse')
                        self.assertEqual(hook['permissionDecision'], 'deny')
                        self.assertTrue(hook['permissionDecisionReason'])
                    else:
                        self.assertIs(frame['ok'], False)
                        self.assertEqual(frame['code'], 'INVALID_ARGUMENTS')
                        self.assertEqual(frame['exit_code'], result.returncode)
                        self.assertIn(invalid, frame['error'])


class OutputGuidanceTests(unittest.TestCase):
    def _paragraph(self, document, *terms):
        for line in document.splitlines():
            if all(term in line for term in terms):
                return line
        self.fail(f'Missing related terms in one paragraph: {terms!r}')

    def test_runtime_surface_matches_public_output_contract(self):
        surface = (ROOT / 'docs/architecture/runtime-surface.md').read_text(encoding='utf-8')
        self.assertEqual(cli.CLI_CONTRACT_VERSION, '16.0')
        self._paragraph(surface, 'CLI_CONTRACT_VERSION', '不匹配', '拒绝')
        self._paragraph(surface, 'Owns:', '`assembly/egress.py`')
        ports = {
            'emit_cli_receipt': 'CLI 回执', 'emit_mcp_frame': 'MCP 帧',
            'emit_hook_json': '钩子 JSON', 'write_output_file': '用户文件',
            'emit_diag_stderr': '诊断',
        }
        self.assertCountEqual(egress.EGRESS_PORTS, ports.keys())
        for name in ports:
            self.assertTrue(callable(getattr(egress, name)))
        self._paragraph(surface, 'egress.py', '独占', 'stdout', '五个端口', *ports.values())
        self.assertEqual(cli.OUTPUT_FAMILIES, ('observe', 'control', 'delivery', 'turn', 'error'))
        self.assertEqual(set(cli.RECEIPT_SPECS), set(cli.BBX_SUBCOMMANDS) | {'error'})
        self._paragraph(surface, 'egress.py', 'encode_cli_receipt', 'command', 'RECEIPT_SPECS',
                        '单遍', '同名', *cli.OUTPUT_FAMILIES)
        self._paragraph(surface, 'bbx_job_host', 'IPC', 'compact_submit_result', 'restore_submit_result', '无损')
        self._paragraph(surface, 'MCP_OUTPUT_LIMIT_BYTES', '换行', 'UTF-8', 'truncated', 'evidence_incomplete')
        self._paragraph(surface, 'ISSUES_FOUND', '截断', '禁计为通过')
        self._paragraph(surface, 'bbx_status', '`branch`', '`branches`', 'history=true', 'CLI')

    def test_workflows_and_lead_agree_on_status_and_receipt_states(self):
        conductor = ROOT / 'boxes/conductor'
        workflows = (conductor / 'rules/WORKFLOWS.md').read_text(encoding='utf-8')
        lead = (conductor / 'agents/bbx-squad-lead.md').read_text(encoding='utf-8')
        parser = cli.build_bbx_parser
        self.assertTrue(callable(parser))
        self._paragraph(workflows, 'bbx status <repo>', '--branch')
        self._paragraph(workflows, 'bbx status <repo>', '--history')
        self._paragraph(workflows, '`branch`', '`run_id`', '`probe=true`', '`stats=true`',
                        '互斥', '末轮', 'history=true')
        self._paragraph(workflows, '`tickets`', '`lease_id`', '`slice_id`', '`branch`', '`instance_id`', '`state`')
        self._paragraph(workflows, 'bbx_exec', '`out`', '`raw_text`')
        self._paragraph(workflows, 'bbx_consult', '`out`', '`partial_out`')
        for name, text in (('WORKFLOWS', workflows), ('squad-lead', lead)):
            with self.subTest(document=name):
                self._paragraph(text, 'bbx_status(repo, branch=', '点查')
                self._paragraph(text, '末轮', 'history=true')
                self._paragraph(text, '`request_id`', '`run_id`', '`tickets`', '原票续等', '禁换号')
                self._paragraph(text, '`UNKNOWN`', '保留写占位', '`pool_instance_id`', '`thread_id`',
                                '`turn_id`', '停止确认', '`binding`', '禁', '重派', '复用工作区')
                # Scope the evidence to its own state, even when both states share a line.
                absorbed = self._paragraph(text, '`ABSORBED`', '核销')
                clause = absorbed.split('`ABSORBED`', 1)[1].split('。', 1)[0]
                for field in ('lease_id', 'landed_oid', 'group_lease_ids', 'group_landed_oid'):
                    self.assertIn(f'`{field}`', clause)
                escalated = self._paragraph(text, '`ESCALATED`', '`failure_attribution`')
                clause = escalated.split('`ESCALATED`', 1)[1].split('。', 1)[0]
                for field in ('local_verify', 'join_verify', 'failure_attribution'):
                    self.assertIn(f'`{field}`', clause)
                review = self._paragraph(text, '`reviewed_sha`', '`out`', 'evidence_incomplete=true',
                                         '完整回执', '归档', '禁凭', '预览')
                self.assertNotIn('`out_path`', review)
                self._paragraph(text, '`hotspot_advisories`', '非空')
                self._paragraph(text, '`PASS`', 'intent_aligned == true', 'reviewed_sha == verified_sha == HEAD')
                self.assertNotRegex(text, re.compile(r'`(?:main_base_sha|out_path)`'))
