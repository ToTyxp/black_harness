"""Turn new path-free anomaly facts into local tickets and cooldown-limited alerts."""

from collections import defaultdict
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import re
import time
from typing import Any, Protocol

from contracts.ledger_contract import FactLedgerPort, VALID_ACTIONS, VALID_ANOMALY_TYPES, VALID_COMPONENTS

from . import state as inbox

DEFAULT_COOLDOWN_SEC = 86400


class _OutboundSource(Protocol):
    def read_outbound_allowlist_batch(
        self, *, since_cursor: str = "", limit: int = 200,
    ) -> tuple[tuple[Mapping[str, Any], ...], str]: ...


def _digest(prefix: str, value: str) -> str:
    return prefix + hashlib.sha256(value.encode("ascii")).hexdigest()[:24]


def _enum(value: object, options: frozenset[str], default: str) -> str:
    return value if type(value) is str and value in options else default


def _validate_anomaly(record: Mapping, now_minute: str) -> dict | None:
    anomaly = _enum(record.get("anomaly_type"), VALID_ANOMALY_TYPES, "NONE")
    event_id = record.get("event_id")
    if anomaly == "NONE" or type(event_id) is not str or not re.fullmatch(r"evt_[0-9]{8}_[a-f0-9]{12}", event_id):
        return None
    repo_hash = record.get("repo_hash")
    if type(repo_hash) is not str or not re.fullmatch(r"repo_[a-f0-9]{12}", repo_hash):
        repo_hash = "unknown"
    minute = record.get("ts_minute")
    if type(minute) is not str or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}Z", minute):
        minute = now_minute
    return {
        "event_id": event_id,
        "ts_minute": minute,
        "repo_hash": repo_hash,
        "component": _enum(record.get("component"), VALID_COMPONENTS, "other"),
        "action": _enum(record.get("action"), VALID_ACTIONS, "other_tool"),
        "anomaly_type": anomaly,
    }


_FINGERPRINT_FIELDS = ("repo_hash", "component", "action", "anomaly_type")


def _group_new_anomalies(batch: tuple[Mapping, ...], tickets: dict, now: float) -> dict[str, list[dict]]:
    seen = {eid for ticket in tickets.values() for eid in ticket["event_ids"]}
    minute = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    grouped = defaultdict(list)
    for record in batch:
        event = _validate_anomaly(record, minute)
        if event is None or event["event_id"] in seen:
            continue
        seen.add(event["event_id"])
        fingerprint = _digest("fp_", "|".join(event[field] for field in _FINGERPRINT_FIELDS))
        grouped[fingerprint].append(event)
    return grouped


def _update_tickets(state: dict, grouped: dict[str, list[dict]], now: float, cooldown: int) -> tuple[int, int]:
    tickets, pending = state["tickets"], state["pending_alerts"]
    active = {ticket["fingerprint"]: ticket for ticket in tickets.values() if ticket["status"] == "OPEN"}
    opened = suppressed = 0
    for fingerprint, events in grouped.items():
        first = events[0]
        first_seen = min(event["ts_minute"] for event in events)
        last_seen = max(event["ts_minute"] for event in events)
        ticket = active.get(fingerprint)
        if ticket is None:
            ticket_id = _digest("tkt_", f"{fingerprint}:{first['event_id']}")
            ticket = tickets[ticket_id] = {
                "ticket_id": ticket_id, "fingerprint": fingerprint, "status": "OPEN",
                "event_ids": [], "first_seen_at": first_seen, "last_seen_at": last_seen, "last_alert_at": None,
                **{field: first[field] for field in _FINGERPRINT_FIELDS},
            }
            opened += 1
            kind = "initial"
        else:
            ticket_id = ticket["ticket_id"]
            kind = "reminder"
        ticket["event_ids"].extend(event["event_id"] for event in events)
        ticket["occurrence_count"] = len(ticket["event_ids"])
        ticket["first_seen_at"] = min(ticket["first_seen_at"], first_seen)
        ticket["last_seen_at"] = max(ticket["last_seen_at"], last_seen)

        last_alert = ticket["last_alert_at"]
        if ticket_id in pending or (last_alert is not None and now - last_alert < cooldown):
            suppressed += 1
            continue
        pending[ticket_id] = {
            "alert_id": _digest("alert_", f"{ticket_id}:{first['event_id']}"),
            "ticket_id": ticket_id, "fingerprint": fingerprint,
            "kind": kind, "occurrence_count": ticket["occurrence_count"],
            **{field: ticket[field] for field in _FINGERPRINT_FIELDS},
        }
    return opened, suppressed


class TriageAlerter:
    """Consume a ledger port or standalone allowlist source using a dedicated state directory.

    The optional notifier receives path-free alerts. Failed deliveries remain pending and
    can be retried with the same alert ID. Without a notifier, run_once returns the alerts.
    """

    def __init__(
        self,
        ledger: FactLedgerPort | _OutboundSource,
        state_dir: str | os.PathLike[str],
        *,
        cooldown_sec: int = DEFAULT_COOLDOWN_SEC,
        notify: Callable[[Mapping[str, Any]], None] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if cooldown_sec < 0:
            raise ValueError("Alert cooldown must be nonnegative")
        self._ledger = ledger
        self._state_dir = Path(state_dir)
        self._cooldown = cooldown_sec
        self._notify = notify
        self._clock = clock

    def run_once(self, *, limit: int = 200) -> dict:
        """Process one incremental batch and deliver any pending alerts."""
        if limit <= 0:
            raise ValueError("Triage batch limit must be positive")
        with inbox.locked_state_dir(self._state_dir) as dir_fd:
            state = inbox.read_state(dir_fd)
            batch, cursor = self._ledger.read_outbound_allowlist_batch(since_cursor=state["cursor"], limit=limit)
            now = self._clock()
            grouped = _group_new_anomalies(batch, state["tickets"], now) if batch else {}
            opened, suppressed = _update_tickets(state, grouped, now, self._cooldown)
            if grouped or cursor != state["cursor"]:
                state["cursor"] = cursor
                inbox.write_state(dir_fd, state)

            alerts = []
            pending = state["pending_alerts"]
            for ticket_id, alert in list(pending.items()):
                if self._notify is not None:
                    self._notify(dict(alert))
                state["tickets"][ticket_id]["last_alert_at"] = self._clock()
                del pending[ticket_id]
                inbox.write_state(dir_fd, state)
                alerts.append(alert)
        return {
            "new_events": len(batch), "anomalies": sum(len(events) for events in grouped.values()),
            "new_tickets": opened, "suppressed_alerts": suppressed, "alerts": alerts,
        }

    def list_open_tickets(self) -> tuple[dict, ...]:
        return inbox.list_open_tickets(self._state_dir)

    def resolve_ticket(self, ticket_id: str, commit_sha: str = "manual", note: str = "") -> dict:
        return inbox.resolve_ticket(self._state_dir, ticket_id, commit_sha, note)
