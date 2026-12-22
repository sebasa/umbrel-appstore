# Cripto Suite Bitcoin

Herramientas Bitcoin open-source corriendo sin modificar, cada una en su propio `<iframe sandbox>`.

## Herramientas incluidas

| Pestaña | Proyecto | Función |
|---|---|---|
| BIP39 / HD | iancoleman/bip39 | Mnemónico → semilla → direcciones |
| WarpWallet | keybase/warpwallet | Cartera determinista (frase + sal, scrypt+PBKDF2) |
| Wallet / TX | OutCast3k/coinbin | Direcciones, multisig, TX, broadcast |
| Firmar mensajes | ReinProject/bitcoin-signature-tool | Firmar / verificar mensajes |
| Direcciones / Paper | pointbiz/bitaddress.org | Paper wallet, bulk, vanity, split |
| Mnemónico avanzado | bitaps-com/mnemonic-offline-tool | Dados, split/restore, XPUB, BIP44/49/84 |
| BrowserPGP | browserPGP | Claves PGP, cifrar, descifrar, firmar, verificar |
| Sweep / Vaciado | propia (usa @scure/btc-signer) | Vaciar claves WIF → rawtx firmada → broadcast por el nodo o Tor |

## Sweep / Vaciado

Herramienta propia (`tools/sweep/`) para generar una transacción de vaciado:

1. **Claves:** WIF comprimidas o sin comprimir. Por cada clave comprimida se revisan P2PKH, P2SH-P2WPKH,
   P2WPKH y P2TR (keypath BIP86); las sin comprimir sólo P2PKH.
2. **UTXOs:** se buscan en **Electrs** (`blockchain.scripthash.listunspent`): es instantáneo e incluye
   salidas sin confirmar del mempool. Si Electrs no responde (por ejemplo, mientras indexa), se usa
   `scantxoutset` del nodo, en segundo plano, con progreso y cancelación; la herramienta indica cuál se usó.
   También se pueden cargar a mano (`txid:vout:sats:dirección`) para usarla sin nodo.
3. **Salidas:** varias direcciones; cada una con monto fijo (BTC o sats) y exactamente una marcada **MAX**,
   que recibe el resto después de la comisión. Se valida dust y red de cada dirección.
4. **Opciones:** fee rate en sat/vB; por defecto es **el doble de la estimación del nodo para el próximo
   bloque** (`estimatesmartfee 1`), con botones para las demás estimaciones. **RBF** on/off, apagado por
   defecto (`nSequence` 0xfffffffd con RBF; 0xfffffffe/0xffffffff sin RBF), y anti fee-sniping
   (`nLockTime` = altura actual).
5. **Rawtx:** se firma en el navegador; la comisión se recalcula con el vsize real. Copiar o descargar.
6. **Broadcast:** `testmempoolaccept` y luego `sendrawtransaction` en el nodo de Umbrel (con **private
   broadcast** si el nodo lo tiene activado), o envío por el proxy Tor de Umbrel a un explorador `.onion`:
   mempool.space (mainnet, testnet4, signet, testnet3) o Blockstream (mainnet, testnet3), o envío a
   **MARA Slipstream** (sólo mainnet, ver abajo).

Las claves privadas nunca salen del navegador: al backend (`api/server.py`) sólo le llegan direcciones y la
transacción firmada. El backend sólo expone un puñado de métodos RPC, exige `Content-Type: application/json`
+ `X-Sweep: 1` (bloquea pedidos cross-origin) y rechaza comisiones mayores a 10 000 sat/vB
(`MAX_FEE_RATE_BTC_KVB`).

Sobre Tor: con **Nodo Umbrel** la transacción se propaga por las redes que tenga habilitadas el nodo. La
herramienta avisa si el nodo tiene alcance por IPv4/IPv6; para salir sólo por Tor, activá private broadcast,
configurá el nodo de Umbrel con conexiones salientes sólo por Tor o usá la opción **Tor → .onion**.

### MARA Slipstream

[Slipstream](https://slipstream.mara.com/docs/) recibe la transacción directo en el mempool privado del pool
de MARA (`POST /api/transactions`). No tiene `.onion`: el backend la envía por HTTPS a través del proxy Tor
de Umbrel (o directo, si destildás **por Tor**; en ese caso MARA ve la IP pública del Umbrel). Como está
detrás de Cloudflare, a veces bloquea salidas de Tor: si pasa, el error lo dice y podés reintentar.

Slipstream exige un **fee rate mínimo**: el mayor entre 2× la tasa prioritaria del mempool y 2 sat/vB
(`submit_fee_rate` de `GET /api/block-info`). La herramienta lo consulta, agrega el botón
**mín. Slipstream** a los presets, avisa al construir si quedaste por debajo, y el backend lo vuelve a
verificar (con el vsize y la comisión que reporta `testmempoolaccept`) antes de enviar. MARA no garantiza
propagarla a la red pública: puede confirmarse recién cuando MARA mine un bloque.

### Private broadcast (Bitcoin Core ≥ 31, recomendado ≥ 32.1)

Con `privatebroadcast=1`, Bitcoin Core manda cada transacción de `sendrawtransaction` a unos pocos peers al
azar por conexiones Tor/I2P de corta duración, separadas de las conexiones habituales del nodo. Así la
transacción no queda asociada a tu nodo ni a sus peers de siempre. Es una mejora "best effort", no una
garantía de anonimato.

Para activarlo en Umbrel:

1. En la app **Bitcoin Node**, revisá que la versión de Bitcoin Core sea **32.1 o superior**. La 32.1 corrige
   una posible fuga de IP de esta función (y una retransmisión que podía saltear Tor en 31.x).
2. En los ajustes del nodo, abrí la configuración avanzada (bitcoin.conf / editor de configuración) y
   agregá la línea `privatebroadcast=1`.
3. Guardá y dejá que el nodo se reinicie.

La herramienta lo detecta sola llamando a `getprivatebroadcastinfo` (desde 32.1 devuelve `-32601` cuando la
opción está apagada): muestra la pastilla **private broadcast** en el estado del nodo y, después de
transmitir, si la transacción sigue en la cola del nodo y cuántos intentos le quedan. En Core 31.x esa RPC
puede responder aunque la opción esté apagada, así que el estado aparece como `?`.

Los hosts de los exploradores se pueden cambiar con las variables `ONION_MEMPOOL` y `ONION_BLOCKSTREAM`.

La app depende de **Bitcoin Node** y **Electrs** (`dependencies: [bitcoin, electrs]`): Umbrel le pasa las
credenciales RPC del nodo y la dirección de Electrs (`APP_ELECTRS_NODE_IP` / `APP_ELECTRS_NODE_PORT`).

## Uso local (Docker)

    docker build -t sebasa/criptosuite:dev .
    docker run --rm -p 8777:8080 sebasa/criptosuite:dev     # http://127.0.0.1:8777

Sin variables `BITCOIN_RPC_*` la suite funciona igual; el Sweep sólo queda sin nodo (UTXOs a mano,
copiar la rawtx).

## Uso local (sin Docker)

    STATIC_DIR=. python3 api/server.py      # http://127.0.0.1:8080

No abrir `index.html` directamente con `file://`: Chrome bloquea subrecursos de iframes file://.

## Umbrel: imagen propia

Desde la 1.3.1 la app es una imagen propia multi-arch (`ghcr.io/sebasa/criptosuite`, GHCR) con la suite y
el backend del Sweep adentro, servidos por `api/server.py` (sólo librería estándar de Python). La
compila y fija en `docker-compose.yml` el workflow de release en cada push que toque el código.

Antes se montaban los archivos desde `${APP_DATA_DIR}`, pero Umbrel sólo copia la carpeta de la app al
**instalar**, no al actualizar: las actualizaciones quedaban con archivos viejos.

## Estructura del proyecto

    index.html                              shell (sidebar + iframes)
    api/server.py                           servidor: estáticos + API del Sweep (stdlib, RPC + SOCKS5 Tor)
    Dockerfile                              imagen propia (python:alpine + suite)
    docker-compose.yml                      imagen publicada y fijada por el workflow
    tools/
      bip39/                                iancoleman/bip39
      warpwallet-1.0.8/                     keybase/warpwallet
      coinbin/                              OutCast3k/coinbin
      bitcoin-signature-tool/              ReinProject/bitcoin-signature-tool
      bitaddress.org-3.3.0/               pointbiz/bitaddress.org
      mnemonic-offline-tool-master/        bitaps-com/mnemonic-offline-tool
      browserpgp/                          browserPGP
      sweep/                               Sweep (index.html, sweep-core.js, sweep-ui.js, vendor/)

## Agregar otra herramienta

1. Copiar el proyecto en `tools/<nombre>/`
2. Agregar un `<button data-tool data-src>` y un `<iframe id="f-nombre">` en `index.html`
3. Extender el objeto `frames` en el script de `index.html`
4. Commit + push: el workflow compila la imagen, la fija y sube la versión
