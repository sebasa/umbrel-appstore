# btc-signer.bundle.js

Bundle IIFE (expone `globalThis.BTC`) servido localmente para que la herramienta
Sweep funcione sin CDN ni conexión a internet. Generado a partir de `entry.js`:

| Paquete | Versión |
|---|---|
| @scure/btc-signer | 2.4.1 |
| @noble/curves | 2.4.0 |
| @noble/hashes | 2.4.0 |
| @scure/base | 2.4.0 |
| micro-packed | 0.11.1 |

Para regenerarlo:

    mkdir /tmp/sweep-bundle && cd /tmp/sweep-bundle
    cp <repo>/sebasa-criptosuite/tools/sweep/vendor/entry.js .
    npm init -y
    npm install --save-exact @scure/btc-signer@2.4.1 @noble/hashes@2.4.0 @scure/base@2.4.0 esbuild@0.25.10
    npx esbuild entry.js --bundle --format=iife --minify --target=es2020 \
      --legal-comments=inline --outfile=btc-signer.bundle.js

SHA-256 del bundle incluido: `14e69f7ac6872bf7d509d09a74792cc380209d356c0e396f9afa7f790531fef5`
