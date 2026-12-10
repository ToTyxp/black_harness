"""Shared JSON-RPC dispatch and stdio framing for fake Codex app-servers."""

from itertools import count
import json
import sys
from threading import Lock


class FakeCodex:
    def __init__(self, emit):
        self.emit = emit
        self.ids = count(1)
        self.handlers = {
            "initialize": self.initialize,
            "model/list": self.model_list,
            "thread/start": self.open_thread,
            "thread/resume": self.open_thread,
            "thread/unsubscribe": self.unsubscribe,
            "turn/start": self.start_turn,
            "turn/interrupt": self.interrupt,
        }

    def dispatch(self, message):
        method, request_id = message.get("method"), message.get("id")
        if method is None:
            self.receive_reply(request_id, message)
        elif handler := self.handlers.get(method):
            handler(method, request_id, message.get("params") or {})
        elif request_id is not None:
            self.unknown_method(method, request_id, {})

    def send(self, **message):
        self.emit(message)

    def reply(self, request_id, result=None):
        self.send(id=request_id, result={} if result is None else result)

    def notice(self, method, **params):
        self.send(method=method, params=params)

    def unknown_method(self, method, request_id, params):
        self.send(id=request_id, error={"code": -32601, "message": "Unknown method"})

    model_list = unknown_method

    def initialize(self, method, request_id, params):
        self.reply(request_id)

    unsubscribe = interrupt = initialize

    def open_thread(self, method, request_id, params):
        raise NotImplementedError

    def start_turn(self, method, request_id, params):
        raise NotImplementedError

    def receive_reply(self, request_id, message):
        pass


def serve_stdio(server, *args):
    lock = Lock()

    def emit(message):
        with lock:
            print(json.dumps(message), flush=True)

    peer = server(emit, *args)
    for line in sys.stdin:
        if line.strip():
            peer.dispatch(json.loads(line))
