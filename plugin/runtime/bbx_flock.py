#!/usr/bin/env python3
"""Hold an exclusive advisory lock for the lifetime of the launched command."""

import fcntl
import os
import sys


def main():
    mode, path, *command = sys.argv[1:]
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        flags = fcntl.LOCK_EX | (fcntl.LOCK_NB if mode == "try" else 0)
        fcntl.flock(fd, flags)
    except BlockingIOError:
        print("CONCURRENT_ATTEMPT_DENY: worktree already has an active worker", file=sys.stderr)
        return 74
    os.set_inheritable(fd, True)
    os.environ["BBX_LOCK_FD"] = str(fd)
    os.execvp(command[0], command)


if __name__ == "__main__":
    sys.exit(main())
