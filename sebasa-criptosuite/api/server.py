#!/usr/bin/env python3
"""
Servidor de Cripto Suite: sirve la suite estática (STATIC_DIR) y la API de la
herramienta Sweep bajo /api/.

Sólo librería estándar. Habla con el nodo Bitcoin de Umbrel por RPC y,
opcionalmente, con exploradores .onion (mempool.space, Blockstream) a través
del proxy Tor de Umbrel, o con MARA Slipstream (HTTPS, por Tor si hay proxy). Detecta si el nodo tiene activado -privatebroadcast
(Bitcoin Core >= 31; recomendado >= 32.1).

Las claves privadas NUNCA llegan acá: el navegador sólo envía direcciones
(para buscar UTXOs) y la transacción ya firmada.

Endpoints (todos bajo /api/):
  GET  status            red del nodo, altura, alcance onion/clearnet, Tor,
                         private broadcast y exploradores .onion disponibles
  GET  privatebroadcast  ?txid=...  estado en la cola de private broadcast
  GET  fees              estimatesmartfee + mempoolminfee
  GET  slipstream        fee rate mínimo que exige MARA Slipstream (sólo mainnet)
  POST scan              {"addresses":[...]}  busca UTXOs (electrs o scantxoutset) en segundo plano
  GET  scan              estado/progreso/resultado del escaneo
  POST scan/abort        aborta el escaneo
  POST decode            {"hex":...}  decoderawtransaction
  POST test              {"hex":...}  testmempoolaccept
  POST broadcast         {"hex":..., "method":"node"|"tor:mempool"|"tor:blockstream"|"slipstream",
                          "tor": true|false}  (tor sólo aplica a slipstream)
"""
import base64
import hashlib
import json
import os
import re
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

# ── Configuración (variables que inyecta Umbrel) ────────────────────────────
RPC_HOST = os.environ.get("BITCOIN_RPC_HOST") or os.environ.get("APP_BITCOIN_NODE_IP", "127.0.0.1")
RPC_PORT = int(os.environ.get("BITCOIN_RPC_PORT") or os.environ.get("APP_BITCOIN_RPC_PORT") or 8332)
RPC_USER = os.environ.get("BITCOIN_RPC_USER") or os.environ.get("APP_BITCOIN_RPC_USER", "")
RPC_PASS = os.environ.get("BITCOIN_RPC_PASS") or os.environ.get("APP_BITCOIN_RPC_PASS", "")
TOR_HOST = os.environ.get("TOR_PROXY_IP", "")
# Electrs de Umbrel (protocolo Electrum por TCP). Si está, se usa para buscar
# UTXOs (instantáneo y ve el mempool); si no, se usa scantxoutset.
ELECTRS_HOST = os.environ.get("ELECTRS_HOST") or os.environ.get("APP_ELECTRS_NODE_IP", "")
ELECTRS_PORT = int(os.environ.get("ELECTRS_PORT") or os.environ.get("APP_ELECTRS_NODE_PORT") or 50001)
TOR_PORT = int(os.environ.get("TOR_PROXY_PORT") or 9050)
LISTEN_PORT = int(os.environ.get("PORT") or 8080)
STATIC_DIR = os.environ.get("STATIC_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
# Comisión máxima aceptada por testmempoolaccept/sendrawtransaction, en BTC/kvB
# (0.10 BTC/kvB = 10 000 sat/vB). Protege contra errores de tipeo groseros.
MAX_FEE_RATE = float(os.environ.get("MAX_FEE_RATE_BTC_KVB") or 0.10)
# Exploradores .onion para el broadcast vía Tor. Ambos exponen la API Esplora:
# POST <path> con la rawtx en hex como text/plain, responde el txid.
EXPLORERS = {
    "mempool": {
        "name": "mempool.space",
        "host": os.environ.get("ONION_MEMPOOL") or os.environ.get("ONION_EXPLORER")
        or "mempoolhqx4isw62xs7abwphsq7ldayuidyx2v2oethdhhj6mlo2r6ad.onion",
        "paths": {"main": "/api/tx", "testnet4": "/testnet4/api/tx", "signet": "/signet/api/tx", "test": "/testnet/api/tx"},
    },
    "blockstream": {
        "name": "Blockstream",
        "host": os.environ.get("ONION_BLOCKSTREAM")
        or "explorerzydxu5ecjrkwceayqybizmpjjznk5izmitf2modhcusuqlid.onion",
        "paths": {"main": "/api/tx", "test": "/testnet/api/tx"},
    },
}

# MARA Slipstream: envío directo al mempool privado del pool de MARA.
# https://slipstream.mara.com/docs/  — sin .onion, se usa HTTPS (por Tor si hay proxy).
SLIPSTREAM_HOST = os.environ.get("SLIPSTREAM_HOST") or "slipstream.mara.com"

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


# ── Electrs (protocolo Electrum: JSON-RPC por TCP, una línea por mensaje) ───
class ElectrumError(Exception):
    pass


def electrum_call(requests, timeout=30):
    """requests: [(method, params), ...] → lista de results en el mismo orden."""
    if not ELECTRS_HOST:
        raise ElectrumError("electrs no configurado")
    try:
        s = socket.create_connection((ELECTRS_HOST, ELECTRS_PORT), timeout=timeout)
    except OSError as e:
        raise ElectrumError(f"No se pudo conectar a electrs ({ELECTRS_HOST}:{ELECTRS_PORT}): {e}")
    try:
        msgs = [("server.version", ["criptosuite-sweep", "1.4"])] + list(requests)
        payload = b"".join(json.dumps({"jsonrpc": "2.0", "id": i, "method": m, "params": p}).encode() + b"\n"
                           for i, (m, p) in enumerate(msgs))
        s.sendall(payload)
        results, buf = {}, b""
        while len(results) < len(msgs):
            chunk = s.recv(1 << 16)
            if not chunk:
                raise ElectrumError("electrs cerró la conexión")
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                if not line.strip():
                    continue
                msg = json.loads(line)
                if "id" not in msg:  # notificaciones
                    continue
                if msg.get("error"):
                    err = msg["error"]
                    raise ElectrumError(err.get("message", str(err)) if isinstance(err, dict) else str(err))
                results[msg["id"]] = msg.get("result")
    except (OSError, ValueError) as e:
        raise ElectrumError(f"Error hablando con electrs: {e}")
    finally:
        s.close()
    return [results[i] for i in range(1, len(msgs))]


def electrs_status():
    if not ELECTRS_HOST:
        return {"configured": False}
    try:
        electrum_call([], timeout=4)
        return {"configured": True, "ok": True}
    except ElectrumError as e:
        return {"configured": True, "ok": False, "error": str(e)}


def scripthash(spk_hex):
    return hashlib.sha256(bytes.fromhex(spk_hex)).digest()[::-1].hex()


def scan_electrs(scripts):
    """scripts: {address: scriptPubKey hex} → (utxos, tip)."""
    items = list(scripts.items())
    res = electrum_call([("blockchain.scripthash.listunspent", [scripthash(spk)]) for _, spk in items], timeout=120)
    utxos = []
    for (addr, spk), unspent in zip(items, res):
        for u in unspent or []:
            h = u.get("height") or 0
            utxos.append({"txid": u["tx_hash"], "vout": u["tx_pos"], "script": spk, "amount": int(u["value"]),
                          "height": h if h > 0 else None, "unconfirmed": h <= 0, "desc": f"addr({addr})"})
    return utxos


def run_scan(scripts):
    global scan_state
    started = time.time()
    fallback = None
    if ELECTRS_HOST:
        try:
            utxos = scan_electrs(scripts)
            tip = rpc("getblockcount")
            new = {"state": "done", "source": "electrs", "height": tip, "utxos": utxos,
                   "seconds": round(time.time() - started, 1)}
            with scan_lock:
                scan_state = new
            return
        except (ElectrumError, RPCError) as e:
            fallback = str(e)
            with scan_lock:
                scan_state = dict(scan_state, source="scantxoutset", fallback=fallback)
    descs = [f"addr({a})" for a in scripts]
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
        new = {"state": "done", "source": "scantxoutset", "height": res.get("height"),
               "bestblock": res.get("bestblock"), "utxos": utxos, "seconds": round(time.time() - started, 1)}
        if fallback:
            new["fallback"] = fallback
    except RPCError as e:
        new = {"state": "error", "error": str(e)}
    with scan_lock:
        scan_state = new


def scan_status():
    with scan_lock:
        st = dict(scan_state)
    if st["state"] == "running" and st.get("source") == "scantxoutset":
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
        scan_state = {"state": "running", "progress": 0, "count": len(addresses), "started": time.time(),
                      "source": "electrs" if ELECTRS_HOST else "scantxoutset"}
    # Validamos contra el nodo (red correcta) y obtenemos el scriptPubKey de cada
    # dirección, que es lo que indexa electrs.
    scripts = {}
    try:
        for a in addresses:
            v = rpc("validateaddress", a)
            if not v.get("isvalid"):
                raise ValueError(f"La dirección {a} no es válida para la red del nodo")
            scripts[a] = v["scriptPubKey"]
    except Exception:
        with scan_lock:
            scan_state = {"state": "idle"}
        raise
    threading.Thread(target=run_scan, args=(scripts,), daemon=True).start()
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
    return http_exchange(socks5_connect(host, 80), "POST", host, path, body, "text/plain")


def https_request(method, host, path, body=None, tor=True, timeout=90):
    """HTTPS a un host de clearnet; por el proxy Tor de Umbrel si tor=True."""
    if tor:
        if not TOR_HOST:
            raise ValueError("No hay proxy Tor configurado (TOR_PROXY_IP)")
        raw = socks5_connect(host, 443, timeout=timeout)
    else:
        raw = socket.create_connection((host, 443), timeout=timeout)
    try:
        s = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
    except Exception:
        raw.close()
        raise
    return http_exchange(s, method, host, path, body, "application/json")


def http_exchange(s, method, host, path, body, ctype):
    body = body or b""
    try:
        req = (
            f"{method} {path} HTTP/1.1\r\nHost: {host}\r\nUser-Agent: criptosuite-sweep\r\nAccept: */*\r\n"
            + (f"Content-Type: {ctype}\r\n" if method == "POST" else "")
            + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
        ).encode() + body
        s.sendall(req)
        chunks = []
        while True:
            try:
                c = s.recv(65536)
            except (ssl.SSLEOFError, ssl.SSLZeroReturnError):
                break  # servidor que corta TLS sin close_notify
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
        raise OSError(f"Respuesta HTTP inválida de {host}: " + status_line)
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


# ── Private broadcast (Bitcoin Core -privatebroadcast) ─────────────────────
def core_version(subversion):
    """'/Satoshi:32.1.0/' → (32, 1). None si no es Bitcoin Core."""
    m = re.search(r"/Satoshi:(\d+)\.(\d+)", subversion or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def pb_entries(res):
    """getprivatebroadcastinfo: lista de transacciones en cola, sea cual sea la forma."""
    if isinstance(res, list):
        return res
    if isinstance(res, dict):
        for v in res.values():
            if isinstance(v, list):
                return v
    return []


def private_broadcast_state(version):
    """
    on / off / unknown / unsupported.
    Desde 32.1, getprivatebroadcastinfo devuelve -32601 si la opción no está
    activa, así que la detección es exacta. En 31.x la RPC puede existir aunque
    la opción esté apagada: si responde, el estado queda como "unknown".
    """
    info = {"state": "unsupported", "recommended": bool(version and version >= (32, 1)), "queue": None}
    if version and version < (31, 0):
        return info
    try:
        res = rpc("getprivatebroadcastinfo", timeout=10)
    except RPCError as e:
        if e.code != -32601:
            info["state"] = "unknown"
        elif version:  # Core >= 31 sin la RPC habilitada → opción apagada
            info["state"] = "off"
        # sin versión de Core reconocible y sin la RPC: queda "unsupported"
        return info
    info["queue"] = len(pb_entries(res))
    info["state"] = "on" if (version is None or version >= (32, 1)) else "unknown"
    return info


def private_broadcast_lookup(txid):
    if txid and not re.fullmatch(r"[0-9a-fA-F]{64}", txid):
        raise ValueError("txid inválido")
    try:
        entries = pb_entries(rpc("getprivatebroadcastinfo", timeout=10))
    except RPCError as e:
        if e.code == -32601:
            return {"enabled": False}
        raise
    out = {"enabled": True, "queue": len(entries)}
    if txid:
        t = txid.lower()
        match = next((e for e in entries if isinstance(e, dict)
                      and any(isinstance(v, str) and v.lower() == t for v in e.values())), None)
        out["entry"] = match
    return out


def explorers_for(chain):
    if not TOR_HOST:
        return []
    return [{"id": k, "name": e["name"], "host": e["host"]} for k, e in EXPLORERS.items() if chain in e["paths"]]


# ── Info del nodo ───────────────────────────────────────────────────────────
def node_status():
    out = {"rpc": f"{RPC_HOST}:{RPC_PORT}", "tor_proxy": bool(TOR_HOST), "max_fee_rate_sat_vb": MAX_FEE_RATE * 1e5}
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
    out["explorers"] = explorers_for(out["chain"])
    out["private_broadcast"] = private_broadcast_state(core_version(out["version"]))
    out["electrs"] = electrs_status()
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


# ── MARA Slipstream ─────────────────────────────────────────────────────────
def slipstream_json(method, path, obj=None, tor=True):
    body = json.dumps(obj).encode() if obj is not None else None
    code, text = https_request(method, SLIPSTREAM_HOST, path, body, tor=tor)
    try:
        data = json.loads(text)
    except ValueError:
        hint = (" — probablemente Cloudflare bloqueó la salida de Tor; reintentá o destildá «por Tor»"
                if tor and code in (403, 429, 503) else "")
        raise OSError(f"Slipstream respondió HTTP {code} sin JSON{hint}: {text[:120]}")
    return code, data


def slipstream_min_fee(tor=True):
    """Fee rate mínimo (sat/vB): el mayor entre 2× la tasa prioritaria del mempool y 2 sat/vB."""
    code, d = slipstream_json("GET", "/api/block-info", tor=tor)
    if code != 200 or not isinstance(d.get("submit_fee_rate"), (int, float)):
        raise OSError(f"Slipstream respondió HTTP {code}: {str(d)[:200]}")
    return float(d["submit_fee_rate"])


def slipstream_info(tor):
    chain = rpc("getblockchaininfo")["chain"]
    if chain != "main":
        return {"available": False, "reason": f"Slipstream sólo funciona en mainnet (tu nodo está en {chain})"}
    return {"available": True, "min_fee_rate": slipstream_min_fee(tor), "tor": tor, "host": SLIPSTREAM_HOST}


def slipstream_broadcast(h, tor):
    if rpc("getblockchaininfo")["chain"] != "main":
        raise ValueError("Slipstream sólo funciona en mainnet")
    test = rpc("testmempoolaccept", [h], MAX_FEE_RATE)[0]
    if not test.get("allowed"):
        raise ValueError("El nodo rechaza la transacción: " + str(test.get("reject-reason")))
    rate = test["fees"]["base"] * 1e8 / test["vsize"]
    need = slipstream_min_fee(tor)
    if rate + 1e-9 < need:
        raise ValueError(f"Fee rate {rate:.2f} sat/vB por debajo del mínimo de Slipstream ({need:g} sat/vB). "
                         "Subí la comisión y volvé a construir la transacción.")
    code, d = slipstream_json("POST", "/api/transactions", {"tx_hex": h}, tor=tor)
    if code != 200 or d.get("status") != "success":
        raise ValueError(f"Slipstream rechazó la transacción (HTTP {code}): {d.get('message') or d.get('error') or d}")
    return {"txid": d.get("message") or test.get("txid"), "via": "slipstream", "tor": tor,
            "fee_rate": round(rate, 2), "min_fee_rate": need}


def check_hex(h):
    if not isinstance(h, str) or not h or len(h) > MAX_TX_HEX or len(h) % 2 or not HEX_RE.match(h):
        raise ValueError("rawtx hex inválida")
    return h.lower()


def broadcast(h, method, tor=True):
    if method == "slipstream":
        return slipstream_broadcast(h, bool(tor))
    if method == "node":
        txid = rpc("sendrawtransaction", h, MAX_FEE_RATE)
        version = core_version(rpc("getnetworkinfo").get("subversion"))
        return {"txid": txid, "via": "node", "private_broadcast": private_broadcast_state(version)["state"]}
    if method == "tor":  # compatibilidad con la 1.3.x
        method = "tor:mempool"
    if method.startswith("tor:"):
        exp = EXPLORERS.get(method[4:])
        if not exp:
            raise ValueError("Explorador .onion desconocido")
        if not TOR_HOST:
            raise ValueError("No hay proxy Tor configurado (TOR_PROXY_IP)")
        chain = rpc("getblockchaininfo")["chain"]
        path = exp["paths"].get(chain)
        if not path:
            raise ValueError(f"{exp['name']} no soporta la red {chain}")
        # Primero validamos contra nuestro propio nodo para no filtrar basura.
        test = rpc("testmempoolaccept", [h], MAX_FEE_RATE)[0]
        if not test.get("allowed"):
            raise ValueError("El nodo rechaza la transacción: " + str(test.get("reject-reason")))
        code, text = tor_post(exp["host"], path, h.encode())
        if code != 200:
            raise ValueError(f"{exp['name']} respondió HTTP {code}: {text[:300]}")
        return {"txid": text, "via": "tor", "explorer": exp["name"], "host": exp["host"]}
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
        elif r == "/slipstream":
            q = urllib.parse.parse_qs(self.path.partition("?")[2])
            self.handle_errors(lambda: slipstream_info((q.get("tor") or ["1"])[0] != "0"))
        elif r == "/privatebroadcast":
            q = urllib.parse.parse_qs(self.path.partition("?")[2])
            self.handle_errors(lambda: private_broadcast_lookup((q.get("txid") or [""])[0]))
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
            "/broadcast": lambda b: broadcast(check_hex(b.get("hex")), b.get("method", "node"), b.get("tor", True)),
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
    print(f"criptosuite escuchando en :{LISTEN_PORT} — estáticos {os.path.abspath(STATIC_DIR)} — RPC {RPC_HOST}:{RPC_PORT}"
          f" — electrs {ELECTRS_HOST or 'no'}:{ELECTRS_PORT} — Tor {TOR_HOST or 'no'}:{TOR_PORT}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
