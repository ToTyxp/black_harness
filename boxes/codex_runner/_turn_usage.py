"""Usage and tool telemetry for one routed turn."""

import time

from contracts.ports.runner_contract import VALID_TOOL_KINDS

from .app_server import turn_id


NON_TOOL_ITEMS = {"agentMessage", "userMessage", "reasoning", "plan", "enteredReviewMode", "exitedReviewMode"}


def _usage_counts(values: dict) -> tuple[int, int, int]:
    return tuple(
        value if type(value := values.get(key)) is int and value >= 0 else 0
        for key in ("inputTokens", "cachedInputTokens", "outputTokens")
    )


class TurnUsage:
    def __init__(
        self,
        effort: str | None,
        children: set[str],
        requested_tier: str | None = None,
        *,
        model: str | None = None,
        sandbox: str | None = None,
        policy_id: str = "",
    ) -> None:
        self.input_tokens = self.cached_input_tokens = self.output_tokens = 0
        self.started = time.monotonic()
        self.queue_wait_ms = 0.0
        self.dispatched: float | None = None
        self.first_output: float | None = None
        self.first_message: float | None = None
        self.finished: float | None = None
        self.attempt_root_output = 0
        self.last_updated = 0.0
        self.totals = {}
        self.effort = effort
        self.model = model or None
        self.sandbox = sandbox or None
        self.policy_id = policy_id
        self.last_denial_rule = ""
        self.denial_rules: list[str] = []
        self.requested_tier = requested_tier
        self.resolved_tier: str | None = None
        self.children = children
        self.last_tool_kind = "none"
        self.steps = set()
        self.compactions = {}
        self.compaction_notices = {}
        self.approval_green = self.approval_red = 0

    def start_attempt(self) -> None:
        # Tier retries have distinct dispatch times but share the turn's token ledger.
        self.dispatched = time.monotonic()
        self.first_output = self.first_message = self.finished = None
        self.attempt_root_output = 0

    def record_stream(self, method: str, params: dict) -> None:
        if self.dispatched is None or self.first_message is not None:
            return
        if method not in ("item/agentMessage/delta", "item/reasoning/textDelta",
                          "item/reasoning/summaryTextDelta", "item/plan/delta"):
            return
        if not isinstance(params.get("itemId"), str) or not isinstance(delta := params.get("delta"), str) or not delta:
            return
        now = time.monotonic()
        if self.first_output is None:
            self.first_output = now
        if method == "item/agentMessage/delta":
            self.first_message = now

    def record_denial(self, rule: str) -> None:
        self.approval_red += 1
        self.last_denial_rule = rule
        if rule and rule not in self.denial_rules:
            self.denial_rules.append(rule)

    def update(self, sid: str, usage: dict) -> None:
        last, total = usage.get("last"), usage.get("total")
        if not isinstance(total, dict) and not isinstance(last, dict):
            return
        if isinstance(total, dict):
            counts = _usage_counts(total)
            previous = self.totals.get(sid, (0, 0, 0))
            if sid in self.totals and counts == previous:
                return
            self.totals[sid] = counts
        if isinstance(last, dict):
            input_tokens, cached, output = _usage_counts(last)
        else:
            input_tokens, cached, output = (max(current - old, 0) for current, old in zip(counts, previous))
        self.input_tokens += input_tokens
        self.cached_input_tokens += cached
        self.output_tokens += output
        # The decode window tracks only the root thread's message stream.
        if sid not in self.children:
            self.attempt_root_output += output
        self.last_updated = time.monotonic()

    def record_step(self, sid: str, params: dict, item: dict) -> None:
        kind, item_id = item.get("type"), item.get("id")
        if not isinstance(kind, str) or not isinstance(item_id, str) or kind in NON_TOOL_ITEMS:
            return
        pair = (sid, item_id)
        if pair in self.steps:
            return
        self.steps.add(pair)
        if kind == "contextCompaction":
            thread_turn = (sid, turn_id(params))
            self.compactions[thread_turn] = self.compactions.get(thread_turn, 0) + 1
        else:
            self.last_tool_kind = kind if kind in VALID_TOOL_KINDS else "other"

    def record_compaction_notice(self, sid: str, params: dict) -> None:
        key = (sid, turn_id(params))
        self.compaction_notices[key] = self.compaction_notices.get(key, 0) + 1

    def snapshot(self, *, final: bool = False) -> dict:
        now = time.monotonic()
        if final and self.finished is None:
            self.finished = now
        end = self.finished if self.finished is not None else now
        elapsed = max(end - self.started, 0.0)
        ttft = (max(self.first_output - self.dispatched, 0.0)
                if self.first_output is not None and self.dispatched is not None else None)
        decode = max(end - self.first_message, 0.0) if self.first_message is not None else None
        output = self.attempt_root_output
        data = {
            "queue_wait_ms": self.queue_wait_ms,
            "ttft_ms": round(ttft * 1000, 3) if ttft is not None else None,
            "decode_ms": round(decode * 1000, 3) if decode is not None else None,
            "decode_tok_per_sec": round(output / decode, 3) if decode and output > 0 else None,
            "input_tokens": self.input_tokens,
            "cached_input_tokens": self.cached_input_tokens,
            "output_tokens": self.output_tokens,
            "tok_per_sec": (
                round(self.output_tokens / max(elapsed, 0.001), 3)
                if self.last_updated else None
            ),
            "cache_hit_rate": (
                self.cached_input_tokens / self.input_tokens if self.input_tokens else None
            ),
            "step_count": len(self.steps),
            "elapsed_sec": elapsed,
            "last_tool_kind": self.last_tool_kind,
            "subagent_spawns": len(self.children),
            # The legacy notice and the item can describe the same compaction.
            "compaction_count": sum(
                max(self.compactions.get(key, 0), self.compaction_notices.get(key, 0))
                for key in self.compactions.keys() | self.compaction_notices.keys()
            ),
            "approval_green": self.approval_green,
            "approval_red": self.approval_red,
            "policy_id": self.policy_id,
            "last_denial_rule": self.last_denial_rule,
            "denial_rules": list(self.denial_rules),
            "effort": self.effort,
        }
        if self.model:
            data["model"] = self.model
        if self.sandbox:
            data["sandbox"] = self.sandbox
        if self.requested_tier is not None:
            data["requested_tier"] = self.requested_tier
        if self.resolved_tier is not None:
            data["resolved_tier"] = self.resolved_tier
        return data
