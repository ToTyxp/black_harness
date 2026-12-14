"""Worker slots and attempt evidence scoped to an OCC branch instance."""

from contextlib import contextmanager
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
from tempfile import NamedTemporaryFile

from vocab import BbxError


class WorkerBudget:
    """OCC holds the slice lock across this worker's read/modify/write cycle."""

    def __init__(self, repo: str, instance: str, run_id: str, slice_id: str):
        common = subprocess.check_output(
            ["git", "-C", repo, "rev-parse", "--path-format=absolute", "--git-common-dir"],
            env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        )
        root = Path(os.fsdecode(common).rstrip("\n")) / "bbx" / "worker-budget"
        root.mkdir(mode=0o700, exist_ok=True)
        self.directory = root / sha256(instance.encode()).hexdigest()
        self.directory.mkdir(mode=0o700, exist_ok=True)
        self.prefix = f"{instance}:{run_id}:{slice_id}:"
        self.path = self.directory / (sha256(self.prefix.encode()).hexdigest() + ".json")
        try:
            self.states = json.loads(self.path.read_bytes())
        except FileNotFoundError:
            self.states = {}

    @contextmanager
    def slot(self, limit: int | None):
        if limit is None:
            yield
            return
        for index in range(limit):
            path = self.directory / f"slot-{index}"
            with path.open("a") as stream:
                try:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                yield
                return
        raise BbxError("budget", "BUDGET_REJECTED", "Branch parallelism exhausted")

    def used(self, rounds, limit: int) -> int:
        charged = {key for key, state in self.states.items() if state != "unused"}
        for row in rounds:
            if row["dispatch_kind"] != "worker":
                continue
            metrics = row.get("turn", {}).get("metrics", {})
            ids = metrics.get("started_attempt_ids")
            if ids is None and f'{self.prefix}{row["round_id"]}:1' not in self.states:
                return limit
            charged.update(ids or ())
            charged.update(metrics.get("unknown_attempt_ids", ()))
        return len(charged)

    def update(self, changes: dict[str, str]):
        states = {**self.states, **changes}
        if states == self.states:
            return
        with NamedTemporaryFile(dir=self.directory, mode="w", delete=False) as tmp:
            try:
                json.dump(states, tmp)
                tmp.flush()
                os.fsync(tmp.fileno())
                os.replace(tmp.name, self.path)
                self.states = states
            finally:
                Path(tmp.name).unlink(missing_ok=True)
        fd = os.open(self.directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
