import http.server, json, os, socket, socketserver, ssl, sys, threading, time

state_file, cert_file, key_file, out_ports_file = sys.argv[1:5]
BIND_ADDR = "127.0.0.1"
port_to_proxy = {}
map_lock = threading.Lock()

def load_state():
    with open(state_file, "r", encoding="utf-8") as f:
        return json.load(f)

class OriginHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, fmt, *args):
        return
    def _proxy_meta(self):
        peer_port = self.client_address[1]
        with map_lock:
            pname = port_to_proxy.get(peer_port, "unknown")
        st = load_state().get(pname, {"loc": "US", "colo": "UNK", "ws_broken": False})
        return pname, st
    def do_GET(self):
        pname, st = self._proxy_meta()
        delay = float(st.get("delay_ms", 0)) / 1000.0
        if delay > 0:
            time.sleep(delay)
        if self.path.startswith("/cdn-cgi/trace"):
            body = f"h=chatgpt.com\nip=203.0.113.9\nloc={st['loc']}\ncolo={st.get('colo','SIN')}\n".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        elif self.path.startswith("/backend-api/codex/responses"):
            if st.get("ws_broken") or self.headers.get("Upgrade", "").lower() != "websocket":
                self.send_response(502)
            else:
                self.send_response(401)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
        elif self.path.startswith("/echo"):
            body = f"TUNNEL_OK:{pname}:{st['loc']}".encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()

class ThreadedTLSServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True

ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.load_cert_chain(certfile=cert_file, keyfile=key_file)
origin_srv = ThreadedTLSServer((BIND_ADDR, 0), OriginHandler)
origin_srv.socket = ctx.wrap_socket(origin_srv.socket, server_side=True)
origin_port = origin_srv.server_address[1]
threading.Thread(target=origin_srv.serve_forever, daemon=True).start()

def make_socks_server(pname):
    class SocksHandler(socketserver.BaseRequestHandler):
        def handle(self):
            st = load_state().get(pname, {})
            if st.get("drop_dial"):
                return
            hdr = self.request.recv(2)
            if len(hdr) < 2 or hdr[0] != 0x05:
                return
            self.request.recv(hdr[1])
            self.request.sendall(b"\x05\x00")
            req = self.request.recv(4)
            if len(req) < 4 or req[1] != 0x01 or req[3] != 0x03:
                self.request.sendall(b"\x05\x08\x00\x01\x00\x00\x00\x00\x00\x00")
                return
            dlen = self.request.recv(1)[0]
            _dom = self.request.recv(dlen)
            _port = self.request.recv(2)
            up = socket.create_connection((BIND_ADDR, origin_port), timeout=3.0)
            local_p = up.getsockname()[1]
            with map_lock:
                port_to_proxy[local_p] = pname
            self.request.sendall(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x00")
            def pipe(a, b):
                try:
                    while True:
                        d = a.recv(16384)
                        if not d:
                            break
                        b.sendall(d)
                except Exception:
                    pass
                finally:
                    try:
                        b.shutdown(socket.SHUT_WR)
                    except Exception:
                        pass
            t = threading.Thread(target=pipe, args=(self.request, up), daemon=True)
            t.start()
            pipe(up, self.request)
            t.join(timeout=2.0)
            up.close()

    class ThreadedTCP(socketserver.ThreadingMixIn, socketserver.TCPServer):
        allow_reuse_address = True
        daemon_threads = True

    srv = ThreadedTCP((BIND_ADDR, 0), SocksHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv.server_address[1]

upstreams = []
for name, label in [("us_fast", "USFast"), ("sg_ws_bad", "SGBadWS"), ("xingyun", "星云"), ("clash", "Clash")]:
    p = make_socks_server(name)
    upstreams.append({"name": name, "label": label, "host": BIND_ADDR, "port": p, "dial_scheme": "socks5h"})

with open(out_ports_file, "w", encoding="utf-8") as f:
    json.dump({"origin_port": origin_port, "upstreams": upstreams}, f)

threading.Event().wait()
