"""Loopback SOCKS5h endpoints for the BBX gateway tests and rehearsals."""

import argparse
import base64
from contextlib import ExitStack
import hashlib
import http.server
import json
import os
from pathlib import Path
import socket
import socketserver
import ssl
import tempfile
import threading
import time

if __package__:
    from .capture_schema import CaptureWriter, capture_ids
else:
    from capture_schema import CaptureWriter, capture_ids

BIND_ADDR = "127.0.0.1"
UPSTREAMS = (("us_fast", "USFast"), ("sg_ws_bad", "SGBadWS"), ("xingyun", "星云"), ("clash", "Clash"))
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class OriginHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _proxy_metadata(self):
        with self.server.map_lock:
            upstream = self.server.port_to_proxy.get(self.client_address[1], "unknown")
        return upstream, self.server.load_state().get(upstream, {"loc": "US", "colo": "UNK"})

    def do_GET(self):
        upstream, state = self._proxy_metadata()
        delay = float(state.get("delay_ms", 0)) / 1000.0
        if delay > 0:
            time.sleep(delay)
        loc = state.get("loc", "US")
        headers = {"Connection": "close"}
        body = b""
        if self.path.startswith("/cdn-cgi/trace"):
            status = 200
            body = f"h=chatgpt.com\nip=203.0.113.9\nloc={loc}\ncolo={state.get('colo', 'SIN')}\n".encode()
            headers["Content-Type"] = "text/plain"
        elif self.path.startswith("/backend-api/codex/responses"):
            upgrade = self.headers.get("Upgrade", "").lower() == "websocket"
            key = self.headers.get("Sec-WebSocket-Key", "").strip()
            if state.get("ws_broken") or not upgrade:
                status = 502
            elif state.get("ws_mode") == "101":
                status = 101 if key and key.isascii() else 400
                if status == 101:
                    accept = hashlib.sha1((key + WS_GUID).encode("ascii")).digest()
                    headers = {"Connection": "Upgrade", "Upgrade": "websocket",
                               "Sec-WebSocket-Accept": base64.b64encode(accept).decode("ascii")}
                    self.close_connection = True
            else:
                status = 401
        elif self.path.startswith("/echo"):
            status = 200
            body = f"TUNNEL_OK:{upstream}:{loc}".encode()
            headers["Connection"] = "keep-alive"
        else:
            status = 404

        self.record_request(status, upstream, loc)
        self.send_response(status)
        if status != 101:
            self.send_header("Content-Length", str(len(body)))
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def record_request(self, status, upstream, loc):
        self.server.record("origin_request", path=self.path, upstream=upstream, loc=loc,
                           status_code=status, ws_handshake_101=status == 101)

    def send_error(self, code, message=None, explain=None):
        upstream, state = self._proxy_metadata()
        self.record_request(code, upstream, state.get("loc", "US"))
        super().send_error(code, message, explain)


def recv_exact(sock, size):
    result = bytearray()
    while len(result) < size:
        chunk = sock.recv(size - len(result))
        if not chunk:
            raise EOFError
        result.extend(chunk)
    return result


def pipe(source, destination):
    try:
        while chunk := source.recv(16384):
            destination.sendall(chunk)
    except OSError:
        pass
    finally:
        try:
            destination.shutdown(socket.SHUT_WR)
        except OSError:
            pass


class SocksHandler(socketserver.BaseRequestHandler):
    def handle(self):
        upstream = self.server.upstream
        drop = bool(self.server.load_state().get(upstream, {}).get("drop_dial"))
        domain = port = None
        try:
            if not drop:
                domain, port = self.get_destination()
        except (EOFError, OSError):
            return
        finally:
            self.server.record("socks5_connect", domain=domain, port=port, upstream=upstream, drop_dial=drop)
        if domain is None:
            return

        with socket.create_connection((BIND_ADDR, self.server.origin_port), timeout=3.0) as origin:
            local_port = origin.getsockname()[1]
            with self.server.map_lock:
                self.server.port_to_proxy[local_port] = upstream
            try:
                self.request.sendall(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x00")
                upload = threading.Thread(target=pipe, args=(self.request, origin), daemon=True)
                upload.start()
                pipe(origin, self.request)
                upload.join(timeout=2.0)
            finally:
                with self.server.map_lock:
                    self.server.port_to_proxy.pop(local_port, None)

    def get_destination(self):
        version, methods = recv_exact(self.request, 2)
        if version != 5:
            return None, None
        recv_exact(self.request, methods)
        self.request.sendall(b"\x05\x00")
        _, command, _, address_type = recv_exact(self.request, 4)
        if command != 1 or address_type != 3:
            self.request.sendall(b"\x05\x08\x00\x01\x00\x00\x00\x00\x00\x00")
            return None, None
        length = recv_exact(self.request, 1)[0]
        domain = recv_exact(self.request, length).decode("ascii", errors="replace")
        return domain, int.from_bytes(recv_exact(self.request, 2), "big")


class ThreadedTCP(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def write_ports(path, origin_port, upstreams):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            json.dump({"origin_port": origin_port, "upstreams": upstreams}, stream)
            stream.close()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state_file", type=Path)
    parser.add_argument("cert_file")
    parser.add_argument("key_file")
    parser.add_argument("out_ports_file", type=Path)
    parser.add_argument("--capture-log", type=Path)
    args = parser.parse_args()

    writer = CaptureWriter(args.capture_log) if args.capture_log else None
    ids = capture_ids()
    port_to_proxy = {}
    map_lock = threading.Lock()

    def load_state():
        return json.loads(args.state_file.read_text(encoding="utf-8"))

    def record(event, **payload):
        if writer:
            writer.write("gateway_net", event, payload, **ids)

    def start(server):
        server.load_state = load_state
        server.record = record
        server.port_to_proxy = port_to_proxy
        server.map_lock = map_lock
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server.server_address[1]

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certfile=args.cert_file, keyfile=args.key_file)
    with ExitStack() as stack:
        origin = stack.enter_context(http.server.ThreadingHTTPServer((BIND_ADDR, 0), OriginHandler))
        origin.socket = context.wrap_socket(origin.socket, server_side=True)
        origin_port = start(origin)
        upstreams = []
        for name, label in UPSTREAMS:
            server = stack.enter_context(ThreadedTCP((BIND_ADDR, 0), SocksHandler))
            server.origin_port = origin_port
            server.upstream = name
            upstreams.append({"name": name, "label": label, "host": BIND_ADDR,
                              "port": start(server), "dial_scheme": "socks5h"})
        write_ports(args.out_ports_file, origin_port, upstreams)
        threading.Event().wait()


if __name__ == "__main__":
    main()
