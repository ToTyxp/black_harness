"""Attribute NDJSON messages without changing the app-server wire stream."""

from collections import defaultdict
import json
import threading


def text_bytes(data):
    return data.decode("utf-8", errors="surrogateescape")


def object_value(value):
    return value if isinstance(value, dict) else {}


def identifier(value):
    return value if type(value) in {int, str} else None


def field(obj, *keys):
    for key in keys:
        if (value := identifier(obj.get(key))) is not None:
            return value
    return None


def identifiers(data):
    data = object_value(data)
    thread = object_value(data.get("thread"))
    turn = object_value(data.get("turn"))
    item = object_value(data.get("item"))
    return (
        field(data, "threadId", "thread_id", "conversationId") or field(thread, "id")
        or field(turn, "threadId", "thread_id") or field(item, "threadId", "thread_id"),
        field(data, "turnId", "turn_id") or field(turn, "id") or field(item, "turnId", "turn_id"),
        field(data, "itemId", "item_id") or field(item, "id"),
    )


class LineFramer:
    """Observe complete lines while the relay forwards original chunks."""

    def __init__(self, on_line):
        self.on_line = on_line
        self.pending = bytearray()

    def feed(self, chunk):
        lines = chunk.split(b"\n")
        self.pending.extend(lines[0])
        if len(lines) > 1:
            self.on_line(bytes(self.pending))
            self.pending.clear()
            for line in lines[1:-1]:
                self.on_line(line)
            self.pending.extend(lines[-1])

    def finish(self):
        if self.pending:
            self.on_line(bytes(self.pending))
            self.pending.clear()


class RpcCapture:
    def __init__(self, record):
        self.record = record
        self.lock = threading.Lock()
        self.pending = {"in": {}, "out": {}}
        self.turn_threads = {}
        self.items = defaultdict(set)
        self.turn_items = defaultdict(set)

    def line(self, direction, line):
        try:
            message = json.loads(line)
        except (ValueError, RecursionError):
            message = None
        with self.lock:
            event = "rpc_" + direction
            if not isinstance(message, dict):
                self.record(event, {"method": None, "raw": text_bytes(line)})
                return
            rpc_id, method, thread, turn = self.correlate(direction, message)
            self.record(event, {"method": method, "message": message},
                        rpc_id=rpc_id, thread_id=thread, turn_id=turn)

    def correlate(self, direction, message):
        method = message.get("method")
        rpc_id = identifier(message.get("id"))
        data = message.get("params") if method is not None else message.get("result")
        thread, turn, item = identifiers(data)

        if method is None and rpc_id is not None:
            other = "out" if direction == "in" else "in"
            method, request_thread, request_turn = self.pending[other].pop(rpc_id, (None, None, None))
            thread = thread or request_thread
            turn = turn or request_turn
        if turn and not thread:
            thread = self.turn_threads.get(turn)
        if item and (not thread or not turn):
            matches = {(t, r) for t, r in self.items.get(item, ())
                       if (not thread or t == thread) and (not turn or r == turn)}
            if len(matches) == 1:
                thread, turn = matches.pop()
        if thread and turn:
            self.turn_threads[turn] = thread
            if item:
                self.items[item].add((thread, turn))
                self.turn_items[(thread, turn)].add(item)

        if "method" in message and rpc_id is not None:
            # Client and server request IDs occupy independent namespaces.
            self.pending[direction][rpc_id] = (method, thread, turn)
        if method == "turn/completed":
            for item_id in self.turn_items.pop((thread, turn), ()):
                contexts = self.items[item_id]
                contexts.discard((thread, turn))
                if not contexts:
                    del self.items[item_id]
        if method == "thread/closed" or (
            method == "thread/unsubscribe" and object_value(data).get("status") == "unsubscribed"
        ):
            self.turn_threads = {key: value for key, value in self.turn_threads.items() if value != thread}
        return rpc_id, method, thread, turn
