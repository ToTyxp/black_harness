"""Read audit inputs and retain source locations without exposing raw evidence."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
import json
import math

from .capture_schema import LAYERS, redact_secrets, redact_text


def sanitize(value):
    """Return the capture redactor's sanitized value."""
    return redact_secrets(value)[0]


def obj(value):
    return value if isinstance(value, dict) else {}


def sequence(value):
    return value if isinstance(value, list) else []


def pick(data, *keys):
    return next((data[key] for key in keys if key in data and data[key] is not None), None)


def reference(data, *keys):
    return {key: data[key] for key in keys if type(data.get(key)) in (str, int)}


def _redact_stderr(frame, private_key_ends):
    if frame.event != "rpc_stderr" or not isinstance(text := frame.data.get("text"), str):
        return False
    stream = tuple(reference(frame.data, "run_id", "dispatch_id", "session_id").items())
    cleaned, end = redact_text(text, private_key_ends.get(stream))
    if end is None:
        private_key_ends.pop(stream, None)
    else:
        private_key_ends[stream] = end
    if cleaned != text:
        frame.data.update(text=cleaned, redacted=True)
        return True
    return False


def timestamp(value):
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                return parsed.timestamp()
        except ValueError:
            pass
    return None


def _invalid_constant(value):
    raise ValueError("Non-JSON number")


def _finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        _invalid_constant(value)
    return number


def load_json(path):
    if path is None or not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"), parse_constant=_invalid_constant, parse_float=_finite_float)
    except (ValueError, RecursionError):
        return None


def jsonl(path, *, keep_terminator=False):
    """Yield line locations even when a producer left a truncated or malformed record."""
    if path is None or not path.is_file():
        return
    with path.open("rb") as stream:
        for line_number, binary in enumerate(stream, 1):
            if not binary.strip() and (not keep_terminator or binary.endswith(b"\n")):
                continue
            try:
                line = binary.decode("utf-8")
                record = json.loads(line, parse_constant=_invalid_constant, parse_float=_finite_float)
            except UnicodeDecodeError:
                line, record = binary.decode("utf-8", errors="replace"), None
            except (ValueError, RecursionError):
                record = None
            yield line_number, record if isinstance(record, dict) else None, line if keep_terminator else line.rstrip("\n")


def related(base, value):
    return base / value if isinstance(value, str) and value else None


@dataclass
class Frame:
    event: str
    layer: str
    data: dict
    ref: dict
    moment: float | None = None
    order: int = 0


class Evidence:
    def __init__(self, manifest):
        self.manifest = manifest
        self.frames = []
        self.by_event = defaultdict(list)
        self.capture_leaks = []
        self.capture_complete = False
        self.capture_malformed = False
        self.capture_truncated = False
        self.artifacts = {}

    def add(self, frame):
        frame.order = len(self.frames)
        self.frames.append(frame)
        self.by_event[frame.event].append(frame)

    def get(self, *events):
        return sorted((frame for event in events for frame in self.by_event[event]),
                      key=lambda frame: frame.order)

    def load_capture(self, path):
        if path is None or not path.is_file():
            return
        self.capture_complete = True
        self.artifacts["source_capture"] = True
        private_key_ends = {}
        for line, raw, text in jsonl(path, keep_terminator=True):
            if not text.endswith("\n"):
                self.capture_complete = False
                self.capture_truncated = True
            if raw is None:
                self.capture_complete = False
                self.capture_malformed = True
                if sanitize(text) != text:
                    self.capture_leaks.append({"line": line})
                continue
            frame = capture_frame(raw, line)
            if _redact_stderr(frame, private_key_ends) or sanitize(raw) != raw:
                self.capture_leaks.append(frame.ref)
            if frame.event:
                self.add(frame)
            else:
                self.capture_complete = False
                self.capture_malformed = True

    def source_integrity(self):
        inherited = obj(self.manifest.get("source_integrity"))
        malformed = self.capture_malformed or inherited.get("malformed") is True
        truncated = self.capture_truncated or inherited.get("truncated") is True
        return {
            "capture_complete": (self.capture_complete and inherited.get("capture_complete") is not False
                                 and not malformed and not truncated),
            "malformed": malformed,
            "truncated": truncated,
            "redaction_failed": bool(self.capture_leaks) or inherited.get("redaction_failed") is True,
        }

    def load_events(self, directory, exclude=()):
        if directory is None or not directory.is_dir():
            return
        excluded = {path.resolve() for path in exclude if path is not None}
        count = 0
        for path in sorted(directory.glob("*.jsonl")):
            if path.resolve() in excluded:
                continue
            for line, raw, _ in jsonl(path):
                if raw is None or "step_index" in raw:
                    continue
                frame = capture_frame(raw, line, default_layer="host_hook")
                if frame.event:
                    self.add(frame)
                    count += 1
        self.artifacts["event_frames"] = count


def capture_frame(raw, line, default_layer="rehearsal"):
    event = pick(raw, "event", "action", "type")
    if "event" not in raw and isinstance(raw.get("component"), str) and isinstance(raw.get("action"), str):
        # Local telemetry describes an operation but omits its audit-specific facts.
        event = f"telemetry:{raw['action']}"
    layer = raw.get("layer", default_layer)
    metadata = reference(raw, "run_id", "session_id", "dispatch_id", "rpc_id", "thread_id", "turn_id", "connection_id")
    data = {**raw, **obj(raw.get("payload")), **metadata}
    data.pop("payload", None)
    ref = reference(data, "seq", "step_index", "event_id", "session_id")
    moment = timestamp(pick(data, "created_at", "ts", "timestamp"))
    if "source_moment" in data:
        moment = data["source_moment"] if type(data["source_moment"]) in (int, float) else None
    return Frame(event if isinstance(event, str) else "",
                 layer if isinstance(layer, str) and layer in LAYERS else default_layer,
                 data, ref or {"line": line}, moment)


def before(left, right):
    same_session = left.ref.get("session_id") == right.ref.get("session_id")
    if left.layer == right.layer == "transcript" and same_session:
        left_step, right_step = left.ref.get("step_index"), right.ref.get("step_index")
        if type(left_step) is int and type(right_step) is int:
            return left_step < right_step
    if left.moment is not None and right.moment is not None and left.moment != right.moment:
        return left.moment < right.moment
    if left.layer == right.layer == "transcript" and not same_session:
        return None
    return left.order < right.order


def event_path(directory, manifest, *keys):
    return related(directory, pick(manifest, *keys))


def bundle_path(directory, manifest, standard, *keys):
    """Recover moved bundle-owned paths while honoring explicit external inputs."""
    local = directory / standard
    recorded = event_path(directory, manifest, *keys)
    if recorded is None:
        return local
    raw = pick(manifest, *keys)
    if not raw.startswith("/"):
        return recorded
    capture = manifest.get("capture_log")
    anchor = related(directory, capture) if isinstance(capture, str) and capture.startswith("/") else None
    # Legacy producers stored all three conventional paths under the capture's parent.
    relocated = (recorded.name == standard and anchor is not None and anchor.name == "capture.jsonl"
                 and (directory / "capture.jsonl").is_file() and recorded.parent == anchor.parent)
    if local.exists() and (relocated or not recorded.exists()):
        return local
    return recorded


_RECOVERY_TRIGGERS = ("trigger_exit_code", "worker_exit_code", "initial_exit_code",
                      "anomaly_exit_code", "original_exit_code")
_RECOVERY_MEASUREMENTS = {"salvage": ("continuation_passed",),
                          "recast": ("reset_to_base", "notes_preserved", "recast_archive")}


def recovery_cases(ev, name, exit_code):
    for frame in ev.get(f"{name}_check", "salvage_recast_check", "salvage_or_recast_check"):
        raw = frame.data
        data = obj(pick(raw, f"{name}_check", name, f"exit_{exit_code}")) or raw
        trigger = pick(data, *_RECOVERY_TRIGGERS)
        if frame.event != f"{name}_check" and data is raw:
            if any(isinstance(raw.get(key), dict) for key in
                   ("salvage_check", "salvage", "exit_75", "recast_check", "recast", "exit_79")):
                continue
            if (trigger if trigger is not None else raw.get("exit_code")) != exit_code and not any(
                field in raw for field in _RECOVERY_MEASUREMENTS[name]
            ):
                continue
        yield frame, data, trigger if trigger is not None else data.get("exit_code"), trigger


def salvage_evidence(ev):
    for frame, data, trigger, _ in recovery_cases(ev, "salvage", 75):
        count = pick(data, "continuation_count", "resume_count", "resume_attempts", "continuations", "resume_attempt_count")
        if count is None and data.get("resumed_once") is True:
            count = 1
        yield frame, {
            "trigger": trigger,
            "continuation_count": count,
            "continuation_passed": data.get("continuation_passed"),
            "salvaged_head_sha": pick(data, "salvaged_head_sha", "salvaged_sha", "salvage_sha"),
            "expected_head_sha": pick(data, "expected_head_sha", "continuation_head_sha", "resume_head_sha",
                                      "resumed_head_sha", "continuation_expected_head_sha",
                                      "resume_expected_head_sha", "expected_resume_head_sha"),
            "legacy_violation": data.get("resumed_once") is False or data.get("second_exit75_stopped") is False,
        }


def recast_evidence(ev):
    for frame, data, trigger, legacy_trigger in recovery_cases(ev, "recast", 79):
        result = pick(data, "recast_exit_code", "recast_rc", "recast_succeeded", "recast_ok", "recast_success")
        if result is None and legacy_trigger is not None:
            result = data.get("exit_code")
        yield frame, {**data, "trigger": trigger, "result": result}
