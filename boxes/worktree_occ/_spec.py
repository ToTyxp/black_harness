"""Normalize slice specifications and bind the frozen branch contract."""

from collections.abc import Mapping
from dataclasses import asdict
from math import isfinite

from contracts.policies.model_policy import WORKER_REASONING_EFFORTS, resolve_role_turn_policy, validate_role_effort
from contracts.ports.worktree_contract import SLICE_SPEC_FIELDS, SliceScope, SliceSpec
from contracts.primitives.batch_edits import parse_batch_edits, parse_context_ref
from contracts.primitives.path_rules import compile_scope, fold, scope_patterns
from vocab import HEADS_PREFIX, BbxError, parse_slice_id

from . import _git as g
from ._state import pending_landing
from .hooks.rules import check_path


def validate_contract(contract):
    resolve_role_turn_policy("worker", model=contract.frozen_model)
    if contract.max_effort is not None and contract.max_effort not in WORKER_REASONING_EFFORTS:
        raise ValueError("Invalid max_effort")
    for limit in (contract.max_attempts, contract.max_parallel):
        if limit is not None and (type(limit) is not int or limit < 1):
            raise ValueError("Attempt and parallel limits must be positive integers")
    deadline = contract.deadline_ts
    if deadline is not None and (type(deadline) not in (int, float) or not isfinite(deadline) or deadline <= 0):
        raise ValueError("Invalid deadline_ts")
    return contract


def _inline_edits(raw):
    """Include line numbers only for range edits in typed request fingerprints and persisted specs."""
    rows = []
    for edit in parse_batch_edits(raw):
        row = asdict(edit)
        if edit.start_line is None:
            del row["start_line"], row["end_line"]
        rows.append(row)
    return rows


def spec_fields(value):
    """Project persisted specs onto fields used by current workers and manifests."""
    projected = {key: item for key, item in value.items() if key in SLICE_SPEC_FIELDS}
    if "edits" in projected:
        try:
            projected["edits"] = _inline_edits(projected["edits"])
        except ValueError as exc:
            raise BbxError("state", "BAD_STATE_RECORD", str(exc)) from exc
    return projected


def _spec_dict(value: SliceSpec):
    raw = asdict(value)
    if value.edits:
        raw["edits"] = _inline_edits(list(raw["edits"]))
    else:
        del raw["edits"]
    return raw


def spec(raw):
    if isinstance(raw, SliceSpec):
        raw = _spec_dict(raw)
    if not isinstance(raw, Mapping):
        raise BbxError("spec", "BAD_SLICE_SPEC", "Expected a slice specification object")
    scope = raw.get("scope", {})
    if isinstance(scope, SliceScope):
        scope = asdict(scope)
    try:
        if unknown := raw.keys() - SLICE_SPEC_FIELDS:
            raise ValueError(f"Unknown slice specification fields: {', '.join(sorted(map(str, unknown)))}")
        if not isinstance(scope, Mapping) or scope.keys() - {"allowed", "protected"}:
            raise ValueError("Scope uses allowed and protected path arrays")
        normalized = {"scope": {key: scope_patterns(scope.get(key, ())) for key in ("allowed", "protected")}}
        compile_scope(normalized["scope"]["allowed"])
        for key in ("intent", "verify_cmd", "goal"):
            value = raw.get(key, "")
            if not isinstance(value, str):
                raise ValueError(f"{key} must be a string")
            value = value.strip()
            if value or key in ("intent", "verify_cmd"):
                normalized[key] = value
        if effort := validate_role_effort("worker", raw.get("effort")):
            normalized["effort"] = effort
        for key in ("agy_session_dir", "plan", "prior_review"):
            value = raw.get(key)
            if value is not None:
                if not isinstance(value, str):
                    raise ValueError(f"{key} must be a string")
                if value.strip():
                    normalized[key] = value
        refs = raw.get("context_refs", ())
        if not isinstance(refs, (list, tuple)) or any(not isinstance(path, str) or not path.strip() for path in refs):
            raise ValueError("context_refs must be an array of nonempty strings")
        for ref in refs:
            parse_context_ref(ref)
        normalized["context_refs"] = list(refs)
        if "edits" in raw:
            normalized["edits"] = _inline_edits(raw["edits"])
        return normalized
    except ValueError as exc:
        raise BbxError("spec", "BAD_SLICE_SPEC", str(exc)) from exc


def edits_stripped(run, item):
    """A stable update can drop edits. Only an explicit patch can restore them."""
    return "edits" not in item["spec"] and (
        item.get("inline_edits") is True
        or run is not None and "edits" in run["manifest"][item["slice_id"]]
        or any("edits" in row["spec"] for row in item["rounds"])
    )


def missing_spec(run, item):
    value = item["spec"]
    return [key for key, supplied in (
        ("intent", value["intent"] or value.get("plan") or value.get("goal")),
        ("verify_cmd", value["verify_cmd"]),
        ("scope", value["scope"]["allowed"]),
        ("edits", not edits_stripped(run, item)),
    ) if not supplied]


def item_for(run, sid):
    if sid not in run["slices"]:
        raise BbxError("state", "SLICE_NOT_FOUND", sid)
    item = run["slices"][sid]
    if not item["ready"]:
        raise BbxError("state", "SLICE_NOT_READY", sid)
    return item


def _require_run_open(run, *, phase):
    if run["landed"] is not None or pending_landing(run) is not None or run.get("merged_verified_sha"):
        raise BbxError(phase, "RUN_CLOSED", run["run_id"])


def pending_rebase(item):
    legacy = item.get("pending_rebase")
    pending = item.get("pending_f3_rebase")
    if (legacy is not None and (pending is not None or "old_staged_oid" in legacy)
            or pending is not None and "old_staged_oid" not in pending):
        raise BbxError("rebase", "REBASE_INTERRUPTED", item["slice_id"])
    return legacy if legacy is not None else pending


def require_open(run, item, *, rebase=False, recast=False):
    _require_run_open(run, phase="run")
    if item["slice_id"] in (run.get("partial_landed") or {}).get("slice_heads", {}):
        raise BbxError("run", "SLICE_ALREADY_LANDED", item["slice_id"])
    if not rebase and not recast and (item["staged_oid"] or item["pending_stage"]):
        raise BbxError("run", "SLICE_ALREADY_STAGED", item["slice_id"])
    if item["pending_recast"] and not recast:
        raise BbxError("run", "RECAST_INTERRUPTED", item["slice_id"])
    if pending_rebase(item) and not rebase:
        raise BbxError("run", "REBASE_INTERRUPTED", item["slice_id"])


def slice_base(run, item):
    return item.get("base_sha") or run["base_sha"]


def latest(item):
    return item["rounds"][-1] if item["rounds"] else None


def staged_round(item):
    round_id = item["staged_round_id"]
    return next(row for row in item["rounds"] if row["round_id"] == round_id)


def _slice_input(raw):
    if not isinstance(raw, Mapping):
        raise BbxError("batch-init", "INVALID_SLICE", "Expected a slice object")
    sid = parse_slice_id(raw.get("slice_id"), phase="batch-init")
    flat = {key: value for key, value in raw.items() if key != "slice_id"}
    if "spec" in flat and len(flat) != 1:
        raise BbxError("batch-init", "AMBIGUOUS_SPEC", sid)
    return sid, flat.get("spec", flat)


def _manifest(repo, slices, run_id):
    manifest = {}
    seen = set()
    for raw in slices:
        sid, value = _slice_input(raw)
        if sid.casefold() in seen:
            raise BbxError("batch-init", "DUPLICATE_SLICE", sid)
        g.git(repo, "check-ref-format", f"{HEADS_PREFIX}work/{run_id}/{sid}")
        manifest[sid] = spec(value)
        seen.add(sid.casefold())
    if not manifest:
        raise BbxError("batch-init", "INVALID_SLICES", "Expected at least one slice")
    return manifest


def _work_slices(slices, default_verify_cmd, agy_session_dir):
    normalized = []
    for raw in slices:
        sid, value = _slice_input(raw)
        if isinstance(value, SliceSpec):
            value = _spec_dict(value)
        if isinstance(value, Mapping):
            value = dict(value)
            for key, default in (("verify_cmd", default_verify_cmd), ("agy_session_dir", agy_session_dir)):
                current = value.get(key)
                if default is not None and (current is None or isinstance(current, str) and not current.strip()):
                    value[key] = default
            if agy_session_dir and value.get("agy_session_dir") != agy_session_dir:
                raise BbxError("spec", "BAD_SLICE_SPEC", f"Slice {sid} cannot override the batch agy_session_dir")
        normalized.append({"slice_id": sid, "spec": value})
    return normalized


def _bind_spec(value, run):
    if "contract_version" not in run:
        return value
    contract = run["branch_contract"]
    value = {**value, "instance_id": run["instance_id"], "contract_version": run["contract_version"]}
    if contract["plan"] or contract["goal"]:
        value.pop("plan", None)
        value.pop("goal", None)
        if contract["plan"]:
            value["plan"] = contract["plan"]
        if contract["goal"]:
            value["goal"] = contract["goal"]
    if contract["agy_session_dir"]:
        value["agy_session_dir"] = contract["agy_session_dir"]
    if run.get("prior_review"):
        value["prior_review"] = run["prior_review"]
    scope = value["scope"]
    protected = list(dict.fromkeys([*scope["protected"], *contract["protect"]]))
    try:
        value["scope"] = {**scope, "protected": scope_patterns(protected)}
        for edit in value.get("edits", ()):
            check_path(edit["path"], value["scope"])
            if edit["from_path"]:
                check_path(edit["from_path"], value["scope"])
    except ValueError as exc:
        raise BbxError("spec", "BAD_SLICE_SPEC", str(exc)) from exc
    return value


def _patched_spec(item, run, patch):
    return _bind_spec(spec({**spec_fields(item["spec"]), **patch}), run)


def protection_keys(patterns):
    # Folding a whole character class can equate distinct guards such as [ß] and [ss].
    return {pattern if "[" in pattern else fold(pattern) for pattern in scope_patterns(patterns)}


def _covers_protection(value, required):
    return required.issubset(protection_keys(value["scope"]["protected"]))
