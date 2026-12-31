"""Exercise paired CLI/MCP frames, ticket transport and source-side status I/O."""

from dataclasses import asdict
import os
from pathlib import Path
from typing import get_args
import unittest
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine
from contracts.cli.cli_contract import (
    MCP_EXPOSED_SUBCOMMANDS, RECEIPT_SPECS, compact_submit_result, encode_cli_receipt, restore_submit_result,
)
from contracts.ports.worktree_contract import LeaseState, LeaseTicket, SubmitResult, TicketBinding
from contracts.primitives.json_strict import loads_strict
from tests.contracts._occ_test_base import OccTestBase
from vocab import BbxError, MERGES_SUBDIR, RUN_LOCKS_SUBDIR


class PairedReceiptTests(unittest.TestCase):
    def assert_projection(self, cli, mcp, path=()):
        self.assertIs(type(mcp), type(cli), path)
        if isinstance(mcp, dict):
            self.assertLessEqual(mcp.keys(), cli.keys(), path)
            for key, value in mcp.items():
                self.assert_projection(cli[key], value, (*path, key))
        elif isinstance(mcp, list):
            self.assertEqual(len(mcp), len(cli), path)
            for index, value in enumerate(mcp):
                self.assert_projection(cli[index], value, (*path, index))
        else:
            self.assertEqual(mcp, cli, path)

    def pair(self, command, payload):
        cli = loads_strict(encode_cli_receipt(payload, command=command))
        frame = encode_cli_receipt(payload, 'mcp', command=command)
        self.assertTrue(frame.endswith(b'\n'))
        self.assertLess(len(frame), 15_000)
        mcp = loads_strict(frame)
        self.assertNotIn('truncated', mcp)
        self.assert_projection(cli, mcp)
        return mcp

    def test_all_exposed_tools_preserve_same_path_controls_on_success_and_failure(self):
        sha = 'a' * 40
        cases = {
            'branch': {'branch': 'feat/demo', 'instance_id': 'i', 'contract': {'goal': '交付'}},
            'delegate': {'delegation_id': 'd', 'parent_instance_id': 'p', 'child_instance_id': 'c',
                         'generation': 2, 'child_branch': 'child', 'parent_branch': 'parent'},
            'submit': {'request_id': 'q', 'run_id': 'r', 'tickets': [{'lease_id': 'l', 'state': 'ACTIVE'}]},
            'wait': {'lease_id': 'l', 'state': 'ABSORBED', 'group_lease_ids': ['l'], 'landed_oid': sha},
            'abort': {'lease_id': 'l', 'state': 'ABORTED', 'generation': 2},
            'review': {'verdict': 'PASS', 'intent_aligned': True, 'reviewed_sha': sha, 'out': 'review.json',
                       'hotspot_advisories': ['check scope']},
            'exec': {'out': 'answer.txt', 'session_id': 's'},
            'consult': {'raw_text': '答复', 'out': 'consult.txt'},
            'merge-main': {'main_after': sha, 'verified_sha': sha, 'run_ids': ['r']},
            'merge-branch': {'parent_after': sha, 'merged_child': {'child_ref': 'child', 'verified_sha': sha}},
            'status': {'branches': [{'branch': 'feat/demo', 'latest_review': {'out_path': 'report.json',
                                                                            'intent_aligned': False}}]},
            'run': {'slice_id': 'a', 'round_id': 'r1', 'staged': False, 'turn': {'session_id': 's'}},
            'land-batch': {'slice_heads': {'metrics': sha, 'verify': sha}, 'partial': False, 'advanced': False},
            'update-spec': {'run_id': 'r', 'slice_id': 'a', 'spec_version': 2, 'missing': ['intent']},
            'reverify': {'slice_id': 'a', 'local_verify': {'ok': True, 'exit_code': 0, 'vacuous': False}},
        }
        self.assertEqual(len(cases), 15)
        self.assertCountEqual(cases, MCP_EXPOSED_SUBCOMMANDS)
        self.assertEqual(set(cases), {key for key, spec in RECEIPT_SPECS.items() if not spec.cli_only} - {'error'})
        for command, controls in cases.items():
            for ok in (True, False):
                with self.subTest(command=command, ok=ok):
                    expected = {'ok': ok, 'preflight_event_id': 'event', **controls}
                    if not ok:
                        expected.update(phase=command, code='FAILED', error='failure', exit_code=1)
                    payload = {**expected, 'metrics': {'input_tokens': 100}, 'ledger_event_id': 'private',
                               'future_field': 'unpublished', 'verify': {'ok': False}, 'out_path': 'archive'}
                    self.assertEqual(self.pair(command, payload), expected)

    def test_identifiers_survive_at_each_dynamic_depth(self):
        heads = {'metrics': 'a' * 40, 'verify': 'b' * 40}
        verify = {'ok': False, 'output_tail': 'failed', 'vacuous': False}
        diagnostics = {sid: {'reason': sid, 'verify': verify, 'metrics': 42} for sid in heads}
        landing = {'slice_heads': heads, 'conflict_diagnostics': diagnostics}
        slices = {sid: {'slice_id': sid, 'metrics': 42, 'verify': verify, 'rounds': [
            {'slice_id': sid, 'verify': verify, 'failure_attribution': {'probe_failure': {'verify': verify}}},
        ]} for sid in heads}
        run = self.pair('status', {'run': {'slices': slices, 'landed': landing, 'partial_landed': landing}})['run']
        self.assertEqual(set(run['slices']), set(heads))
        for sid in heads:
            self.assertEqual(run['slices'][sid], {'slice_id': sid, 'rounds': [
                {'slice_id': sid, 'failure_attribution': {'probe_failure': {'verify': verify}}},
            ]})
        for result in (run['landed'], run['partial_landed'], self.pair('land-batch', landing)):
            self.assertEqual(result['slice_heads'], heads)
            self.assertEqual(result['conflict_diagnostics'], {sid: {'reason': sid, 'verify': verify} for sid in heads})

    def test_sanitized_busy_repository_stays_under_fifteen_kilobytes(self):
        # Synthetic paths and IDs keep the sample independent of local runs and user data.
        branches = []
        for index in range(12):
            branches.append({'branch': f'feat/sample-{index}', 'instance_id': f'instance-{index}',
                             'head_sha': 'a' * 40, 'base_sha': 'b' * 40, 'goal': '交付示例',
                             'reviews': [{'summary': '历史记录' * 500}], 'main_base_sha': 'b' * 40,
                             'latest_review': {'round': 3, 'verdict': 'ISSUES_FOUND', 'intent_aligned': False,
                                               'reviewed_sha': 'a' * 40, 'out_path': f'reports/{index}.json',
                                               'diff_stat': 'detail' * 500},
                             'open_leases': [{'lease_id': f'l-{index}-{n}', 'slice_id': f's-{n}',
                                              'state': 'ACTIVE', 'write_scope': ['src/**'] * 100}
                                             for n in range(4)]})
        payload = {'ok': True, 'branches': branches}
        self.assertGreater(len(encode_cli_receipt(payload, command='status')), 15_000)
        rows = self.pair('status', payload)['branches']
        for index, row in enumerate(rows):
            self.assertEqual(row['latest_review']['out_path'], f'reports/{index}.json')
            self.assertIs(row['latest_review']['intent_aligned'], False)
            self.assertEqual([lease['lease_id'] for lease in row['open_leases']], [f'l-{index}-{n}' for n in range(4)])
            self.assertNotIn('reviews', row)
            self.assertNotIn('diff_stat', row['latest_review'])
            self.assertTrue(all('write_scope' not in lease for lease in row['open_leases']))

    def test_ipc_and_public_tickets_across_lease_states(self):
        tickets = []
        for index, state in enumerate(get_args(LeaseState)):
            identity = dict(request_id='request', run_id='run', lease_id=f'lease-{index}', generation=index + 1,
                            slice_id=f'slice-{index}', instance_id=f'instance-{index}', attempt_id=f'attempt-{index}')
            binding = TicketBinding(**identity, pool_instance_id='pool', thread_id=f'thread-{index}', turn_id='turn')
            tickets.append(LeaseTicket(**identity, state=state, binding=binding, branch=f'feat/test-{index}'))
        result = SubmitResult('request', 'run', tuple(tickets), True, 'warning')
        wire = loads_strict(encode_cli_receipt(compact_submit_result(result), command='submit'))
        self.assertEqual(wire['ticket_defaults'], {})
        self.assertEqual(restore_submit_result(wire), result)
        self.assertEqual(loads_strict(encode_cli_receipt(result, command='submit'))['tickets'],
                         [asdict(ticket) for ticket in tickets])
        public = self.pair('submit', result)
        self.assertEqual(public, self.pair('submit', asdict(result)))
        self.assertNotIn('ticket_defaults', public)
        for ticket, row in zip(tickets, public['tickets']):
            self.assertEqual(row, dict(lease_id=ticket.lease_id, slice_id=ticket.slice_id, branch=ticket.branch,
                                       instance_id=ticket.instance_id, state=ticket.state))
        failed = self.pair('submit', {'ok': False, 'code': 'JOB_HOST_START_FAILED', 'tickets': tickets})
        for ticket, row in zip(tickets, failed['tickets']):
            self.assertEqual(row, {key: value for key, value in asdict(ticket).items()
                                   if key not in ('attempt_id', 'binding')})
        wire['tickets'][0]['generation'] = 0
        with self.assertRaises(BbxError):
            restore_submit_result(wire)

    def test_recovery_handles_visible_only_while_unknown(self):
        handles = dict(pool_instance_id='pool', thread_id='thread', turn_id='turn')
        for state in get_args(LeaseState):
            with self.subTest(state=state):
                identity = dict(state=state, lease_id='lease', generation=3)
                row = {**identity, **handles, 'binding': {'attempt_id': 'private'}}
                expected = {**identity, **(handles if state == 'UNKNOWN' else {})}
                status = self.pair('status', {'branches': [{'open_leases': [row]}]})
                self.assertEqual(status['branches'][0]['open_leases'], [expected])
                deputy = self.pair('delegate', {'ok': False, 'code': 'OPEN_CHILD_LEASES', 'open_child_leases': [row]})
                self.assertEqual(deputy['open_child_leases'], [expected])
                for command in ('wait', 'abort'):
                    ok = state in ('ABSORBED', 'ABORTED')
                    self.assertEqual(self.pair(command, {'ok': ok, **row}), {'ok': ok, **expected})


class StatusReadTests(OccTestBase):
    def setUp(self):
        super().setUp()
        self.engine = WorktreeOccEngine(self.unexpected_worker)
        self.state = self.repo_state
        self.run_path = self.state.subdir(RUN_LOCKS_SUBDIR, create=True) / 'batch.json'
        self.merge_path = self.state.subdir(MERGES_SUBDIR, create=True) / 'example.json'
        self.history_path = self.merge_path.with_suffix('.history')
        for path in (self.merge_path, self.history_path):
            path.write_text('{}', encoding='utf-8')

    def observed_status(self, **kwargs):
        with patch.object(os, 'open', wraps=os.open) as opened:
            result = self.engine.status(self.repo, **kwargs)
        paths = [Path(call.args[0]) for call in opened.call_args_list if call.args and
                 isinstance(call.args[0], (str, Path))]
        return result, [path for path in paths if path.parent.name in (RUN_LOCKS_SUBDIR, MERGES_SUBDIR)
                        and path.suffix in ('.json', '.history')]

    def test_empty_repository_skips_even_populated_history(self):
        self.state.save_run({'run_id': 'batch', 'target_ref': 'refs/heads/feat/stale', 'merged_verified_sha': self.base,
                             'planned_slices': [], 'slices': {}, 'child_wt': 'stale', 'goal': '', 'base_sha': self.base})
        for branch in (None, 'feat/missing'):
            with self.subTest(branch=branch), patch.object(type(self.state), 'recent_runs',
                                                          side_effect=AssertionError('unexpected history scan')):
                result, paths = self.observed_status(branch=branch, include_history=False)
                self.assertEqual(result, {'branches': []})
                self.assertEqual(paths, [])
        result, paths = self.observed_status(include_history=True)
        self.assertEqual((result['total_runs'], result['total_merges']), (1, 1))
        self.assertCountEqual(paths, [self.run_path, self.merge_path, self.history_path])

    def test_active_branch_reads_hot_run_once_and_missing_branch_reads_nothing(self):
        self.init(self.engine, 'metrics')
        with patch.object(type(self.state), 'recent_runs', side_effect=AssertionError('unexpected history scan')):
            for branch in (None, 'feat/delivery', 'feat/missing'):
                with self.subTest(branch=branch):
                    result, paths = self.observed_status(branch=branch, include_history=False)
                    self.assertEqual(set(result), {'branches'})
                    if branch == 'feat/missing':
                        self.assertEqual(result['branches'], [])
                        self.assertEqual(paths, [])
                    else:
                        self.assertEqual(len(result['branches']), 1)
                        self.assertEqual(paths, [self.run_path])

    def test_single_run_history_selection_preserves_stored_rounds(self):
        rounds = [{'round_id': 'r1'}, {'round_id': 'r2'}]
        slices = {sid: {'slice_id': sid, 'rounds': rounds} for sid in ('metrics', 'verify')}
        self.state.save_run({'run_id': 'batch', 'slices': slices})
        result, paths = self.observed_status(run_id='batch', include_history=False)
        self.assertEqual(paths, [self.run_path])
        self.assertEqual(result['run']['slices'], {sid: {'slice_id': sid, 'rounds': rounds[-1:]} for sid in slices})
        self.assertEqual(self.engine.status(self.repo, 'batch')['run']['slices'], slices)
