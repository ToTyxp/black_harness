"""Validate archived V9 JSONL ledgers and link recorded staging and landing."""

from collections import defaultdict
import json

from .auditor_input import Frame, _finite_float, _invalid_constant, obj
from .runtime_contract import SchemaError, git_fence, ledger


def _complete_rows(path):
    with path.open("rb") as stream:
        for line_number, line in enumerate(stream, 1):
            if not line.endswith(b"\n"):
                break
            try:
                raw = json.loads(line.decode("utf-8"), parse_constant=_invalid_constant, parse_float=_finite_float)
            except (ValueError, RecursionError):
                raw = None
            yield line_number, raw if isinstance(raw, dict) else None


def load_artifacts(ev, directory):
    if directory is None or not directory.is_dir() or directory.is_symlink():
        return
    runs = directory / "runs"
    if not runs.is_dir() or runs.is_symlink():
        return
    files = sorted(path for path in runs.glob("*.jsonl") if path.is_file() and not path.is_symlink())
    ev.artifacts["run_ledgers"] = len(files)
    for path in files:
        source = f"runs/{path.name}"
        rows = list(_complete_rows(path))
        if not rows:
            ev.add(Frame("ledger_error", "worktree_promote", {}, {"artifact": source}))
        for line, raw in rows:
            ref = {"artifact": source, "line": line}
            if raw is None or raw.get("run_id") != path.stem:
                ev.add(Frame("ledger_error", "worktree_promote", {}, ref))
            else:
                ev.add(Frame("ledger_event", "worktree_promote", raw, ref))


class LedgerMismatch(ValueError):
    """Describe a recorded contradiction without exposing raw ledger contents."""


def _require(condition, message):
    if not condition:
        raise LedgerMismatch(message)


def _oid(value):
    return isinstance(value, str) and git_fence.HEX40_RE.fullmatch(value) is not None


def _worker_verified(turn, start, base):
    receipt = obj(turn.get("worker_receipt"))
    response = obj(turn.get("turn"))
    if "raw_text" in response or "spec" in turn:
        try:
            raw = json.loads(response.get("raw_text", ""))
        except (ValueError, TypeError):
            raw = None
        _require(raw == receipt and response.get("worker_state") == turn.get("worker_state"),
                 "旧版轮次的 V9 工兵原回执不一致")
    _require(receipt.keys() == {"state", "summary", "assumptions"}
             and receipt["state"] == turn.get("worker_state") == "completed"
             and isinstance(receipt["summary"], str) and isinstance(receipt["assumptions"], list)
             and all(isinstance(item, str) for item in receipt["assumptions"])
             and response.get("ok") is True and type(response.get("exit_code")) is int
             and response["exit_code"] == 0, "成功轮次缺少匹配的 V9 工兵原回执")
    verify = obj(turn.get("verify"))
    audit = obj(turn.get("audit"))
    chain = turn.get("full_commits")
    pinned = turn.get("pinned_oid")
    expected = start.get("expected_head_sha")
    _require(turn.get("fence_ok") is True and audit.get("ok") is True
             and _oid(pinned) and pinned == audit.get("pinned_oid") == turn.get("head_sha")
             and isinstance(chain, list) and bool(chain) and all(_oid(oid) for oid in chain)
             and len(set(chain)) == len(chain) and base not in chain and chain[-1] == pinned
             and chain == audit.get("full_commits") and turn.get("touched_paths") == audit.get("touched_paths")
             and isinstance(turn.get("touched_paths"), list)
             and not audit.get("violations") and not audit.get("dirty_paths")
             and (expected == base or expected in chain), "宿主导入、提交链或围栏结果不一致")
    scope = start["spec"]["scope"]
    _require(all(isinstance(path, str) and git_fence.check_path_scope(
                     path, scope["allowed"], scope["protected"], allow_root_files=scope.get("allow_root_files", False),
                 )[0] for path in turn["touched_paths"]), "宿主围栏记录中的变更路径超出冻结 scope")
    delta = chain if expected == base else chain[chain.index(expected) + 1:]
    _require(delta == audit.get("delta_commits") and (delta or start.get("continuation") is True),
             "宿主轮次提交增量与冻结基线不一致")
    _require(verify.get("ok") is True and type(verify.get("exit_code")) is int and verify["exit_code"] == 0
             and verify.get("vacuous") is False and verify.get("command") == start["spec"]["verify_cmd"],
             "宿主实测未通过或实测命令与冻结 spec 不一致")


def _check_landing(row, run, staged, prepared):
    keys = ("target_ref", "current_tip", "landed_oid", "commit_map", "slice_heads")
    _require(row.get("target_ref") == run["target_ref"] and _oid(row.get("current_tip"))
             and _oid(row.get("landed_oid")) and bool(staged)
             and staged.keys() == set(run["planned_slices"]), "合流记录缺少同批完整暂存或有效目标 OID")
    expected = [(slice_id, oid) for slice_id in run["planned_slices"] for oid in staged[slice_id]["full_commits"]]
    mapping = row.get("commit_map")
    _require(isinstance(mapping, list) and len(mapping) == len(expected), "合流提交映射的数量与暂存链不一致")
    heads = {}
    replayed = set()
    for entry, (slice_id, source) in zip(mapping, expected, strict=True):
        landed = obj(entry).get("landed_oid")
        _require(_oid(landed) and landed not in replayed and entry.get("slice_id") == slice_id
                 and entry.get("source_oid") == source, "合流提交映射未绑定暂存切片和源提交")
        replayed.add(landed)
        heads[slice_id] = landed
    _require(row.get("slice_heads") == heads and row["landed_oid"] == heads[expected[-1][0]],
             "合流最终 OID 与切片重放结果不一致")
    if row["type"] == "batch_landed":
        _require(prepared is not None and all(row[key] == prepared[key] for key in keys),
                 "合流确认与准备记录不一致")


def _validate(rows):
    run = ledger.project_run(rows)
    created = rows[0]
    base = run["base_sha"]
    _require(_oid(base) and isinstance(run["target_ref"], str) and run["target_ref"].startswith("refs/heads/feat/"),
             "批次的 base SHA 或目标分支无效")
    manifest = {item["slice_id"]: item for item in created["slice_manifest"]}
    _require(len(manifest) == len(created["slice_manifest"])
             and set(manifest) == set(run["planned_slices"]), "批次冻结清单与计划切片不一致")
    specs, heads, started, finished, staged, verified = {}, {}, {}, {}, {}, {}
    prepared = landed = None
    closed = False
    for row in rows[1:]:
        kind = row["type"]
        slice_id = row.get("slice_id")
        _require(not closed and (prepared is None or kind in {"batch_landing_prepared", "batch_landed"}),
                 "已封闭批次出现额外事件")
        if kind in {"spec_updated", "round_started", "slice_recast", "slice_staged"}:
            _require(slice_id not in staged, "已暂存切片被重复暂存或改写")
        if kind in {"slice_created", "spec_updated"}:
            version = row["spec_version"]
            spec = row["spec"]
            normalized, _ = ledger.validate_slice_spec(spec)
            previous_version = specs.get(slice_id, (0, None))[0]
            _require(spec == normalized and type(version) is int and version == previous_version + 1,
                     "切片 spec 或版本无效")
            if kind == "slice_created":
                _require(manifest[slice_id]["spec"] == spec and manifest[slice_id]["backend"] == row["backend"]
                         and row["head_sha"] == base, "切片创建与初始冻结清单不一致")
                heads[slice_id] = base
            specs[slice_id] = (version, spec)
            staged.pop(slice_id, None)
        elif kind == "round_started":
            ledger.validate_slice_spec(row["spec"], require_runnable=True)
            _require((row["spec_version"], row["spec"]) == specs[slice_id]
                     and row["expected_head_sha"] == heads[slice_id], "轮次未使用当前冻结 spec 和预期 HEAD")
            started[slice_id] = row
        elif kind == "round_finished":
            start = started.pop(slice_id)
            _require(row["round_id"] == start["round_id"] and _oid(row.get("head_sha"))
                     and all(row[key] == start[key] for key in ("spec", "spec_version", "expected_head_sha",
                             "backend", "tier", "continuation") if key in row),
                     "轮次起止记录的冻结 spec、身份或 HEAD 不一致")
            if row.get("ok") is True:
                _worker_verified(row, start, base)
                verified[slice_id, row["round_id"]] = row
            heads[slice_id] = row["head_sha"]
            finished[slice_id] = {**start, **row}
        elif kind == "slice_staged":
            turn = finished.get(slice_id, {})
            _require(slice_id not in started and turn.get("ok") is True
                     and row["round_id"] == turn.get("round_id") and row["spec_version"] == turn.get("spec_version")
                     and (row["spec_version"], turn["spec"]) == specs[slice_id]
                     and row["staged_oid"] == turn["pinned_oid"] == heads[slice_id]
                     and row["touched_paths"] == turn["touched_paths"], "暂存 OID 未绑定本切片最新已验轮次")
            staged[slice_id] = turn
        elif kind == "slice_recast":
            _require(row.get("base_sha") == row.get("head_sha") == base, "重铸记录未回到冻结基线")
            heads[slice_id] = base
            for state in (started, finished, staged):
                state.pop(slice_id, None)
        elif kind in {"batch_landing_prepared", "batch_landed"}:
            _check_landing(row, run, staged, prepared)
            if kind == "batch_landing_prepared":
                prepared = row
            else:
                landed = row
                closed = True
        elif kind == "run_abandoned":
            closed = True
    return run, verified, staged, landed


def archived(ev, check):
    key = "run_ledger"
    for frame in ev.get("ledger_error"):
        check.fail("V9 账本为空、事件损坏或 run_id 与文件名不一致", [frame])
    ledgers = defaultdict(list)
    for frame in ev.get("ledger_event"):
        run_id = frame.data.get("run_id")
        if not isinstance(run_id, str):
            check.fail("账本事件缺少 run_id", [frame])
            continue
        ledgers[run_id].append(frame)
    validated = {}
    for run_id, frames in ledgers.items():
        try:
            run, verified, staged, landed = _validate([frame.data for frame in frames])
        except LedgerMismatch as error:
            check.fail(str(error), frames)
        except (KeyError, TypeError, AttributeError, ValueError, ledger.LedgerError, SchemaError):
            check.fail("V9 账本事件缺少契约字段或顺序无效", frames)
        else:
            validated[run_id] = run, verified, staged, landed
            if staged or landed:
                check.cover(key, frames)

    for frame in ev.get("batch_init", "bbx_run", "slice_staged", "batch_landed"):
        code = frame.data.get("exit_code")
        if frame.event == "bbx_run" and (type(code) is not int or code != 0):
            continue
        run_id = frame.data.get("run_id")
        if not isinstance(run_id, str) or run_id not in ledgers:
            if frame.event != "batch_init":
                check.need(key, [frame])
            continue
        if run_id not in validated:
            continue
        run, verified, staged, landed = validated[run_id]
        if frame.event == "batch_init":
            matches = frame.data.get("planned_slices") == run["planned_slices"]
        elif frame.event == "bbx_run":
            identity = (frame.data.get("slice_id"), frame.data.get("round_id"))
            turn = verified.get(identity) if all(isinstance(value, str) for value in identity) else None
            matches = turn and frame.data.get("pinned_oid") == turn["pinned_oid"]
        elif frame.event == "slice_staged":
            slice_id = frame.data.get("slice_id")
            turn = staged.get(slice_id) if isinstance(slice_id, str) else None
            matches = turn and frame.data.get("staged_oid") == turn.get("pinned_oid")
            matches = matches and frame.data.get("round_id") == turn["round_id"]
        else:
            matches = landed and frame.data.get("landed_oid") == landed["landed_oid"]
        if not matches:
            check.fail("命令结果的轮次或 OID 与 V9 账本不一致", [frame, *ledgers[run_id]])
        elif frame.event == "bbx_run":
            check.cover(key, [frame, *ledgers[run_id]])
