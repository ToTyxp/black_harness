"""Private bounded stderr files for the pool and its child."""

import logging
import os
import stat

from contracts.primitives.text_budget import HeadTailBytesBuffer


LOG_LIMIT = 1024 * 1024
DAEMON_LOG = "pool-daemon.stderr.log"


def open_log(path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    stream = os.fdopen(fd, "a+b", buffering=0)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise OSError("Invalid diagnostic file")
        os.fchmod(fd, 0o600)
        stream.truncate(0)
        return stream
    except BaseException:
        stream.close()
        raise


class RollingLog:
    def __init__(self, stream):
        self.stream = stream
        self.buffer = HeadTailBytesBuffer(LOG_LIMIT // 2)
        self.size = 0

    def append(self, chunk):
        self.buffer.feed(chunk)
        if self.size + len(chunk) > LOG_LIMIT:
            chunk = self.buffer.text().encode()
            self.stream.truncate(0)
            self.size = 0
        self.size += self.stream.write(chunk)

    def write(self, text):
        self.append(text.encode("utf-8", "backslashreplace"))
        return len(text)

    def flush(self):
        self.stream.flush()


async def drain_stderr(source, path):
    try:
        with open_log(path) as stream:
            log = RollingLog(stream)
            while chunk := await source.read(65536):
                log.append(chunk)
    except OSError:
        logging.exception("Cannot write app-server diagnostics")
        while await source.read(65536):
            continue
