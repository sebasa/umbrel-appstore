"""
Descarga una compra de Bandcamp en el formato elegido (FLAC por defecto) usando
las cookies de la sesión del usuario. Usa bandcampsync como librería.

Uso: bandcamp_purchase.py <url> <destino> <formato> <archivo_cookies>

Códigos de salida:
  0  descargado
  3  la URL no es una compra de esta cuenta (el servidor usa el stream público)
  1  error
"""
import logging
import shutil
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from bandcampsync.bandcamp import Bandcamp, BandcampDownloadUnavailable, BandcampError
from bandcampsync.download import download_file, is_zip_file, unzip_file

NOT_PURCHASED = 3
EXT = {"flac": "flac", "mp3-320": "mp3", "mp3-v0": "mp3", "aac-hi": "m4a", "alac": "m4a",
       "wav": "wav", "aiff-lossless": "aiff", "vorbis": "ogg"}
BAD = '<>:"/\\|?*'


def norm(url):
    u = urlsplit((url or "").strip())
    return (u.hostname or "").lower() + u.path.rstrip("/").lower()


def safe(name):
    name = "".join("_" if c in BAD or ord(c) < 32 else c for c in name).strip(" .")
    return name[:150] or "bandcamp"


def main():
    url, dest, encoding, cookies_file = sys.argv[1:5]
    dest = Path(dest)
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)

    cookies = Path(cookies_file).read_text(errors="replace")
    bc = Bandcamp(cookies=cookies)
    bc.verify_authentication()
    if not bc.is_authenticated:
        print("Las cookies de Bandcamp no corresponden a una sesión iniciada (¿vencieron?)")
        return 1
    print("Buscando la URL entre tus compras de Bandcamp…")
    bc.load_purchases()
    target = norm(url)
    item = next((i for i in bc.purchases if norm(getattr(i, "item_url", "")) == target), None)
    if not item:
        print("Esta URL no está entre tus compras con descarga digital.")
        return NOT_PURCHASED

    print(f"Compra encontrada: {item.band_name} / {item.item_title} → {encoding}")
    try:
        file_url = bc.get_download_file_url(item, encoding=encoding)
    except BandcampDownloadUnavailable as e:
        print(f"La compra no tiene descarga disponible: {e}")
        return NOT_PURCHASED
    file_url = bc.check_download_stat(item, file_url)

    base = safe(f"{item.band_name} - {item.item_title}")
    with TemporaryDirectory() as tmp:  # fuera del trabajo: no aparece a medio bajar
        tmp_file = Path(tmp) / "download.bin"
        with open(tmp_file, "wb") as f:
            download_file(file_url, f, impersonate=bc.browser_profile)
        if is_zip_file(tmp_file):
            out = dest / base
            unzip_file(tmp_file, out)
            print(f"Descomprimido en {out.name}/ ({sum(1 for _ in out.iterdir())} archivos)")
        else:
            out = dest / f"{base}.{EXT.get(encoding, 'bin')}"
            shutil.move(str(tmp_file), str(out))
            print(f"Guardado {out.name}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BandcampError as e:
        print(f"Error de Bandcamp: {e}")
        sys.exit(1)
