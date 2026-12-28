"""Rollback discovery tied to the managed workspace and its append-only round history."""

from dataclasses import asdict, dataclass, replace
from hashlib import sha256
import os
from pathlib import Path

from contracts.ports.runner_contract import runner_authority_for
from contracts.primitives.json_strict import dumps_bytes_strict
from vocab import BbxError, parse_run_id, parse_slice_id

from . import _state


@dataclass(frozen=True)
class ContextLocator:
    repo: str
    run_id: str
    slice_id: str
    lease_id: str
    generation: int
    rebase_round: int | None = None
    binding: str | None = None


def _context_root(config, *, create=False):
    return _state.directory(config / "context-leases", create=create)


def _context_name(key):
    if not isinstance(key, str) or not key or "/" in key:
        raise BbxError("lease", "LEASE_MISMATCH", key)
    return key + ".json"


def scan(config):
    for path in sorted(_state.scan(_context_root(config), "*.json")):
        data = _state.read_json(path)
        if data is None:
            continue
        try:
            locator = ContextLocator(**data)
        except TypeError as exc:
            raise BbxError("rollback", "LEASE_MISMATCH", str(path)) from exc
        if (("binding" in data or "rebase_round" in data) and not isinstance(locator.binding, str)
                or path.name != _context_name(locator.lease_id) or type(locator.generation) is not int
                or locator.generation < 1 or not isinstance(locator.repo, str) or not os.path.isabs(locator.repo)
                or locator.rebase_round is not None and (type(locator.rebase_round) is not int or not locator.binding)):
            raise BbxError("rollback", "LEASE_MISMATCH", str(path))
        parse_run_id(locator.run_id)
        parse_slice_id(locator.slice_id)
        yield locator


def _proof(config, state, run, item, locator):
    info = state.common.stat()
    prior = []
    if locator.rebase_round is not None:
        prior = [(a["round_id"], a.get("lease_id"), a.get("generation"))
                 for a in item["rounds"][:locator.rebase_round - 1]]
    binding = [runner_authority_for(config), state.workspace_root.name, info.st_dev, info.st_ino,
               run["instance_id"], run["run_id"], item["slice_id"], locator.lease_id,
               locator.generation, locator.rebase_round, prior]
    return sha256(dumps_bytes_strict(binding, sort_keys=True)).hexdigest()


def _write(config, locator):
    root = _context_root(config, create=True)
    _state.sync_directory(config)
    _state.write_json(root / _context_name(locator.lease_id), asdict(locator))


def track(config, state, run, item, attempt, *, preregister=False):
    if attempt.get("runner_authority") != runner_authority_for(config):
        raise BbxError("lease", "LEASE_MISMATCH", item["slice_id"])
    config.mkdir(mode=0o700, parents=True, exist_ok=True)
    locator = ContextLocator(str(state.primary), run["run_id"], item["slice_id"],
                             attempt["lease_id"], attempt["generation"])
    if preregister:
        locator = replace(locator, rebase_round=len(item["rounds"]))
    _write(config, replace(locator, binding=_proof(config, state, run, item, locator)))


def _unpublished(run, key):
    # Dispatch requires the atomic publication of the lease and its round.
    for item in run["slices"].values():
        if any(a.get("lease_id") == key for a in item["rounds"]):
            return False
        if any(item.get(field, {}).get("lease_id") == key for field in ("lease", "recovery")):
            return False
    if (run["pending_landing"] or {}).get("lease_id") == key:
        return False
    if "request" in run and any(ticket["lease_id"] == key for ticket in run["request"]["receipt"]["tickets"]):
        return False
    return not any(row["lease_id"] == key for row in run.get("publication_leases", ()))


def validate(config, state, run, locator, primary):
    key = locator.lease_id
    item = run["slices"].get(locator.slice_id)
    if (locator.repo != str(primary) or not item or item["slice_id"] != locator.slice_id
            or item["spec"]["instance_id"] != run["instance_id"]):
        raise BbxError("rollback", "LEASE_MISMATCH", key)
    # Path-only records still require a matching durable round and runner authority.
    if locator.binding is not None and locator.binding != _proof(config, state, run, item, locator):
        raise BbxError("rollback", "LEASE_MISMATCH", key)
    attempt = next((a for a in item["rounds"] if a.get("lease_id") == key), None)
    number = locator.rebase_round
    if number is not None:
        if (not 1 <= number <= len(item["rounds"]) + 1
                or attempt and attempt["round_id"] != f"r{number}"):
            raise BbxError("rollback", "LEASE_MISMATCH", key)
        if attempt is None and _unpublished(run, key):
            return None
    if (not attempt or type(attempt["generation"]) is not int or attempt["generation"] != locator.generation
            or attempt.get("runner_authority") != runner_authority_for(config)):
        raise BbxError("rollback", "LEASE_MISMATCH", key)
    return attempt


def relocate(config, state, old_common):
    """Run under the proven workspace binding before committing its new path."""
    old = Path(old_common).parent
    for locator in scan(config):
        if locator.repo != str(old):
            continue
        with state.run_lock(locator.run_id), state.slice_lock(locator.run_id, locator.slice_id):
            run = state.run(locator.run_id)
            validate(config, state, run, locator, old)
            binding = _proof(config, state, run, run["slices"][locator.slice_id], locator)
            _write(config, replace(locator, repo=str(state.primary), binding=binding))


def forget(config, key):
    root = _context_root(config)
    try:
        (root / _context_name(key)).unlink()
    except FileNotFoundError:
        return
    _state.sync_directory(root)
