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
2. **UTXOs:** se buscan en el nodo con `scantxoutset` (en segundo plano, con progreso y cancelación) o se
   cargan a mano (`txid:vout:sats:dirección`) para usarla sin nodo.
3. **Salidas:** varias direcciones; cada una con monto fijo (BTC o sats) y exactamente una marcada **MAX**,
   que recibe el resto después de la comisión. Se valida dust y red de cada dirección.
4. **Opciones:** fee rate en sat/vB (con estimaciones del nodo), **RBF** on/off (`nSequence` 0xfffffffd /
   0xffffffff) y anti fee-sniping (`nLockTime` = altura actual).
5. **Rawtx:** se firma en el navegador; la comisión se recalcula con el vsize real. Copiar o descargar.
6. **Broadcast:** `testmempoolaccept` y luego `sendrawtransaction` en el nodo de Umbrel, o envío por el proxy
   Tor de Umbrel al explorador `.onion` de mempool.space (mainnet, testnet4, signet).

Las claves privadas nunca salen del navegador: al backend (`api/server.py`) sólo le llegan direcciones y la
transacción firmada. El backend sólo expone un puñado de métodos RPC, exige `Content-Type: application/json`
+ `X-Sweep: 1` (bloquea pedidos cross-origin) y rechaza comisiones mayores a 10 000 sat/vB
(`MAX_FEE_RATE_BTC_KVB`).

Sobre Tor: con **Nodo Umbrel** la transacción se propaga por las redes que tenga habilitadas el nodo. La
herramienta avisa si el nodo tiene alcance por IPv4/IPv6; para salir sólo por Tor, configurá el nodo de Umbrel
con conexiones salientes sólo por Tor o usá la opción **Tor → .onion**.

La app ahora depende de **Bitcoin Node** (`dependencies: [bitcoin]`) para recibir las credenciales RPC.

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
