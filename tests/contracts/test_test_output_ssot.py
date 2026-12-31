"""Repository and source-level regression tests for the output ownership gate."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from scripts.checks import check_output_ssot as gate


ROOT = Path(__file__).resolve().parents[2]
EGRESS = 'assembly/egress.py'
CODEC = 'contracts/cli/receipt_contract.py'
GRAMMAR = 'contracts/cli/_cli_grammar.py'


class OutputSourceTests(unittest.TestCase):
    def reject(self, path, source, message):
        issues = list(gate.findings(path, source))
        self.assertTrue(any(message in row.invariant for row in issues), issues)
        for row in issues:
            self.assertEqual(row.file, path)
            self.assertGreater(row.line, 0)
            self.assertTrue(row.prescription)

    def test_stream_access_including_aliases_and_original_streams(self):
        for source, message in (
            ('sys.stdout.flush()', 'sys.stdout'),
            ('import sys as system\nstream = system.__stdout__', 'sys.__stdout__'),
            ('alias = sys\nalias.stderr.write(text)', 'sys.stderr'),
            ('getattr(sys, "__stderr__")', 'sys.__stderr__'),
            ('from sys import stdout as stream', 'direct import of sys.stdout'),
            ('from sys import stderr', 'direct import of sys.stderr'),
            ('print(text)', 'print bypasses'),
            ('from builtins import print as log\nlog(text)', 'print bypasses'),
            ('log = print\nlog(text, file=sys.stderr)', 'print bypasses'),
        ):
            with self.subTest(source=source):
                self.reject('boxes/example.py', source, message)
        safe = 'result.stdout, child.stderr, sys.stdin\n# print(sys.stdout)\ntext = "sys.stderr"'
        self.assertEqual(list(gate.findings('contracts/example.py', safe)), [])

    def test_runner_diagnostic_exception_is_path_and_stream_specific(self):
        for name in ('daemon', 'transport'):
            path = f'boxes/codex_runner/{name}.py'
            with self.subTest(path=path):
                for source in ('print(msg, file=sys.stderr)', 'sys.__stderr__.flush()',
                               'from sys import stderr as err\nprint(msg, file=err)'):
                    self.assertEqual(list(gate.findings(path, source)), [])
                self.reject(path, 'print(msg)', 'print bypasses')
                self.reject(path, 'print(msg, file=log)', 'print bypasses')
                self.reject(path, 'sys.stdout.write(msg)', 'sys.stdout')
                self.reject(path, 'from sys import __stdout__', 'direct import')
        self.reject('boxes/other/daemon.py', 'sys.stderr.flush()', 'sys.stderr')

    def test_all_six_entries_control_both_help_and_errors(self):
        prefix = 'from argparse import ArgumentParser as Parser\nclass Controlled(Parser):\n'
        error = '    def error(self, message): raise ValueError(message)\n'
        for entry in ('bbx_cli', 'bbx_mcp', 'runtime_hook', 'codex_hook', 'codex_project', 'bbx_job_host'):
            path = f'assembly/{entry}.py'
            with self.subTest(entry=entry):
                self.reject(path, 'argparse.ArgumentParser(add_help=False)', 'bare ArgumentParser')
                self.reject(path, 'from argparse import ArgumentParser as P\nP()', 'bare ArgumentParser')
                for body in ('    pass\nControlled(add_help=False)', error + 'Controlled()',
                             error + 'Controlled(add_help=False)\nControlled(add_help=True)'):
                    self.reject(path, prefix + body, 'inherits ArgumentParser output')
                for body in ('    def _print_message(self, message, file=None): emit(message)\nControlled()',
                             error + 'Controlled(add_help=False)',
                             error + '    def __init__(self): super().__init__(add_help=False)\nControlled()'):
                    self.assertEqual(list(gate.findings(path, prefix + body)), [])

    def test_encoder_call_ownership_and_explicit_keyword(self):
        for source in ('codec.encode_cli_receipt(data, command="run")',
                       'from codec import encode_cli_receipt as encode\nencode(data, command="run")',
                       'encode = codec.encode_cli_receipt\nencode(data, command="run")',
                       'getattr(codec, "encode_cli_receipt")(data, command="run")'):
            with self.subTest(source=source):
                self.reject('assembly/bbx_cli.py', source, 'egress ownership')
        source = (ROOT / EGRESS).read_text(encoding='utf-8')
        self.assertEqual(list(gate.findings(EGRESS, source)), [])
        for args in ('data', 'data, "cli", "run"', 'data, **options'):
            self.reject(EGRESS, source + f'\nencode_cli_receipt({args})', 'explicit command=')
        self.reject(EGRESS, source.replace('encode_cli_receipt', 'other_encoder'), 'missing encode_cli_receipt')

    def test_port_registry_matches_actual_public_writers(self):
        source = (ROOT / EGRESS).read_text(encoding='utf-8')
        self.assertEqual(list(gate.findings(EGRESS, source + '\ndef inspect_frame(): sys.stdout.flush()')), [])
        for extra in ('def leak(): sys.stdout.write(text)', 'async def leak(): path.write_bytes(data)',
                      'def leak(): atomic_write_json(path, data)', 'def leak(): print(text)',
                      'def leak(): os.replace(temp, path)', 'def leak(): sys.stderr.writelines(lines)',
                      'EGRESS_PORTS = ()'):
            with self.subTest(extra=extra):
                self.reject(EGRESS, source + '\n' + extra, 'EGRESS_PORTS mismatch')
        self.reject(EGRESS, source.replace('def emit_hook_json(', 'def _emit_hook_json('), 'EGRESS_PORTS mismatch')
        self.reject(EGRESS, source.replace('"emit_hook_json"', '"emit_hook_json", "emit_hook_json"'),
                    'EGRESS_PORTS mismatch')
        sixth = source.replace('"emit_hook_json"', '"emit_hook_json", "leak"') + '\ndef leak(): path.write_text(text)'
        self.reject(EGRESS, sixth, 'EGRESS_PORTS mismatch')


class OutputRepositoryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        for name in (GRAMMAR, CODEC, EGRESS):
            self.write(name, (ROOT / name).read_text(encoding='utf-8'))
        self.codec = (self.root / CODEC).read_text(encoding='utf-8')

    def write(self, name, source):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding='utf-8')

    def mutate(self, old, new, expected):
        self.assertIn(old, self.codec)
        self.write(CODEC, self.codec.replace(old, new))
        issues = gate.check(self.root)
        self.assertTrue(any(row.file == CODEC and expected in row.invariant for row in issues), issues)

    def test_real_tables_allow_nested_review_and_probe_fields(self):
        self.assertEqual(gate.check(self.root), [])
        self.write('boxes/safe.py', 'child.stdout, child.stderr\n# print(sys.stdout)')
        self.write('tests/outside.py', 'print(sys.stdout)')
        self.assertEqual(gate.check(self.root), [])

    def test_all_layers_scanned_and_findings_sorted(self):
        files = [f'{layer}/example.py' for layer in ('vocab', 'contracts', 'boxes', 'assembly')]
        for name in files:
            self.write(name, 'import sys as s\ns.stdout.flush()\nprint(1)')
        self.assertEqual([(row.file, row.line) for row in gate.check(self.root)],
                         [(name, line) for name in sorted(files) for line in (2, 3)])

    def test_missing_symlinked_and_unreadable_sources_fail_closed(self):
        (self.root / EGRESS).unlink()
        (self.root / EGRESS).symlink_to(ROOT / EGRESS)
        (self.root / GRAMMAR).unlink()
        self.write(CODEC, 'RECEIPT_SPECS = {')
        issues = gate.check(self.root)
        self.assertEqual({row.file for row in issues if 'missing output contract' in row.invariant},
                         {EGRESS, GRAMMAR})
        self.assertTrue(any(row.file == CODEC and row.prescription == 'repair source' for row in issues))
        (self.root / CODEC).write_bytes(b'\xff')
        self.assertTrue(any(row.file == CODEC for row in gate.check(self.root)))
        self.assertEqual(next(gate.findings('boxes/bad.py', 'print(')).prescription, 'repair Python syntax')

    def test_closed_families_and_exact_grammar_coverage(self):
        for old, new, message in (
            ('("observe", "control",', '("control", "observe",', 'OUTPUT_FAMILIES mismatch'),
            ('"status": _spec("observe"', '"status": _spec("sixth"', 'invalid family'),
            ('_spec("observe",', '_spec("control",', 'family coverage mismatch'),
            ('ReceiptSpec("error",', 'ReceiptSpec("turn",', 'invalid family'),
            ('"error": ERROR_SPEC,', '', 'coverage mismatch'),
            ('"error": ERROR_SPEC,', '"error": ERROR_SPEC, "extra": ERROR_SPEC,', 'coverage mismatch'),
            ('"error": ERROR_SPEC,', '"error": ERROR_SPEC, "error": ERROR_SPEC,', 'duplicate table key'),
            ('"error": ERROR_SPEC,', '"error": build_dynamic_spec(),', 'cannot resolve receipt declarations'),
        ):
            with self.subTest(new=new):
                self.mutate(old, new, message)
        self.write(CODEC, self.codec)
        self.write(GRAMMAR, 'BBX_SUBCOMMANDS = {"status": None}')
        self.assertTrue(any('coverage mismatch' in row.invariant for row in gate.check(self.root)))

    def test_public_failure_and_shared_spreads_are_checked_at_top_level(self):
        for command in ('wait', 'run', 'reverify'):
            with self.subTest(command=command):
                anchor = f'"{command}": _spec("delivery",'
                self.mutate(anchor, f'"{command}": _spec("delivery", _keys("verify")), "extra": _spec("delivery",',
                            f'{command}.verify')
        for key in ('out_path', 'main_base_sha'):
            self.mutate('failure=_REVIEW_FAILURE', f'failure={{**_REVIEW_FAILURE, "{key}": None}}', f'review.{key}')
        for key in ('metrics', 'usage', 'token_usage', 'preflight_gate_ms', 'review_llm_ms', 'billing',
                    'ticket_defaults', 'binding', 'ledger_event_id', 'findings', 'slice_dispositions'):
            with self.subTest(key=key):
                self.mutate('**(failure or {})', f'**(failure or {{}}), "{key}": None', f'status.{key}')
        self.mutate('_ROUND = _keys("ok ', '_ROUND = _keys("ok metrics ', 'reverify.metrics')
        self.mutate('_ERROR = _keys("ok ', '_ERROR = _keys("ok metrics ', 'error.metrics')
        self.mutate('_STATUS = _keys(', '_STATUS = _keys(names="metrics", ', 'status.metrics')
