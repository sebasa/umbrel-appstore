/*
 * sweep-core.js — lógica pura de la transacción de vaciado (sweep).
 *
 * Todo corre en el navegador: las claves privadas NUNCA salen de esta página.
 * Al backend sólo se le envían direcciones (para buscar UTXOs) y la rawtx ya
 * firmada (para testmempoolaccept / sendrawtransaction).
 *
 * Depende de vendor/btc-signer.bundle.js (expone globalThis.BTC).
 */
(function (root) {
  'use strict';

  const { btc, secp256k1, hex, base58check } = root.BTC;

  // ── Redes ────────────────────────────────────────────────────────────────
  const NETWORKS = {
    main:    btc.NETWORK,
    test:    btc.TEST_NETWORK,
    testnet4: btc.TEST_NETWORK,
    signet:  btc.TEST_NETWORK,
    regtest: { ...btc.TEST_NETWORK, bech32: 'bcrt' },
  };
  function getNetwork(chain) {
    const n = NETWORKS[chain];
    if (!n) throw new Error('Red desconocida: ' + chain);
    return n;
  }

  // ── Constantes de política ───────────────────────────────────────────────
  const SEQ_RBF = 0xfffffffd;      // BIP125: señaliza reemplazo
  const SEQ_FINAL = 0xffffffff;    // sin RBF (y locktime deshabilitado)
  const SEQ_NO_RBF_LOCKTIME = 0xfffffffe; // sin RBF pero respetando nLockTime
  const DUST = { pkh: 546n, sh: 540n, wpkh: 294n, wsh: 330n, tr: 330n };
  const TYPE_LABEL = {
    pkh: 'P2PKH (legacy)',
    'sh-wpkh': 'P2SH-P2WPKH (nested segwit)',
    wpkh: 'P2WPKH (segwit)',
    tr: 'P2TR (taproot, BIP86)',
  };

  // ── Claves ───────────────────────────────────────────────────────────────
  function parseWIF(wif, net) {
    let raw;
    try { raw = base58check.decode(wif.trim()); }
    catch (e) { throw new Error('WIF inválida (checksum o base58): ' + short(wif)); }
    if (raw[0] !== net.wif)
      throw new Error('La WIF ' + short(wif) + ' no corresponde a esta red');
    const body = raw.subarray(1);
    let compressed;
    if (body.length === 33 && body[32] === 0x01) compressed = true;
    else if (body.length === 32) compressed = false;
    else throw new Error('Longitud de WIF inválida: ' + short(wif));
    const priv = body.slice(0, 32);
    if (!secp256k1.utils.isValidSecretKey(priv))
      throw new Error('Clave privada fuera de rango: ' + short(wif));
    return { priv, compressed };
  }

  function short(s) {
    s = String(s).trim();
    return s.length > 12 ? s.slice(0, 5) + '…' + s.slice(-4) : s;
  }

  /**
   * Deriva, para cada WIF, las direcciones estándar que puede gastar.
   * Una clave comprimida puede tener fondos en P2PKH, P2SH-P2WPKH, P2WPKH y
   * P2TR (keypath BIP86). Una sin comprimir (paper wallets viejos) sólo P2PKH.
   */
  function deriveKeys(wifs, chain) {
    const net = getNetwork(chain);
    const seen = new Set();
    const keys = [];
    for (const line of wifs) {
      const w = line.trim();
      if (!w || seen.has(w)) continue;
      seen.add(w);
      const { priv, compressed } = parseWIF(w, net);
      const pub = secp256k1.getPublicKey(priv, compressed);
      const k = { index: keys.length, wif: w, priv, pub, compressed, scripts: [] };
      if (compressed) {
        const xonly = btc.utils.pubSchnorr(priv);
        const wpkh = btc.p2wpkh(pub, net);
        const pays = [
          ['pkh', btc.p2pkh(pub, net)],
          ['sh-wpkh', btc.p2sh(wpkh, net)],
          ['wpkh', wpkh],
          ['tr', btc.p2tr(xonly, undefined, net)],
        ];
        for (const [type, p] of pays)
          k.scripts.push({ type, address: p.address, script: hex.encode(p.script), redeemScript: p.redeemScript, xonly });
      } else {
        const p = pkhUncompressed(pub, net);
        k.scripts.push({ type: 'pkh', address: p.address, script: hex.encode(p.script) });
      }
      keys.push(k);
    }
    return keys;
  }

  // Para paper wallets viejos (clave sin comprimir) armamos el P2PKH a mano: OP_DUP OP_HASH160 <hash160(pub65)> OP_EQUALVERIFY OP_CHECKSIG
  function pkhUncompressed(pub, net) {
    const h = root.BTC.ripemd160(root.BTC.sha256(pub));
    const script = btc.OutScript.encode({ type: 'pkh', hash: h });
    const address = btc.Address(net).encode({ type: 'pkh', hash: h });
    return { script, address };
  }

  // ── UTXOs ────────────────────────────────────────────────────────────────
  /** Asocia cada UTXO (por scriptPubKey) a la clave/tipo que lo puede gastar. */
  function matchUtxos(utxos, keys) {
    const byScript = new Map();
    for (const k of keys) for (const s of k.scripts) byScript.set(s.script.toLowerCase(), { key: k, spk: s });
    return utxos.map((u) => {
      const m = byScript.get(String(u.script).toLowerCase());
      return { ...u, amount: BigInt(u.amount), match: m || null };
    });
  }

  /**
   * Parsea UTXOs ingresados a mano: una línea por UTXO con el formato
   *   txid:vout:sats:direccion
   */
  function parseManualUtxos(text, chain) {
    const net = getNetwork(chain);
    const out = [];
    text.split(/\r?\n/).forEach((line, i) => {
      line = line.trim();
      if (!line || line.startsWith('#')) return;
      const parts = line.split(/[:\s,;]+/);
      if (parts.length < 4) throw new Error(`Línea ${i + 1}: formato txid:vout:sats:direccion`);
      const [txid, vout, sats, address] = parts;
      if (!/^[0-9a-fA-F]{64}$/.test(txid)) throw new Error(`Línea ${i + 1}: txid inválido`);
      if (!/^\d+$/.test(vout)) throw new Error(`Línea ${i + 1}: vout inválido`);
      if (!/^\d+$/.test(sats) || BigInt(sats) <= 0n) throw new Error(`Línea ${i + 1}: monto en sats inválido`);
      let script;
      try { script = hex.encode(btc.OutScript.encode(btc.Address(net).decode(address))); }
      catch (e) { throw new Error(`Línea ${i + 1}: dirección inválida para esta red`); }
      out.push({ txid: txid.toLowerCase(), vout: Number(vout), amount: BigInt(sats), script, address, height: null });
    });
    return out;
  }

  // ── Salidas ──────────────────────────────────────────────────────────────
  function decodeAddress(address, net) {
    const a = address.trim();
    let dec;
    try { dec = btc.Address(net).decode(a); }
    catch (e) { throw new Error('Dirección de salida inválida para esta red: ' + a); }
    return { address: a, type: dec.type, script: btc.OutScript.encode(dec) };
  }

  function dustLimit(type) { return DUST[type] ?? 546n; }

  // ── Construcción y firma ────────────────────────────────────────────────
  /**
   * @param {object} p
   * @param {Array}  p.utxos     UTXOs ya asociados (matchUtxos) y seleccionados
   * @param {Array}  p.outputs   [{address, amount: bigint|null}] — exactamente uno con amount=null (recibe el resto)
   * @param {number} p.feeRate   sat/vB
   * @param {boolean} p.rbf
   * @param {number} p.locktime  nLockTime (0 = sin locktime)
   * @param {string} p.chain     main | test | testnet4 | signet | regtest
   */
  function buildSweep(p) {
    const net = getNetwork(p.chain);
    const feeRate = Number(p.feeRate);
    if (!(feeRate >= 0.1) || !isFinite(feeRate)) throw new Error('Fee rate inválido (mínimo 0.1 sat/vB)');
    const locktime = Number(p.locktime || 0);
    if (!Number.isInteger(locktime) || locktime < 0 || locktime > 0xffffffff) throw new Error('nLockTime inválido');

    const utxos = p.utxos;
    if (!utxos.length) throw new Error('No hay UTXOs seleccionados para vaciar');
    for (const u of utxos)
      if (!u.match) throw new Error(`El UTXO ${u.txid}:${u.vout} no corresponde a ninguna de las claves cargadas`);

    const outs = p.outputs.map((o) => ({ ...decodeAddress(o.address, net), amount: o.amount }));
    if (!outs.length) throw new Error('Agregá al menos una dirección de salida');
    const maxIdx = outs.map((o, i) => (o.amount == null ? i : -1)).filter((i) => i >= 0);
    if (maxIdx.length !== 1)
      throw new Error('Marcá exactamente una salida como "MAX" (recibe todo lo que sobra después de la comisión)');
    for (const o of outs) {
      if (o.amount == null) continue;
      if (typeof o.amount !== 'bigint' || o.amount <= 0n) throw new Error('Monto inválido en ' + o.address);
      if (o.amount < dustLimit(o.type)) throw new Error(`El monto a ${o.address} está por debajo del límite de dust (${dustLimit(o.type)} sats)`);
    }

    const total = utxos.reduce((s, u) => s + u.amount, 0n);
    const fixed = outs.reduce((s, o) => s + (o.amount ?? 0n), 0n);
    const sequence = p.rbf ? SEQ_RBF : (locktime > 0 ? SEQ_NO_RBF_LOCKTIME : SEQ_FINAL);

    const build = (fee) => {
      const change = total - fixed - fee;
      const m = outs[maxIdx[0]];
      if (change < dustLimit(m.type))
        throw new Error(`No alcanza: total ${total} sats − salidas fijas ${fixed} − comisión ${fee} = ${change} sats para la salida MAX (mínimo ${dustLimit(m.type)})`);
      const tx = new btc.Transaction({ allowLegacyWitnessUtxo: true, lowR: true, lockTime: locktime, version: 2 });
      for (const u of utxos) {
        const { key, spk } = u.match;
        const inp = {
          txid: u.txid,
          index: u.vout,
          sequence,
          witnessUtxo: { script: hex.decode(spk.script), amount: u.amount },
        };
        if (spk.type === 'sh-wpkh') inp.redeemScript = spk.redeemScript;
        if (spk.type === 'tr') inp.tapInternalKey = spk.xonly;
        tx.addInput(inp);
      }
      outs.forEach((o, i) => tx.addOutput({ script: o.script, amount: i === maxIdx[0] ? change : o.amount }));
      utxos.forEach((u, i) => {
        signInput(tx, i, u);
        // Los P2PKH sin comprimir ya quedan con finalScriptSig armado a mano.
        if (u.match.key.compressed) tx.finalizeIdx(i);
      });
      return { tx, change };
    };

    // Iteramos: firmamos, medimos el vsize real y recalculamos la comisión.
    // Con lowR las firmas ECDSA tienen tamaño fijo, así que converge en 1–2 pasadas.
    let fee = BigInt(Math.ceil(estimateVsize(utxos, outs) * feeRate));
    let res;
    for (let i = 0; i < 5; i++) {
      res = build(fee);
      const need = BigInt(Math.ceil(res.tx.vsize * feeRate));
      if (need <= fee) break;
      fee = need;
    }
    const tx = res.tx;
    if (tx.fee !== fee) throw new Error('Error interno: comisión inconsistente');

    return {
      hex: tx.hex,
      txid: tx.id,
      vsize: tx.vsize,
      weight: tx.weight,
      fee,
      feeRate: Number(fee) / tx.vsize,
      total,
      rbf: !!p.rbf,
      sequence,
      locktime,
      inputs: utxos.map((u) => ({ txid: u.txid, vout: u.vout, amount: u.amount, type: u.match.spk.type, address: u.match.spk.address })),
      outputs: outs.map((o, i) => ({ address: o.address, type: o.type, amount: i === maxIdx[0] ? res.change : o.amount, max: i === maxIdx[0] })),
    };
  }

  function signInput(tx, idx, u) {
    const { key, spk } = u.match;
    if (key.compressed) {
      tx.signIdx(key.priv, idx);
      return;
    }
    // P2PKH con clave sin comprimir: btc-signer sólo firma con claves
    // comprimidas, así que calculamos el sighash legacy y armamos el scriptSig.
    const SIGHASH_ALL = 1;
    const hash = tx.preimageLegacy(idx, hex.decode(spk.script), SIGHASH_ALL);
    const der = secp256k1.sign(hash, key.priv, { prehash: false, lowS: true, format: 'der' });
    const sig = new Uint8Array([...der, SIGHASH_ALL]);
    tx.updateInput(idx, { finalScriptSig: btc.Script.encode([sig, key.pub]) }, true);
  }

  // Estimación inicial (vbytes) — sólo para la primera pasada.
  function estimateVsize(utxos, outs) {
    const IN = { pkh: 148, 'sh-wpkh': 91, wpkh: 68, tr: 57.5 };
    const OUT = { pkh: 34, sh: 32, wpkh: 31, wsh: 43, tr: 43 };
    let v = 10.5;
    for (const u of utxos) v += u.match.key.compressed ? IN[u.match.spk.type] : 180;
    for (const o of outs) v += OUT[o.type] ?? 43;
    return v;
  }

  // ── Formato ──────────────────────────────────────────────────────────────
  function fmtBTC(sats) {
    const s = BigInt(sats);
    const neg = s < 0n; const a = neg ? -s : s;
    const str = (a / 100000000n) + '.' + String(a % 100000000n).padStart(8, '0');
    return (neg ? '-' : '') + str;
  }
  /** Parsea un monto en BTC ("0.001") o sats ("100000 sat") a BigInt sats. */
  function parseAmount(str, unit) {
    str = String(str).trim().replace(',', '.');
    if (!str) return null;
    if (unit === 'sat') {
      if (!/^\d+$/.test(str)) throw new Error('Monto en sats inválido: ' + str);
      return BigInt(str);
    }
    if (!/^\d+(\.\d{0,8})?$/.test(str)) throw new Error('Monto en BTC inválido (máx. 8 decimales): ' + str);
    const [i, d = ''] = str.split('.');
    return BigInt(i) * 100000000n + BigInt(d.padEnd(8, '0'));
  }

  root.SweepCore = {
    NETWORKS, TYPE_LABEL, SEQ_RBF, SEQ_FINAL,
    getNetwork, parseWIF, deriveKeys, matchUtxos, parseManualUtxos,
    buildSweep, dustLimit, fmtBTC, parseAmount, decodeAddress,
  };
})(typeof window !== 'undefined' ? window : globalThis);
