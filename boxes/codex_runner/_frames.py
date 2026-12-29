"""Read newline-delimited app-server frames, projecting oversized JSON as it arrives."""

import asyncio
import codecs
import re

from contracts.primitives.json_strict import loads_strict

from .wire import MESSAGE_LIMIT, PoolProtocolError, decode


_CHUNK = 64 * 1024
_SPECIAL = re.compile(rb'["\\\x00-\x1f]')
_SPACE = re.compile(rb'[ \t\r]+')
_ATOM = re.compile(rb'[^ \t\r,\]}]+')
_ERROR = {"message": True, "code": True}
PARENT_KEYS = ("parentThreadId", "parent_thread_id")
SPAWN_KEYS = ("thread_spawn", "threadSpawn")
_PARENT = dict.fromkeys(PARENT_KEYS, True)
_PARAMS = {
    "threadId": True, "conversationId": True, "turnId": True, "itemId": True, "delivery": True,
    "thread": {
        "id": True, "cwd": True, **_PARENT,
        "source": {"subAgent": dict.fromkeys(SPAWN_KEYS, _PARENT)},
    },
    "turn": {"id": True, "status": True, "rootTurnId": True, "error": _ERROR},
    "item": dict.fromkeys((
        "id", "type", "phase", "delivery", "status", "exitCode", "tool", "agentThreadId", "receiverThreadIds",
    ), True),
}
_ROOT = {"id": True, "method": True, "error": _ERROR, "params": _PARAMS, "result": _PARAMS}


class Envelope:
    """Validate skipped values too. Only control fields and a bounded token survive a chunk."""

    def __init__(self):
        self.frames = []
        self.result = None
        self.state = "root"
        self.key = None
        self.string = False
        self.escape = 0
        self.token = bytearray()
        self.space = 8192
        self.utf8 = codecs.getincrementaldecoder("utf-8")()

    def _value(self, value):
        if self.state == "root" and value == {}:
            self.result = value
            return _ROOT
        if self.state not in ("value", "first_element", "element"):
            raise PoolProtocolError("Unexpected JSON value")
        _, target, fields = self.frames[-1]
        self.state = "end"
        if not fields:
            return None
        if isinstance(target, list):
            if not isinstance(value, str):
                raise PoolProtocolError("Invalid receiver thread")
            target.append(value)
            projection = None
        else:
            if self.key not in fields:
                return None
            if self.key in target:
                raise PoolProtocolError("Duplicate control field")
            target[self.key] = value
            projection = fields[self.key]
        self.space -= 32 + (len(value.encode()) if isinstance(value, str) else 0)
        if self.space < 0:
            raise PoolProtocolError("Control envelope too large")
        if isinstance(value, list) and self.key == "receiverThreadIds":
            return True
        if isinstance(value, dict) and isinstance(projection, dict):
            return projection
        return None

    def _punctuation(self, char):
        if char in b"{[":
            if len(self.frames) >= 256:
                raise PoolProtocolError("JSON nesting limit")
            obj = char == ord("{")
            target = {} if obj else []
            fields = self._value(target)
            self.frames.append((ord("}") if obj else ord("]"), target if fields else None, fields))
            self.state = "first_key" if obj else "first_element"
        elif char in b"}]" and self.state in ("end", "first_key", "first_element"):
            if not self.frames or self.frames.pop()[0] != char:
                raise PoolProtocolError("Unbalanced JSON")
            self.state = "end" if self.frames else "done"
        elif char == ord(":") and self.state == "colon":
            self.state = "value"
        elif char == ord(",") and self.state == "end":
            self.state = "key" if self.frames[-1][0] == ord("}") else "element"
        else:
            raise PoolProtocolError("Unexpected JSON delimiter")

    def _string_part(self, chunk, pos):
        start = pos
        while pos < len(chunk):
            if self.escape:
                char = chunk[pos]
                if self.escape == 1 and char in b'"\\/bfnrtu':
                    self.escape = 5 if char == ord("u") else 0
                elif self.escape > 1 and char in b"0123456789abcdefABCDEF":
                    self.escape = self.escape - 1 if self.escape > 2 else 0
                else:
                    raise PoolProtocolError("Invalid JSON escape")
                pos += 1
                continue
            marker = _SPECIAL.search(chunk, pos)
            if not marker:
                pos = len(chunk)
                break
            pos = marker.end()
            if chunk[pos - 1] == ord('"'):
                self.string = False
                break
            if chunk[pos - 1] != ord("\\"):
                raise PoolProtocolError("Invalid JSON control character")
            self.escape = 1
        if self.token is not None:
            if len(self.token) + pos - start > 4096:
                self.token = None
            else:
                self.token.extend(chunk[start:pos])
        if not self.string:
            value = loads_strict(self.token) if self.token is not None else None
            if self.state in ("first_key", "key"):
                self.key = value
                self.state = "colon"
            else:
                if value is None and self.frames:
                    fields = self.frames[-1][2]
                    if self.key in ("message", "error"):
                        value = "Oversized app-server error"
                    elif fields is True or fields and self.key in fields:
                        raise PoolProtocolError("Control string too large")
                self._value(value)
            self.token = bytearray()
        return pos

    def feed(self, chunk):
        if not chunk.isascii() or self.utf8.getstate()[0]:
            for offset in range(0, len(chunk), 4096):
                self.utf8.decode(memoryview(chunk)[offset:offset + 4096])
        pos = 0
        while pos < len(chunk):
            if self.string:
                pos = self._string_part(chunk, pos)
                continue
            char = chunk[pos]
            if self.token or char not in b' \t\r{}[],:"':
                if match := _ATOM.match(chunk, pos):
                    if len(self.token) + match.end() - pos > 4096:
                        raise PoolProtocolError("Invalid JSON literal")
                    self.token.extend(match.group())
                    pos = match.end()
                    if pos == len(chunk):
                        break
                self._value(loads_strict(self.token))
                self.token.clear()
            elif char == ord('"'):
                self.string = True
                self.token.append(char)
                pos += 1
            elif match := _SPACE.match(chunk, pos):
                pos = match.end()
            else:
                self._punctuation(char)
                pos += 1

    def finish(self):
        self.utf8.decode(b"", final=True)
        if self.string or self.token or self.state != "done":
            raise PoolProtocolError("Incomplete oversized frame")
        self.result["_oversized"] = True
        return self.result


async def frames(stream):
    prefix = b""
    while True:
        try:
            line = await stream.readuntil(b"\n")
        except asyncio.LimitOverrunError as exc:
            envelope = Envelope()
            envelope.feed(prefix)
            remaining = exc.consumed
            while remaining:
                block = await stream.readexactly(min(remaining, _CHUNK))
                envelope.feed(block)
                remaining -= len(block)
                await asyncio.sleep(0)
            while block := await stream.read(_CHUNK):
                part, newline, prefix = block.partition(b"\n")
                envelope.feed(part)
                if newline:
                    break
                await asyncio.sleep(0)
            else:
                raise PoolProtocolError("Truncated oversized frame")
            yield envelope.finish()
            while b"\n" in prefix:
                part, _, prefix = prefix.partition(b"\n")
                yield decode(part + b"\n")
        except asyncio.IncompleteReadError as exc:
            if prefix or exc.partial:
                raise PoolProtocolError("Truncated frame") from exc
            return
        else:
            if len(prefix) + len(line) <= MESSAGE_LIMIT:
                yield decode(prefix + line)
            else:
                envelope = Envelope()
                envelope.feed(prefix)
                for start in range(0, len(line) - 1, _CHUNK):
                    envelope.feed(line[start:min(start + _CHUNK, len(line) - 1)])
                yield envelope.finish()
            prefix = b""
