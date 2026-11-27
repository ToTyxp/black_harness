"""Relay a live or offline Codex CLI and optionally capture its protocol."""

from contextlib import suppress
import json
import os
from pathlib import Path
import select
import signal
import stat
import subprocess
import sys
import threading

if __package__:
    from .capture_schema import CaptureWriter, capture_ids, record_codex_home, redact_text
    from .codex_args import CodexArgs
    from .rpc_capture import LineFramer, RpcCapture, text_bytes
else:
    from capture_schema import CaptureWriter, capture_ids, record_codex_home, redact_text
    from codex_args import CodexArgs
    from rpc_capture import LineFramer, RpcCapture, text_bytes

_SIGNALS = (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)
_CAPTURE_ERRORS = (OSError, ValueError, TypeError, RecursionError)


def write_all(fd, chunk):
    view = memoryview(chunk)
    while view:
        view = view[os.write(fd, view):]


def relay(source, destination, observe, *, stop=None, close=None):
    """Copy bytes promptly, including chunks without a line ending."""
    try:
        while stop is None or not stop.is_set():
            if stop is not None and not select.select([source], [], [], 0.1)[0]:
                continue
            chunk = os.read(source, 65536)
            if not chunk:
                break
            observe(chunk)
            write_all(destination, chunk)
    except OSError:
        # A peer can close a pipe before draining it, just as with a direct CLI.
        pass
    finally:
        if close is not None:
            close()


def run_relay(command, stdout, stderr, stdin=None, *, out_eof=None, err_eof=None, in_eof=None):
    stopped = threading.Event()
    proc = subprocess.Popen(command, stdin=subprocess.PIPE if stdin else None,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
    handlers = {}
    with proc:
        def forward(signum, frame):
            with suppress(ProcessLookupError):
                proc.send_signal(signum)

        def start(source, dest, observe, **kwargs):
            worker = threading.Thread(target=relay, args=(source, dest, observe), kwargs=kwargs, daemon=True)
            worker.start()
            return worker

        def finish(stream, eof):
            try:
                if eof:
                    eof()
            finally:
                stream.close()

        try:
            handlers = {sig: signal.signal(sig, forward) for sig in _SIGNALS}
            output = [
                start(proc.stdout.fileno(), 1, stdout, close=lambda: finish(proc.stdout, out_eof)),
                start(proc.stderr.fileno(), 2, stderr, close=lambda: finish(proc.stderr, err_eof)),
            ]
            input_worker = None
            if stdin:
                input_worker = start(0, proc.stdin.fileno(), stdin, stop=stopped,
                                     close=lambda: finish(proc.stdin, in_eof))
            status = proc.wait()
            stopped.set()
            for worker in output:
                worker.join()
            if input_worker:
                input_worker.join()
        finally:
            stopped.set()
            for sig, original in handlers.items():
                signal.signal(sig, original)
    return status


def cli_session(data):
    for line in data.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(event, dict) and event.get("type") == "thread.started":
            return event.get("thread_id")
    return None


def output_paths(cli):
    output = cli.value("-o", "--output-last-message")
    if output is None:
        return ()
    path = Path(output)
    if not path.is_absolute() and (cwd := cli.value("-C", "--cd")):
        return path, Path(cwd) / path
    return (path,)


def output_state(path):
    try:
        current = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    if stat.S_ISREG(current.st_mode):
        return current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns, current.st_ctime_ns
    return None


def output_text(before):
    for path, previous in before.items():
        with suppress(OSError):
            current = output_state(path)
            if current is not None and current != previous:
                return text_bytes(path.read_bytes())
    return None


def record_cli(command, argv, cli, event, record):
    stdout = bytearray()
    stderr = bytearray()
    stdin = bytearray()
    fallback = event == "fallback_exec"
    before = {}
    if fallback:
        for path in output_paths(cli):
            with suppress(OSError):
                before[path] = output_state(path)
    status = run_relay(command, stdout.extend, stderr.extend, stdin.extend if fallback else None)
    payload = {"argv": argv, "exit_code": status, "stdout": text_bytes(stdout), "stderr": text_bytes(stderr)}
    if fallback:
        session = cli_session(stdout) or cli.resume_id
        record(event, {**payload, "stdin": text_bytes(stdin), "output": output_text(before)},
               thread_id=session)
    else:
        record(event, payload)
    return status


def record_rpc(command, record):
    rpc = RpcCapture(record)
    incoming = LineFramer(lambda line: rpc.line("in", line))
    outgoing = LineFramer(lambda line: rpc.line("out", line))
    private_key_end = None

    def capture_stderr(line):
        nonlocal private_key_end
        text = text_bytes(line)
        with suppress(*_CAPTURE_ERRORS):
            # Keep only the delimiter between frames, so key material never reaches storage.
            cleaned, private_key_end = redact_text(text, private_key_end)
            record("rpc_stderr", {"text": cleaned}, redacted=cleaned != text)

    stderr = LineFramer(capture_stderr)
    return run_relay(command, outgoing.feed, stderr.feed, incoming.feed,
                     out_eof=outgoing.finish, err_eof=stderr.finish, in_eof=incoming.finish)


def main(argv):
    target = os.environ.get("BBX_CAPTURE_TARGET_CODEX") or str(Path(__file__).with_name("fake_codex.py"))
    command = [target, *argv]
    try:
        if not (log := os.environ.get("BBX_CAPTURE_LOG")):
            os.execvp(target, command)

        writer = CaptureWriter(log)
        ids = capture_ids()

        def record(event, payload, **route):
            fields = {**ids, **route}
            fields["session_id"] = fields["session_id"] or route.get("thread_id")
            # Capture storage failures must not interrupt the child's streams.
            with suppress(*_CAPTURE_ERRORS):
                writer.write("codex_rpc", event, payload, **fields)

        if home := os.environ.get("CODEX_HOME"):
            with suppress(*_CAPTURE_ERRORS):
                record_codex_home(writer, home, **ids)
        cli = CodexArgs(argv)
        if cli.probe:
            return record_cli(command, argv, cli, "cli_probe", record)
        if cli.is_debug_models:
            return record_cli(command, argv, cli, "debug_models", record)
        if cli.command == "exec":
            return record_cli(command, argv, cli, "fallback_exec", record)
        if cli.command == "app-server":
            return record_rpc(command, record)
        os.execvp(target, command)
    except OSError as exc:
        print(f"{target}: {exc.strerror}", file=sys.stderr)
        return 127 if isinstance(exc, FileNotFoundError) else 126


if __name__ == "__main__":
    exit_code = main(sys.argv[1:])
    if exit_code < 0:
        sig = -exit_code
        if sig not in {signal.SIGKILL, signal.SIGSTOP}:
            signal.signal(sig, signal.SIG_DFL)
        os.kill(os.getpid(), sig)
        exit_code = 128 + sig
    raise SystemExit(exit_code)
