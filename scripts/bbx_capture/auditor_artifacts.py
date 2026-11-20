"""Check archived capture bundles without opening private worker directories."""

from collections import defaultdict

from .auditor_input import Frame, load_json, obj, pick
from .auditor_orchestration import STAGE_EVENTS, staged, staged_modules

_FILES = ("scope", "dispatch", "receipt")
_RECEIPT_FIELDS = {"schema", "dispatch_id", "module_id", "base_sha", "head_sha", "state", "reason_code",
                   "commits", "regression_tests", "verification", "evidence", "assumptions"}


def _scope(value):
    if not isinstance(value, dict):
        return False
    return type(value.get("allow_root_files", False)) is bool and bool(value.get("allowed")) and all(isinstance(value.get(key), list) and all(
        isinstance(path, str) and path.strip() for path in value[key]) for key in ("allowed", "protected"))


def _normalized_scope(scope):
    return {"allow_root_files": False, **scope}


def _text_fields(data, fields):
    return all(isinstance(data.get(key), str) and data[key].strip() for key in fields)


def _valid(module, data):
    scope, dispatch, receipt = (obj(data.get(key)) for key in _FILES)
    if (
        not _scope(scope) or not _scope(dispatch.get("scope"))
        or _normalized_scope(scope) != _normalized_scope(dispatch["scope"])
        or dispatch.get("schema") != "bbx.dispatch.v1" or receipt.get("schema") != "bbx.receipt.v1"
        or not _text_fields(dispatch, ("dispatch_id", "module_id", "base_sha", "expected_head_sha"))
        or not (_text_fields(dispatch, ("intent",)) or _text_fields(dispatch, ("objective",)))
        or not _RECEIPT_FIELDS <= receipt.keys()
        or not _text_fields(receipt, ("dispatch_id", "module_id", "base_sha", "head_sha"))
        or receipt["module_id"] != module
        or any(receipt[key] != dispatch[key] for key in ("dispatch_id", "module_id", "base_sha"))
        or receipt["state"] != "completed" or receipt["reason_code"] != "NONE"
        or not all(isinstance(receipt[key], list) for key in ("commits", "assumptions", "regression_tests"))
        or not isinstance(receipt["evidence"], str)
        or not _valid_verification(receipt["verification"])
        or any(not _valid_entry(commit, ("sha", "summary"))
               or commit.get("role") not in ("worker", "refactor-split", "review-fix") for commit in receipt["commits"])
        or any(not _valid_entry(test, ("test_file", "caught_failure")) for test in receipt["regression_tests"])
        or any(not isinstance(item, str) or not item.strip() for item in receipt["assumptions"])
    ):
        return False
    return True


def _valid_entry(data, fields):
    return isinstance(data, dict) and _text_fields(data, fields)


def _valid_verification(data):
    if not isinstance(data, dict):
        return False
    checks = data.get("checks")
    return (
        type(data.get("executed")) is bool and isinstance(data.get("command"), str)
        and type(data.get("exit_code")) is int and isinstance(checks, list)
        and all(isinstance(item, dict) and isinstance(item.get("id"), str)
                and isinstance(item.get("measured"), str) and type(item.get("passed")) is bool for item in checks)
    )


def load_artifacts(ev, directory):
    if directory is None or not directory.is_dir():
        return
    folders = sorted({file.parent for key in _FILES for file in directory.rglob(key + ".json")
                      if not file.is_symlink() and not file.parent.is_symlink()})
    ev.artifacts["artifact_directories"] = len(folders)
    for folder in folders:
        values = {}
        for key in _FILES:
            path = folder / (key + ".json")
            if not path.is_symlink() and path.is_file():
                values[key] = load_json(path)
        dispatch = obj(values.get("dispatch"))
        ev.add(Frame("archived_artifact", "worktree_promote",
                     {"module_id": dispatch.get("module_id") or folder.name.removeprefix("wt-"), **values},
                     {"artifact": str(folder.relative_to(directory))}))


def _records(data):
    for key in ("modules", "artifacts", "records", "snapshots", "entries"):
        value = data.get(key)
        if isinstance(value, list):
            yield from (item for item in value if isinstance(item, dict))
        elif isinstance(value, dict):
            yield from ({"module_id": module, **item} for module, item in value.items() if isinstance(item, dict))
    if any(key in data for key in (*_FILES, "scope_json", "dispatch_json", "receipt_json")):
        yield data


def _links(ev, data):
    normalized = {key: pick(data, key, key + "_json") for key in _FILES}
    directory = getattr(ev, "artifacts_dir", None)
    if directory is None:
        return normalized
    root = directory.resolve()
    for key, value in normalized.items():
        if isinstance(value, str):
            path = (directory / value).resolve()
            normalized[key] = load_json(path) if path.is_relative_to(root) else None
    return normalized


def archived(ev, check):
    key = "artifact_snapshot"
    required = defaultdict(list)
    for frame in ev.get(*STAGE_EVENTS):
        if staged(frame):
            for module in staged_modules(frame):
                required[module].append(frame)
    covered = set()
    for frame in ev.get(key, "artifact_snapshots", "archived_artifact"):
        if frame.event != "archived_artifact" and pick(frame.data, "stage", "phase") != "pre_cleanup":
            continue
        for entry in _records(frame.data):
            data = _links(ev, entry)
            module = pick(entry, "module_id", "module", "task_id") or obj(data.get("dispatch")).get("module_id")
            if not isinstance(module, str) or not module:
                check.need("工件所属模块", [frame])
                continue
            if all(data[key] is None for key in _FILES):
                check.need("scope、dispatch、receipt 工件", [frame])
                continue
            if not _valid(module, data):
                check.fail("归档的 scope、dispatch 或 receipt 缺失、格式无效或绑定字段不一致", [frame])
                continue
            receipt = data["receipt"]
            staged_refs = required[module] if module in required else []
            heads = {value for row in staged_refs
                     if isinstance(value := pick(row.data, "staged_sha", "staged_agile", "STAGED_AGILE"), str)}
            if heads and receipt["head_sha"] not in heads:
                check.fail("归档回执的 HEAD 与模块已暂存 SHA 不一致", [*staged_refs, frame])
                continue
            covered.add(module)
            check.cover(key, [frame])
    if required.keys() - covered:
        check.need("已暂存模块的预清理工件", [row for module in required.keys() - covered for row in required[module]])
