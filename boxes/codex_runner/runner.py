"""Client entry points for turn execution, health, and pool lifecycle."""

from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
import fcntl
import math
import os
from pathlib import Path
import secrets
import stat
import time

from contracts.policies.guard_policy import get_guard_policy
from contracts.ports.guard_contract import TurnSandboxPolicy, TurnSandboxRequest
from contracts.policies.model_policy import DETACH_TIMEOUT_SEC
from contracts.ports.runner_contract import (
    CODEX_HOME_MAX_LOG_DB_BYTES, POOL_STARTUP_TIMEOUT_SEC,
    ApprovalHandler, AttemptIdentity, CancelCheck, PoolBinding, PoolLiveSnapshot, ProbeSnapshot, SeatbeltDenyLookup,
    StopConfirmation, TurnRequest, TurnResult, TurnSandboxResolver,
)
from contracts.primitives.atomic_io import rmtree_owned, sync_directory
from contracts.primitives.runtime_env import (
    expand_host_path, resolve_cache_dir, resolve_canonical_path, resolve_codex_home, runtime_dirs,
    sandbox_prefix, verify_current_snapshot,
)
from vocab.errors import BbxError
from vocab.protocol import TEMP_FAILURE_EXIT_CODE

from ._defaults import (
    CANCEL_POLL_SEC, CONTROL_TIMEOUT,
    DRAIN_TIMEOUT_SEC, POOL_LOCK_POLL_SEC,
)
from ._app_hold import reap, released
from ._client_session import ClientSession, _StartReport, _CancelUnconfirmed
from ._codec import _request, _result
from ._stops import covered_starts, has_record, read_stop, record_unstarted
from .home import (
    ProxyCheck, checked_bin_paths, executable, native_config_digest, pool_denied_paths,
    private_directory, proxy_digest, proxy_preflight,
)
from .transport import (
    LAUNCH_LOCK, LOCK, PACKAGE_ROOT, PoolTransport, TurnCancelled,
    UnixPoolTransport, check_cancelled, control, exchange,
)


_TURN_CONTROL_TIMEOUT_SEC = _CANCEL_RECEIPT_TIMEOUT_SEC = DETACH_TIMEOUT_SEC + CONTROL_TIMEOUT


def _valid_live_status(status: dict) -> bool:
    if not isinstance(status, dict) or status.get("running") is not True:
        return False
    live = status.get("live_turns")
    if (type(status.get("stopping")) is not bool
            or not isinstance(status.get("pool_instance_id"), str) or not status["pool_instance_id"].strip()
            or type(status.get("pid")) is not int or status["pid"] <= 0
            or not isinstance(status.get("snapshot_root"), str) or not status["snapshot_root"].strip()
            or not isinstance(live, list) or not all(isinstance(item, dict) for item in live)
            or type(status.get("active_turns")) is not int or status["active_turns"] != len(live)):
        return False
    for key in ("recent_tok_per_sec", "cache_hit_rate"):
        if key not in status:
            return False
        value = status[key]
        if value is None:
            continue
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            return False
        if key == "cache_hit_rate" and value > 1:
            return False
    return True


def _sandbox_paths(status: dict) -> tuple[tuple[str, str | None], ...] | None:
    entries = status["active_sandboxes"]
    if not _valid_live_status(status) or not isinstance(entries, list) or len(entries) < status["active_turns"]:
        return None
    paths = []
    for entry in entries:
        cwd, tmp = entry["cwd"], entry["turn_tmp"]
        if not isinstance(cwd, str) or not os.path.isabs(cwd):
            return None
        if tmp is not None and (not isinstance(tmp, str) or not os.path.isabs(tmp)):
            return None
        paths.append((cwd, tmp))
    return tuple(paths)


def _processes_gone(pids: set[int]) -> bool:
    for pid in pids:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            continue
        except (OSError, OverflowError):
            return False
        return False
    return True


def _observe_pool(status: dict, pids: set[int]) -> None:
    if status.get("running") or status.get("stopping"):
        pid = status.get("pid")
        if type(pid) is not int or pid <= 0:
            raise ValueError("Invalid Codex pool pid")
        pids.add(pid)


def _poll_before(deadline: float) -> bool:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return False
    time.sleep(min(remaining, POOL_LOCK_POLL_SEC))
    return time.monotonic() < deadline


def _cold_logs(home: Path, *, apply: bool) -> list[str]:
    if home.is_symlink() or not home.is_dir():
        return []
    logs = []
    size = 0
    for suffix in ("", "-wal", "-shm"):
        path = home / ("logs_2.sqlite" + suffix)
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            return []
        size += info.st_size
        logs.append(path)
    if size < CODEX_HOME_MAX_LOG_DB_BYTES:
        return []
    if apply:
        for path in reversed(logs):
            path.unlink()
        sync_directory(home)
    return [str(path) for path in logs]


class CodexRunner:
    def __init__(
        self, approval_handler: ApprovalHandler | None = None,
        config_dir: Path | None = None, snapshot_root: str | None = None,
        proxy_check: ProxyCheck | None = None, transport: PoolTransport | None = None,
        seatbelt_denied_paths: SeatbeltDenyLookup | None = None,
        sandbox_resolver: TurnSandboxResolver | None = None, turn_tmp_root: Path | None = None,
    ) -> None:
        self.config_dir = expand_host_path(config_dir if config_dir is not None else runtime_dirs()[0]).absolute()
        self.snapshot_root = str(PACKAGE_ROOT if snapshot_root is None else snapshot_root)
        self.approval_handler = approval_handler
        self.proxy_check = proxy_check
        self.transport = UnixPoolTransport() if transport is None else transport
        self.seatbelt_denied_paths = seatbelt_denied_paths
        self.sandbox_resolver = sandbox_resolver
        self.turn_tmp_root = turn_tmp_root or resolve_cache_dir("bbx-turn-tmp")

    def _sandbox_liveness(self) -> tuple[tuple[str, str | None], ...] | None:
        try:
            status = control(self.transport, self.config_dir, "status")
            if status["running"] is True:
                return _sandbox_paths(status)
            if status["running"] is not False:
                return None
            try:
                fd = self._lock_pool(create=False)
                if fd is None:
                    return None
            except FileNotFoundError:
                fd = None
            try:
                return () if released(self.config_dir) else None
            except FileNotFoundError:
                return ()
            finally:
                if fd is not None:
                    os.close(fd)
        except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
            return None

    def active_cow_paths(self) -> tuple[str, ...] | None:
        live = self._sandbox_liveness()
        return None if live is None else tuple(sorted({cwd for cwd, _ in live}))

    def gc(self, *, apply: bool = False) -> dict:
        root = expand_host_path(self.turn_tmp_root)
        prefix = sandbox_prefix("turn", self.config_dir)
        candidates = {}
        if not root.is_symlink() and root.is_dir():
            for path in root.resolve().glob("turn-*"):
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    continue
                if path.name != "turn-stops" and stat.S_ISDIR(info.st_mode):
                    candidates[path] = info

        live = self._sandbox_liveness()
        active = {resolve_canonical_path(tmp) for _, tmp in live or () if tmp is not None}
        reclaimable, retained = [], []
        for path, info in sorted(candidates.items()):
            if not path.name.startswith(prefix) or live is None or resolve_canonical_path(path) in active:
                retained.append(str(path))
                continue
            if apply:
                try:
                    if not os.path.samestat(info, path.lstat()):
                        retained.append(str(path))
                        continue
                    rmtree_owned(path)
                except FileNotFoundError:
                    continue
            reclaimable.append(str(path))
        starts, logs = [], []
        if self.config_dir.is_dir() and not self.config_dir.is_symlink():
            with self._offline_locks(create=apply) as offline:
                if offline:
                    starts = covered_starts(self.config_dir, apply=apply)
                    logs = _cold_logs(self.config_dir / "codex-home", apply=apply)
        return {"applied": apply, "turn_tmp": reclaimable, "retained": retained,
                "turn_starts": starts, "logs_2": logs}

    @contextmanager
    def _offline_locks(self, *, create: bool):
        with ExitStack() as locks:
            for name in (LAUNCH_LOCK, LOCK, "app-hold.lock"):
                try:
                    fd = self._try_lock(name, create=create)
                except FileNotFoundError:
                    if not create:
                        continue
                    raise
                if fd is None:
                    yield False
                    return
                locks.callback(os.close, fd)
            yield True

    def fence_offline_unstarted(self, identity: AttemptIdentity) -> StopConfirmation:
        try:
            private_directory(self.config_dir)
            with self._offline_locks(create=True) as offline:
                if offline and not has_record(self.config_dir, identity):
                    return record_unstarted(self.config_dir, identity, secrets.token_hex(16))
        except (OSError, ValueError):
            return StopConfirmation(False, "pool_unavailable")
        return StopConfirmation(False, "binding_unknown")

    def read_pool_live_status(self) -> PoolLiveSnapshot:
        try:
            status = control(self.transport, self.config_dir, "status")
            if _valid_live_status(status):
                return PoolLiveSnapshot(
                    running=True, stopping=status["stopping"], pid=status["pid"], snapshot_root=status["snapshot_root"],
                    active_turns=status["active_turns"], live_turns=tuple(status["live_turns"]),
                    recent_tok_per_sec=status["recent_tok_per_sec"], cache_hit_rate=status["cache_hit_rate"],
                    pool_instance_id=status["pool_instance_id"],
                )
        except (OSError, ValueError, OverflowError, RecursionError):
            pass
        # A failed status request alone cannot distinguish an idle pool from a lost connection.
        try:
            fd = self._lock_pool(create=False)
        except FileNotFoundError:
            return PoolLiveSnapshot(running=False)
        except OSError:
            fd = None
        if fd is not None:
            os.close(fd)
            return PoolLiveSnapshot(running=False)
        return PoolLiveSnapshot(running=False, reachable=False, error="pool_unreachable")

    def confirm_turn_stopped(
        self, *, pool_instance_id: str, lease_id: str, generation: int,
        thread_id: str | None = None, turn_id: str | None = None,
    ) -> StopConfirmation:
        return self._turn_control("confirm_stopped", PoolBinding(
            pool_instance_id, thread_id, turn_id, lease_id, generation,
        ))

    def recorded_stop(
        self, request_id: str, attempt_id: str, lease_id: str, generation: int,
        pool: str | None, thread: str | None, turn: str | None,
    ) -> StopConfirmation:
        return read_stop(self.config_dir, request_id, attempt_id, PoolBinding(
            pool, thread, turn, lease_id, generation,
        ), self._pool_released)

    def _pool_released(self, pool_instance_id: str) -> bool:
        # A transport failure says nothing about the lifetime of the lock holder.
        fd = self._lock_pool(create=False)
        if fd is not None:
            try:
                return released(self.config_dir)
            finally:
                os.close(fd)
        status = control(self.transport, self.config_dir, "status")
        current = status.get("pool_instance_id")
        return (status.get("running") is True and isinstance(current, str)
                and bool(current.strip()) and current != pool_instance_id)

    def interrupt_turn(
        self, *, pool_instance_id: str | None = None, lease_id: str, generation: int,
        thread_id: str | None = None, turn_id: str | None = None,
        request_id: str | None = None, attempt_id: str | None = None,
        allow_unstarted_fence: bool = False,
    ) -> StopConfirmation:
        binding = PoolBinding(pool_instance_id, thread_id, turn_id, lease_id, generation)
        if request_id is None and attempt_id is None:
            if pool_instance_id is None or allow_unstarted_fence:
                return StopConfirmation(False, "binding_unknown")
            return self._turn_control("interrupt", binding)
        if not all(isinstance(value, str) and value.strip() for value in (request_id, attempt_id)):
            return StopConfirmation(False, "binding_unknown")
        return self._turn_control("interrupt", binding, request_id=request_id, attempt_id=attempt_id,
                                  allow_unstarted_fence=allow_unstarted_fence)

    def _turn_control(self, action: str, binding: PoolBinding, *, allow_unstarted_fence: bool = False,
                      **identity: str) -> StopConfirmation:
        try:
            request = {"action": action, **asdict(binding), **identity}
            if allow_unstarted_fence is True:
                request["allow_unstarted_fence"] = True
            with exchange(self.transport, self.config_dir, request) as (_, stream):
                data = stream.read(_TURN_CONTROL_TIMEOUT_SEC)
            if data.get("unstarted") is not None:
                data["unstarted"] = AttemptIdentity(**data["unstarted"])
            result = StopConfirmation(**data)
            if result.reason == "not_started" or result.unstarted is not None:
                if (action != "interrupt" or not identity or binding.thread_id is not None
                        or binding.turn_id is not None or binding.pool_instance_id not in (None, result.pool_instance_id)
                        or not result.proves_unstarted(AttemptIdentity(**identity, lease_id=binding.lease_id,
                                                                      generation=binding.generation))):
                    return StopConfirmation(False, "binding_mismatch")
                return result
        except (OSError, ValueError, KeyError, TypeError):
            return StopConfirmation(False, "pool_unavailable")
        if type(result.confirmed) is not bool or (result.confirmed and (
            binding.pool_instance_id not in (None, result.pool_instance_id)
            or not all(isinstance(v, str) and v.strip() for v in
                       (result.pool_instance_id, result.thread_id, result.turn_id))
            or binding.thread_id not in (None, result.thread_id)
            or binding.turn_id not in (None, result.turn_id)
        )):
            return StopConfirmation(False, "binding_mismatch")
        return result

    def probe(self) -> ProbeSnapshot:
        errors = []
        path = ""
        proxy_ok = False
        try:
            path = executable()
        except BbxError as exc:
            errors.append(str(exc))
        try:
            proxy_preflight(self.proxy_check)
            proxy_ok = True
        except BbxError as exc:
            errors.append(str(exc))
        return ProbeSnapshot(bool(path and proxy_ok), proxy_ok, path, self.read_pool_live_status(), ". ".join(errors))

    def drain_under_launch_lock(self, swap_fn: Callable[[], None], timeout_sec: float) -> None:
        deadline = time.monotonic() + max(timeout_sec, 0)
        self.config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        while (gate := self._try_launch_gate()) is None:
            if not _poll_before(deadline):
                raise RuntimeError("Could not acquire Codex pool launch lock within timeout")
        try:
            if not self._drain_until(deadline) or time.monotonic() > deadline:
                raise RuntimeError("Codex pool failed to drain within timeout; aborting pointer switch")
            swap_fn()
        finally:
            os.close(gate)

    def drain_pool(self, timeout_sec: float = DRAIN_TIMEOUT_SEC) -> bool:
        return self._drain_until(time.monotonic() + max(timeout_sec, 0))

    def _drain_until(self, deadline: float) -> bool:
        observed = set()
        stopping = False
        while True:
            try:
                fd = self._lock_pool(create=False)
            except FileNotFoundError:
                return not observed
            except OSError:
                return False
            if fd is not None:
                try:
                    if _processes_gone(observed):
                        return reap(self.config_dir, deadline)
                finally:
                    os.close(fd)
            elif (remaining := deadline - time.monotonic()) > 0:
                status = control(self.transport, self.config_dir, "status" if stopping else "stop", remaining)
                try:
                    _observe_pool(status, observed)
                except ValueError:
                    return False
                stopping = stopping or bool(status.get("stopping"))
            if not _poll_before(deadline):
                return False

    def run_turn(self, req: TurnRequest, *, request_id: str | None = None) -> TurnResult:
        starts = _StartReport()
        try:
            check_cancelled(req.cancel_check)
            try:
                turn = _request(req)
                turn["request_id"] = request_id
                proxy = proxy_preflight(self.proxy_check)
                codex = executable()
                checked_bin_paths(self.config_dir, codex)
                policy = self._resolve_sandbox(turn, codex)
                turn["sandbox_policy"] = policy.to_dict()
                host_paths = (
                    self.seatbelt_denied_paths(self.config_dir)
                    if self.seatbelt_denied_paths is not None else frozenset()
                )
                denied_paths = pool_denied_paths(self.config_dir, host_paths)
                identity = {
                    "codex": codex,
                    "snapshot_root": self.snapshot_root,
                    "proxy_digest": proxy_digest(proxy),
                    "config_digest": native_config_digest(self.config_dir, denied_paths),
                }
            except BbxError as exc:
                return TurnResult(False, exc.exit_code, req.session_id, phase=exc.phase, reason=exc.code, detail=str(exc))
            except (OSError, ValueError, TypeError, OverflowError) as exc:
                return TurnResult(False, 64, req.session_id, phase="preflight", reason="invalid_codex_request", detail=str(exc))

            try:
                self._ensure_pool(identity, proxy, req.cancel_check, denied_paths)
            except BbxError as exc:
                return TurnResult(False, exc.exit_code, req.session_id, phase=exc.phase, reason=exc.code, detail=str(exc))
            response = self._run(turn, identity, req, starts, policy)
            return _result(req, response)
        except _CancelUnconfirmed as exc:
            return exc.result
        except TurnCancelled:
            return starts.interrupted(req, 130, "turn_cancelled")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return starts.interrupted(req, TEMP_FAILURE_EXIT_CODE, "pool_unavailable", str(exc))

    def _lock_pool(self, *, create: bool) -> int | None:
        return self._try_lock(LOCK, create=create)

    def _try_launch_gate(self) -> int | None:
        return self._try_lock(LAUNCH_LOCK, create=True)

    def _try_lock(self, name: str, *, create: bool) -> int | None:
        flags = os.O_NOFOLLOW | os.O_NONBLOCK
        flags |= os.O_RDWR | os.O_CREAT if create else os.O_RDONLY
        fd = os.open(self.config_dir / name, flags, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise OSError(f"Invalid Codex pool lock: {name}")
            if stat.S_IMODE(info.st_mode) != 0o600 or not os.path.samestat(info, (self.config_dir / name).lstat()):
                raise OSError("Invalid Codex pool lock file permissions")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return None
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _resolve_sandbox(self, turn: dict, codex: str) -> TurnSandboxPolicy:
        if self.sandbox_resolver is None:
            raise ValueError("Missing Codex sandbox resolver")
        token = sandbox_prefix("turn", self.config_dir).removeprefix("turn-") + secrets.token_hex(16)
        temporary = None
        if get_guard_policy().sandboxes[turn["sandbox"]].private_tmp:
            temporary = str(resolve_canonical_path(self.turn_tmp_root) / f"turn-{token}")
        request = TurnSandboxRequest(
            role=turn["role"], sandbox=turn["sandbox"], cwd=turn["cwd"], repo=turn["repo"],
            config_dir=str(self.config_dir), graph_dir=turn["graph_dir"], turn_tmp=temporary,
            codex_home=str(resolve_codex_home()), codex_bin=codex, profile_name=f"bbx_turn_{token}",
        )
        policy = self.sandbox_resolver(request)
        if not isinstance(policy, TurnSandboxPolicy) or any(
            getattr(policy, key) != getattr(request, key)
            for key in ("profile_name", "role", "sandbox", "cwd", "repo", "turn_tmp", "graph_dir")
        ):
            raise ValueError("Sandbox policy does not match this Codex turn")
        return policy

    def _ensure_pool(self, identity: dict, proxy: dict[str, str], cancel_check: CancelCheck | None,
                     denied: tuple[str, ...]) -> None:
        check_cancelled(cancel_check)
        deadline = time.monotonic() + POOL_STARTUP_TIMEOUT_SEC
        control_timeout = CANCEL_POLL_SEC if cancel_check is not None else CONTROL_TIMEOUT
        private_directory(self.config_dir)
        while (gate := self._try_launch_gate()) is None:
            if not _poll_before(deadline):
                raise TimeoutError("Codex pool launch lock is busy")
            check_cancelled(cancel_check)
        try:
            verify_current_snapshot(PACKAGE_ROOT)
            # Keep the gate through rotation so another launcher cannot miss the retiring PID.
            observed = set()
            while time.monotonic() < deadline:
                check_cancelled(cancel_check)
                status = control(self.transport, self.config_dir, "status",
                                 min(control_timeout, deadline - time.monotonic()))
                _observe_pool(status, observed)
                if status.get("running") and not status.get("stopping"):
                    if all(status.get(key) == value for key, value in identity.items()):
                        return
                    check_cancelled(cancel_check)
                    stopped = control(self.transport, self.config_dir, "stop",
                                      min(control_timeout, deadline - time.monotonic()))
                    _observe_pool(stopped, observed)
                if (lock := self._lock_pool(create=True)) is not None:
                    try:
                        check_cancelled(cancel_check)
                        if _processes_gone(observed) and time.monotonic() < deadline:
                            self.transport.launch(self.config_dir, lock, identity, proxy, deadline, denied,
                                                  cancel_check=cancel_check)
                            return
                    finally:
                        os.close(lock)
                _poll_before(deadline)
            raise TimeoutError("Codex pool is still starting or draining")
        finally:
            os.close(gate)

    def _run(self, turn: dict, identity: dict, req: TurnRequest, starts: _StartReport,
             policy: TurnSandboxPolicy) -> dict:
        request = {"action": "run", "identity": identity, "turn": turn}

        def mark_dispatched() -> None:
            if req.budget:
                starts.pending = req.budget.attempt_id
            starts.dispatched = True

        with exchange(self.transport, self.config_dir, request, cancel_check=req.cancel_check,
                      before_send=mark_dispatched) as (conn, stream):
            session = ClientSession(conn, self, _CANCEL_RECEIPT_TIMEOUT_SEC)
            try:
                return session.receive(stream, req, starts, policy)
            finally:
                session.close()
