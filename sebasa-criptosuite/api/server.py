#!/usr/bin/env python3
"""
Servidor de Cripto Suite: sirve la suite estática (STATIC_DIR) y la API de la
herramienta Sweep bajo /api/.

Sólo librería estándar. Habla con el nodo Bitcoin de Umbrel por RPC y,
opcionalmente, con un explorador .onion a través del proxy Tor de Umbrel.

Las claves privadas NUNCA llegan acá: el navegador sólo envía direcciones
(para buscar UTXOs) y la transacción ya firmada.

Endpoints (todos bajo /api/):
  GET  status            red del nodo, altura, alcance onion/clearnet, Tor
  GET  fees              estimatesmartfee + mempoolminfee
  POST scan              {"addresses":[...]}  inicia scantxoutset en segundo plano
  GET  scan              estado/progreso/resultado del escaneo
  POST scan/abort        aborta el escaneo
  POST decode            {"hex":...}  decoderawtransaction
  POST test              {"hex":...}  testmempoolaccept
  POST broadcast         {"hex":..., "method":"node"|"tor"}
"""
import base64
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

# ── Configuración (variables que inyecta Umbrel) ────────────────────────────
RPC_HOST = os.environ.get("BITCOIN_RPC_HOST") or os.environ.get("APP_BITCOIN_NODE_IP", "127.0.0.1")
RPC_PORT = int(os.environ.get("BITCOIN_RPC_PORT") or os.environ.get("APP_BITCOIN_RPC_PORT") or 8332)
RPC_USER = os.environ.get("BITCOIN_RPC_USER") or os.environ.get("APP_BITCOIN_RPC_USER", "")
RPC_PASS = os.environ.get("BITCOIN_RPC_PASS") or os.environ.get("APP_BITCOIN_RPC_PASS", "")
TOR_HOST = os.environ.get("TOR_PROXY_IP", "")
TOR_PORT = int(os.environ.get("TOR_PROXY_PORT") or 9050)
LISTEN_PORT = int(os.environ.get("PORT") or 8080)
STATIC_DIR = os.environ.get("STATIC_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
# Comisión máxima aceptada por testmempoolaccept/sendrawtransaction, en BTC/kvB
# (0.10 BTC/kvB = 10 000 sat/vB). Protege contra errores de tipeo groseros.
MAX_FEE_RATE = float(os.environ.get("MAX_FEE_RATE_BTC_KVB") or 0.10)
# Explorador .onion para el broadcast vía Tor (API compatible con mempool.space).
ONION_EXPLORER = os.environ.get(
    "ONION_EXPLORER", "mempoolhqx4isw62xs7abwphsq7ldayuidyx2v2oethdhhj6mlo2r6ad.onion"
)
ONION_PATHS = {"main": "/api/tx", "testnet4": "/testnet4/api/tx", "signet": "/signet/api/tx", "test": "/testnet/api/tx"}

HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
ADDR_RE = re.compile(r"^[a-zA-Z0-9]{14,90}$")
MAX_TX_HEX = 2 * 400_000  # 400 kB: más que suficiente para un sweep estándar
MAX_ADDRESSES = 2000


class NotFound(Exception):
    pass


class RPCError(Exception):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


def rpc(method, *params, timeout=30):
    body = json.dumps({"jsonrpc": "1.0", "id": "sweep", "method": method, "params": list(params)}).encode()
    req = urllib.request.Request(f"http://{RPC_HOST}:{RPC_PORT}/", data=body, method="POST")
    token = base64.b64encode(f"{RPC_USER}:{RPC_PASS}".encode()).decode()
    req.add_header("Authorization", "Basic " + token)
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read())
    except urllib.error.HTTPError as e:
        # bitcoind devuelve 500 con el error JSON-RPC en el cuerpo
        try:
            data = json.loads(e.read())
        except Exception:
            raise RPCError(f"RPC HTTP {e.code}: {e.reason}")
    except (urllib.error.URLError, OSError) as e:
        raise RPCError(f"No se pudo conectar al nodo Bitcoin ({RPC_HOST}:{RPC_PORT}): {e}")
    if data.get("error"):
        raise RPCError(data["error"].get("message", "error RPC"), data["error"].get("code"))
    return data["result"]


# ── Escaneo de UTXOs (scantxoutset, en segundo plano) ───────────────────────
scan_lock = threading.Lock()
scan_state = {"state": "idle"}


def run_scan(descs):
    global scan_state
    started = time.time()
    try:
        res = rpc("scantxoutset", "start", descs, timeout=3600)
        utxos = [
            {
                "txid": u["txid"],
                "vout": u["vout"],
                "script": u["scriptPubKey"],
                # Pasamos a sats como entero exacto (bitcoind devuelve BTC con 8 decimales).
                # (exacto: 21e6 BTC en sats < 2^53, así que el float no pierde precisión)
                "amount": int(round(float(u["amount"]) * 1e8)),
                "height": u.get("height"),
                "desc": u.get("desc"),
                "coinbase": u.get("coinbase", False),
            }
            for u in res.get("unspents", [])
        ]
        new = {"state": "done", "height": res.get("height"), "bestblock": res.get("bestblock"),
               "utxos": utxos, "seconds": round(time.time() - started, 1)}
    except RPCError as e:
        new = {"state": "error", "error": str(e)}
    with scan_lock:
        scan_state = new


def scan_status():
    with scan_lock:
        st = dict(scan_state)
    if st["state"] == "running":
        try:
            p = rpc("scantxoutset", "status", timeout=10)
            if p:
                st["progress"] = p.get("progress")
        except RPCError:
            pass
    return st


def start_scan(addresses):
    global scan_state
    if not isinstance(addresses, list) or not addresses:
        raise ValueError("Falta la lista de direcciones")
    if len(addresses) > MAX_ADDRESSES:
        raise ValueError(f"Máximo {MAX_ADDRESSES} direcciones por escaneo")
    for a in addresses:
        if not isinstance(a, str) or not ADDR_RE.match(a):
            raise ValueError(f"Dirección inválida: {a!r}")
    with scan_lock:
        if scan_state["state"] == "running":
            raise ValueError("Ya hay un escaneo en curso")
        scan_state = {"state": "running", "progress": 0, "count": len(addresses), "started": time.time()}
    # Validamos contra el nodo (red correcta) antes de lanzar el escaneo.
    try:
        for a in addresses:
            if not rpc("validateaddress", a).get("isvalid"):
                raise ValueError(f"La dirección {a} no es válida para la red del nodo")
    except Exception:
        with scan_lock:
            scan_state = {"state": "idle"}
        raise
    descs = [f"addr({a})" for a in addresses]
    threading.Thread(target=run_scan, args=(descs,), daemon=True).start()
    return scan_status()


# ── Tor: SOCKS5 mínimo + HTTP POST al explorador .onion ─────────────────────
def socks5_connect(host, port, timeout=90):
    s = socket.create_connection((TOR_HOST, TOR_PORT), timeout=timeout)
    s.sendall(b"\x05\x01\x00")
    if s.recv(2) != b"\x05\x00":
        s.close()
        raise OSError("El proxy Tor rechazó el saludo SOCKS5")
    h = host.encode()
    s.sendall(b"\x05\x01\x00\x03" + bytes([len(h)]) + h + port.to_bytes(2, "big"))
    rep = s.recv(4)
    if len(rep) < 4 or rep[1] != 0:
        s.close()
        codes = {1: "fallo general", 4: "host inalcanzable", 5: "conexión rechazada", 6: "TTL expirado"}
        raise OSError("SOCKS5: " + codes.get(rep[1] if len(rep) > 1 else -1, f"error {rep!r}"))
    atyp = rep[3]
    skip = {1: 4, 4: 16}.get(atyp)
    if skip is None:
        skip = s.recv(1)[0]
    s.recv(skip + 2)
    return s


def tor_post(host, path, body):
    s = socks5_connect(host, 80)
    try:
        req = (
            f"POST {path} HTTP/1.1\r\nHost: {host}\r\nUser-Agent: criptosuite-sweep\r\n"
            f"Content-Type: text/plain\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n"
        ).encode() + body
        s.sendall(req)
        chunks = []
        while True:
            c = s.recv(65536)
            if not c:
                break
            chunks.append(c)
    finally:
        s.close()
    raw = b"".join(chunks)
    head, _, payload = raw.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n", 1)[0].decode(errors="replace")
    try:
        code = int(status_line.split()[1])
    except Exception:
        raise OSError("Respuesta HTTP inválida del explorador: " + status_line)
    if b"transfer-encoding: chunked" in head.lower():
        payload = dechunk(payload)
    return code, payload.decode(errors="replace").strip()


def dechunk(data):
    out = b""
    while data:
        line, _, rest = data.partition(b"\r\n")
        size = int(line.split(b";")[0] or b"0", 16)
        if size == 0:
            break
        out += rest[:size]
        data = rest[size + 2:]
    return out


# ── Info del nodo ───────────────────────────────────────────────────────────
def node_status():
    out = {"rpc": f"{RPC_HOST}:{RPC_PORT}", "tor_proxy": bool(TOR_HOST),
           "onion_explorer": ONION_EXPLORER if TOR_HOST else None, "max_fee_rate_sat_vb": MAX_FEE_RATE * 1e5}
    bc = rpc("getblockchaininfo")
    out.update(chain=bc["chain"], blocks=bc["blocks"], headers=bc["headers"],
               ibd=bc.get("initialblockdownload"), pruned=bc.get("pruned"))
    ni = rpc("getnetworkinfo")
    out["version"] = ni.get("subversion")
    out["networks"] = [{"name": n["name"], "reachable": n["reachable"], "proxy": n.get("proxy", "")}
                       for n in ni.get("networks", [])]
    out["localaddresses"] = [a["address"] for a in ni.get("localaddresses", [])]
    try:
        peers = rpc("getpeerinfo")
        counts = {}
        for p in peers:
            net = p.get("network", "?")
            counts[net] = counts.get(net, 0) + 1
        out["peers"] = counts
    except RPCError:
        out["peers"] = {}
    clear = [n["name"] for n in out["networks"] if n["name"] in ("ipv4", "ipv6") and n["reachable"]]
    onion = any(n["name"] == "onion" and n["reachable"] for n in out["networks"])
    out["tor_only"] = onion and not clear
    out["onion_path"] = ONION_PATHS.get(out["chain"])
    return out


def fees():
    out = {}
    for target in (1, 2, 3, 6, 12, 24, 144):
        r = rpc("estimatesmartfee", target, "economical")
        if "feerate" in r:
            out[str(target)] = round(r["feerate"] * 1e5, 2)  # BTC/kvB → sat/vB
    mp = rpc("getmempoolinfo")
    return {"estimates": out, "mempoolminfee": round(mp.get("mempoolminfee", 0) * 1e5, 2),
            "minrelaytxfee": round(mp.get("minrelaytxfee", 0) * 1e5, 2)}


def check_hex(h):
    if not isinstance(h, str) or not h or len(h) > MAX_TX_HEX or len(h) % 2 or not HEX_RE.match(h):
        raise ValueError("rawtx hex inválida")
    return h.lower()


def broadcast(h, method):
    if method == "node":
        txid = rpc("sendrawtransaction", h, MAX_FEE_RATE)
        return {"txid": txid, "via": "node"}
    if method == "tor":
        if not TOR_HOST:
            raise ValueError("No hay proxy Tor configurado (TOR_PROXY_IP)")
        chain = rpc("getblockchaininfo")["chain"]
        path = ONION_PATHS.get(chain)
        if not path:
            raise ValueError(f"El explorador .onion no soporta la red {chain}")
        # Primero validamos contra nuestro propio nodo para no filtrar basura.
        test = rpc("testmempoolaccept", [h], MAX_FEE_RATE)[0]
        if not test.get("allowed"):
            raise ValueError("El nodo rechaza la transacción: " + str(test.get("reject-reason")))
        code, text = tor_post(ONION_EXPLORER, path, h.encode())
        if code != 200:
            raise ValueError(f"El explorador respondió HTTP {code}: {text[:300]}")
        return {"txid": text, "via": "tor", "explorer": ONION_EXPLORER}
    raise ValueError("Método de broadcast desconocido")


# ── HTTP ────────────────────────────────────────────────────────────────────
class Handler(SimpleHTTPRequestHandler):
    server_version = "criptosuite"
    protocol_version = "HTTP/1.1"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=STATIC_DIR, **kwargs)

    def is_api(self):
        return self.path == "/api" or self.path.startswith("/api/")

    def log_message(self, fmt, *args):
        if self.is_api():  # los estáticos no llenan el log
            sys.stderr.write("%s %s\n" % (self.command, fmt % args))

    def end_headers(self):
        if not self.is_api():
            # Que el navegador revalide siempre: tras una actualización se ve la versión nueva.
            self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def send_json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def route(self):
        return self.path.split("?", 1)[0].rstrip("/").removeprefix("/api")

    def read_json(self):
        # Exigir JSON + cabecera propia fuerza un preflight CORS en pedidos
        # cross-origin (que no respondemos), así otra web no puede usar la API.
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_TX_HEX + 200_000:
            self.close_connection = True
            raise ValueError("Pedido demasiado grande")
        raw = self.rfile.read(n)  # siempre consumir el cuerpo (keep-alive)
        if self.headers.get("X-Sweep") != "1" or "application/json" not in (self.headers.get("Content-Type") or ""):
            raise PermissionError("Pedido no permitido")
        return json.loads(raw or b"{}")

    def handle_errors(self, fn):
        try:
            self.send_json(200, fn())
        except NotFound:
            self.send_json(404, {"error": "no encontrado"})
        except PermissionError as e:
            self.send_json(403, {"error": str(e)})
        except (ValueError, json.JSONDecodeError) as e:
            self.send_json(400, {"error": str(e)})
        except RPCError as e:
            self.send_json(502, {"error": str(e), "code": e.code})
        except OSError as e:
            self.send_json(502, {"error": f"Error de red: {e}"})

    def do_GET(self):
        if not self.is_api():
            return super().do_GET()
        r = self.route()
        if r == "/status":
            self.handle_errors(node_status)
        elif r == "/fees":
            self.handle_errors(fees)
        elif r == "/scan":
            self.handle_errors(scan_status)
        elif r == "/health":
            self.send_json(200, {"ok": True})
        else:
            self.send_json(404, {"error": "no encontrado"})

    def do_POST(self):
        if not self.is_api():
            self.send_error(405)
            return
        routes = {
            "/scan": lambda b: start_scan(b.get("addresses")),
            "/scan/abort": lambda b: {"aborted": rpc("scantxoutset", "abort")},
            "/decode": lambda b: rpc("decoderawtransaction", check_hex(b.get("hex"))),
            "/test": lambda b: rpc("testmempoolaccept", [check_hex(b.get("hex"))], MAX_FEE_RATE)[0],
            "/broadcast": lambda b: broadcast(check_hex(b.get("hex")), b.get("method", "node")),
        }

        def run():
            body = self.read_json()
            fn = routes.get(self.route())
            if not fn:
                raise NotFound
            if not isinstance(body, dict):
                raise ValueError("Se esperaba un objeto JSON")
            return fn(body)
        self.handle_errors(run)


def main():
    srv = ThreadingHTTPServer(("0.0.0.0", LISTEN_PORT), Handler)
    srv.daemon_threads = True
    print(f"criptosuite escuchando en :{LISTEN_PORT} — estáticos {os.path.abspath(STATIC_DIR)} — RPC {RPC_HOST}:{RPC_PORT} — Tor {TOR_HOST or 'no'}:{TOR_PORT}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
