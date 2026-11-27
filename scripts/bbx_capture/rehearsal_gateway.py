"""Observe gateway transport behaviour from the client side."""

import base64
from contextlib import contextmanager
import hashlib
import http.client
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import tempfile
import time

from .rehearsal_sandbox import private_bytes, private_json, read_capture_frames
from guards import defaults


HOST = "chatgpt.com"
WS_PATH = "/backend-api/codex/responses"
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
TIMEOUT = 5
_DISCOVER = """\
import json
from pathlib import Path
import sys

sys.path.insert(0, sys.argv[1])
from codex_net_gateway import discover_upstreams

print(json.dumps({candidate.name: (candidate.host, candidate.port)
                  for candidate in discover_upstreams(set(), home=Path(sys.argv[2]), scutil_raw='')}))
"""


def observe_eviction(stream):
    try:
        data = stream.recv(1)
    except ssl.SSLEOFError:
        return {"observation": "eof", "evicted": True}
    except (ConnectionResetError, BrokenPipeError):
        return {"observation": "connection_reset", "evicted": True}
    except TimeoutError:
        return {"observation": "timeout", "evicted": False}
    if data == b"":
        return {"observation": "eof", "evicted": True}
    return {"observation": "data", "evicted": False}


def seed_live_proxy_discovery(plugin_root, host_home, env):
    """Give the private gateway the host app proxy endpoints without copying app settings."""
    home = Path(env["HOME"])
    result = subprocess.run([sys.executable, "-B", "-c", _DISCOVER, plugin_root / "scripts", host_home],
                            env=env, cwd=home, check=True, capture_output=True, text=True, timeout=10)
    endpoints = json.loads(result.stdout)
    support = home / "Library" / "Application Support"
    if "xingyun" in endpoints:
        folder = support / "xingyun"
        folder.mkdir(mode=0o700, parents=True)
        private_json(folder / "vortex.json", {"proxy_port": endpoints["xingyun"][1]})
    if "clash" in endpoints:
        folder = support / "io.github.clash-verge-rev.clash-verge-rev"
        folder.mkdir(mode=0o700, parents=True)
        host, port = endpoints["clash"]
        private_bytes(folder / "clash-verge.yaml", f"mixed-port: {port}\nbind-address: {host}\n".encode())


@contextmanager
def _service(argv, *, scratch, env, ready_file):
    with tempfile.TemporaryFile(dir=scratch) as diagnostics, subprocess.Popen(
        argv, cwd=scratch, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=diagnostics,
    ) as process:
        try:
            deadline = time.monotonic() + 10
            while not ready_file.is_file():
                if process.poll() is not None:
                    size = diagnostics.seek(0, os.SEEK_END)
                    diagnostics.seek(max(0, size - 4096))
                    lines = diagnostics.read().decode("utf-8", "replace").strip().splitlines()
                    name = Path(argv[2]).name
                    detail = f": {lines[-1]}" if lines else ""
                    raise RuntimeError(f"{name} exited before readiness (rc={process.returncode}){detail}")
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"{argv[2]} did not become ready")
                time.sleep(0.05)
            yield json.loads(ready_file.read_text(encoding="utf-8"))
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=TIMEOUT)
                except subprocess.TimeoutExpired:
                    process.kill()


@contextmanager
def _offline_upstreams(scratch, env):
    cert, key = scratch / "ca.pem", scratch / "key.pem"
    subprocess.run(["/usr/bin/openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-keyout", key, "-out", cert, "-subj", f"/CN={HOST}",
                    "-addext", f"subjectAltName=DNS:{HOST}"], cwd=scratch, env=env, check=True,
                   capture_output=True, timeout=15)
    state = scratch / "upstream-state.json"
    private_json(state, {
        "us_fast": {"loc": "US", "colo": "SJC", "delay_ms": 5},
        "sg_ws_bad": {"loc": "SG", "colo": "SIN", "delay_ms": 10, "ws_broken": True},
        "xingyun": {"loc": "SG", "colo": "SIN", "delay_ms": 20},
        "clash": {"loc": "AU", "colo": "SYD", "delay_ms": 140},
    })
    endpoints = scratch / "upstream-ports.json"
    script = Path(__file__).with_name("fake_upstream.py")
    argv = [sys.executable, "-B", script, state, cert, key, endpoints, "--capture-log", env["BBX_CAPTURE_LOG"]]
    with _service(argv, scratch=scratch, env=env, ready_file=endpoints) as ready:
        yield state, cert, ["--allow-test-upstreams", "--test-upstreams-json", json.dumps(ready["upstreams"]),
                            "--test-ca-bundle", cert]


@contextmanager
def start_gateway(plugin_root, scratch, config, env, *, live_codex):
    """Launch one private dynamically bound gateway and, offline only, its fixtures."""
    scratch.mkdir(mode=0o700)
    argv = [sys.executable, "-B", plugin_root / "scripts" / "codex_net_gateway.py"]
    serve = [*argv, "serve", "--desktop-port", "0", "--bridge-port", "0"]
    ready_file = config / "gateway" / "runtime.json"
    if live_codex:
        with _service(serve, scratch=scratch, env=env, ready_file=ready_file) as runtime:
            yield Gateway(argv, scratch, env, runtime)
    else:
        with _offline_upstreams(scratch, env) as (state, cert, options):
            with _service([*serve, *options], scratch=scratch, env=env, ready_file=ready_file) as runtime:
                yield Gateway(argv, scratch, env, runtime, state=state, cert=cert)


def _response(stream, *, body=False):
    with http.client.HTTPResponse(stream) as response:
        response.begin()
        return response.status, response.headers, response.read() if body else b""


def _receive_exact(stream, size):
    data = bytearray()
    while len(data) < size:
        chunk = stream.recv(size - len(data))
        if not chunk:
            raise EOFError("Incomplete gateway reply")
        data.extend(chunk)
    return bytes(data)


class Gateway:
    def __init__(self, argv, scratch, env, runtime, *, state=None, cert=None):
        self.argv = argv
        self.scratch = scratch
        self.env = env
        self.endpoint = runtime["bind_host"], runtime["bridge_port"]
        self.state = state
        self.tls = ssl.create_default_context(cafile=str(cert)) if cert else None

    def command(self, *args):
        result = subprocess.run([*self.argv, *args], cwd=self.scratch, env=self.env, check=True,
                                capture_output=True, text=True, timeout=20)
        return json.loads(result.stdout)

    def _http(self, request):
        with socket.create_connection(self.endpoint, timeout=TIMEOUT) as stream:
            stream.sendall(request.encode("ascii"))
            return _response(stream)[0]

    @staticmethod
    def _connect_request(host):
        return f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n\r\n"

    @contextmanager
    def _connect_tls(self):
        with socket.create_connection(self.endpoint, timeout=TIMEOUT) as stream:
            stream.sendall(self._connect_request(HOST).encode("ascii"))
            status, _, _ = _response(stream)
            if status != 200:
                raise RuntimeError(f"Gateway returned {status} for CONNECT")
            with self.tls.wrap_socket(stream, server_hostname=HOST) as secured:
                yield secured

    def _websocket_upgrade(self):
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        expected = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")
        with self._connect_tls() as stream:
            request = (f"GET {WS_PATH} HTTP/1.1\r\nHost: {HOST}\r\nConnection: Upgrade\r\n"
                       f"Upgrade: websocket\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Key: {key}\r\n\r\n")
            stream.sendall(request.encode("ascii"))
            status, headers, _ = _response(stream)
        return status, status == 101 and headers.get("Sec-WebSocket-Accept") == expected and (
            headers.get("Upgrade", "").lower() == "websocket"
            and "upgrade" in [value.strip().lower() for value in headers.get("Connection", "").split(",")]
        )

    def _probe_http_results(self):
        results = {}
        for frame in read_capture_frames(Path(self.env["BBX_CAPTURE_LOG"])):
            if frame["layer"] != "gateway_net" or frame["event"] != "origin_request":
                continue
            payload = frame["payload"]
            results.setdefault(payload["upstream"], {})[payload["path"]] = payload["status_code"]
        return results

    def _write_upstream_state(self, state):
        replacement = self.state.with_suffix(".new")
        private_json(replacement, state)
        replacement.replace(self.state)

    def check_probe(self, record):
        probe = self.command("probe")
        upstreams = {item["name"]: item for item in probe["upstreams"]}
        payload = {"selected_bridge": probe.get("selected_bridge"), "upstreams": list(upstreams.values())}
        if self.state is None:
            selected = upstreams.get(probe.get("selected_bridge"), {})
            passed = selected.get("loc") in defaults.ALLOWED_EXIT_COUNTRIES and selected.get("wss_ok") is True
        else:
            probe_results = self._probe_http_results()
            # The curl health probe expects the unauthenticated origin response.
            state = json.loads(self.state.read_bytes())
            state["xingyun"]["ws_mode"] = "101"
            self._write_upstream_state(state)
            try:
                status, accepted = self._websocket_upgrade()
            finally:
                del state["xingyun"]["ws_mode"]
                self._write_upstream_state(state)
            payload.update(probe_http_status_codes=probe_results, websocket_status_code=status,
                           ws_handshake_101=status == 101 and accepted, ws_handshake_valid=accepted,
                           sec_websocket_accept_valid=accepted)
            for name, item in upstreams.items():
                http_status = probe_results.get(name, {}).get("/cdn-cgi/trace")
                if http_status is not None:
                    item["http_status"] = http_status
                if name == probe.get("selected_bridge"):
                    item.update(ws_status=status, ws_handshake_valid=accepted)
            expected_geo = {"xingyun": ("SG", True), "clash": ("AU", True),
                            "us_fast": ("US", False), "sg_ws_bad": ("SG", False)}
            passed = probe.get("selected_bridge") == "xingyun" and status == 101 and accepted and all(
                (upstreams[name]["loc"], upstreams[name]["eligible"]) == expected
                for name, expected in expected_geo.items()
            )
        record("gateway_net", "gateway_probe_result", {**payload, "passed": passed})
        return passed

    def _fake_ip_socks(self):
        with socket.create_connection(self.endpoint, timeout=TIMEOUT) as stream:
            stream.sendall(b"\x05\x01\x00")
            greeting = _receive_exact(stream, 2)
            stream.sendall(b"\x05\x01\x00\x01" + socket.inet_aton("198.18.0.1") + b"\x01\xbb")
            version, code = _receive_exact(stream, 2)
        return greeting == b"\x05\x00" and version == 5, code

    def _rejection_reasons(self):
        log_path = Path(self.env["CODEX_BLACKBOX_CONFIG_DIR"]) / "gateway" / "gateway.log"
        logs = map(json.loads, log_path.read_bytes().splitlines()) if log_path.is_file() else ()
        return [row["detail"]["reason"] for row in logs if row["event"] == "protocol_rejected"
                and row["detail"]["role"] == "bridge"]

    def check_rejections(self, record):
        initial = reasons = self._rejection_reasons()

        def observe(request, reason):
            nonlocal reasons
            result = request()
            previous, reasons = reasons, self._rejection_reasons()
            return result, reason in reasons[len(previous):]

        plain, plain_logged = observe(lambda: self._http(f"GET http://{HOST}/ HTTP/1.1\r\nHost: {HOST}\r\n\r\n"), "http_405")
        fake, fake_logged = observe(lambda: self._http(self._connect_request("198.18.0.1")), "fake_ip_forbidden")
        (socks_valid, code), socks_logged = observe(self._fake_ip_socks, "ip_literal_forbidden")
        raw, raw_logged = observe(lambda: self._http(self._connect_request("1.1.1.1")), "ip_literal_forbidden")
        loopback, loopback_logged = observe(lambda: self._http(self._connect_request("127.0.0.1")), "loopback_target_forbidden")
        statuses = {"plain_http_status": plain, "fake_ip_connect_status": fake, "fake_ip_socks5_code": code,
                    "raw_ip_connect_status": raw, "loopback_connect_status": loopback}
        cases = {
            "plain_http_405": {"status_code": plain, "logged": plain_logged},
            "fake_ip": {"rejected": fake == 403 and socks_valid and code == 8, "logged": fake_logged and socks_logged},
            "raw_ip": {"rejected": raw == 403, "logged": raw_logged},
            "loopback": {"rejected": loopback == 403, "logged": loopback_logged},
        }
        passed = socks_valid and statuses == {
            "plain_http_status": 405, "fake_ip_connect_status": 403, "fake_ip_socks5_code": 8,
            "raw_ip_connect_status": 403, "loopback_connect_status": 403,
        } and all(case["logged"] for case in cases.values())
        record("gateway_net", "gateway_reject_check", {
            **statuses, "cases": cases, "logged_reasons": sorted(reasons[len(initial):]), "passed": passed,
        })
        return passed

    @staticmethod
    def _echo(stream):
        stream.sendall(f"GET /echo HTTP/1.1\r\nHost: {HOST}\r\n\r\n".encode("ascii"))
        status, _, body = _response(stream, body=True)
        if status != 200:
            raise RuntimeError(f"Origin returned {status} for /echo")
        return body.decode("ascii")

    def check_eviction(self, record):
        with self._connect_tls() as stream:
            before = self._echo(stream)
            state = json.loads(self.state.read_text(encoding="utf-8"))
            state["xingyun"]["loc"] = "US"
            self._write_upstream_state(state)
            refreshed = self.command("set-mode", "--mode", "auto", "--probe-now")
            result = observe_eviction(stream)
        with self._connect_tls() as stream:
            after = self._echo(stream)
        passed = (result["evicted"] and before == "TUNNEL_OK:xingyun:SG" and after == "TUNNEL_OK:clash:AU"
                  and refreshed.get("selected_bridge") == "clash")
        record("gateway_net", "gateway_evict_check", {
            **result, "before": before, "after": after, "selected_bridge_after": refreshed.get("selected_bridge"),
            "passed": passed,
        })
        return passed
