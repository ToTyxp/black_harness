"""Process-local transport substitute for test sandboxes that forbid socket bind."""

import asyncio
import json
import os
from pathlib import Path
import time
from uuid import uuid4


class Reply:
    def __init__(self, path):
        self.path = path
        self.data = b""

    def write(self, data):
        self.data += data

    async def drain(self):
        temporary = self.path.with_suffix(".tmp")
        temporary.write_bytes(self.data)
        temporary.replace(self.path)

    def close(self):
        pass

    async def wait_closed(self):
        if not self.path.exists():
            self.path.touch()


class Inbox:
    def __init__(self, path, callback):
        self.path = path
        self.callback = callback
        self.tasks = set()

    async def poll(self):
        while True:
            for request in self.path.glob("*.request"):
                reader = asyncio.StreamReader()
                reader.feed_data(request.read_bytes())
                request.unlink()
                task = asyncio.create_task(self.callback(reader, Reply(request.with_suffix(".reply"))))
                self.tasks.add(task)
                task.add_done_callback(self.tasks.discard)
            await asyncio.sleep(.005)

    async def __aenter__(self):
        self.task = asyncio.create_task(self.poll())
        return self

    async def __aexit__(self, *_):
        self.task.cancel()
        await asyncio.gather(self.task, *self.tasks, return_exceptions=True)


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
        folder = directory
        base = folder / uuid4().hex
        temporary, incoming, reply = (base.with_suffix(ext) for ext in (".tmp", ".request", ".reply"))
        temporary.write_text(json.dumps({**request, "token": state["token"]}) + "\n")
        temporary.replace(incoming)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if reply.exists():
                data = reply.read_text()
                reply.unlink()
                return json.loads(data)
            time.sleep(.005)
        incoming.unlink(missing_ok=True)
        raise TimeoutError("Mock pool reply timed out")

    pool.asyncio.start_unix_server = start
    pool.socket_exchange = exchange
