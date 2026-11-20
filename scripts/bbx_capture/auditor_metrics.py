"""Build the performance profile from observed timestamps and telemetry counters."""

from collections import Counter, defaultdict
import math

from .auditor_input import obj, pick

_FIELDS = ("spawn_ms", "tok_per_sec", "output_tokens", "compaction_count")
_ALIASES = {"spawn_ms": ("spawn_latency_ms", "mean_spawn_ms"), "tok_per_sec": ("tokens_per_sec",),
            "output_tokens": ("total_output_tokens",), "compaction_count": ("compactions",)}
_METRICS_EVENTS = {"timeline_metrics", "performance_metrics", "latency_profile", "telemetry_summary"}


def _number(value):
    return type(value) in (float, int) and 0 <= value < math.inf


def metrics_for(ev):
    layers = Counter(frame.layer for frame in ev.frames)
    durations = []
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
        duration = pick(values, "duration_ms", "elapsed_ms", "wall_ms")
        if _number(duration):
            durations.append(duration)
            layer_durations[frame.layer].append(duration)
        accepted = []
        rejected = type(duration) in (float, int) and duration < 0
        for key in _FIELDS:
            value = pick(values, key, *_ALIASES[key])
            if _number(value):
                target = summary if frame.event in _METRICS_EVENTS else observed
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
    metrics = {"frames": len(ev.frames), "frames_by_layer": dict(sorted(layers.items())),
               "duration_ms": round(sum(durations), 3) if durations else None,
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
    hints = []
    if metrics["compaction_count"]:
        hints.append("已发生上下文压缩，可结合轮次定位载荷增长")
    elif metrics["compaction_count"] == 0:
        hints.append("本次采集未发生上下文压缩")
    metrics["inflation_hints"] = hints
    return metrics, refs, invalid


def timeline(ev, check):
    metrics, refs, invalid = metrics_for(ev)
    ev.metrics = metrics
    missing = [key for key in ("duration_ms", *_FIELDS) if metrics[key] is None]
    if invalid:
        check.fail("性能遥测含负数计数或耗时", invalid)
    if missing:
        for key in missing:
            check.need(key, refs)
    elif metrics["frames_by_layer"]:
        check.cover("timeline_metrics", refs or ev.frames[:1])
