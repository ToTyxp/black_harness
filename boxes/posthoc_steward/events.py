"""Discover replayable evidence and drive the four steward event states."""

from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import time
from typing import Any

from contracts.ledger_contract import FactLedgerPort, LocalAnomalyRecord, SessionPointerRecord

from .doc_archiver import DEFAULT_SESSION_IDLE_SEC, dehydrate_session, session_artifact_dir, session_max_mtime_ns
from .judge import judge_event
from .publication import (
    GateRejected, QuotaDeferred, active_inventory, prepare_manifest, proposed_paths,
    publish_manifest, reconcile_written, repo_relative, sha256, verify_overlay,
)
from .snapshot import blob_oid_at_commit, materialize_commit_tree, run_git
from .store import CLOSED, IGNORED, MAX_ACTIVE_PROPOSED, NEW, WRITTEN, PatrolStoreError, StewardWorkspace

_CURSOR_FIELDS = ("anomaly_cursor", "session_cursor")
_MAX_GATE_REJECTIONS = 3


def _key(*parts: Any) -> str:
    return sha256(json.dumps(parts, sort_keys=True).encode())


def _new(kind: str, version: Any, evidence: dict[str, Any]) -> dict[str, Any]:
    return {"state": NEW, "kind": kind, "evidence_version": version, "evidence": evidence}


def _root_cause(record: LocalAnomalyRecord) -> str:
    raw = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", record.raw_diag.casefold())
    raw = re.sub(r"(?:[a-z]:)?[/\\](?:[^\s/\\'\"]+[/\\])*[^\s'\")\],;]+", "<path>", raw)
    raw = re.sub(r"\b(?:evt_\w+|[0-9a-f]{12,}|[0-9a-f]{8}(?:-[0-9a-f]+){4})\b", "<id>", raw)
    raw = re.sub(r"\b\d+(?:[.:/-]\d+)*\b", "<n>", raw)
    return _key(record.component, record.action, record.anomaly_type, record.exit_code, " ".join(raw.split()))


def _session_location(pointer: SessionPointerRecord) -> tuple[Path | None, Path | None]:
    transcript = pointer.transcript_path.strip()
    return Path(transcript).expanduser() if transcript else None, session_artifact_dir(pointer)


def discover(
    steward: StewardWorkspace, ledger: FactLedgerPort, entry: dict[str, Any], state: dict[str, Any],
) -> None:
    repo_hash = entry["repo_hash"]
    if any(field not in entry for field in _CURSOR_FIELDS):
        # A legacy registry has no trustworthy per-repository opt-in cursor.
        tail = ledger.current_tail_cursor()
        entry.update(steward.update_repo(repo_hash, **{field: tail for field in _CURSOR_FIELDS if field not in entry}))
    events, sources = state["events"], state["session_sources"]
    cursors = {}
    for field, read_batch in zip(_CURSOR_FIELDS, (ledger.read_local_anomaly_events, ledger.read_local_session_pointers)):
        cursor = entry[field]
        while True:
            batch, next_cursor = read_batch(repo_hash=repo_hash, since_cursor=cursor, limit=200)
            for record in batch:
                if record.repo_hash != repo_hash:
                    continue
                if field == "anomaly_cursor":
                    signature = _root_cause(record)
                    events.setdefault(_key("anomaly", signature), _new("anomaly", signature, asdict(record)))
                else:
                    pointer = asdict(record)
                    previous = sources.get(record.conversation_id, {})
                    for key in ("transcript_path", "artifact_dir"):
                        pointer[key] = pointer[key].strip() or previous.get(key, "")
                    sources[record.conversation_id] = pointer
            if next_cursor == cursor or not batch:
                cursors[field] = next_cursor
                break
            cursor = next_cursor

    versions = {}
    for cid, source in sources.items():
        version = session_max_mtime_ns(*_session_location(SessionPointerRecord(**source)))
        event_id = _key("session", cid, version)
        versions[cid] = version
        event = events.setdefault(event_id, _new("session", version, source))
        if event["state"] == NEW and "publish_manifest" not in event:
            event["evidence"] = source
    for event in events.values():
        if (event["kind"] == "session" and event["state"] == NEW and "publish_manifest" not in event
                and event["evidence_version"] != versions.get(event["evidence"]["conversation_id"])):
            _ignore(event, "Superseded by newer session evidence")
    steward.save_events(repo_hash, state)
    if any(entry[field] != cursor for field, cursor in cursors.items()):
        entry.update(steward.update_repo(repo_hash, **cursors))


def queue_patrol(
    steward: StewardWorkspace, entry: dict[str, Any], state: dict[str, Any], head_oid: str, mode: str, focus: str,
) -> str:
    event_id = _key("patrol", head_oid, mode, focus)
    if event_id not in state["events"]:
        state["events"][event_id] = _new(
            "patrol", head_oid, {"head_oid": head_oid, "base_oid": entry["last_patrol_oid"], "mode": mode, "focus": focus},
        )
        steward.save_events(entry["repo_hash"], state)
    return event_id


def _ignore(event: dict[str, Any], reason: str) -> None:
    event.pop("decision", None)
    event.pop("retry_at", None)
    event.update(state=IGNORED, reason=reason)


def _judge_input(repo: Path, event: dict[str, Any], flush_sessions: bool) -> dict[str, Any] | None:
    evidence = event["evidence"]
    if event["kind"] == "session":
        version = event["evidence_version"]
        transcript, artifacts = _session_location(SessionPointerRecord(**evidence))
        if not version or transcript is None or not transcript.name:
            return None
        if not flush_sessions and time.time_ns() - version < DEFAULT_SESSION_IDLE_SEC * 1_000_000_000:
            return None
        if session_max_mtime_ns(transcript, artifacts) != version:
            return None
        first_date, digest = dehydrate_session(repo, evidence["conversation_id"], transcript, artifacts)
        if session_max_mtime_ns(transcript, artifacts) != version:
            return None
        evidence = {
            "conversation_id": evidence["conversation_id"], "first_date": first_date,
            "digest": digest.encode()[:110000].decode("utf-8", errors="ignore"),
        }
    elif event["kind"] == "anomaly":
        evidence = {**evidence, "raw_diag": evidence["raw_diag"][:16000]}
    elif evidence["base_oid"]:
        try:
            changes = run_git(repo, "diff", "--name-only", "-z", evidence["base_oid"], evidence["head_oid"], "--")
        except PatrolStoreError:
            # A history rewrite can leave no usable base for this patrol.
            changes = b""
        evidence = {**evidence, "changed_paths": changes.decode("utf-8", errors="replace").split("\0")[:-1][:200]}

    return {
        "kind": event["kind"], "evidence_version": event["evidence_version"], "evidence": evidence,
        "active_inventory": active_inventory(repo),
        "remaining_proposed_quota": max(0, MAX_ACTIVE_PROPOSED - len(proposed_paths(repo))),
        "previous_gate_rejection": event.get("gate_error"),
    }


def _read_decision(raw: dict[str, Any]) -> dict[str, Any]:
    outcome, reason = raw.get("outcome"), raw.get("reason")
    if outcome not in ("ignore", "write") or not isinstance(reason, str) or not reason.strip() or len(reason) > 4000:
        raise GateRejected("Judge must provide an outcome and reason")
    decision = {"outcome": outcome, "reason": reason}
    for key in ("files", "archive_moves", "prune_suggestions"):
        rows = raw.get(key, [])
        if not isinstance(rows, list) or len(rows) > 15:
            raise GateRejected(f"Invalid judge list: {key}")
        for row in rows:
            if key == "prune_suggestions":
                suggestion = row.get("reason") if isinstance(row, dict) else row
                if not isinstance(suggestion, str) or not suggestion.strip() or len(suggestion) > 4000:
                    raise GateRejected("Invalid prune suggestion")
            elif not isinstance(row, dict):
                raise GateRejected(f"Invalid judge row: {key}")
            elif key == "archive_moves" and (
                not isinstance(row.get("reason"), str) or not row["reason"].strip() or len(row["reason"]) > 4000
            ):
                raise GateRejected("Archive moves require an explicit milestone reason")
        decision[key] = rows
    if (outcome == "write") != bool(decision["files"] or decision["archive_moves"]):
        raise GateRejected("Only a write outcome can contain files or archive moves, and it must contain at least one")
    return decision


def _patrol_finding(repo: Path, head_oid: str, row: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    key, paths = row.get("finding_key"), row.get("target_paths")
    if (not isinstance(key, str) or not key.strip() or len(key) > 200
            or not isinstance(paths, list) or not 1 <= len(paths) <= 15):
        raise GateRejected("Patrol findings require a stable finding_key and committed target_paths")
    key = " ".join(key.casefold().split())
    target_hashes = {}
    for path in sorted({repo_relative(path) for path in paths}):
        blob = blob_oid_at_commit(repo, head_oid, path)
        if blob is None:
            raise GateRejected(f"Patrol target is missing from the pinned tree: {path}")
        target_hashes[path] = blob
    return _key("patrol_finding", key, target_hashes), {"finding_key": key, "target_hashes": target_hashes}


def _distribute(
    repo: Path, event_id: str, event: dict[str, Any], events: dict[str, Any], decision: dict[str, Any],
) -> dict[str, tuple[dict[str, Any], dict[str, Any]]]:
    if event["kind"] != "patrol":
        return {event_id: (event, decision)}
    main = {**decision, "files": [], "prune_suggestions": []}
    groups = {event_id: (event, main)}
    head_oid = event["evidence"]["head_oid"]
    for collection in ("files", "prune_suggestions"):
        for row in decision[collection]:
            if collection == "prune_suggestions" and isinstance(row, str):
                main[collection].append(row)
                continue
            finding_id, finding = _patrol_finding(repo, head_oid, row)
            if finding_id in events:
                continue
            if finding_id not in groups:
                child = _new("patrol", finding_id, {"head_oid": head_oid, **finding})
                groups[finding_id] = (child, {
                    "reason": decision["reason"], "files": [], "archive_moves": [], "prune_suggestions": [],
                })
            groups[finding_id][1][collection].append(row)
    return groups


def _approve(
    steward: StewardWorkspace, repo: Path, repo_hash: str, head_oid: str, state: dict[str, Any],
    event_id: str, decision: dict[str, Any],
) -> list[str]:
    events = state["events"]
    groups = _distribute(repo, event_id, events[event_id], events, decision)
    manifests = {key: prepare_manifest(repo, head_oid, row) for key, (_, row) in groups.items()}
    actionable = [manifest for manifest in manifests.values() if manifest["docs"]]
    gate = verify_overlay(repo, actionable) if actionable else None

    # One durable replacement approves the whole overlay before any of its documents can appear.
    for key, (event, row) in groups.items():
        event.pop("decision", None)
        event.pop("retry_at", None)
        event["reason"] = row["reason"]
        event["prune_suggestions"] = row["prune_suggestions"]
        manifest = manifests[key]
        if manifest["docs"]:
            event["publish_manifest"] = {**manifest, "gate": gate}
            if key != event_id and manifests[event_id]["archive_moves"]:
                event["publish_after"] = event_id
        elif not row["prune_suggestions"]:
            _ignore(event, row["reason"])
        else:
            # Keep the notification pending until the event's result is emitted.
            event["prune_pending"] = True
        events[key] = event
    steward.save_events(repo_hash, state)
    return list(groups)


def _finish(
    steward: StewardWorkspace, repo: Path, repo_hash: str, state: dict[str, Any],
    event_id: str, result: dict[str, Any],
) -> None:
    events = state["events"]
    current_event = events[event_id]
    manifest = current_event.get("publish_manifest")
    if not (manifest or current_event.get("prune_pending")):
        return
    dependency = current_event.get("publish_after")
    if dependency and events[dependency]["state"] not in {WRITTEN, CLOSED}:
        return

    completed = {**current_event}
    try:
        current = steward.get_repo(repo)
        if not current or current["enabled"] is not True:
            result["skipped"] = "disabled"
            return
        if manifest:
            publish_manifest(repo, manifest)
            docs = [{**doc, "delivery": "pending"} for doc in manifest["docs"]]
            completed.update(state=WRITTEN, publish_manifest={**manifest, "docs": docs})
        else:
            _ignore(completed, completed["reason"])
            completed.pop("prune_pending")
        events[event_id] = completed
        try:
            steward.save_events(repo_hash, state)
        except OSError:
            events[event_id] = current_event
            raise
    except QuotaDeferred:
        result.setdefault("deferred", []).append(event_id)
        return
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        result["event_errors"].append(f"{event_id}: {exc}")
        return

    if manifest:
        result["written_files"].extend(doc["rel_path"] for doc in manifest["docs"])
    result["prune_suggestions"].extend(completed.get("prune_suggestions", []))


def process_events(
    steward: StewardWorkspace, repo: Path, entry: dict[str, Any], state: dict[str, Any], *,
    head_oid: str, bbx_bin: Path, llm_ready: bool, flush_sessions: bool = False, patrol_only: bool = False,
) -> dict[str, Any]:
    repo_hash, events = entry["repo_hash"], state["events"]
    result: dict[str, Any] = {"written_files": [], "prune_suggestions": [], "event_errors": []}
    try:
        if reconcile_written(repo, head_oid, events):
            steward.save_events(repo_hash, state)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        result["event_errors"].append(f"Reconcile: {exc}")

    # Finish manifests first. Patrol archives precede the finding documents that can use the freed slots.
    selected = {key: event for key, event in events.items() if not patrol_only or event["kind"] == "patrol"}
    ready = [key for key, event in selected.items()
             if event["state"] == NEW and ("publish_manifest" in event or event.get("prune_pending"))]
    ready.sort(key=lambda key: not events[key].get("publish_manifest", {}).get("archive_moves"))
    for key in ready:
        _finish(steward, repo, repo_hash, state, key, result)

    for key in selected:
        event = events[key]
        if (event["state"] != NEW or "publish_manifest" in event or event.get("prune_pending")
                or event.get("gate_rejections", 0) >= _MAX_GATE_REJECTIONS
                or event.get("retry_at", 0) > time.time()):
            continue
        decision = event.get("decision")
        try:
            if decision is None:
                if not llm_ready:
                    continue
                payload = _judge_input(repo, event, flush_sessions)
                if payload is None:
                    continue
                oid = event["evidence"]["head_oid"] if event["kind"] == "patrol" else head_oid
                with TemporaryDirectory(prefix="bbx-steward-judge-") as scratch:
                    root = Path(scratch).resolve()
                    snapshot = materialize_commit_tree(repo, oid, root / "tree", init_git=True)
                    raw = judge_event(bbx_bin, snapshot.tree_dir, root, payload)
                decision = _read_decision(raw)
            if event["kind"] == "session":
                locations = _session_location(SessionPointerRecord(**event["evidence"]))
                if session_max_mtime_ns(*locations) != event["evidence_version"]:
                    continue
            approved = _approve(steward, repo, repo_hash, head_oid, state, key, decision)
        except QuotaDeferred:
            event["decision"] = decision
            steward.save_events(repo_hash, state)
            result.setdefault("deferred", []).append(key)
            continue
        except GateRejected as exc:
            event.pop("decision", None)
            event["gate_rejections"] = event.get("gate_rejections", 0) + 1
            event["gate_error"] = str(exc)
            steward.save_events(repo_hash, state)
            result["event_errors"].append(f"{key}: {exc}")
            continue
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            failures = event["retry_count"] = event.get("retry_count", 0) + 1
            event["retry_at"] = time.time() + min(3600, 60 * 2 ** min(failures - 1, 6))
            steward.save_events(repo_hash, state)
            result["event_errors"].append(f"{key}: {exc}")
            continue

        # A crash here can replay from the approved group without asking the judge again.
        for approved_id in approved:
            _finish(steward, repo, repo_hash, state, approved_id, result)

    return result


def advance_patrol(
    steward: StewardWorkspace, entry: dict[str, Any], state: dict[str, Any], head_oid: str,
) -> None:
    if head_oid == entry["last_patrol_oid"]:
        return
    for event in state["events"].values():
        evidence = event["evidence"]
        if (event["kind"] == "patrol" and "mode" in evidence and evidence["head_oid"] == head_oid
                and (event["state"] != NEW or "publish_manifest" in event or event.get("prune_pending"))):
            steward.update_repo(entry["repo_hash"], last_patrol_oid=head_oid)
            return
