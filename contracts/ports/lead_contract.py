"""Public values passed between the launcher and the host guard."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Protocol, Sequence

from .worktree_contract import BranchInstanceSnapshot

RELAY_AGENT = "bbx-relay"
SQUAD_AGENT = "bbx-squad-lead"
DEPUTY_AGENT = "bbx-deputy-lead"
LEAD_TIERS = ("flash", "inherit")
RELAY_RESUME = {
    "sync": "同步冻结基准并复验交卷，保留已用修复额度。",
    "repair": "主控批准在原边界内续批一个修复窗口，按原规程复审交卷。",
}


@dataclass(frozen=True)
class LeadReply:
    conversation: str
    recipient: str
    report_json: str
    usage: tuple[tuple[str, int], ...]
    duration_ms: int


class LeadPort(Protocol):
    def dispatch(self, repo: Path, snapshot: BranchInstanceSnapshot, tier: str, *,
                 conversation: Optional[str], action: Optional[str],
                 on_bound: Optional[Callable[[], None]] = None) -> LeadReply:
        """Call on_bound once after all binding copies are persisted, before awaiting the report."""
        ...

    def gc(self, *, apply: bool = False, sealed_keys: Sequence[str] = (),
           primary_keys: Sequence[str] = ()) -> Mapping[str, Any]: ...
