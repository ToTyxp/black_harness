"""Local network, Git and Stdio fixtures for assembly tests and benchmarks."""

from contextlib import contextmanager
import json
from pathlib import Path
from queue import Queue
import socket
import subprocess
import sys
import threading


class LoopbackListener:
    def __init__(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            conn.close()

    def close(self) -> None:
        # Closing a listening socket does not reliably wake accept on every platform.
        self._stop.set()
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=1.0):
                pass
            self._thread.join(timeout=1.0)
        finally:
            self.sock.close()


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], check=check, capture_output=True, text=True, timeout=30)


def init_repo(path: Path, files: dict[str, str] | None = None) -> str:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-b", "main", "--template=")
    with (path / ".git" / "config").open("a", encoding="utf-8") as config:
        config.write("[user]\n\tname = Smoke Tester\n\temail = smoke@example.com\n"
                     "[commit]\n\tgpgsign = false\n")
    for rel, content in (files or {"README.md": "# Target Repo\n"}).items():
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    git(path, "add", ".")
    git(path, "commit", "-m", "chore: initial commit")
    return git(path, "rev-parse", "HEAD").stdout.strip()


SCORECARD_METRICS = (
    "batch_wall_ms",
    "critical_path_ms",
    "parallel_speedup_ratio",
    "coordinator_wakeups",
    "auto_healed_slices",
    "loop_breakers_tripped",
)

SHARED_FILE = "src/shared.txt"
SHARED_CONTENT = "".join(f"base line {index}\n" for index in range(40))


class StdioMcp:
    def __init__(self, proc):
        self.proc = proc
        self.responses = Queue()
        self.diagnostics = []

        def read_responses():
            for line in proc.stdout:
                self.responses.put(line)

        self.stdout_reader = threading.Thread(target=read_responses, daemon=True)
        self.stderr_reader = threading.Thread(target=self._read_stderr, daemon=True)
        self.stdout_reader.start()
        self.stderr_reader.start()

    def _read_stderr(self):
        for line in self.proc.stderr:
            self.diagnostics.append(line)

    def send(self, method, *, request_id=None, **params):
        msg = {"jsonrpc": "2.0", "method": method, "params": params}
        if request_id is not None:
            msg["id"] = request_id
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()

    def receive(self, timeout=10):
        return json.loads(self.responses.get(timeout=timeout))

    def call(self, name, request_id=1, **arguments):
        self.send("tools/call", request_id=request_id, name=name, arguments=arguments)


@contextmanager
def mcp_session(entry, env):
    with subprocess.Popen(
        [sys.executable, "-B", "-u", str(entry)], env=env, text=True, encoding="utf-8",
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as proc:
        client = StdioMcp(proc)
        try:
            yield client
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            client.stdout_reader.join(timeout=2)
            client.stderr_reader.join(timeout=2)
