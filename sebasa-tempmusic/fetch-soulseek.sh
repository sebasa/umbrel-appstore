#!/bin/sh
# Descarga el binario estático (musl) de soulseek-rs (última release) para la arquitectura actual.
set -eu
arch="${1:-}"
if [ -z "$arch" ]; then
  case "$(uname -m)" in
    x86_64|amd64) arch=amd64 ;;
    aarch64|arm64) arch=arm64 ;;
    *) echo "arquitectura no soportada: $(uname -m)"; exit 1 ;;
  esac
fi
case "$arch" in
  amd64) target=x86_64-unknown-linux-musl ;;
  arm64) target=aarch64-unknown-linux-musl ;;
  *) echo "arquitectura no soportada: $arch"; exit 1 ;;
esac

api=https://api.github.com/repos/michel/soulseek-rs/releases/latest
urls=$(curl -fsSL "$api" | grep -o '"browser_download_url": *"[^"]*"' | cut -d'"' -f4)
tgz=$(echo "$urls" | grep "$target" | grep '\.tar\.gz$' | head -n1)
[ -n "$tgz" ] || { echo "No encontré el tarball $target en la release"; exit 1; }
echo "Descargando $tgz"

mkdir -p /tmp/slsk && cd /tmp/slsk
curl -fsSL -o slsk.tar.gz "$tgz"
# Verificación de checksum si la release publica el .sha256 correspondiente.
sha=$(echo "$urls" | grep "$target" | grep '\.sha256$' | head -n1 || true)
if [ -n "$sha" ]; then
  curl -fsSL -o slsk.sha256 "$sha"
  want=$(cut -d' ' -f1 slsk.sha256)
  got=$(sha256sum slsk.tar.gz | cut -d' ' -f1)
  [ "$want" = "$got" ] || { echo "checksum no coincide ($got != $want)"; exit 1; }
  echo "checksum OK"
fi
tar xzf slsk.tar.gz
bin=$(find . -maxdepth 3 -type f -name 'soulseek-rs' | head -n1)
[ -n "$bin" ] || { echo "No encontré el binario soulseek-rs dentro del tarball"; exit 1; }
install -m755 "$bin" /usr/local/bin/soulseek-rs
rm -rf /tmp/slsk
/usr/local/bin/soulseek-rs --version
