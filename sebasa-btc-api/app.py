"""
Bitcoin Node API - Umbrel App
FastAPI service that connects to the local Bitcoin node and Mempool instance.
Minimal dependencies: fastapi, uvicorn, bit, httpx
"""

import os
import re
import hashlib
import logging
import struct
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from bit import Key
from bit.format import bytes_to_wif, wif_to_bytes
from bit.network.meta import Unspent
from bit.transaction import address_to_scriptpubkey

# ── Config from environment ──────────────────────────────────────────────────
RPC_USER = os.getenv("BITCOIN_RPC_USER")
RPC_PASS = os.getenv("BITCOIN_RPC_PASS")
RPC_HOST = os.getenv("BITCOIN_RPC_HOST")
RPC_PORT = int(os.getenv("BITCOIN_RPC_PORT")) 
MEMPOOL_HOST = os.getenv("MEMPOOL_HOST")
MEMPOOL_PORT = int(os.getenv("MEMPOOL_PORT")) 
# La dirección de destino del sweep NO se guarda en el repo (es público). Se
# toma de la variable SWEEP_ADDRESS o, si está vacía, del archivo
# ${DATA_DIR}/sweep_address.txt (en el volumen de datos del nodo, fuera de git).
DATA_DIR = os.getenv("DATA_DIR", "/data")
SWEEP_ADDRESS_FILE = Path(DATA_DIR) / "sweep_address.txt"
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
TELEGRAM_CHATID = os.getenv("TELEGRAM_CHATID", "")
WEBHOOKHA = os.getenv("WEBHOOKHA", "")
MEMPOOL_URL = f"http://{MEMPOOL_HOST}:{MEMPOOL_PORT}/api"
RPC_URL = f"http://{RPC_USER}:{RPC_PASS}@{RPC_HOST}:{RPC_PORT}"
HIGH_FEE = int(os.getenv("HIGH_FEE", "150"))

# ── App ──────────────────────────────────────────────────────────────────────
http = httpx.AsyncClient(timeout=30.0)


class _RedactSweepKeys(logging.Filter):
    """GET /sweep/{clave} lleva la clave privada en la URL: que no quede en el log de acceso."""
    def filter(self, record):
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str) and args[2].startswith("/sweep/"):
            record.args = args[:2] + ("/sweep/<redacted>",) + args[3:]
        return True


logging.getLogger("uvicorn.access").addFilter(_RedactSweepKeys())


@asynccontextmanager
async def lifespan(_app: FastAPI):
    yield
    await http.aclose()


app = FastAPI(
    title="Bitcoin Node API",
    description="Lightweight API for interacting with a local Bitcoin node on Umbrel",
    version="1.2.0",
    lifespan=lifespan,
)


# ═════════════════════════════════════════════════════════════════════════════
#  RAW TX PARSER — extract R, S, Z, pubkey from each input (zero dependencies)
# ═════════════════════════════════════════════════════════════════════════════

def _read_varint(data: bytes, offset: int) -> tuple[int, int]:
    """Read a Bitcoin variable-length integer. Returns (value, new_offset)."""
    first = data[offset]
    if first < 0xFD:
        return first, offset + 1
    elif first == 0xFD:
        return struct.unpack_from("<H", data, offset + 1)[0], offset + 3
    elif first == 0xFE:
        return struct.unpack_from("<I", data, offset + 1)[0], offset + 5
    else:
        return struct.unpack_from("<Q", data, offset + 1)[0], offset + 9


def _parse_der_signature(sig_bytes: bytes) -> tuple[str, str]:
    """
    Parse a DER-encoded ECDSA signature and return (R, S) as hex strings.
    DER format: 30 <len> 02 <r_len> <r> 02 <s_len> <s> [sighash]
    """
    idx = 0
    if sig_bytes[idx] != 0x30:
        raise ValueError("Not a DER signature")
    idx += 1
    # total length
    idx += 1  # skip length byte

    # R
    if sig_bytes[idx] != 0x02:
        raise ValueError("Expected 0x02 for R")
    idx += 1
    r_len = sig_bytes[idx]
    idx += 1
    r_bytes = sig_bytes[idx:idx + r_len]
    idx += r_len

    # S
    if sig_bytes[idx] != 0x02:
        raise ValueError("Expected 0x02 for S")
    idx += 1
    s_len = sig_bytes[idx]
    idx += 1
    s_bytes = sig_bytes[idx:idx + s_len]

    # Strip leading zero padding
    r_hex = r_bytes.lstrip(b"\x00").hex()
    s_hex = s_bytes.lstrip(b"\x00").hex()
    return r_hex, s_hex


def _double_sha256(data: bytes) -> bytes:
    return hashlib.sha256(hashlib.sha256(data).digest()).digest()


def _serialize_output(tx_data: bytes, offset: int) -> tuple[bytes, int]:
    """Serialize a single output: value (8 bytes) + scriptPubKey."""
    value = tx_data[offset:offset + 8]
    offset += 8
    script_len, offset = _read_varint(tx_data, offset)
    script = tx_data[offset:offset + script_len]
    offset += script_len
    return value + _encode_varint(script_len) + script, offset


def _encode_varint(n: int) -> bytes:
    if n < 0xFD:
        return bytes([n])
    elif n <= 0xFFFF:
        return b"\xfd" + struct.pack("<H", n)
    elif n <= 0xFFFFFFFF:
        return b"\xfe" + struct.pack("<I", n)
    else:
        return b"\xff" + struct.pack("<Q", n)


def _parse_legacy_tx(raw_hex: str) -> list[dict]:
    """
    Parse a legacy (non-segwit) raw transaction.
    For each input that has a standard P2PKH scriptsig (sig + pubkey),
    compute R, S from the DER signature, and Z (sighash) by re-serializing.
    Returns a list of dicts per input: {vin, R, S, Z, pubkey, sighash_type}.
    """
    data = bytes.fromhex(raw_hex)
    results = []

    offset = 0
    # version (4 bytes)
    version = data[offset:offset + 4]
    offset += 4

    # Check for segwit marker
    is_segwit = False
    if data[offset] == 0x00 and data[offset + 1] != 0x00:
        is_segwit = True
        offset += 2  # skip marker + flag

    # ── Parse inputs ─────────────────────────────────────────────────────
    in_count, offset = _read_varint(data, offset)
    inputs = []
    for _ in range(in_count):
        txid_prev = data[offset:offset + 32]
        offset += 32
        vout = struct.unpack_from("<I", data, offset)[0]
        offset += 4
        script_len, offset = _read_varint(data, offset)
        scriptsig = data[offset:offset + script_len]
        offset += script_len
        sequence = data[offset:offset + 4]
        offset += 4
        inputs.append({
            "txid": txid_prev,
            "vout": vout,
            "scriptsig": scriptsig,
            "sequence": sequence,
        })

    # ── Parse outputs (we need them for sighash) ─────────────────────────
    out_start = offset
    out_count, offset = _read_varint(data, offset)
    outputs_raw = []
    for _ in range(out_count):
        out_begin = offset
        offset += 8  # value
        spk_len, offset = _read_varint(data, offset)
        offset += spk_len
        outputs_raw.append(data[out_begin:offset])

    # ── Witness data (if segwit) ─────────────────────────────────────────
    witness_data = []
    if is_segwit:
        for _ in range(in_count):
            wit_count, offset = _read_varint(data, offset)
            items = []
            for _ in range(wit_count):
                item_len, offset = _read_varint(data, offset)
                items.append(data[offset:offset + item_len])
                offset += item_len
            witness_data.append(items)

    # locktime (4 bytes)
    locktime = data[offset:offset + 4]

    # ── Extract R, S, Z per input ────────────────────────────────────────
    for i, inp in enumerate(inputs):
        sig_bytes = None
        pubkey_bytes = None

        if not is_segwit and len(inp["scriptsig"]) > 0:
            # Legacy P2PKH: scriptsig = <push sig> <push pubkey>
            ss = inp["scriptsig"]
            try:
                pos = 0
                sig_push_len = ss[pos]
                pos += 1
                sig_bytes = ss[pos:pos + sig_push_len]
                pos += sig_push_len
                pub_push_len = ss[pos]
                pos += 1
                pubkey_bytes = ss[pos:pos + pub_push_len]
            except (IndexError, ValueError):
                continue
        elif is_segwit and i < len(witness_data) and len(witness_data[i]) >= 2:
            # Segwit P2WPKH: witness = [sig, pubkey]
            sig_bytes = witness_data[i][-2]  # second to last is sig
            pubkey_bytes = witness_data[i][-1]  # last is pubkey

        if sig_bytes is None or pubkey_bytes is None:
            continue
        if len(sig_bytes) < 8:
            continue

        # Sighash type is the last byte of the signature
        sighash_type = sig_bytes[-1]
        der_sig = sig_bytes[:-1]

        try:
            r_hex, s_hex = _parse_der_signature(der_sig)
        except (ValueError, IndexError):
            continue

        # ── Compute Z (sighash) ──────────────────────────────────────────
        # For legacy: SIGHASH_ALL → blank all scriptsigs except current,
        # put the subscript (scriptPubKey of prev output) in current input.
        # For simplicity, we use the pubkey to derive the expected P2PKH script.
        if not is_segwit:
            # Build the scriptPubKey for P2PKH from the pubkey
            pubkey_hash = hashlib.new("ripemd160", hashlib.sha256(pubkey_bytes).digest()).digest()
            subscript = b"\x76\xa9\x14" + pubkey_hash + b"\x88\xac"

            # Serialize for signing
            preimage = version
            preimage += _encode_varint(in_count)
            for j, jinp in enumerate(inputs):
                preimage += jinp["txid"]
                preimage += struct.pack("<I", jinp["vout"])
                if j == i:
                    preimage += _encode_varint(len(subscript)) + subscript
                else:
                    preimage += b"\x00"  # empty scriptsig
                preimage += jinp["sequence"]
            preimage += _encode_varint(out_count)
            for out_raw in outputs_raw:
                preimage += out_raw
            preimage += locktime
            preimage += struct.pack("<I", sighash_type)

            z = _double_sha256(preimage).hex()
        else:
            # BIP143 sighash for segwit v0
            # hashPrevouts
            prevouts = b""
            for jinp in inputs:
                prevouts += jinp["txid"] + struct.pack("<I", jinp["vout"])
            hash_prevouts = _double_sha256(prevouts)

            # hashSequence
            sequences = b""
            for jinp in inputs:
                sequences += jinp["sequence"]
            hash_sequence = _double_sha256(sequences)

            # hashOutputs
            all_outputs = b""
            for out_raw in outputs_raw:
                all_outputs += out_raw
            hash_outputs = _double_sha256(all_outputs)

            # scriptCode for P2WPKH
            pubkey_hash = hashlib.new("ripemd160", hashlib.sha256(pubkey_bytes).digest()).digest()
            script_code = b"\x19\x76\xa9\x14" + pubkey_hash + b"\x88\xac"

            # We need the input amount for BIP143, which we don't have from raw tx alone.
            # Set Z to "unavailable" — would need UTXO lookup to compute.
            z = "requires_utxo_amount"

        results.append({
            "vin": i,
            "R": r_hex,
            "S": s_hex,
            "Z": z,
            "pubkey": pubkey_bytes.hex(),
            "sighash_type": sighash_type,
        })

    return results


# ═════════════════════════════════════════════════════════════════════════════
#  HELPERS
# ═════════════════════════════════════════════════════════════════════════════

async def rpc_call(method: str, params: list = None):
    """Make a JSON-RPC call to the Bitcoin node."""
    payload = {"jsonrpc": "1.0", "id": "api", "method": method, "params": params or []}
    try:
        r = await http.post(RPC_URL, json=payload)
        data = r.json()
        if data.get("error"):
            raise HTTPException(status_code=500, detail=data["error"])
        return data["result"]
    except httpx.RequestError as e:
        raise HTTPException(status_code=502, detail=f"Node connection error: {e}")


async def mempool_get(path: str):
    """GET request to the local Mempool API."""
    url = f"{MEMPOOL_URL}{path}"
    try:
        r = await http.get(url)
        r.raise_for_status()
        return r.json()
    except httpx.HTTPStatusError as e:
        raise HTTPException(
            status_code=e.response.status_code,
            detail=f"Mempool API error: {e.response.status_code} on {url} — {e.response.text[:200]}"
        )
    except httpx.RequestError as e:
        raise HTTPException(status_code=502, detail=f"Mempool connection error: {url} — {e}")


async def get_raw_hex(txid: str) -> str:
    """Get raw tx hex, trying node first then Mempool."""
    try:
        return await rpc_call("getrawtransaction", [txid])
    except HTTPException:
        r = await http.get(f"{MEMPOOL_URL}/tx/{txid}/hex")
        r.raise_for_status()
        return r.text


# ═════════════════════════════════════════════════════════════════════════════
#  ENDPOINTS
# ═════════════════════════════════════════════════════════════════════════════

# ── Root ─────────────────────────────────────────────────────────────────────
@app.get("/", include_in_schema=False)
async def root():
    """Redirect root to the API documentation."""
    return RedirectResponse(url="/docs")

# ── Address ──────────────────────────────────────────────────────────────────
@app.get("/address/{address}")
async def address_info(address: str):
    """Get address info from Mempool (balance, tx count)."""
    return await mempool_get(f"/address/{address}")


@app.get("/address/{address}/utxos")
async def address_utxos(address: str):
    """Get UTXOs for an address via Mempool."""
    return await mempool_get(f"/address/{address}/utxo")


@app.get("/address/{address}/txs")
async def address_txs(address: str):
    """Get transaction history for an address."""
    return await mempool_get(f"/address/{address}/txs")


@app.get("/address/{address}/out_txids")
async def address_out_txids(address: str):
    """
    Get only the transaction IDs (txid) where the address appears as an input (enviando fondos).
    """
    txs = await mempool_get(f"/address/{address}/txs")
    out_txids = []
    
    # Asegurar case insensitive por si acaso
    address_lower = address.lower()

    for tx in txs:
        is_spend = False
        for vin in tx.get("vin", []):
            prevout = vin.get("prevout")
            if isinstance(prevout, dict):
                vin_addr = prevout.get("scriptpubkey_address", "")
                if vin_addr.lower() == address_lower:
                    is_spend = True
                    break
        
        if is_spend:
            out_txids.append(tx["txid"])
            
    return out_txids


# ── Transactions ─────────────────────────────────────────────────────────────
@app.get("/tx/{txid}")
async def get_transaction(txid: str):
    """Get transaction details from Mempool."""
    return await mempool_get(f"/tx/{txid}")


@app.get("/tx/{txid}/hex")
async def get_tx_hex(txid: str):
    """Get raw transaction hex from the node."""
    raw = await get_raw_hex(txid)
    return {"hex": raw}


@app.get("/tx/{txid}/rsz")
async def get_rsz(txid: str):
    """
    Extract ECDSA signature values (R, S, Z) and public key for each input.
    Parses the raw transaction hex directly — no external crypto libraries needed.
    For segwit inputs, Z requires UTXO amounts (BIP143) and will show 'requires_utxo_amount'.
    """
    raw = await get_raw_hex(txid)
    try:
        inputs = _parse_legacy_tx(raw)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Parse error: {e}")
    if not inputs:
        raise HTTPException(
            status_code=404,
            detail="No extractable signatures found (multisig/taproot inputs are not supported)"
        )
    return {"txid": txid, "inputs": inputs}


@app.post("/tx/broadcast")
async def broadcast_tx(body: dict):
    """Broadcast a raw transaction hex to the network."""
    hex_tx = body.get("hex", "")
    if not hex_tx:
        raise HTTPException(status_code=400, detail="Missing 'hex' field in body")
    txid = await rpc_call("sendrawtransaction", [hex_tx])
    return {"txid": txid}


# ── Sweep ────────────────────────────────────────────────────────────────────
SECP256K1_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
_HEX_KEY = re.compile(r"^(?:0x)?([0-9a-fA-F]{1,64})$")


def parse_private_key(raw: str) -> tuple[str, list[Key]]:
    """
    Detecta si la clave es WIF (mainnet, con checksum) o hex (1-64 dígitos,
    con o sin 0x). Devuelve (tipo, claves). Para hex se prueban las dos
    variantes de pubkey (comprimida y sin comprimir) porque la clave sola no
    dice cuál se usó. Lanza ValueError si no es ninguna de las dos.
    """
    s = raw.strip()
    if 51 <= len(s) <= 52:
        try:
            priv, _compressed, version = wif_to_bytes(s)
        except ValueError:
            priv, version = None, None
        if priv is not None:
            if version != "main":
                raise ValueError("WIF de testnet: esta API sólo barre mainnet")
            if len(priv) != 32 or not 0 < int.from_bytes(priv, "big") < SECP256K1_N:
                raise ValueError("WIF inválida")
            return "wif", [Key(s)]
    m = _HEX_KEY.match(s)
    if m:
        n = int(m.group(1), 16)
        if not 0 < n < SECP256K1_N:
            raise ValueError("Clave hex fuera de rango (debe estar entre 1 y n-1 de secp256k1)")
        b = n.to_bytes(32, "big")
        return "hex", [Key(bytes_to_wif(b, compressed=True)), Key(bytes_to_wif(b, compressed=False))]
    raise ValueError("Clave inválida: no es WIF ni hex")


async def _local_unspents(address: str, utype: str, tip: int) -> list[Unspent]:
    """UTXOs de la dirección desde el Mempool local (incluye los no confirmados)."""
    script = address_to_scriptpubkey(address).hex()
    out = []
    for u in await mempool_get(f"/address/{address}/utxo"):
        st = u.get("status") or {}
        conf = tip - st["block_height"] + 1 if st.get("confirmed") and st.get("block_height") else 0
        out.append(Unspent(u["value"], conf, script, u["txid"], u["vout"], type=utype))
    return out


def sweep_address() -> str:
    """Dirección de destino: SWEEP_ADDRESS o el archivo del volumen de datos (fuera del repo)."""
    a = (os.getenv("SWEEP_ADDRESS") or "").strip()
    if a:
        return a
    try:
        return SWEEP_ADDRESS_FILE.read_text().strip()
    except OSError:
        return ""


async def sweep_key(raw_key: str) -> dict:
    """Barre todos los fondos de la clave (WIF o hex) hacia la dirección de sweep."""
    dest = sweep_address()
    if not dest:
        raise HTTPException(status_code=503, detail=(
            "Falta configurar la dirección de destino: definí SWEEP_ADDRESS o escribila "
            f"en {SWEEP_ADDRESS_FILE}"))
    try:
        kind, keys = parse_private_key(raw_key)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    tip = int(await mempool_get("/blocks/tip/height"))
    sent, checked, skipped = [], [], []
    for k in keys:
        compressed = k.is_compressed()
        candidates = [(k.address, "p2pkh" if compressed else "p2pkh-uncompressed")]
        if compressed:
            candidates.append((k.segwit_address, "np2wkh"))  # P2SH-P2WPKH (3…)
        unspents, sources = [], []
        for addr, utype in candidates:
            checked.append(addr)
            us = await _local_unspents(addr, utype, tip)
            if us:
                unspents += us
                sources.append(addr)
        if compressed:
            # bit no firma P2WPKH nativo (bc1q): sólo avisamos si tiene fondos.
            bech = _bech32_encode("bc", 0, list(_hash160(k.public_key)))
            checked.append(bech)
            bal = sum(u["value"] for u in await mempool_get(f"/address/{bech}/utxo"))
            if bal:
                skipped.append({"address": bech, "sats": bal, "reason": "P2WPKH (bc1q) no soportado por bit"})
        if not unspents:  # ojo: con lista vacía, bit saldría a buscar UTXOs a APIs externas
            continue
        try:
            tx = k.create_transaction([], fee=HIGH_FEE, leftover=dest,
                                      unspents=unspents, replace_by_fee=False)
        except Exception as e:  # p. ej. fondos insuficientes para pagar la comisión
            raise HTTPException(status_code=422, detail=f"No se pudo armar la transacción desde {', '.join(sources)}: {e}")
        txid = await rpc_call("sendrawtransaction", [tx])
        sent.append({"txid": txid, "from": sources, "inputs": len(unspents),
                     "amount_sats": sum(u.amount for u in unspents)})

    if not sent:
        raise HTTPException(status_code=404, detail={
            "error": "Sin fondos para barrer", "type": kind, "checked": checked, "skipped": skipped})
    return {"type": kind, "to": dest, "fee_sat_vb": HIGH_FEE, "txs": sent,
            "checked": checked, "skipped": skipped}


@app.get("/sweep/{key}")
async def sweep(key: str):
    """
    Barre todos los fondos de una clave privada hacia la dirección de sweep
    (SWEEP_ADDRESS o el archivo sweep_address.txt del volumen de datos).
    Detecta sola si la clave es WIF o hex; si no es ninguna, responde 400.
    Busca UTXOs en el Mempool local (P2PKH comprimida y sin comprimir y
    P2SH-P2WPKH), firma sin RBF a HIGH_FEE sat/vB y transmite desde el nodo.
    """
    return await sweep_key(key)


# ── Public Key Recovery ───────────────────────────────────────────────────────

def _hash160(data: bytes) -> bytes:
    """RIPEMD160(SHA256(data))"""
    return hashlib.new("ripemd160", hashlib.sha256(data).digest()).digest()


def _base58check_encode(version: bytes, payload: bytes) -> str:
    """Base58Check encode: version + payload + checksum."""
    data = version + payload
    checksum = hashlib.sha256(hashlib.sha256(data).digest()).digest()[:4]
    raw = data + checksum
    # Base58 encoding
    alphabet = b"123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    n = int.from_bytes(raw, "big")
    chars = []
    while n > 0:
        n, r = divmod(n, 58)
        chars.append(alphabet[r])
    # leading zeros
    for byte in raw:
        if byte == 0:
            chars.append(alphabet[0])
        else:
            break
    return bytes(reversed(chars)).decode()


_BECH32_CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"


def _bech32_polymod(values):
    GEN = [0x3b6a57b2, 0x26508e6d, 0x1ea119fa, 0x3d4233dd, 0x2a1462b3]
    chk = 1
    for v in values:
        b = chk >> 25
        chk = ((chk & 0x1FFFFFF) << 5) ^ v
        for i in range(5):
            chk ^= GEN[i] if ((b >> i) & 1) else 0
    return chk


def _bech32_hrp_expand(hrp):
    return [ord(x) >> 5 for x in hrp] + [0] + [ord(x) & 31 for x in hrp]


def _bech32_encode(hrp, witver, witprog):
    """Encode a segwit address (bech32 for v0)."""
    data = [witver] + _convertbits(witprog, 8, 5)
    polymod = _bech32_polymod(_bech32_hrp_expand(hrp) + data + [0, 0, 0, 0, 0, 0]) ^ 1
    checksum = [(polymod >> 5 * (5 - i)) & 31 for i in range(6)]
    return hrp + "1" + "".join(_BECH32_CHARSET[d] for d in data + checksum)


def _convertbits(data, frombits, tobits):
    acc, bits, ret = 0, 0, []
    maxv = (1 << tobits) - 1
    for value in data:
        acc = (acc << frombits) | value
        bits += frombits
        while bits >= tobits:
            bits -= tobits
            ret.append((acc >> bits) & maxv)
    if bits:
        ret.append((acc << (tobits - bits)) & maxv)
    return ret


def _pubkey_to_addresses(pubkey_hex: str) -> list[str]:
    """Derive all standard address forms from a public key."""
    pubkey_bytes = bytes.fromhex(pubkey_hex)
    h160 = _hash160(pubkey_bytes)
    addresses = []
    # P2PKH (1...)
    addresses.append(_base58check_encode(b"\x00", h160))
    # P2SH-P2WPKH (3...)
    witness_script = b"\x00\x14" + h160
    addresses.append(_base58check_encode(b"\x05", _hash160(witness_script)))
    # P2WPKH bech32 (bc1q...)
    addresses.append(_bech32_encode("bc", 0, list(h160)))
    return addresses


@app.get("/address/{address}/getpubkey")
async def get_pubkey(address: str):
    """
    Recover the public key for a Bitcoin address by scanning its transaction history.
    Only works if the address has spent funds at least once (pubkey is revealed on-chain).
    """
    txs = await mempool_get(f"/address/{address}/txs")
    if not txs:
        raise HTTPException(status_code=404, detail="No transactions found for this address")

    for tx in txs:
        txid = tx["txid"]
        # Check if any input belongs to this address
        has_matching_input = False
        for vin in tx.get("vin", []):
            prevout = vin.get("prevout", {})
            if prevout and prevout.get("scriptpubkey_address") == address:
                has_matching_input = True
                break
        if not has_matching_input:
            continue

        # Parse the raw tx to extract pubkeys
        try:
            raw = await get_raw_hex(txid)
            parsed_inputs = _parse_legacy_tx(raw)
        except Exception:
            continue

        for pinp in parsed_inputs:
            pubkey_hex = pinp["pubkey"]
            derived = _pubkey_to_addresses(pubkey_hex)
            if address in derived:
                return {
                    "address": address,
                    "pubkey": pubkey_hex,
                    "found_in_txid": txid,
                    "derived_addresses": {
                        "p2pkh": derived[0],
                        "p2sh_p2wpkh": derived[1],
                        "p2wpkh": derived[2],
                    },
                }

    raise HTTPException(
        status_code=404,
        detail="Public key not found. The address may have never spent funds (only received)."
    )


# ── Worker Notifications & Telegram ──────────────────────────────────────────

async def share_telegram(msg: str):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHATID:
        return ""
    postdata = {
        "chat_id": TELEGRAM_CHATID,
        "text": msg
    }
    try:
        r = await http.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage", data=postdata)
        return r.text
    except Exception as e:
        print(f"Telegram error: {e}")
        return ""

@app.post("/btcpuzzleinfo")
async def handle_worker_notification(request: Request):
    headers = request.headers
    status = headers.get('status', '')
    hex_value = headers.get('hex', '')
    worker_address = headers.get('workeraddress', '')
    worker_name = headers.get('workername', '')
    private_key = headers.get('privatekey', '')

    if status == "workerStarted":
        await share_telegram(f"{worker_address}{worker_name} started job!")
    elif status == "workerExited":
        await share_telegram(f"{worker_address}{worker_name} goes offline!")
    elif status == "rangeScanned":
        await share_telegram(f"{hex_value} scanned by {worker_address}{worker_name}")
    elif status == "reachedOfKeySpace":
        await share_telegram(f"{worker_address}{worker_name} reached of keyspace!")
    elif status == "keyFound":
        await share_telegram(private_key)
        await share_telegram(f"Congratulations! {worker_address}{worker_name} found the key!")
        try:
            r = await sweep_key(private_key)
            await share_telegram("Sweep: " + ", ".join(t["txid"] for t in r["txs"]))
        except Exception as e:
            await share_telegram(f"Sweep failed: {e}")
        
        if WEBHOOKHA:
            try:
                await http.get(WEBHOOKHA)
            except Exception as e:
                print(f"Webhook error: {e}")

    return JSONResponse(content="Notification received successfully!", status_code=200)


# ── Health ───────────────────────────────────────────────────────────────────
@app.get("/health")
async def health():
    """Health check — verifies node and Mempool connectivity."""
    status = {"node": False, "mempool": False}
    try:
        await rpc_call("getblockcount")
        status["node"] = True
    except Exception:
        pass
    try:
        await mempool_get("/v1/fees/recommended")
        status["mempool"] = True
    except Exception:
        pass
    ok = all(status.values())
    return JSONResponse(content=status, status_code=200 if ok else 503)

