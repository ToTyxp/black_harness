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


def jsonl(path):
    """Yield line locations even when a producer left a truncated or malformed record."""
    if path is None or not path.is_file():
        return
    with path.open(encoding="utf-8", errors="replace") as stream:
        for line_number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                record = json.loads(line, parse_constant=_invalid_constant, parse_float=_finite_float)
            except (ValueError, RecursionError):
                record = None
            yield line_number, record if isinstance(record, dict) else None, line.rstrip("\n")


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
        for line, raw, text in jsonl(path):
            if raw is None:
                self.capture_complete = False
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
    metadata = reference(raw, "run_id", "session_id", "dispatch_id", "rpc_id", "thread_id", "turn_id")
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
