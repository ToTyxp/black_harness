"""UTF-8 previews with a byte budget and explicit omission counts."""


def clip_utf8(value: str | bytes, limit: int) -> str:
    """Keep complete code points, replacing invalid input bytes before budgeting."""
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    raw = value.encode("utf-8")
    return clip_utf8_edges(raw, raw, len(raw), raw.count(b"\n"), limit)


def clip_utf8_edges(first: bytes, last: bytes, size: int, newlines: int, limit: int) -> str:
    """Preview a scanned log from its first and last limit bytes and total LF count."""
    if limit <= 0:
        return ""
    if size <= limit:
        text = first.decode("utf-8", "replace")
        return text if len(text.encode("utf-8")) <= limit else clip_utf8(text, limit)

    # Reserve the widest counts so digit changes cannot overflow the budget.
    def marker(missing: int, lines: int) -> str:
        return f"\n[... elided {missing} bytes / {lines} lines ...]\n"

    available = limit - len(marker(size, newlines))
    if available < 0:
        return first[:limit].decode("utf-8", "ignore")
    head_size = available * 3 // 10
    tail_size = available - head_size
    head = first[:head_size].decode("utf-8", "ignore")
    tail = last[-tail_size:].decode("utf-8", "ignore") if tail_size else ""
    omitted = size - len(head.encode("utf-8")) - len(tail.encode("utf-8"))
    lines = newlines - head.count("\n") - tail.count("\n")
    return head + marker(omitted, lines) + tail


class HeadTailBytesBuffer:
    """Retain at most limit bytes at each edge of a diagnostic stream."""

    def __init__(self, limit: int):
        if type(limit) is not int or limit < 0:
            raise ValueError("Expected a nonnegative byte limit")
        self.limit = limit
        self.head = bytearray()
        self.tail = bytearray()
        self.size = self.lines = 0

    def feed(self, chunk: bytes) -> None:
        self.size += len(chunk)
        self.lines += chunk.count(b"\n")
        if self.limit:
            self.head.extend(chunk[:self.limit - len(self.head)])
            self.tail.extend(chunk[-self.limit:])
            del self.tail[:-self.limit]

    def text(self) -> str:
        return clip_utf8_edges(bytes(self.head), bytes(self.tail), self.size, self.lines, self.limit)
