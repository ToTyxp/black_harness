"""Local network and Git fixtures shared by assembly smoke tests and benchmarks."""

from pathlib import Path
import socket
import subprocess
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
        self.sock.settimeout(0.2)
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
                conn.close()
            except OSError:
                continue

    def close(self) -> None:
        self._stop.set()
        self.sock.close()
        self._thread.join(timeout=1.0)


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], check=check, capture_output=True, text=True, timeout=30)


def init_repo(path: Path, files: dict[str, str] | None = None) -> str:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-b", "main")
    git(path, "config", "user.name", "Smoke Tester")
    git(path, "config", "user.email", "smoke@example.com")
    git(path, "config", "commit.gpgsign", "false")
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
