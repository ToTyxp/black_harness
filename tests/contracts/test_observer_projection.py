"""Exercise the same public snapshots in Python and the standalone observer."""

from contextlib import redirect_stderr
from dataclasses import asdict
import io
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from typing import Annotated, Any, Optional
import unittest

from contracts.ports import ledger_contract, observer_contract as public, runner_contract, worktree_contract
from scripts import gen_observer_projection as generator
from vocab import parse_branch_ref, short_branch_name


class ProjectionTests(unittest.TestCase):
    def test_port_exports_are_frozen_public_types(self):
        for port, names in (
            (worktree_contract, ("ObserverRun", "ObserverMerge", "ObserverLease", "ObserverDelegation",
                                 "ObserverWorktreeStatus")),
            (ledger_contract, ("ObserverEvent", "ObserverUsage", "ObserverLedgerSnapshot")),
            (runner_contract, ("LiveTurnPublic", "PoolLivePublic")),
        ):
            for name in names:
                kind = getattr(public, name)
                self.assertIs(getattr(port, name), kind)
                self.assertTrue(kind.__dataclass_params__.frozen)
                self.assertIn(kind, generator.MODELS)

    def test_generator_rejects_unregistered_types(self):
        for kind in (str, int, float, Any, tuple[Any, ...], Optional[str], Annotated[int, "unknown"]):
            with self.subTest(kind=kind), self.assertRaises(TypeError):
                generator.projector(kind)

    def test_deterministic_write_and_read_only_check(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "projection.mjs"
            args = ["--path", str(path)]
            self.assertEqual(generator.main(["--write", *args]), 0)
            self.assertEqual(path.read_bytes(), generator.OUTPUT.read_bytes())
            self.assertEqual(generator.main(["--check", *args]), 0)
            path.write_bytes(b"stale")
            with redirect_stderr(io.StringIO()):
                self.assertEqual(generator.main(["--check", *args]), 1)
            self.assertEqual(path.read_bytes(), b"stale")

    def test_ledger_freezes_input_rows_and_rejects_private_fields(self):
        event = {"action": "probe"}
        usage = {"provider": "codex", "count": 1}
        snapshot = public.ObserverLedgerSnapshot(events=(event,), usage=(usage,))
        event.clear()
        usage.clear()
        self.assertEqual(snapshot.events, (public.ObserverEvent(action="probe"),))
        self.assertEqual(snapshot.usage, (public.ObserverUsage("codex", 1),))
        for row in ({"raw_diag": "secret"}, {"local_only": {}}, public.ObserverEvent(action={"private": 1})):
            with self.assertRaises(TypeError):
                public.ObserverLedgerSnapshot(events=(row,))

    def test_pool_drops_private_and_invalid_fields(self):
        snapshot = runner_contract.PoolLiveSnapshot(
            True, pid=123, snapshot_root="/private", error="secret", active_turns=1,
            live_turns=({"turn_id": "t", "step_count": 0, "pool_instance_id": "private",
                         "lease_id": "private", "session_id": "/secret", "effort": {"secret": 1},
                         "elapsed_sec": -1, "subagent_spawns": True, "tok_per_sec": float("inf")},
                        {"pid": 42}, {"step_count": 2**53}),
        )
        self.assertEqual(snapshot.to_public(), public.PoolLivePublic(
            True, active_turns=1, live_turns=(public.LiveTurnPublic(turn_id="t", step_count=0),),
        ))
        self.assertNotIn("private", json.dumps(asdict(snapshot.to_public())))

    def test_static_module_round_trip_and_injection(self):
        ts = "2026-01-02T03:04:05.123456+00:00"
        sha = "a" * 40
        branch = "feat/" + ("a" * 80 + "/") * 3 + "observer"
        target = parse_branch_ref(branch)
        child = short_branch_name(parse_branch_ref(branch + "--dep-b"))
        worktree = public.ObserverWorktreeStatus(
            runs=(public.ObserverRun("r", "交付", 0, 1, "run_active", ts),),
            merges=(public.ObserverMerge(ts, sha, "refs/heads/main", None, ("r",)),
                    public.ObserverMerge(ts, sha, target, None, ("r",))),
            leases=(public.ObserverLease("l", "ACTIVE", branch, "r", "s", 1),),
            delegations=(public.ObserverDelegation(
                "dep", 1, branch, child, "ABSORBED", ("src/**",), None, sha, sha, 0, 0,
            ),),
        )
        ledger = public.ObserverLedgerSnapshot(
            events=(public.ObserverEvent("evt", ts, "runner", "turn_failed", -1, True, "FAILED"),),
            usage=(public.ObserverUsage("agy", 1, 0, None, 3, None, 123),),
        )
        pool = public.PoolLivePublic(True, False, 1, (
            public.LiveTurnPublic("s", "t", 1, 1.5, "tool", "high", 0, None),
        ), 2.5, 1)
        data = {"status": {**asdict(worktree), **asdict(ledger)}, "pool": asdict(pool)}
        script = """
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { handleStatus, handlePoolLive } from './core.mjs';
import { projectObserverStatus, projectPoolLive } from './observer_projection.generated.mjs';
const {status, pool} = JSON.parse(readFileSync(0, 'utf8'));
function inject(input) {
  const copy = JSON.parse(JSON.stringify(input));
  const extras = { local_only: {}, raw_diag: 'secret', instance_id: 'private', pid: 3,
    snapshot_root: '/private', pool_instance_id: 'private', error: 'secret' };
  for (const rows of Object.values(copy).filter(Array.isArray)) {
    for (const row of rows) Object.assign(row, extras);
  }
  return Object.assign(copy, extras);
}
assert.deepEqual(projectObserverStatus(inject(status)), status);
assert.deepEqual(projectPoolLive(inject(pool)), pool);
process.env.BBX_RUNTIME_BIN = process.argv[1];
process.env.BBX_TEST_REPLY = JSON.stringify({ok: true, ...inject(status)});
assert.deepEqual(await handleStatus({workspaceUri: 'file:///workspace'}), {ok: true, status});
process.env.BBX_TEST_REPLY = JSON.stringify({ok: true, pool: inject(pool)});
assert.deepEqual(await handlePoolLive(), {ok: true, pool});
assert.throws(() => projectObserverStatus({runs: [], merges: []}), /INVALID_STATUS/);
assert.throws(() => projectPoolLive({running: 1}), /INVALID_STATUS/);
assert.throws(() => projectPoolLive({reachable: false}), /POOL_UNREACHABLE/);
assert.deepEqual(projectPoolLive({running: true, cache_hit_rate: 1.1, recent_tok_per_sec: Infinity,
  live_turns: [null, {lease_id: 'x'}, {step_count: -1}, {session_id: '/secret'},
               {turn_id: 'ok', subagent_spawns: 2 ** 53, elapsed_sec: NaN, tok_per_sec: null}]}),
  {running: true, live_turns: [{turn_id: 'ok', tok_per_sec: null}]});
const projected = projectObserverStatus({runs: [], merges: [], events: [{action: 'probe', exit_code: true}],
  delegations: [{generation: 0, child_branch: '../secret', parent_branch: 'feat/' + 'a'.repeat(81),
                 write_scope: [{}], open_child_leases: 0}]});
assert.deepEqual(projected.events, [{action: 'probe'}]);
assert.deepEqual(projected.delegations, [{open_child_leases: 0}]);
"""
        with TemporaryDirectory() as tmp:
            runtime = Path(tmp) / "bbx"
            runtime.write_text('#!/bin/sh\nprintf "%s" "$BBX_TEST_REPLY"\n')
            runtime.chmod(0o700)
            subprocess.run(["node", "--input-type=module", "-e", script, str(runtime)], check=True,
                           cwd=generator.OUTPUT.parent, input=json.dumps(data), text=True, timeout=10)
