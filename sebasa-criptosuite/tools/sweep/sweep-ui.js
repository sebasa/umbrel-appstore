/* sweep-ui.js — interfaz de la herramienta Sweep. Lógica en sweep-core.js. */
(function () {
  'use strict';
  const C = window.SweepCore;
  const API = '/api/';
  const $ = (id) => document.getElementById(id);

  const S = {
    status: null,     // /api/status
    fees: null,       // /api/fees
    ss: null,         // /api/slipstream ({available, min_fee_rate} o {error})
    keys: [],         // claves derivadas
    utxos: [],        // UTXOs asociados (con .selected)
    built: null,      // resultado de buildSweep
    tested: false,
  };

  // ── Utilidades ────────────────────────────────────────────────────────────
  function el(tag, attrs, ...kids) {
    const e = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (k === 'class') e.className = v;
      else if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
      else if (v !== false && v != null) e.setAttribute(k, v === true ? '' : v);
    }
    for (const k of kids.flat()) if (k != null) e.append(k instanceof Node ? k : String(k));
    return e;
  }
  function msg(target, kind, text) {
    const box = $(target);
    box.replaceChildren();
    if (text) box.append(el('div', { class: 'msg ' + kind }, text));
  }
  async function api(path, body) {
    const opt = body === undefined ? {} : {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Sweep': '1' },
      body: JSON.stringify(body),
    };
    let r;
    try { r = await fetch(API + path, opt); }
    catch (e) { throw new Error('No se pudo contactar al backend (' + e.message + ')'); }
    let data;
    try { data = await r.json(); } catch (e) { throw new Error('Backend no disponible (HTTP ' + r.status + ')'); }
    if (!r.ok) throw new Error(data.error || ('HTTP ' + r.status));
    return data;
  }
  const btc = (s) => C.fmtBTC(s) + ' BTC';
  const sats = (s) => BigInt(s).toLocaleString('es-AR') + ' sat';
  function invalidate() {
    S.built = null; S.tested = false;
    $('build-out').style.display = 'none';
    $('btn-test').disabled = true; $('btn-broadcast').disabled = true;
    msg('build-msg'); msg('bcast-msg');
  }
  const chain = () => $('chain').value;

  // ── 0. Nodo ───────────────────────────────────────────────────────────────
  async function loadStatus() {
    const box = $('node');
    try {
      const st = await api('status');
      S.status = st;
      $('chain').value = st.chain;
      $('chain').disabled = true;
      $('maxfee').textContent = Math.round(st.max_fee_rate_sat_vb);
      const nets = st.networks.filter((n) => n.reachable).map((n) => n.name);
      const peers = Object.entries(st.peers || {}).map(([k, v]) => `${k}:${v}`).join(' ');
      box.replaceChildren(...[
        el('span', { class: 'pill ok' }, '● conectado'),
        el('span', { class: 'pill' }, st.chain),
        el('span', { class: 'pill' }, 'bloque ' + st.blocks.toLocaleString('es-AR')),
        st.ibd ? el('span', { class: 'pill warn' }, 'sincronizando') : null,
        st.tor_only ? el('span', { class: 'pill ok' }, 'sólo Tor') :
          el('span', { class: 'pill warn' }, 'redes: ' + (nets.join(', ') || '—')),
        pbPill(st.private_broadcast),
        st.electrs && st.electrs.configured ? el('span', { class: 'pill ' + (st.electrs.ok ? 'ok' : 'warn'), title: st.electrs.error || 'Búsqueda de UTXOs por Electrs' },
          st.electrs.ok ? 'electrs' : 'electrs: sin respuesta') : null,
        peers ? el('span', { class: 'pill' }, 'peers ' + peers) : null,
        el('span', { class: 'faint mono', style: 'font-size:11px' }, st.version || ''),
      ].filter(Boolean));
      const pb = (st.private_broadcast || {}).state;
      if (st.ibd) msg('node-msg', 'warn', 'El nodo todavía está sincronizando: el escaneo de UTXOs puede dar resultados incompletos.');
      else if (pb === 'on' && !st.private_broadcast.recommended) msg('node-msg', 'warn', 'Private broadcast está activo, pero tu Bitcoin Core es anterior a 32.1, que corrige una posible fuga de IP en esta función. Actualizá el nodo a 32.1 o superior.');
      else if (pb === 'unknown') msg('node-msg', 'warn', 'Tu Bitcoin Core (31.x) no permite confirmar si private broadcast está activo, y la 32.1 corrige una posible fuga de IP en esa función. Conviene actualizar el nodo a 32.1 o superior.');
      else if (!st.tor_only && pb !== 'on') msg('node-msg', 'warn', 'Tu nodo tiene alcance por clearnet (' + nets.filter((n) => n === 'ipv4' || n === 'ipv6').join(', ') + '). Una transmisión por "Nodo Umbrel" podría salir también por IPv4/IPv6. Para evitarlo, activá private broadcast en el nodo, usá "Tor → .onion" o configurá el nodo sólo con Tor.');
      renderTorOptions(st);
      if (!st.tor_proxy) { $('ss-tor').checked = false; $('ss-tor').disabled = true; }
      loadSlipstream();
      $('btn-scan').disabled = !S.keys.length;
      loadFees();
    } catch (e) {
      box.replaceChildren(el('span', { class: 'pill err' }, '● sin nodo'), el('span', { class: 'muted' }, e.message));
      msg('node-msg', 'info', 'Podés usar la herramienta igual: elegí la red, cargá los UTXOs a mano y copiá la rawtx para transmitirla desde otro lado.');
      $('chain').disabled = false;
      setUtab('manual');
      ['btn-test', 'btn-broadcast'].forEach((b) => ($(b).title = 'Requiere el backend del nodo'));
    }
    updateMethodInfo();
    updateOptsInfo();
  }

  // Fee mínimo de MARA Slipstream (lo consulta el backend, por Tor si está tildado).
  async function loadSlipstream() {
    const tor = $('ss-tor').checked;
    S.ss = null;
    ssPreset();
    if (S.status && S.status.chain !== 'main') {
      S.ss = { available: false, reason: 'Slipstream sólo funciona en mainnet' };
    } else {
      try { S.ss = await api('slipstream?tor=' + (tor ? 1 : 0)); }
      catch (e) { S.ss = { available: false, error: e.message }; }
    }
    if (tor !== $('ss-tor').checked) return; // cambió mientras consultaba
    const ok = S.ss.available;
    $('ss-radio').disabled = !ok && !S.ss.error;  // con error de red se puede reintentar
    $('ss-label').className = ok ? '' : 'faint';
    $('ss-label').title = ok ? `Fee mínimo actual: ${S.ss.min_fee_rate} sat/vB` : (S.ss.reason || S.ss.error || '');
    ssPreset();
    updateMethodInfo();
  }
  // Botón "mín. Slipstream" en los presets de fee (loadFees los redibuja, por eso se re-agrega).
  function ssPreset() {
    const old = $('ss-preset');
    if (old) old.remove();
    const min = ssMin();
    if (min == null) return;
    $('presets').prepend(el('button', { class: 'ghost', id: 'ss-preset', title: 'Fee mínimo que exige MARA Slipstream',
      onclick: () => { $('feerate').value = min; invalidate(); } }, `mín. Slipstream · ${min}`));
  }
  const ssMin = () => (S.ss && S.ss.available ? S.ss.min_fee_rate : null);

  async function loadFees() {
    try {
      S.fees = await api('fees');
      const p = $('presets');
      p.replaceChildren();
      const label = { 1: 'próx. bloque', 3: '~30 min', 6: '~1 h', 24: '~4 h', 144: '~1 día' };
      // Por defecto: el doble de la estimación para el próximo bloque.
      const next = S.fees.estimates['1'] ?? S.fees.estimates['2'];
      const dbl = next ? Math.round(next * 2 * 100) / 100 : null;
      if (dbl) p.append(el('button', { class: 'ghost', onclick: () => { $('feerate').value = dbl; invalidate(); } }, `2× próx. bloque · ${dbl}`));
      for (const [t, rate] of Object.entries(S.fees.estimates)) {
        if (!label[t]) continue;
        p.append(el('button', { class: 'ghost', onclick: () => { $('feerate').value = rate; invalidate(); } },
          `${label[t]} · ${rate}`));
      }
      p.append(el('span', { class: 'faint', style: 'font-size:11.5px' }, `mín. mempool ${S.fees.mempoolminfee} sat/vB`));
      if (dbl) $('feerate').value = dbl;
      ssPreset();
    } catch (e) { /* sin estimaciones: queda el valor manual */ }
  }

  // ── 1. Claves ─────────────────────────────────────────────────────────────
  function derive() {
    msg('keys-msg'); invalidate();
    S.keys = []; S.utxos = []; renderUtxos();
    const lines = $('wifs').value.split(/\s+/).filter(Boolean);
    if (!lines.length) { msg('keys-msg', 'err', 'Pegá al menos una clave WIF.'); return; }
    try { S.keys = C.deriveKeys(lines, chain()); }
    catch (e) { msg('keys-msg', 'err', e.message); renderKeys(); return; }
    renderKeys();
    $('btn-scan').disabled = !S.status;
    msg('keys-msg', 'ok', `${S.keys.length} clave(s) válidas · ${S.keys.reduce((n, k) => n + k.scripts.length, 0)} direcciones a revisar.`);
  }
  function renderKeys() {
    const out = $('keys-out');
    out.replaceChildren();
    if (!S.keys.length) return;
    const t = el('table', {}, el('tr', {}, el('th', {}, '#'), el('th', {}, 'Tipo'), el('th', {}, 'Dirección')));
    for (const k of S.keys) for (const s of k.scripts)
      t.append(el('tr', {}, el('td', { class: 'faint' }, k.index + 1 + (k.compressed ? '' : ' (u)')),
        el('td', {}, C.TYPE_LABEL[s.type]), el('td', { class: 'addr' }, s.address)));
    out.append(el('div', { class: 'scroll' }, t));
  }
  function clearKeys() {
    $('wifs').value = ''; S.keys = []; S.utxos = [];
    renderKeys(); renderUtxos(); invalidate(); msg('keys-msg'); msg('utxo-msg');
    $('btn-scan').disabled = true;
  }

  // ── 2. UTXOs ──────────────────────────────────────────────────────────────
  function setUtab(name) {
    document.querySelectorAll('[data-utab]').forEach((b) => b.classList.toggle('active', b.dataset.utab === name));
    $('u-node').style.display = name === 'node' ? '' : 'none';
    $('u-manual').style.display = name === 'manual' ? '' : 'none';
  }
  let pollTimer = null;
  async function scan() {
    if (!S.keys.length) { msg('utxo-msg', 'err', 'Primero derivá las direcciones (paso 1).'); return; }
    const addrs = S.keys.flatMap((k) => k.scripts.map((s) => s.address));
    msg('utxo-msg', 'info', 'Escaneando el UTXO set…');
    $('btn-scan').disabled = true; $('btn-abort').style.display = '';
    $('scan-prog').style.display = ''; $('scan-prog').firstElementChild.style.width = '0';
    try {
      await api('scan', { addresses: addrs });
      poll();
    } catch (e) {
      scanDone(); msg('utxo-msg', 'err', e.message);
    }
  }
  async function poll() {
    clearTimeout(pollTimer);
    let st;
    try { st = await api('scan'); }
    catch (e) { scanDone(); msg('utxo-msg', 'err', e.message); return; }
    if (st.state === 'running') {
      const pct = st.progress || 0;
      $('scan-prog').firstElementChild.style.width = pct + '%';
      msg('utxo-msg', 'info', st.source === 'electrs' ? 'Consultando Electrs…'
        : (st.fallback ? `Electrs no respondió (${st.fallback}). ` : '') + `Escaneando el UTXO set… ${pct.toFixed ? pct.toFixed(1) : pct}%`);
      pollTimer = setTimeout(poll, 1500);
      return;
    }
    scanDone();
    if (st.state === 'error') { msg('utxo-msg', 'err', 'Error en el escaneo: ' + st.error); return; }
    if (st.state !== 'done') { msg('utxo-msg', 'warn', 'Escaneo cancelado.'); return; }
    setUtxos(st.utxos.map((u) => ({ ...u, address: null })), st.height);
    const tot = S.utxos.reduce((s, u) => s + u.amount, 0n);
    const via = `vía ${st.source || 'scantxoutset'}` + (st.fallback ? ` (Electrs falló: ${st.fallback})` : '');
    const unconf = S.utxos.filter((u) => u.unconfirmed).length;
    msg('utxo-msg', S.utxos.length && !st.fallback ? 'ok' : 'warn', (S.utxos.length
      ? `${S.utxos.length} UTXO(s) encontrados · ${btc(tot)} · altura ${st.height} · ${st.seconds}s · ${via}` +
        (unconf ? `\n${unconf} sin confirmar (en mempool): se pueden gastar, pero la transacción depende de que confirmen.` : '')
      : `No se encontraron fondos en estas direcciones (${via}).`));
  }
  function scanDone() {
    $('btn-scan').disabled = !S.keys.length; $('btn-abort').style.display = 'none';
    $('scan-prog').style.display = 'none';
  }
  async function abortScan() {
    try { await api('scan/abort', {}); } catch (e) { /* ignore */ }
  }
  function loadManual() {
    msg('utxo-msg');
    if (!S.keys.length) { msg('utxo-msg', 'err', 'Primero derivá las direcciones (paso 1).'); return; }
    try {
      const list = C.parseManualUtxos($('manual-utxos').value, chain());
      if (!list.length) throw new Error('No hay UTXOs en el texto');
      setUtxos(list, null);
      const bad = S.utxos.filter((u) => !u.match).length;
      msg('utxo-msg', bad ? 'warn' : 'ok', bad
        ? `${bad} UTXO(s) no corresponden a ninguna clave cargada y quedaron deseleccionados.`
        : `${S.utxos.length} UTXO(s) cargados.`);
    } catch (e) { msg('utxo-msg', 'err', e.message); }
  }
  function setUtxos(list, height) {
    const seen = new Set();
    S.utxos = C.matchUtxos(list.filter((u) => {
      const k = u.txid + ':' + u.vout; if (seen.has(k)) return false; seen.add(k); return true;
    }), S.keys).map((u) => ({ ...u, selected: !!u.match, tip: height }));
    renderUtxos(); invalidate();
  }
  function renderUtxos() {
    const out = $('utxo-out');
    out.replaceChildren();
    if (!S.utxos.length) return;
    const all = el('input', { type: 'checkbox', checked: S.utxos.every((u) => u.selected || !u.match) });
    all.addEventListener('change', () => { S.utxos.forEach((u) => (u.selected = all.checked && !!u.match)); renderUtxos(); invalidate(); });
    const t = el('table', {}, el('tr', {}, el('th', {}, all), el('th', {}, 'Outpoint'), el('th', {}, 'Tipo'),
      el('th', {}, 'Dirección'), el('th', { class: 'num' }, 'Conf.'), el('th', { class: 'num' }, 'Monto')));
    for (const u of S.utxos) {
      const cb = el('input', { type: 'checkbox', checked: u.selected, disabled: !u.match });
      cb.addEventListener('change', () => { u.selected = cb.checked; renderTotals(); invalidate(); });
      const conf = u.unconfirmed ? 0 : (u.height && u.tip ? u.tip - u.height + 1 : '—');
      t.append(el('tr', {},
        el('td', {}, cb),
        el('td', { class: 'mono', title: u.txid + ':' + u.vout }, u.txid.slice(0, 10) + '…:' + u.vout),
        el('td', {}, u.match ? C.TYPE_LABEL[u.match.spk.type].split(' ')[0] : el('span', { class: 'err' }, 'sin clave')),
        el('td', { class: 'addr' }, u.match ? u.match.spk.address : (u.address || '?')),
        el('td', { class: 'num' }, u.coinbase && conf !== '—' && conf < 100 ? el('span', { class: 'warn', title: 'coinbase inmadura (<100 conf.)' }, conf) : conf),
        el('td', { class: 'num' }, C.fmtBTC(u.amount))));
    }
    out.append(el('div', { class: 'scroll' }, t), el('div', { id: 'utxo-total', class: 'muted', style: 'margin-top:8px; text-align:right' }));
    renderTotals();
  }
  function renderTotals() {
    const box = $('utxo-total'); if (!box) return;
    const sel = S.utxos.filter((u) => u.selected);
    const tot = sel.reduce((s, u) => s + u.amount, 0n);
    box.textContent = `Seleccionados: ${sel.length} · ${btc(tot)} (${sats(tot)})`;
  }

  // ── 3. Salidas ────────────────────────────────────────────────────────────
  let outSeq = 0;
  function addOut(isMax) {
    const id = 'o' + outSeq++;
    const row = el('div', { class: 'out-row', 'data-out': id },
      el('input', { type: 'text', class: 'addr-in', placeholder: 'Dirección de destino', spellcheck: 'false', autocomplete: 'off' }),
      el('input', { type: 'text', class: 'amt', placeholder: 'Monto', inputmode: 'decimal' }),
      (() => { const s = el('select', { class: 'unit' }, el('option', { value: 'btc' }, 'BTC'), el('option', { value: 'sat' }, 'sat')); return s; })(),
      el('label', { class: 'max', title: 'Recibe el resto (total − salidas fijas − comisión)' },
        el('input', { type: 'radio', name: 'maxout', value: id, checked: !!isMax }), 'MAX'),
      el('button', { class: 'xs ghost', title: 'Quitar', onclick: () => { row.remove(); syncMax(); invalidate(); } }, '✕'));
    row.querySelectorAll('input,select').forEach((i) => i.addEventListener('input', () => { syncMax(); invalidate(); }));
    $('outs').append(row);
    syncMax();
  }
  function syncMax() {
    const rows = [...document.querySelectorAll('[data-out]')];
    if (rows.length && !rows.some((r) => r.querySelector('[name=maxout]').checked))
      rows[rows.length - 1].querySelector('[name=maxout]').checked = true;
    for (const r of rows) {
      const isMax = r.querySelector('[name=maxout]').checked;
      const amt = r.querySelector('.amt');
      amt.disabled = isMax; amt.placeholder = isMax ? 'resto (MAX)' : 'Monto';
      if (isMax) amt.value = '';
    }
  }
  function readOutputs() {
    return [...document.querySelectorAll('[data-out]')].map((r, i) => {
      const address = r.querySelector('.addr-in').value.trim();
      if (!address) throw new Error(`La salida ${i + 1} no tiene dirección`);
      const isMax = r.querySelector('[name=maxout]').checked;
      if (isMax) return { address, amount: null };
      const amount = C.parseAmount(r.querySelector('.amt').value, r.querySelector('.unit').value);
      if (amount == null) throw new Error(`La salida ${i + 1} no tiene monto (o marcala como MAX)`);
      return { address, amount };
    });
  }

  // ── 4. Opciones ───────────────────────────────────────────────────────────
  function locktime() {
    return $('antisnipe').checked && S.status ? S.status.blocks : 0;
  }
  function updateOptsInfo() {
    const rbf = $('rbf').checked, lt = locktime();
    const seq = rbf ? 'fffffffd' : (lt ? 'fffffffe' : 'ffffffff');
    $('opts-info').textContent = `nSequence = 0x${seq} · nLockTime = ${lt}` +
      ($('antisnipe').checked && !S.status ? ' (sin nodo no se conoce la altura: se usa 0)' : '');
  }

  // ── 5. Construir ──────────────────────────────────────────────────────────
  function build() {
    invalidate();
    try {
      if (!S.keys.length) throw new Error('Cargá las claves (paso 1).');
      const utxos = S.utxos.filter((u) => u.selected);
      if (!utxos.length) throw new Error('No hay UTXOs seleccionados (paso 2).');
      const r = C.buildSweep({
        utxos, outputs: readOutputs(), feeRate: Number($('feerate').value),
        rbf: $('rbf').checked, locktime: locktime(), chain: chain(),
      });
      S.built = r;
      renderBuilt(r);
      const warns = [];
      if (r.fee * 20n > r.total) warns.push(`La comisión es ${(Number(r.fee * 10000n / r.total) / 100).toFixed(2)}% del total vaciado.`);
      if (S.fees && r.feeRate < S.fees.mempoolminfee) warns.push(`El fee rate está por debajo del mínimo del mempool del nodo (${S.fees.mempoolminfee} sat/vB): no se va a aceptar.`);
      if (method() === 'slipstream' && ssMin() != null && r.feeRate < ssMin()) warns.push(`El fee rate está por debajo del mínimo de MARA Slipstream (${ssMin()} sat/vB): Slipstream la va a rechazar. Subilo o elegí otro método.`);
      if (utxos.some((u) => u.coinbase && u.height && u.tip && u.tip - u.height + 1 < 100)) warns.push('Incluye una salida coinbase con menos de 100 confirmaciones: no se puede gastar todavía.');
      msg('build-msg', warns.length ? 'warn' : 'ok', warns.length ? warns.join('\n') : 'Transacción firmada. Revisá los montos antes de transmitir.');
      $('btn-test').disabled = !S.status; $('btn-broadcast').disabled = !S.status;
    } catch (e) { msg('build-msg', 'err', e.message); }
    updateMethodInfo();
  }
  function renderBuilt(r) {
    $('build-out').style.display = '';
    const cell = (k, v) => el('div', {}, el('small', {}, k), el('b', {}, v));
    $('summary').replaceChildren(
      cell('Total entradas', btc(r.total)),
      cell('Comisión', sats(r.fee)),
      cell('Fee rate', r.feeRate.toFixed(2) + ' sat/vB'),
      cell('Tamaño', r.vsize + ' vB'),
      cell('RBF', r.rbf ? 'sí' : 'no'),
      cell('nLockTime', String(r.locktime)));
    const ti = el('table', {}, el('tr', {}, el('th', {}, 'Entrada'), el('th', {}, 'Tipo'), el('th', { class: 'num' }, 'Monto')));
    r.inputs.forEach((i) => ti.append(el('tr', {}, el('td', { class: 'mono' }, i.txid.slice(0, 16) + '…:' + i.vout),
      el('td', {}, C.TYPE_LABEL[i.type].split(' ')[0]), el('td', { class: 'num' }, C.fmtBTC(i.amount)))));
    const to = el('table', {}, el('tr', {}, el('th', {}, 'Salida'), el('th', {}, ''), el('th', { class: 'num' }, 'Monto')));
    r.outputs.forEach((o) => to.append(el('tr', {}, el('td', { class: 'addr' }, o.address),
      el('td', {}, o.max ? el('span', { class: 'pill ok' }, 'MAX') : ''), el('td', { class: 'num' }, C.fmtBTC(o.amount)))));
    to.append(el('tr', {}, el('td', { class: 'muted' }, 'Comisión'), el('td', {}), el('td', { class: 'num muted' }, C.fmtBTC(r.fee))));
    $('tx-tables').replaceChildren(el('div', { class: 'scroll', style: 'max-height:180px' }, ti),
      el('div', { style: 'height:10px' }), el('div', { class: 'scroll' }, to));
    $('rawtx').value = r.hex;
    $('txid-line').textContent = 'txid ' + r.txid;
  }
  async function copy() {
    const ta = $('rawtx');
    try { await navigator.clipboard.writeText(ta.value); }
    catch (e) { ta.select(); document.execCommand('copy'); }
    $('btn-copy').textContent = 'Copiado ✓';
    setTimeout(() => ($('btn-copy').textContent = 'Copiar'), 1500);
  }
  function download() {
    const a = el('a', { href: URL.createObjectURL(new Blob([S.built.hex + '\n'], { type: 'text/plain' })), download: `sweep-${S.built.txid.slice(0, 12)}.txt` });
    document.body.append(a); a.click(); a.remove();
  }

  // ── 6. Broadcast ──────────────────────────────────────────────────────────
  const method = () => document.querySelector('[name=bmethod]:checked').value;
  const explorer = (m) => ((S.status && S.status.explorers) || []).find((x) => 'tor:' + x.id === m);
  function pbPill(pb) {
    if (!pb || pb.state === 'unsupported') return null;
    if (pb.state === 'on') return el('span', { class: 'pill ok', title: 'privatebroadcast=1 en el nodo' }, 'private broadcast');
    if (pb.state === 'off') return el('span', { class: 'pill', title: 'Se activa con privatebroadcast=1 en la configuración del nodo' }, 'private broadcast: off');
    return el('span', { class: 'pill', title: 'Bitcoin Core 31.x no permite confirmar si está activo' }, 'private broadcast: ?');
  }
  function renderTorOptions(st) {
    const box = $('tor-opts');
    const list = st.explorers || [];
    if (!list.length) {
      box.replaceChildren(el('label', { class: 'faint', title: !st.tor_proxy ? 'No hay proxy Tor configurado' : 'Ningún explorador .onion soporta esta red' },
        el('input', { type: 'radio', disabled: true }), ' Tor → explorador .onion'));
      return;
    }
    box.replaceChildren(...list.map((x) => {
      const r = el('input', { type: 'radio', name: 'bmethod', value: 'tor:' + x.id });
      r.addEventListener('change', updateMethodInfo);
      return el('label', { title: x.host }, r, ` Tor → ${x.name} `, el('span', { class: 'mono' }, '.onion'));
    }));
  }
  function updateMethodInfo() {
    const st = S.status, m = method(), pb = st && st.private_broadcast ? st.private_broadcast.state : null;
    $('pb-tag').replaceChildren(pb === 'on' ? el('span', { class: 'pill ok' }, 'privado') : '');
    const x = explorer(m);
    if (m === 'slipstream') {
      const ss = S.ss || {};
      const via = $('ss-tor').checked ? 'por el proxy Tor de Umbrel' : 'directo (MARA ve la IP pública del Umbrel)';
      $('method-info').textContent = ss.available
        ? `Valida en tu nodo y la envía por HTTPS ${via} al mempool privado de MARA. Fee mínimo actual: ${ss.min_fee_rate} sat/vB` +
          (S.built && S.built.feeRate < ss.min_fee_rate ? ` — tu transacción tiene ${S.built.feeRate.toFixed(2)}: reconstruila con más comisión.` : '.') +
          ' Puede confirmarse recién cuando MARA mine un bloque.'
        : ss.error ? `No se pudo consultar Slipstream ${via}: ${ss.error}` : (ss.reason || 'Consultando Slipstream…');
    } else if (x) {
      $('method-info').textContent = `Valida en tu nodo y envía por el proxy Tor de Umbrel a ${x.name} (${x.host.slice(0, 16)}….onion).`;
    } else if (pb === 'on') {
      $('method-info').textContent = 'Private broadcast activo: el nodo la envía a unos pocos peers al azar por conexiones Tor/I2P efímeras, separadas de sus conexiones habituales.';
    } else {
      $('method-info').textContent = (st && st.tor_only ? 'Tu nodo sólo usa Tor: la transacción se propaga a sus peers por Tor.'
        : 'Se propaga a los peers del nodo por las redes que tenga habilitadas.') +
        (pb === 'off' ? ' Para más privacidad, activá private broadcast en el nodo (ver notas de seguridad).' : '');
    }
  }
  async function test() {
    if (!S.built) return;
    msg('bcast-msg', 'info', 'Validando contra el mempool del nodo…');
    try {
      const r = await api('test', { hex: S.built.hex });
      if (r.allowed) {
        S.tested = true;
        msg('bcast-msg', 'ok', `✓ El nodo la aceptaría. txid ${r.txid} · ${r.vsize} vB · comisión ${C.fmtBTC(BigInt(Math.round(r.fees.base * 1e8)))} BTC`);
      } else msg('bcast-msg', 'err', 'El nodo la rechaza: ' + r['reject-reason'] + (r['reject-details'] ? '\n' + r['reject-details'] : ''));
    } catch (e) { msg('bcast-msg', 'err', e.message); }
  }
  async function broadcast() {
    const r = S.built;
    if (!r) return;
    const lines = r.outputs.map((o) => `  ${C.fmtBTC(o.amount)} BTC → ${o.address}${o.max ? ' (MAX)' : ''}`).join('\n');
    const m = method(), x = explorer(m), ssTor = $('ss-tor').checked;
    if (m === 'slipstream') {
      if (ssMin() == null) await loadSlipstream();
      if (ssMin() != null && r.feeRate < ssMin()) {
        msg('bcast-msg', 'err', `El fee rate (${r.feeRate.toFixed(2)} sat/vB) está por debajo del mínimo de Slipstream (${ssMin()} sat/vB). Subilo en el paso 4 y volvé a construir.`);
        return;
      }
    }
    const how = m === 'slipstream' ? `a MARA Slipstream ${ssTor ? 'por Tor' : 'directo (con la IP del Umbrel)'}`
      : x ? `por Tor a ${x.name} (.onion)` : 'desde tu nodo Umbrel' +
      (S.status && S.status.private_broadcast && S.status.private_broadcast.state === 'on' ? ' con private broadcast' : '');
    if (!confirm(`¿Transmitir ${how}?\n\nRed: ${chain()}\n${lines}\n  Comisión: ${C.fmtBTC(r.fee)} BTC (${r.feeRate.toFixed(2)} sat/vB)\n  RBF: ${r.rbf ? 'sí' : 'no'}\n\nEsta acción no se puede deshacer.`)) return;
    $('btn-broadcast').disabled = true;
    msg('bcast-msg', 'info', x || (m === 'slipstream' && ssTor) ? 'Transmitiendo por Tor (puede tardar hasta un minuto)…' : 'Transmitiendo…');
    try {
      const res = await api('broadcast', { hex: r.hex, method: m, tor: ssTor });
      if (res.via === 'slipstream') {
        msg('bcast-msg', 'ok', `✓ Aceptada por MARA Slipstream${res.tor ? ' (enviada por Tor)' : ''} · ${res.fee_rate} sat/vB (mín. ${res.min_fee_rate}).
txid ${res.txid}`);
      } else if (res.via === 'tor') {
        msg('bcast-msg', 'ok', `✓ Transmitida por Tor vía ${res.explorer}.\ntxid ${res.txid}`);
      } else if (res.private_broadcast === 'on') {
        msg('bcast-msg', 'ok', `✓ Entregada al nodo con private broadcast.\ntxid ${res.txid}`);
        setTimeout(() => pbCheck(res.txid), 4000);
      } else {
        msg('bcast-msg', 'ok', `✓ Transmitida desde el nodo.\ntxid ${res.txid}`);
      }
    } catch (e) {
      msg('bcast-msg', 'err', e.message);
      $('btn-broadcast').disabled = false;
    }
  }

  async function pbCheck(txid) {
    let st;
    try { st = await api('privatebroadcast?txid=' + txid); } catch (e) { return; }
    if (!st.enabled) return;
    const box = $('bcast-msg').firstElementChild;
    if (!box) return;
    const e = st.entry;
    box.append('\n' + (e
      ? `En la cola de private broadcast${e.attempts_remaining != null ? ` · intentos restantes: ${e.attempts_remaining}` : ''}.`
      : 'Ya no figura en la cola de private broadcast del nodo.'));
  }

  // ── Eventos ───────────────────────────────────────────────────────────────
  $('btn-derive').addEventListener('click', derive);
  $('btn-clear-keys').addEventListener('click', clearKeys);
  $('btn-scan').addEventListener('click', scan);
  $('btn-abort').addEventListener('click', abortScan);
  $('btn-manual').addEventListener('click', loadManual);
  document.querySelectorAll('[data-utab]').forEach((b) => b.addEventListener('click', () => setUtab(b.dataset.utab)));
  $('btn-add-out').addEventListener('click', () => addOut(false));
  $('feerate').addEventListener('input', invalidate);
  $('rbf').addEventListener('change', () => { updateOptsInfo(); invalidate(); });
  $('antisnipe').addEventListener('change', () => { updateOptsInfo(); invalidate(); });
  $('chain').addEventListener('change', () => { if (S.keys.length) derive(); });
  $('btn-build').addEventListener('click', build);
  $('btn-copy').addEventListener('click', copy);
  $('btn-download').addEventListener('click', download);
  $('btn-test').addEventListener('click', test);
  $('btn-broadcast').addEventListener('click', broadcast);
  document.querySelectorAll('[name=bmethod]').forEach((r) => r.addEventListener('change', () => {
    updateMethodInfo();
    if (method() === 'slipstream' && S.ss && S.ss.error) loadSlipstream();
    if (S.built) build();  // re-evaluar avisos de fee mínimo
  }));
  $('ss-tor').addEventListener('change', loadSlipstream);

  addOut(true);
  loadStatus();
})();
