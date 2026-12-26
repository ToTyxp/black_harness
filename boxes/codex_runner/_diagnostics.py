"""Private bounded stderr files for the pool and its child."""

from contextlib import suppress
import logging
import os
import stat

from contracts.primitives.atomic_io import write_bytes_atomic
from contracts.primitives.text_budget import HeadTailBytesBuffer


LOG_LIMIT = 1024 * 1024
DAEMON_LOG = "pool-daemon.stderr.log"


def _check_log(info):
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
        raise OSError("Invalid diagnostic file")


def open_log(path, initial=b""):
    with suppress(FileNotFoundError):
        _check_log(path.lstat())
    write_bytes_atomic(path, initial)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK)
    stream = os.fdopen(fd, "ab", buffering=0)
    try:
        info = os.fstat(fd)
        _check_log(info)
        if stat.S_IMODE(info.st_mode) != 0o600 or not os.path.samestat(info, path.lstat()):
            raise OSError("Diagnostic file replaced or permissions changed")
        return stream
    except BaseException:
        stream.close()
        raise


class RollingLog:
    def __init__(self, stream, path):
        self.stream = stream
        self.path = path
        self.buffer = HeadTailBytesBuffer(LOG_LIMIT // 2)
        self.size = 0

    def append(self, chunk):
        self.buffer.feed(chunk)
        if self.size + len(chunk) > LOG_LIMIT:
            preview = self.buffer.text().encode()
            self.stream.flush()
            # Keep the inherited stderr descriptor attached to the published log.
            fd = self.stream.fileno()
            with open_log(self.path, preview) as replacement:
                os.dup2(replacement.fileno(), fd, inheritable=os.get_inheritable(fd))
            self.size = len(preview)
        else:
            self.size += self.stream.write(chunk)

    def write(self, text):
        self.append(text.encode("utf-8", "backslashreplace"))
        return len(text)

    def flush(self):
        self.stream.flush()


async def drain_stderr(source, path):
    try:
        with open_log(path) as stream:
            log = RollingLog(stream, path)
            while chunk := await source.read(65536):
                log.append(chunk)
    except OSError:
        logging.exception("Cannot write app-server diagnostics")
        while await source.read(65536):
            continue
