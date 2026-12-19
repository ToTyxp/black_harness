"""Read native planner usage without writing to the transcript or ledger."""

from collections.abc import Callable, Iterator
from datetime import datetime
import os
from pathlib import Path

from contracts.ports.ledger_contract import FactEventInput

from .storage import open_regular, read_records


def _count(value: object) -> int | None:
    return value if type(value) is int and 0 <= value < 2**63 else None


def iter_agy_events(
    transcript_path: str | os.PathLike[str], *, session_id: str, workspace: str = "",
    on_corrupt: Callable[[int], None] | None = None,
) -> Iterator[FactEventInput]:
    """Yield planner usage in file order and report any corrupt record count at the end."""
    if not session_id.strip():
        raise ValueError("Expected a non-empty session ID")
    path = Path(transcript_path)
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with open_regular(parent, path.name) as fd, os.fdopen(fd, "rb", closefd=False) as stream:
            for row in read_records(stream, on_corrupt=on_corrupt):
                if row.get("type") != "PLANNER_RESPONSE":
                    continue
                created_at = row.get("created_at")
                step = _count(row.get("step_index"))
                if not isinstance(created_at, str) or step is None:
                    continue
                try:
                    datetime.fromisoformat(created_at)
                except ValueError:
                    continue
                yield FactEventInput(
                    component="other", action="agy_response", exit_code=0, provider="agy",
                    conversation_id=session_id, workspace=workspace, transcript_path=str(path),
                    idempotency_key=f"agy:{session_id}:{created_at}:{step}",
                    metrics={
                        "created_at": created_at,
                        "input_tokens": _count(row.get("input_tokens")),
                        "cached_input_tokens": _count(row.get("cache_read_tokens")),
                        "output_tokens": _count(row.get("output_tokens")),
                        "reasoning_tokens": _count(row.get("reasoning_tokens")),
                        "response_duration_ms": _count(row.get("response_duration_ms")),
                    },
                )
    finally:
        os.close(parent)
