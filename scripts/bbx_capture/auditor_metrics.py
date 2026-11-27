"""Build the performance profile from observed timestamps and telemetry counters."""

from collections import Counter, defaultdict
import math

from .auditor_input import obj, pick
from .auditor_rpc import _messages

_REQUIRED = ("spawn_ms", "tok_per_sec", "output_tokens", "compaction_count")
_FIELDS = (*_REQUIRED, "suppressed_output_bytes")
_ALIASES = {"spawn_ms": ("spawn_latency_ms", "mean_spawn_ms"), "tok_per_sec": ("tokens_per_sec",),
            "output_tokens": ("total_output_tokens",), "compaction_count": ("compactions",),
            "suppressed_output_bytes": ()}
_METRICS_EVENTS = {"timeline_metrics", "performance_metrics", "latency_profile", "telemetry_summary"}
_HIGH_SUPPRESSED_BYTES = 1024 * 1024
_HIGH_OUTPUT_TOKENS = 16_384


def _number(value):
    return type(value) in (float, int) and 0 <= value < math.inf


def _counter(value):
    return value if type(value) is int and value >= 0 else None


def _rpc_counters(ev):
    deltas = []
    snapshots = {}
    previous = {}
    seen = set()
    compacted = []
    refs = []
    for msg in _messages(ev):
        if msg.response or msg.frame.event != "rpc_out":
            continue
        if msg.method == "thread/compacted":
            compacted.append(msg.frame)
            continue
        if msg.method != "thread/tokenUsage/updated":
            continue
        usage = obj(pick(msg.params, "tokenUsage", "token_usage"))
        total = obj(usage.get("total"))
        stamp = _counter(pick(total, "totalTokens", "total_tokens"))
        cumulative = _counter(pick(total, "outputTokens", "output_tokens"))
        delta = _counter(pick(obj(usage.get("last")), "outputTokens", "output_tokens"))
        if delta is None and cumulative is None:
            continue
        thread = msg.thread or msg.frame.ref.get("session_id") or msg.frame.order
        turn = (thread, msg.turn)
        identity = (turn, stamp)
        if stamp is not None and identity in seen:
            continue
        refs.append(msg.frame)
        if stamp is not None:
            seen.add(identity)
        if delta is None:
            prior = previous.get(thread, 0)
            deltas.append(cumulative - prior if cumulative >= prior else cumulative)
        elif stamp is not None or msg.turn is None:
            deltas.append(delta)
        else:
            snapshots[turn] = delta
        if cumulative is not None:
            previous[thread] = cumulative
    counters = {"output_tokens": sum(deltas) + sum(snapshots.values()) if refs else None,
                "compaction_count": len(compacted) if compacted else None}
    return counters, {"output_tokens": refs, "compaction_count": compacted}


def metrics_for(ev):
    layers = Counter(frame.layer for frame in ev.frames)
    durations = []
    wall_clock = None
    layer_durations = defaultdict(list)
    moments = [frame.moment for frame in ev.frames if frame.moment is not None]
    observed = {key: [] for key in _FIELDS}
    summary = {key: [] for key in _FIELDS}
    refs = []
    invalid = []
    for frame in ev.frames:
        data = frame.data
        nested = obj(pick(data, "metrics", "probe_metrics", "profile", "latency"))
        values = {**data, **nested}
        rehearsal_summary = frame.layer == "rehearsal" and frame.event == "summary"
        duration = data.get("duration_ms") if rehearsal_summary else pick(values, "duration_ms", "elapsed_ms", "wall_ms")
        if _number(duration):
            if rehearsal_summary:
                wall_clock = duration
            else:
                durations.append(duration)
                layer_durations[frame.layer].append(duration)
        accepted = []
        rejected = type(duration) in (float, int) and duration < 0
        for key in _FIELDS:
            value = pick(values, key, *_ALIASES[key])
            if _number(value):
                target = summary if rehearsal_summary or frame.event in _METRICS_EVENTS else observed
                target[key].append(value)
                accepted.append(key)
            elif type(value) in (float, int) and value < 0:
                rejected = True
        if rejected:
            invalid.append(frame)
        if accepted or _number(duration):
            refs.append(frame)
    if not durations and len(moments) > 1:
        durations.append(round((max(moments) - min(moments)) * 1000, 3))
    duration = wall_clock if wall_clock is not None else sum(durations) if durations else None
    metrics = {"frames": len(ev.frames), "frames_by_layer": dict(sorted(layers.items())),
               "duration_ms": round(duration, 3) if duration is not None else None,
               "duration_ms_by_layer": {layer: round(sum(values), 3)
                                        for layer, values in sorted(layer_durations.items())}}
    for key in _FIELDS:
        if summary[key]:
            metrics[key] = summary[key][-1]
        elif not observed[key]:
            metrics[key] = None
        elif key in {"spawn_ms", "tok_per_sec"}:
            values = observed[key]
            metrics[key] = round(sum(values) / len(values), 3)
        else:
            metrics[key] = sum(observed[key])
    if metrics["output_tokens"] is None or metrics["compaction_count"] is None:
        counters, rpc_refs = _rpc_counters(ev)
        for key, value in counters.items():
            if metrics[key] is None and value is not None:
                metrics[key] = value
                refs.extend(rpc_refs[key])
    hints = []
    if metrics["compaction_count"]:
        hints.append("已发生上下文压缩，可结合轮次定位载荷增长")
    elif metrics["compaction_count"] == 0:
        hints.append("本次采集未发生上下文压缩")
    if (metrics["suppressed_output_bytes"] or 0) >= _HIGH_SUPPRESSED_BYTES:
        hints.append("累计抑制输出达到 1 MiB，可检查命令日志体积")
    if (metrics["output_tokens"] or 0) >= _HIGH_OUTPUT_TOKENS:
        hints.append("累计输出达到 16384 Token，可检查长轮次的载荷")
    metrics["inflation_hints"] = hints
    return metrics, refs, invalid


def timeline(ev, check):
    metrics, refs, invalid = metrics_for(ev)
    ev.metrics = metrics
    missing = [key for key in ("duration_ms", *_REQUIRED) if metrics[key] is None]
    if invalid:
        check.fail("性能遥测含负数计数或耗时", invalid)
    if missing:
        for key in missing:
            check.need(key, refs)
    elif metrics["frames_by_layer"]:
        check.cover("timeline_metrics", refs or ev.frames[:1])
