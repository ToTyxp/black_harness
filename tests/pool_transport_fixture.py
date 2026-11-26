"""Process-local transport substitute for test sandboxes that forbid socket bind."""

import asyncio
import json
import os
from pathlib import Path
import time
from uuid import uuid4


class Reply:
    def __init__(self, path, reader):
        self.path = path
        self.reader = reader
        self.data = b""
        self.sent = False

    def write(self, data):
        self.data += data

    async def drain(self):
        if self.reader.at_eof():
            return
        temporary = self.path.with_suffix(".tmp")
        temporary.write_bytes(self.data)
        temporary.replace(self.path)
        self.sent = True

    def close(self):
        pass

    async def wait_closed(self):
        if not self.sent and not self.reader.at_eof():
            self.path.touch()


class Inbox:
    def __init__(self, path, callback):
        self.path = path
        self.callback = callback
        self.handlers = {}

    async def poll(self):
        while True:
            for request in self.path.glob("*.request"):
                reader = asyncio.StreamReader()
                reader.feed_data(request.read_bytes())
                request.unlink()
                task = asyncio.create_task(self.callback(reader, Reply(request.with_suffix(".reply"), reader)))
                self.handlers[request] = (reader, task)
                task.add_done_callback(lambda _, path=request: self.handlers.pop(path, None))
            for marker in self.path.glob("*.eof"):
                request = marker.with_suffix(".request")
                if handler := self.handlers.get(request):
                    handler[0].feed_eof()
                elif request.exists():
                    # The request may have arrived after this poll's request scan.
                    continue
                marker.with_suffix(".reply").unlink(missing_ok=True)
                marker.unlink()
            await asyncio.sleep(.005)

    async def __aenter__(self):
        self.task = asyncio.create_task(self.poll())
        return self

    async def __aexit__(self, *_):
        self.task.cancel()
        handlers = [task for _, task in self.handlers.values()]
        for task in handlers:
            task.cancel()
        await asyncio.gather(self.task, *handlers, return_exceptions=True)


def install(pool):
    directory = Path(os.environ["TEST_POOL_INBOX"])
    directory.mkdir(mode=0o700, exist_ok=True)

    async def start(callback, path, **kwargs):
        path.touch(mode=0o600)
        return Inbox(directory, callback)

    def exchange(config, request, timeout):
        state = pool.read_json(config / pool.STATE, {})
        if not state:
            raise pool.PoolUnavailable("Mock pool is offline")
        base = directory / uuid4().hex
        temporary, incoming, reply = (base.with_suffix(ext) for ext in (".tmp", ".request", ".reply"))
        temporary.write_text(json.dumps({**request, "token": state["token"]}) + "\n")
        temporary.replace(incoming)
        deadline = time.monotonic() + timeout
        received = False
        try:
            while time.monotonic() < deadline:
                if reply.exists():
                    data = reply.read_text()
                    reply.unlink()
                    received = True
                    return json.loads(data)
                time.sleep(.005)
            raise TimeoutError("Mock pool reply timed out")
        finally:
            if not received:
                base.with_suffix(".eof").touch()

    pool.asyncio.start_unix_server = start
    pool.socket_exchange = exchange
