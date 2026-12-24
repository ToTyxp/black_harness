"""Register detached Python sessions before they can launch a pool or claim a job."""

import os


def _register(path):
    import fcntl

    pid = os.getpid()
    try:
        fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
        # Kernel ownership of one byte per session expires even on SIGKILL.
        fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, pid)
        info = os.fstat(fd)
        if info.st_size or not os.path.samestat(info, os.lstat(path)):
            raise SystemExit("Test session registry closed")
    except OSError as exc:
        # site normally logs import errors and continues. Late launches must stop.
        raise SystemExit(f"Test session registry closed: {exc}") from exc


if "BBX_TEST_SESSION_FILE" in os.environ and os.getsid(0) == os.getpid():
    _register(os.environ["BBX_TEST_SESSION_FILE"])
