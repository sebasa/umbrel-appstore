"""Temp Music: descarga música con yt-dlp / beatportdl / tidaler / spotDL / scdl / bandcampsync
y la borra pasadas TTL_HOURS horas."""
import configparser
import hashlib
import hmac
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import quote, urlencode, urlparse

import yaml
from flask import (Flask, abort, jsonify, redirect, request, send_from_directory, session)

try:
    from mutagen import File as MutagenFile
except Exception:  # noqa: BLE001  (si falta mutagen, la calidad se infiere por extensión)
    MutagenFile = None

DATA = Path(os.environ.get("DATA_DIR", "/data"))
CONFIG = DATA / "config"
DOWNLOADS = DATA / "downloads"
INCOMING = DATA / "incoming"  # carpeta de trabajo de beatportdl
TTL = int(float(os.environ.get("TTL_HOURS", "24")) * 3600)
MAX_PARALLEL = int(os.environ.get("MAX_PARALLEL_JOBS", "2"))
JOB_TIMEOUT = 60 * 60
# Contraseña de acceso: la que Umbrel genera para la app (APP_PASSWORD) o una propia.
ACCESS_PASSWORD = os.environ.get("ACCESS_PASSWORD") or os.environ.get("APP_PASSWORD") or ""

YTDLP_CONF = CONFIG / "yt-dlp.conf"
BP_CONF = CONFIG / "beatportdl-config.yml"
BP_BIN = CONFIG / "beatportdl"  # copia local: beatportdl busca su config junto al binario
BP_BIN_SRC = Path("/opt/beatportdl/beatportdl")
TIDAL_DIR = CONFIG / "tidaler"  # tidaler usa $XDG_CONFIG_HOME/tidaler
TIDAL_CONF = TIDAL_DIR / "settings.json"
TIDAL_TOKEN = TIDAL_DIR / "token.json"
TIDAL_ENV = {**os.environ, "XDG_CONFIG_HOME": str(CONFIG), "HOME": str(DATA / "home"),
             "PYTHONUNBUFFERED": "1", "NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "200"}
TOOL_ENV = TIDAL_ENV  # spotDL y scdl también guardan config/caché bajo /data
SPOTDL_ARGS = CONFIG / "spotdl.args"
SCDL_CONF = CONFIG / "scdl" / "scdl.cfg"  # scdl lee $XDG_CONFIG_HOME/scdl/scdl.cfg
BC_CONF = CONFIG / "bandcamp.json"
BC_COOKIES = CONFIG / "bandcamp-cookies.txt"
BC_SCRIPT = Path(__file__).with_name("bandcamp_purchase.py")
BC_FORMATS = ["flac", "alac", "wav", "aiff-lossless", "mp3-320", "mp3-v0", "aac-hi", "vorbis"]
BC_NOT_PURCHASED = 3

# ---- buscador: Beatport (API v4, reusa el token que guarda beatportdl) ----
BP_CREDS = CONFIG / "beatportdl-credentials.json"  # beatportdl lo escribe en su cwd (= CONFIG)
BP_API = "https://api.beatport.com/v4"
# client_id público de beatportdl (está hardcodeado en su fuente OSS; no es secreto ni credencial del usuario)
BP_CLIENT_ID = "ryZ8LuyQVPqbK2mBX2Hwt4qSMtnWuTYSqBPO92yQ"
BP_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"

# ---- buscador: Soulseek (daemon soulseek-rs, JSON-RPC por socket Unix) ----
SLSK_BIN = shutil.which("soulseek-rs")
SLSK_DIR = DATA / "slsk"
SLSK_STATE = SLSK_DIR / "state"
SLSK_CONFIG = SLSK_DIR / "config"
SLSK_INCOMING = SLSK_DIR / "incoming"   # carpeta de trabajo del daemon; se mueve al job al terminar
SLSK_SOCK = SLSK_STATE / "daemon.sock"
SLSK_CREDS = CONFIG / "soulseek.json"    # {"username": "...", "password": "..."}  (chmod 600)
SLSK_SEARCH_WAIT = int(os.environ.get("SLSK_SEARCH_WAIT", "8"))  # segundos que espera respuestas de la red
SLSK_DL_TIMEOUT = 20 * 60
slsk_lock = threading.Lock()             # una sola descarga de Soulseek a la vez (comparte carpeta)
slsk_daemon = {"proc": None, "lock": threading.Lock()}
_slsk_id = 0

META = "_job.json"
LOG = "_log.txt"
HIDDEN = {META, LOG}
MASK = "********"

# Historial persistente: una línea JSON por descarga terminada (sobrevive al borrado a las 24 h).
HISTORY = DATA / "history.jsonl"
history_lock = threading.Lock()

DEFAULT_YTDLP = """\
# Config de yt-dlp (una opción por línea). Se aplica a todas las descargas que no son de Beatport/Tidal.
-x
--audio-format mp3
--audio-quality 0
--embed-thumbnail
--embed-metadata
--no-playlist
-o "%(artist,uploader)s - %(title)s.%(ext)s"
"""

DEFAULT_SPOTDL = """\
# Opciones de spotDL (una por línea). La app agrega la carpeta de salida.
# spotDL busca cada tema de Spotify en YouTube Music y baja ese audio.
# Máxima calidad sin recomprimir: opus original (~160 kbps).
# Con YouTube Music Premium: cambiá a "--format m4a" y agregá
#   --cookie-file /data/config/cookies-youtube.txt
# (cookies exportadas en formato Netscape) para bajar AAC de 256 kbps.
--audio youtube-music youtube
--format opus
--bitrate disable
"""

DEFAULT_SCDL = """\
[scdl]
# Token OAuth de SoundCloud (opcional). Con una cuenta Go+ habilita el stream de alta
# calidad (AAC 256 kbps). Sin token se baja el archivo original si el artista lo permite
# (a veces WAV/FLAC) o, si no, el mejor stream público.
auth_token =
client_id =
path = .
name_format = %(uploader)s - %(title)s.%(ext)s
playlist_name_format = %(playlist_index)s. %(uploader)s - %(title)s.%(ext)s
"""

DEFAULT_BP = """\
# Credenciales de Beatport (requiere suscripción con streaming)
username: ""
password: ""
quality: lossless        # medium-hls | medium | high | lossless (según tu suscripción)
sort_by_context: false
track_exists: skip
fix_tags: true
show_progress: false
# downloads_directory lo maneja la app (se ignora lo que pongas acá)
"""

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# Número de pista al principio del nombre: "01. ", "01 - ", "1) ", "02_"…
# Exige un separador después de los dígitos para no tocar artistas como "4 Non Blondes".
NUM_PREFIX = re.compile(r"^\s*\d{1,3}\s*[-._)]\s*")
# beatportdl entra en modo interactivo tras bajar y, con stdin cerrado, corta con EOF.
# Ese ruido no es un error real: se filtra del log y no cuenta como fallo.
BP_NOISE = re.compile(r"Enter url or search query|Error reading input string")

app = Flask(__name__, static_folder="static", static_url_path="/static")
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  PERMANENT_SESSION_LIFETIME=30 * 24 * 3600, MAX_CONTENT_LENGTH=1024 * 1024)
pool = ThreadPoolExecutor(max_workers=MAX_PARALLEL)
bp_lock = threading.Lock()      # beatportdl comparte carpeta de salida: se serializa
tidal_lock = threading.Lock()   # tidaler lee download_base_path de un único settings.json
jobs_lock = threading.Lock()
running = set()


# ---------- utilidades ----------
def setup():
    for d in (CONFIG, DOWNLOADS, INCOMING, DATA / "home", TIDAL_DIR, SCDL_CONF.parent,
              SLSK_STATE, SLSK_CONFIG, SLSK_INCOMING):
        d.mkdir(parents=True, exist_ok=True)
    if not YTDLP_CONF.exists():
        YTDLP_CONF.write_text(DEFAULT_YTDLP)
    if not SPOTDL_ARGS.exists():
        SPOTDL_ARGS.write_text(DEFAULT_SPOTDL)
    if not SCDL_CONF.exists():
        SCDL_CONF.write_text(DEFAULT_SCDL)
    if not BC_CONF.exists():
        BC_CONF.write_text(json.dumps({"format": "flac"}))
    if not BP_CONF.exists():
        BP_CONF.write_text(DEFAULT_BP)
    if BP_BIN_SRC.exists():
        shutil.copy2(BP_BIN_SRC, BP_BIN)
        BP_BIN.chmod(0o755)
    if not TIDAL_CONF.exists() and shutil.which("tidaler"):
        try:  # `tidaler cfg` genera settings.json con todos los valores por defecto
            subprocess.run(["tidaler", "cfg"], env=TIDAL_ENV, stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=60)
            cfg = json.loads(TIDAL_CONF.read_text())
            cfg.update(video_download=False, quality_audio="LOSSLESS",
                       path_binary_ffmpeg=shutil.which("ffmpeg") or "")
            TIDAL_CONF.write_text(json.dumps(cfg, indent=2))
        except Exception as e:  # noqa: BLE001
            print("No pude inicializar la config de tidaler:", e, flush=True)
    # Clave de sesión estable entre reinicios
    key_file = CONFIG / ".secret_key"
    if not key_file.exists():
        key_file.write_text(secrets.token_hex(32))
        key_file.chmod(0o600)
    app.secret_key = key_file.read_text().strip()


def job_dir(job_id):
    if not re.fullmatch(r"[0-9a-f]{12}", job_id or ""):
        abort(404)
    p = DOWNLOADS / job_id
    if not p.is_dir():
        abort(404)
    return p


def read_meta(p):
    try:
        return json.loads((p / META).read_text())
    except Exception:
        return None


def write_meta(p, meta):
    tmp = p / (META + ".tmp")
    tmp.write_text(json.dumps(meta))
    tmp.replace(p / META)


def log(p, text):
    with open(p / LOG, "a", encoding="utf-8", errors="replace") as f:
        f.write(text if text.endswith("\n") else text + "\n")


def list_files(p):
    out = []
    for f in sorted(p.rglob("*")):
        if f.is_file() and f.name not in HIDDEN and not f.name.endswith(".tmp"):
            rel = f.relative_to(p).as_posix()
            out.append({"path": rel, "size": f.stat().st_size})
    return out


# ---------- calidad de audio ----------
AUDIO_EXT = {"flac", "mp3", "m4a", "mp4", "aac", "opus", "ogg", "oga", "wav", "wave",
             "aif", "aiff", "aifc", "alac", "wma", "webm"}
LOSSLESS_EXT = {"flac", "wav", "wave", "aif", "aiff", "aifc", "alac", "ape", "wv"}
CODEC_NAME = {"flac": "FLAC", "mp3": "MP3", "aac": "AAC", "opus": "Opus", "ogg": "Vorbis",
              "oga": "Vorbis", "wav": "WAV", "wave": "WAV", "aif": "AIFF", "aiff": "AIFF",
              "aifc": "AIFF", "wma": "WMA", "webm": "Opus"}


def audio_quality(p, files):
    """Calidad del archivo de audio más pesado del trabajo: {label, lossless, hires} o None."""
    cands = [f for f in files if f["path"].rsplit(".", 1)[-1].lower() in AUDIO_EXT]
    if not cands:
        return None
    f = max(cands, key=lambda x: x["size"])
    ext = f["path"].rsplit(".", 1)[-1].lower()
    info = None
    if MutagenFile is not None:
        try:
            mf = MutagenFile(str(p / f["path"]))
            info = getattr(mf, "info", None)
        except Exception:  # noqa: BLE001
            info = None
    sr = getattr(info, "sample_rate", None) if info else None
    bps = getattr(info, "bits_per_sample", 0) if info else 0
    br = getattr(info, "bitrate", None) if info else None
    codec = (getattr(info, "codec", "") or "").lower() if info else ""

    lossless = ext in LOSSLESS_EXT
    if ext in ("m4a", "mp4"):
        lossless = "alac" in codec
        name = "ALAC" if lossless else "AAC"
    else:
        name = CODEC_NAME.get(ext, ext.upper())

    label, hires = name, False
    if lossless:
        if sr and bps:
            label = f"{name} {bps}/{sr / 1000:g}"
        elif sr:
            label = f"{name} {sr / 1000:g} kHz"
        hires = bool((sr and sr > 48000) or (bps and bps > 16))
    elif br:
        label = f"{name} {round(br / 1000)}k"
    return {"label": label, "lossless": lossless, "hires": hires}


TOOLS = ("yt-dlp", "beatportdl", "tidal", "spotdl", "soundcloud", "bandcamp")


def host_is(host, *domains):
    return any(host == d or host.endswith("." + d) for d in domains)


def detect_tool(url, choice):
    if choice in TOOLS:
        return choice
    host = (urlparse(url).hostname or "").lower()
    if host_is(host, "beatport.com", "beatsource.com"):
        return "beatportdl"
    if host_is(host, "tidal.com"):
        return "tidal"
    if host_is(host, "spotify.com", "spotify.link"):
        return "spotdl"
    if host_is(host, "soundcloud.com", "snd.sc"):
        return "soundcloud"
    if host_is(host, "bandcamp.com"):
        return "bandcamp"
    return "yt-dlp"


def args_file(path):
    """Archivo de opciones estilo yt-dlp.conf: una o más opciones por línea, # comenta."""
    out = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            out += shlex.split(line)
    return out


def bc_settings():
    try:
        cfg = json.loads(BC_CONF.read_text())
    except Exception:
        cfg = {}
    fmt = cfg.get("format") if cfg.get("format") in BC_FORMATS else "flac"
    has_cookies = BC_COOKIES.exists() and bool(BC_COOKIES.read_text().strip())
    return fmt, has_cookies


def run_bandcamp(url, p):
    fmt, has_cookies = bc_settings()
    if has_cookies:
        log(p, f"$ bandcamp (compras, {fmt}) {url}")
        code = stream([sys.executable, str(BC_SCRIPT), url, str(p), fmt, str(BC_COOKIES)], p)
        if code == 0:
            return 0
        log(p, "No es una compra de tu cuenta: bajo el stream público." if code == BC_NOT_PURCHASED
            else "Falló la descarga de compras (revisá las cookies): bajo el stream público.")
    # Stream público de Bandcamp: MP3 128 kbps es lo máximo que ofrece. Se baja tal cual,
    # sin recomprimir, y con los discos completos (no aplica --no-playlist).
    cmd = ["yt-dlp", "--ignore-config", "--newline", "--no-colors", "-f", "bestaudio/best",
           "--embed-metadata", "--embed-thumbnail", "--yes-playlist",
           "-o", "%(artist,uploader)s - %(title)s.%(ext)s", "-P", str(p), "--", url]
    log(p, "$ yt-dlp (Bandcamp, stream público) " + url)
    return stream(cmd, p)


def run_soundcloud(url, p):
    # El original se baja si el artista lo permite (--flac lo pasa a FLAC sólo si es sin pérdida);
    # si no, el mejor stream disponible para la cuenta del token.
    cmd = ["scdl", "-l", url, "--path", str(p), "-c", "--original-art", "--flac", "--hide-progress"]
    parts = [s for s in urlparse(url).path.split("/") if s]
    if len(parts) == 1:  # link a un perfil: bajar sus temas subidos
        cmd.append("-t")
    log(p, "$ scdl -l " + url)
    return stream(cmd, p, cwd=str(p), env=TOOL_ENV)


def run_spotdl(url, p):
    cmd = ["spotdl", "download", url, *args_file(SPOTDL_ARGS), "--simple-tui",
           "--output", str(p / "{artists} - {title}.{output-ext}")]
    log(p, "$ spotdl download " + url)
    return stream(cmd, p, cwd=str(p), env=TOOL_ENV)


def stream(cmd, p, cwd=None, env=None, mute=None):
    proc = subprocess.Popen(
        cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True, errors="replace", bufsize=1,
    )
    timer = threading.Timer(JOB_TIMEOUT, proc.kill)
    timer.start()
    try:
        for line in proc.stdout:
            line = ANSI.sub("", line).replace("\r", "\n").strip()
            if line and not (mute and mute.search(line)):
                log(p, line)
        return proc.wait()
    finally:
        timer.cancel()


def strip_track_numbers(p):
    """Saca el número de pista del principio del nombre de cada archivo
    (ej. '01. Artista - Tema.flac' → 'Artista - Tema.flac'), así el nombre
    empieza por el artista. No toca un archivo si el destino ya existe."""
    for f in p.rglob("*"):
        if not f.is_file() or f.name in HIDDEN:
            continue
        new = NUM_PREFIX.sub("", f.name)
        if new and new != f.name and not f.with_name(new).exists():
            try:
                f.rename(f.with_name(new))
            except OSError:
                pass


def prepare_bp_config():
    cfg = yaml.safe_load(BP_CONF.read_text()) or {}
    if not isinstance(cfg, dict):
        raise ValueError("beatportdl-config.yml no es un mapa YAML válido")
    if not cfg.get("username") or not cfg.get("password"):
        raise ValueError("Falta username/password de Beatport en Ajustes")
    cfg["downloads_directory"] = str(INCOMING)
    cfg["show_progress"] = False
    BP_CONF.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False))


def tidal_logged_in():
    """tidaler crea un token.json vacío ({}) aunque el login falle: hay sesión sólo con access_token."""
    try:
        return bool(json.loads(TIDAL_TOKEN.read_text()).get("access_token"))
    except Exception:
        return False


def prepare_tidal_config(dest):
    if not tidal_logged_in():
        raise ValueError("No hay sesión de Tidal: Ajustes → Iniciar sesión en Tidal")
    cfg = json.loads(TIDAL_CONF.read_text())
    cfg["download_base_path"] = str(dest)
    TIDAL_CONF.write_text(json.dumps(cfg, indent=2))


# ========================= BUSCADOR =========================
# Cada fuente devuelve una lista de resultados con la misma forma:
#   {source, tool, title, artist, album, duration, cover, quality, url}   (url: lo que se le pasa a /api/jobs)
# Soulseek no tiene URL: en su lugar lleva {slsk: {username, filename, size}}.

# ---- Soulseek: daemon + JSON-RPC por socket Unix ----
def slsk_creds():
    try:
        c = json.loads(SLSK_CREDS.read_text())
        return (c.get("username") or "").strip(), (c.get("password") or "")
    except Exception:
        return "", ""


def slsk_env():
    user, pw = slsk_creds()
    return {**os.environ,
            "SOULSEEK_USERNAME": user, "SOULSEEK_PASSWORD": pw,
            "SOULSEEK_STATE_DIR": str(SLSK_STATE), "SOULSEEK_CONFIG_DIR": str(SLSK_CONFIG),
            "SOULSEEK_DOWNLOAD_DIR": str(SLSK_INCOMING),
            "SOULSEEK_SEARCH_TIMEOUT": str(SLSK_SEARCH_WAIT), "NO_COLOR": "1"}


def slsk_running():
    p = slsk_daemon["proc"]
    return bool(p and p.poll() is None)


def ensure_slsk_daemon(restart=False):
    """Arranca (o reinicia) el daemon de soulseek-rs si hay credenciales."""
    if not SLSK_BIN:
        return
    user, pw = slsk_creds()
    with slsk_daemon["lock"]:
        if restart and slsk_running():
            slsk_daemon["proc"].terminate()
            try:
                slsk_daemon["proc"].wait(timeout=5)
            except Exception:  # noqa: BLE001
                slsk_daemon["proc"].kill()
            slsk_daemon["proc"] = None
            SLSK_SOCK.unlink(missing_ok=True)
        if not (user and pw) or slsk_running():
            return
        for d in (SLSK_STATE, SLSK_CONFIG, SLSK_INCOMING):
            d.mkdir(parents=True, exist_ok=True)
        try:
            logf = open(SLSK_DIR / "daemon.log", "a", buffering=1)
            slsk_daemon["proc"] = subprocess.Popen(
                [SLSK_BIN, "daemon"], env=slsk_env(), stdin=subprocess.DEVNULL,
                stdout=logf, stderr=subprocess.STDOUT)
        except Exception as e:  # noqa: BLE001
            print("No pude arrancar el daemon de Soulseek:", e, flush=True)


def slsk_wait_socket(timeout=12):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if SLSK_SOCK.exists():
            return True
        time.sleep(0.4)
    return SLSK_SOCK.exists()


def slsk_session(timeout=60):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(str(SLSK_SOCK))
    return s, s.makefile("rwb")


def slsk_call(f, method, params=None):
    """Una llamada JSON-RPC; ignora notificaciones/eventos hasta encontrar la respuesta."""
    global _slsk_id
    _slsk_id += 1
    mid = _slsk_id
    f.write((json.dumps({"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}}) + "\n").encode())
    f.flush()
    while True:
        line = f.readline()
        if not line:
            raise RuntimeError("el daemon de Soulseek cerró la conexión")
        try:
            msg = json.loads(line.decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001
            continue
        if msg.get("id") != mid:
            continue  # notificación o respuesta de otra llamada
        if msg.get("error"):
            raise RuntimeError((msg["error"] or {}).get("message") or str(msg["error"]))
        return msg.get("result")


def slsk_attribs(a):
    """Atributos Soulseek: código 0 = bitrate, 1 = duración (s). Puede venir como dict o lista."""
    br = dur = None
    if isinstance(a, dict):
        for k, v in a.items():
            if str(k) in ("0", "bitrate"):
                br = v
            elif str(k) in ("1", "duration", "length"):
                dur = v
    elif isinstance(a, list):
        for it in a:
            if isinstance(it, dict):
                code, val = it.get("code"), it.get("value")
                if code in (0, "0"):
                    br = val
                elif code in (1, "1"):
                    dur = val
    return br, dur


def soulseek_search(query, limit=20):
    if not SLSK_BIN:
        raise RuntimeError("soulseek-rs no está instalado")
    user, pw = slsk_creds()
    if not (user and pw):
        raise RuntimeError("Configurá tu cuenta de Soulseek en Ajustes")
    ensure_slsk_daemon()
    if not slsk_wait_socket():
        raise RuntimeError("El daemon de Soulseek no está listo (revisá el usuario/clave)")
    s, f = slsk_session(timeout=SLSK_SEARCH_WAIT + 20)
    try:
        slsk_call(f, "auth", {})
        slsk_call(f, "search.start", {"query": query})
        time.sleep(SLSK_SEARCH_WAIT)
        res = slsk_call(f, "search.results", {"query": query}) or {}
    finally:
        try:
            f.close(); s.close()
        except Exception:  # noqa: BLE001
            pass
    out = []
    for peer in (res.get("results") if isinstance(res, dict) else res) or []:
        puser = peer.get("username")
        slots = bool(peer.get("slots"))
        speed = peer.get("speed") or 0
        for fl in peer.get("files", []):
            name = fl.get("name") or ""
            norm = name.replace("\\", "/")
            ext = norm.rsplit(".", 1)[-1].lower() if "." in norm else ""
            if ext not in AUDIO_EXT:
                continue
            br, dur = slsk_attribs(fl.get("attribs"))
            lossless = ext in LOSSLESS_EXT
            label = (CODEC_NAME.get(ext, ext.upper()) if lossless
                     else (f"{br}k" if br else CODEC_NAME.get(ext, ext.upper())))
            parts = [x for x in norm.split("/") if x]
            stem = re.sub(r"\.[^.]+$", "", parts[-1]) if parts else name
            folder = parts[-2] if len(parts) >= 2 else puser
            out.append({
                "source": "soulseek", "tool": "soulseek",
                "title": stem, "artist": folder or puser, "album": "",
                "duration": dur, "cover": None,
                "quality": {"label": label, "lossless": lossless, "hires": False},
                "slsk": {"username": puser, "filename": name, "size": fl.get("size") or 0},
                "slots": slots, "speed": speed,
            })
    out.sort(key=lambda r: (0 if r["slots"] else 1,
                            0 if r["quality"]["lossless"] else 1,
                            -(r["speed"] or 0)))
    return out[:limit]


def slsk_find_status(lst, user, filename):
    base = Path(str(filename).replace("\\", "/")).name
    items = lst
    if isinstance(lst, dict):
        items = []
        for k in ("downloads", "transfers", "list", "items", "results"):
            if isinstance(lst.get(k), list):
                items = lst[k]
                break
    if not isinstance(items, list):
        return None
    for it in items:
        if not isinstance(it, dict):
            continue
        fn = it.get("filename") or it.get("name") or it.get("path") or ""
        u = it.get("username") or it.get("user") or ""
        if (not u or u == user) and (fn == filename or Path(str(fn).replace("\\", "/")).name == base):
            st = it.get("status") or it.get("state") or ""
            if isinstance(st, dict):
                st = st.get("type") or st.get("state") or ""
            return str(st).lower()
    return None


def run_soulseek(slsk, p):
    if not SLSK_BIN:
        log(p, "soulseek-rs no está instalado")
        return 1
    if not all(slsk_creds()):
        log(p, "Falta configurar Soulseek en Ajustes")
        return 1
    ensure_slsk_daemon()
    if not slsk_wait_socket():
        log(p, "El daemon de Soulseek no está listo")
        return 1
    username, filename = slsk["username"], slsk["filename"]
    size = int(slsk.get("size") or 0)
    base = Path(str(filename).replace("\\", "/")).name
    with slsk_lock:
        shutil.rmtree(SLSK_INCOMING, ignore_errors=True)
        SLSK_INCOMING.mkdir(parents=True, exist_ok=True)
        s, f = slsk_session(timeout=60)
        try:
            slsk_call(f, "auth", {})
            try:
                slsk_call(f, "download.set_dir", {"directory": str(SLSK_INCOMING)})
            except Exception as e:  # noqa: BLE001
                log(p, f"(no pude fijar la carpeta de descargas: {e})")
            log(p, f"$ soulseek download [{username}] {base}")
            slsk_call(f, "download.start", {"username": username, "filename": filename, "size": size})
        except Exception as e:  # noqa: BLE001
            log(p, f"ERROR: {e}")
            _close(f, s)
            return 1
        done, last = False, ""
        deadline = time.time() + SLSK_DL_TIMEOUT
        while time.time() < deadline:
            try:
                lst = slsk_call(f, "download.list", {}) or {}
            except Exception as e:  # noqa: BLE001
                log(p, f"(download.list: {e})")
                lst = {}
            st = slsk_find_status(lst, username, filename)
            if st and st != last:
                log(p, f"estado: {st}")
                last = st
            if st in ("completed", "finished", "succeeded", "done"):
                done = True
                break
            if st in ("failed", "cancelled", "canceled", "errored", "timed_out", "aborted"):
                log(p, f"la transferencia terminó en «{st}»")
                break
            got = next((x for x in SLSK_INCOMING.rglob("*") if x.is_file() and x.name == base), None)
            if got and size and got.stat().st_size >= size:
                done = True
                break
            time.sleep(2)
        _close(f, s)
        moved = 0
        for item in sorted(SLSK_INCOMING.rglob("*")):
            if item.is_file():
                try:
                    shutil.move(str(item), str(p / item.name))
                    moved += 1
                except Exception as e:  # noqa: BLE001
                    log(p, f"(no pude mover {item.name}: {e})")
        if moved == 0:
            if not done:
                log(p, "No se descargó nada: el usuario puede estar offline o sin slots libres.")
            return 1
        return 0


def _close(*objs):
    for o in objs:
        try:
            o.close()
        except Exception:  # noqa: BLE001
            pass


# ---- Beatport (API v4, token de beatportdl) ----
def _bp_refresh(creds):
    rt = creds.get("refresh_token")
    if not rt:
        return None
    data = urlencode({"client_id": BP_CLIENT_ID, "refresh_token": rt, "grant_type": "refresh_token"}).encode()
    req = urllib.request.Request(BP_API + "/auth/o/token/", data=data, method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": BP_UA})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            tok = json.loads(r.read())
    except Exception as e:  # noqa: BLE001
        print("beatport refresh falló:", e, flush=True)
        return None
    creds.update(tok)
    creds["issued_at"] = int(time.time())
    try:
        BP_CREDS.write_text(json.dumps(creds, indent=1))
        BP_CREDS.chmod(0o600)
    except Exception:  # noqa: BLE001
        pass
    return tok.get("access_token")


def _bp_token():
    try:
        creds = json.loads(BP_CREDS.read_text())
    except Exception:
        raise RuntimeError("Iniciá sesión en Beatport (Ajustes) y hacé una descarga para generar el token")
    at = creds.get("access_token")
    issued, exp = creds.get("issued_at") or 0, creds.get("expires_in") or 0
    if at and issued and exp and time.time() + 120 < issued + exp:
        return at
    return _bp_refresh(creds) or at or None


def beatport_search(query, limit=20):
    at = _bp_token()
    if not at:
        raise RuntimeError("No hay un token de Beatport válido")
    url = BP_API + "/catalog/search/?" + urlencode(
        {"q": query, "order_by": "-publish_date", "is_available_for_streaming": "true"})
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {at}", "User-Agent": BP_UA,
                                               "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.loads(r.read())
    out = []
    for t in (data.get("tracks") or [])[:limit]:
        name = (t.get("name") or "").strip()
        mix = (t.get("mix_name") or "").strip()
        title = f"{name} ({mix})" if mix and mix.lower() != "original mix" else name
        artists = ", ".join(a.get("name", "") for a in (t.get("artists") or []) if a.get("name"))
        tid, slug = t.get("id"), t.get("slug") or ""
        turl = f"https://www.beatport.com/track/{slug}/{tid}" if tid else t.get("url")
        rel = t.get("release") or {}
        cover = (rel.get("image") or {}).get("uri") if isinstance(rel.get("image"), dict) else None
        out.append({
            "source": "beatport", "tool": "beatportdl", "title": title or name,
            "artist": artists, "album": rel.get("name") or "",
            "duration": round((t.get("length_ms") or 0) / 1000) or None,
            "cover": cover, "quality": None, "url": turl,
        })
    return [o for o in out if o.get("url")]


# ---- Spotify (API de spotDL; corre en su propio venv) ----
SPOTIFY_SEARCH_PY = r"""
import sys, json
query, limit = sys.argv[1], int(sys.argv[2])
from spotdl.utils.config import DEFAULT_CONFIG
from spotdl.utils.spotify import SpotifyClient
try:
    SpotifyClient.init(client_id=DEFAULT_CONFIG["client_id"],
                       client_secret=DEFAULT_CONFIG["client_secret"], no_cache=True)
except Exception:
    pass
sp = SpotifyClient()
res = sp.search(query, type="track", limit=limit) or {}
out = []
for t in (res.get("tracks") or {}).get("items", []):
    if not t:
        continue
    album = t.get("album") or {}
    out.append({
        "title": t.get("name"),
        "artist": ", ".join(a["name"] for a in t.get("artists", []) if a.get("name")),
        "album": album.get("name"),
        "duration": round((t.get("duration_ms") or 0) / 1000) or None,
        "cover": next((im["url"] for im in album.get("images", []) if im.get("url")), None),
        "url": (t.get("external_urls") or {}).get("spotify"),
    })
print(json.dumps([o for o in out if o.get("url")]))
"""


def spotify_search(query, limit=20):
    py = "/opt/spotdl/bin/python"
    if not Path(py).exists():
        raise RuntimeError("spotDL no está instalado")
    r = subprocess.run([py, "-c", SPOTIFY_SEARCH_PY, query, str(limit)],
                       capture_output=True, text=True, timeout=40, env=TOOL_ENV)
    if r.returncode != 0:
        tail = (r.stderr or "spotDL falló").strip().splitlines()
        raise RuntimeError(tail[-1][:200] if tail else "spotDL falló")
    data = json.loads((r.stdout.strip().splitlines() or ["[]"])[-1])
    for d in data:
        d["source"], d["tool"], d["quality"] = "spotify", "spotdl", None
    return data


# ---- YouTube (yt-dlp, ytsearch) ----
def youtube_search(query, limit=20):
    cmd = ["yt-dlp", f"ytsearch{limit}:{query}", "--dump-json", "--flat-playlist",
           "--no-warnings", "--ignore-config"]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
    out = []
    for line in r.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            j = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        vid = j.get("id")
        url = j.get("url") or j.get("webpage_url") or (f"https://www.youtube.com/watch?v={vid}" if vid else None)
        if not url:
            continue
        out.append({
            "source": "youtube", "tool": "yt-dlp", "title": j.get("title"),
            "artist": j.get("uploader") or j.get("channel") or "",
            "album": "", "duration": j.get("duration"),
            "cover": f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg" if vid else None,
            "quality": None, "url": url,
        })
    return out


# ---- Tidal (tidalapi, viene con tidaler) ----
def _tidal_quality(q):
    q = (q or "").upper()
    if "HI_RES" in q or "HIRES" in q or "MAX" in q:
        return {"label": "Hi-Res", "lossless": True, "hires": True}
    if "LOSSLESS" in q:
        return {"label": "FLAC", "lossless": True, "hires": False}
    if q:
        return {"label": q.title(), "lossless": False, "hires": False}
    return None


def tidal_search(query, limit=20):
    if not tidal_logged_in():
        raise RuntimeError("No hay sesión de Tidal (Ajustes → Iniciar sesión en Tidal)")
    try:
        import tidalapi
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"tidalapi no disponible: {e}")
    tok = json.loads(TIDAL_TOKEN.read_text())
    sess = tidalapi.Session()
    sess.load_oauth_session(tok.get("token_type") or "Bearer", tok.get("access_token"),
                            tok.get("refresh_token"))
    if not sess.check_login() and tok.get("refresh_token"):
        try:
            sess.token_refresh(tok["refresh_token"])
        except Exception:  # noqa: BLE001
            pass
    if not sess.check_login():
        raise RuntimeError("La sesión de Tidal expiró: volvé a iniciar sesión")
    res = sess.search(query, models=[tidalapi.media.Track], limit=limit)
    tracks = res.get("tracks") if isinstance(res, dict) else getattr(res, "tracks", [])
    out = []
    for t in (tracks or [])[:limit]:
        try:
            artist = getattr(getattr(t, "artist", None), "name", None) or \
                ", ".join(a.name for a in (getattr(t, "artists", None) or []) if getattr(a, "name", None))
        except Exception:  # noqa: BLE001
            artist = ""
        album = getattr(t, "album", None)
        cover = None
        try:
            cover = album.image(320) if album else None
        except Exception:  # noqa: BLE001
            cover = None
        out.append({
            "source": "tidal", "tool": "tidal", "title": getattr(t, "name", None),
            "artist": artist, "album": getattr(album, "name", "") or "",
            "duration": getattr(t, "duration", None),
            "cover": cover, "quality": _tidal_quality(getattr(t, "audio_quality", None)),
            "url": f"https://tidal.com/browse/track/{t.id}",
        })
    return out


SEARCH_SOURCES = {
    "spotify": spotify_search, "tidal": tidal_search, "beatport": beatport_search,
    "youtube": youtube_search, "soulseek": soulseek_search,
}


def _safe_search(source, query):
    try:
        return source, (SEARCH_SOURCES[source](query) or []), None
    except Exception as e:  # noqa: BLE001
        return source, [], str(e)


# ---------- ejecución de trabajos ----------
def run_job(job_id):
    p = DOWNLOADS / job_id
    meta = read_meta(p)
    meta["status"] = "running"
    write_meta(p, meta)
    url, tool = meta["url"], meta["tool"]
    try:
        if tool == "yt-dlp":
            cmd = ["yt-dlp", "--config-locations", str(YTDLP_CONF), "--newline",
                   "--no-colors", "-P", str(p), "--", url]
            log(p, "$ yt-dlp " + url)
            code = stream(cmd, p)
        elif tool == "spotdl":
            code = run_spotdl(url, p)
        elif tool == "soundcloud":
            code = run_soundcloud(url, p)
        elif tool == "bandcamp":
            code = run_bandcamp(url, p)
        elif tool == "soulseek":
            code = run_soulseek(meta["slsk"], p)
        elif tool == "tidal":
            with tidal_lock:
                prepare_tidal_config(p)
                log(p, "$ tidaler dl " + url)
                code = stream(["tidaler", "dl", url], p, cwd=str(p), env=TIDAL_ENV)
        else:
            with bp_lock:
                prepare_bp_config()
                shutil.rmtree(INCOMING, ignore_errors=True)
                INCOMING.mkdir(parents=True, exist_ok=True)
                log(p, "$ beatportdl " + url)
                code = stream([str(BP_BIN), url], p, cwd=str(CONFIG), mute=BP_NOISE)
                for item in INCOMING.iterdir():
                    shutil.move(str(item), str(p / item.name))
        strip_track_numbers(p)
        files = list_files(p)
        # beatportdl siempre sale con error por el prompt interactivo (EOF); si bajó
        # archivos, el trabajo salió bien igual, así que para esa herramienta nos
        # fijamos en los archivos, no en el código de salida.
        ok = code == 0 or tool == "beatportdl"
        if not files:
            meta["status"], meta["error"] = "error", (
                "Terminó sin generar archivos" if code == 0 else f"No se pudo descargar (código {code})")
        elif not ok:
            meta["status"], meta["error"] = "error", f"Código de salida {code}"
        else:
            meta["status"] = "done"
            meta["quality"] = audio_quality(p, files)
    except Exception as e:  # noqa: BLE001
        log(p, f"ERROR: {e}")
        meta["status"], meta["error"] = "error", str(e)
    meta["finished"] = int(time.time())
    write_meta(p, meta)
    if meta.get("status") == "done":
        add_history(meta, list_files(p))
    with jobs_lock:
        running.discard(job_id)


def display_title(meta, files):
    """Nombre legible de la descarga (igual criterio que el título que muestra la app)."""
    audio = [f for f in files if f["path"].rsplit(".", 1)[-1].lower() in AUDIO_EXT]
    lst = audio or files
    if len(lst) == 1:
        return re.sub(r"\.[^.]+$", "", lst[0]["path"].split("/")[-1])
    withdir = [f for f in lst if "/" in f["path"]]
    tops = {f["path"].split("/", 1)[0] for f in withdir}
    if len(tops) == 1 and len(withdir) == len(lst):
        return next(iter(tops))
    return meta.get("title") or meta.get("url") or "descarga"


def add_history(meta, files):
    """Agrega una línea al historial persistente cuando una descarga termina bien."""
    try:
        entry = {
            "ts": meta.get("finished") or int(time.time()),
            "title": display_title(meta, files),
            "tool": meta.get("tool"),
            "url": meta.get("url"),
            "count": len(files),
            "size": sum(f["size"] for f in files),
            "quality": meta.get("quality"),
        }
        if meta.get("slsk"):
            entry["slsk"] = meta["slsk"]
        with history_lock:
            with open(HISTORY, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as e:  # noqa: BLE001
        print("history:", e, flush=True)


def serialize(p):
    meta = read_meta(p)
    if not meta:
        return None
    files = list_files(p)
    # La calidad se calcula una sola vez, al terminar, y queda guardada en el meta.
    if meta.get("status") == "done" and "quality" not in meta:
        meta["quality"] = audio_quality(p, files)
        write_meta(p, meta)
    meta["expires_at"] = meta["created"] + TTL
    meta["files"] = files
    return meta


# ---------- limpieza ----------
def cleanup_once():
    now = time.time()
    for p in DOWNLOADS.iterdir():
        if not p.is_dir():
            continue
        with jobs_lock:
            if p.name in running:
                continue
        meta = read_meta(p)
        created = meta["created"] if meta else p.stat().st_mtime
        if now - created >= TTL:
            shutil.rmtree(p, ignore_errors=True)


def cleanup_loop():
    while True:
        try:
            cleanup_once()
        except Exception as e:  # noqa: BLE001
            print("cleanup error:", e, flush=True)
        time.sleep(300)


def recover_interrupted():
    """Trabajos que quedaron 'running' por un reinicio del contenedor."""
    for p in DOWNLOADS.iterdir():
        meta = read_meta(p) if p.is_dir() else None
        if meta and meta.get("status") in ("queued", "running"):
            meta["status"], meta["error"] = "error", "Interrumpido por reinicio"
            write_meta(p, meta)


# ---------- acceso (pensado para exponerla con un túnel de Cloudflare) ----------
LOGIN_HTML = """<!DOCTYPE html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="color-scheme" content="dark"><title>tempmusic</title>
<style>*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;color:#e9e9f2;
font:15px "Google Sans",Roboto,system-ui,sans-serif;background:radial-gradient(800px 500px at 15% -10%,#00f0ff14,transparent 60%),
radial-gradient(800px 500px at 95% 0%,#ff2bd612,transparent 60%),#08080d}
form{width:min(360px,92vw);display:flex;flex-direction:column;align-items:center}
.b{display:flex;align-items:center;gap:10px;margin-bottom:28px}.b svg{width:58px;height:58px;overflow:visible}
.w{font-size:42px;font-weight:500;letter-spacing:-1.5px}.w b{font-weight:500;background:linear-gradient(90deg,#00f0ff,#7a5cff 55%,#ff2bd6);
-webkit-background-clip:text;background-clip:text;color:transparent;filter:drop-shadow(0 0 10px #ff2bd666)}
.f{width:100%;display:flex;gap:6px;background:#121219;border:1px solid #262633;border-radius:28px;padding:6px 6px 6px 20px}
.f:focus-within{border-color:transparent;box-shadow:0 0 0 1.5px #00f0ff,0 0 18px #00f0ff55,0 0 40px #ff2bd633}
input{flex:1;min-width:0;background:transparent;border:0;outline:0;color:inherit;font:inherit;font-size:16px}
button{width:44px;height:44px;border-radius:50%;border:0;cursor:pointer;color:#08080d;font-size:20px;
background:linear-gradient(90deg,#00f0ff,#7a5cff 55%,#ff2bd6);box-shadow:0 0 14px #00f0ff66}
.e{color:#ff5c7a;font-size:13px;margin-top:12px;min-height:18px}</style></head>
<body><form method="post" action="/login">
<div class="b"><svg viewBox="0 0 120 120"><defs><linearGradient id="n" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#00f0ff"/>
<stop offset=".55" stop-color="#7a5cff"/><stop offset="1" stop-color="#ff2bd6"/></linearGradient><filter id="g" x="-40%" y="-40%" width="180%" height="180%">
<feGaussianBlur stdDeviation="2.6" result="b"/><feMerge><feMergeNode in="b"/><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge></filter></defs>
<g filter="url(#g)" transform="translate(60 60)"><circle r="46" fill="none" stroke="url(#n)" stroke-width="7" stroke-linecap="round" stroke-dasharray="247 42" transform="rotate(-62)"/>
<circle cy="-46" r="4.2" fill="#00f0ff"/><g fill="url(#n)"><rect x="-30" y="-10" width="8" height="20" rx="4"/><rect x="-17" y="-23" width="8" height="46" rx="4"/>
<rect x="-4" y="-16" width="8" height="32" rx="4"/><rect x="9" y="-28" width="8" height="56" rx="4"/><rect x="22" y="-8" width="8" height="16" rx="4"/></g></g></svg>
<div class="w">temp<b>music</b></div></div>
<div class="f"><input type="password" name="password" placeholder="Contraseña" autofocus required><button title="Entrar">&#8594;</button></div>
<div class="e">__ERR__</div></form></body></html>"""

_fails = {}  # ip -> (cantidad, desbloqueo)


def client_ip():
    return (request.headers.get("CF-Connecting-IP")
            or request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
            or request.remote_addr or "?")


def check_password(candidate):
    a = hashlib.sha256(candidate.encode()).digest()
    b = hashlib.sha256(ACCESS_PASSWORD.encode()).digest()
    return hmac.compare_digest(a, b)


@app.before_request
def require_login():
    if request.path == "/login":
        return None
    if not ACCESS_PASSWORD:
        return ("Falta la contraseña de acceso (APP_PASSWORD / ACCESS_PASSWORD). "
                "La app queda bloqueada hasta configurarla.", 503)
    if session.get("ok"):
        return None
    if request.path.startswith(("/api/", "/files/")):
        return jsonify(error="No autenticado"), 401
    return redirect("/login")


@app.route("/login", methods=["GET", "POST"])
def login():
    if not ACCESS_PASSWORD:
        return ("Falta la contraseña de acceso (APP_PASSWORD / ACCESS_PASSWORD).", 503)
    err = ""
    if request.method == "POST":
        ip = client_ip()
        count, until = _fails.get(ip, (0, 0))
        if time.time() < until:
            err = "Demasiados intentos, esperá un momento."
        elif check_password(request.form.get("password", "")):
            _fails.pop(ip, None)
            session.clear()
            session.permanent = True
            session["ok"] = True
            return redirect("/")
        else:
            count += 1
            _fails[ip] = (count, time.time() + min(2 ** count, 900) if count >= 3 else 0)
            time.sleep(1)
            err = "Contraseña incorrecta."
    return LOGIN_HTML.replace("__ERR__", err), 401 if err else 200


@app.post("/logout")
def logout():
    session.clear()
    return redirect("/login")


# ---------- rutas ----------
@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.post("/api/jobs")
def create_job():
    body = request.get_json(silent=True) or {}
    # Descarga de Soulseek: no hay URL, viene {slsk: {username, filename, size}}.
    if body.get("tool") == "soulseek" and isinstance(body.get("slsk"), dict):
        slsk = body["slsk"]
        if not slsk.get("username") or not slsk.get("filename"):
            return jsonify(error="Faltan datos del archivo de Soulseek"), 400
        job_id = uuid.uuid4().hex[:12]
        p = DOWNLOADS / job_id
        p.mkdir(parents=True)
        base = Path(str(slsk["filename"]).replace("\\", "/")).name
        meta = {"id": job_id, "url": f"slsk://{slsk['username']}/{base}", "tool": "soulseek",
                "slsk": {"username": slsk["username"], "filename": slsk["filename"],
                         "size": int(slsk.get("size") or 0)},
                "title": (body.get("title") or base),
                "status": "queued", "created": int(time.time())}
        write_meta(p, meta)
        with jobs_lock:
            running.add(job_id)
        pool.submit(run_job, job_id)
        return jsonify(ids=[job_id]), 201
    urls = [u.strip() for u in re.split(r"[\s,]+", body.get("url", "")) if u.strip()]
    if not urls:
        return jsonify(error="Pegá al menos un link"), 400
    created = []
    for url in urls:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return jsonify(error=f"Link inválido: {url}"), 400
    for url in urls:
        job_id = uuid.uuid4().hex[:12]
        p = DOWNLOADS / job_id
        p.mkdir(parents=True)
        meta = {"id": job_id, "url": url, "tool": detect_tool(url, body.get("tool", "auto")),
                "status": "queued", "created": int(time.time())}
        write_meta(p, meta)
        with jobs_lock:
            running.add(job_id)
        pool.submit(run_job, job_id)
        created.append(job_id)
    return jsonify(ids=created), 201


@app.get("/api/jobs")
def list_jobs():
    items = [s for p in DOWNLOADS.iterdir() if p.is_dir() and (s := serialize(p))]
    items.sort(key=lambda j: j["created"], reverse=True)
    return jsonify(jobs=items, ttl_seconds=TTL, now=int(time.time()))


@app.get("/api/history")
def get_history():
    items = []
    if HISTORY.exists():
        for line in HISTORY.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line:
                try:
                    items.append(json.loads(line))
                except Exception:  # noqa: BLE001
                    pass
    items.reverse()  # lo más reciente primero
    return jsonify(history=items[:2000])


@app.delete("/api/history")
def clear_history():
    with history_lock:
        HISTORY.unlink(missing_ok=True)
    return "", 204


@app.get("/api/jobs/<job_id>/log")
def job_log(job_id):
    p = job_dir(job_id)
    f = p / LOG
    text = f.read_text(errors="replace") if f.exists() else ""
    return jsonify(log=text[-20000:])


@app.delete("/api/jobs/<job_id>")
def delete_job(job_id):
    p = job_dir(job_id)
    with jobs_lock:
        if job_id in running:
            return jsonify(error="El trabajo sigue en curso"), 409
    shutil.rmtree(p, ignore_errors=True)
    return "", 204


@app.get("/files/<job_id>/<path:rel>")
def get_file(job_id, rel):
    p = job_dir(job_id)
    if Path(rel).name in HIDDEN:
        abort(404)
    return send_from_directory(p, rel, as_attachment=True)


class _Sink:
    """Destino no-posicionable para ZipFile: junta lo escrito para ir transmitiéndolo."""
    def __init__(self):
        self.chunks = []

    def write(self, b):
        self.chunks.append(bytes(b))
        return len(b)

    def flush(self):
        pass


@app.get("/api/jobs/<job_id>/zip")
def get_zip(job_id):
    p = job_dir(job_id)
    files = list_files(p)
    if not files:
        abort(404)
    name = zip_name(files, job_id, read_meta(p), request.args.get("name"))

    def generate():
        # Sin seek/tell, ZipFile usa descriptores de datos y se puede ir
        # transmitiendo a medida que se arma (sin archivo temporal en disco).
        sink = _Sink()
        zf = zipfile.ZipFile(sink, "w", zipfile.ZIP_STORED, allowZip64=True)
        for f in files:
            full = p / f["path"]
            try:
                src = open(full, "rb")
            except OSError:
                continue
            with src, zf.open(f["path"], "w") as dest:
                while True:
                    buf = src.read(262144)
                    if not buf:
                        break
                    dest.write(buf)
                    if sink.chunks:
                        yield b"".join(sink.chunks); sink.chunks.clear()
            if sink.chunks:
                yield b"".join(sink.chunks); sink.chunks.clear()
        zf.close()
        if sink.chunks:
            yield b"".join(sink.chunks); sink.chunks.clear()

    headers = {
        "Content-Type": "application/zip",
        "Content-Disposition": f"attachment; filename=\"{name}\"; filename*=UTF-8''{quote(name)}",
        "Cache-Control": "no-store",
    }
    return app.response_class(generate(), headers=headers)


def zip_name(files, job_id, meta=None, hint=None):
    """Nombre del .zip, automático: la carpeta del álbum/playlist si todo cuelga de una sola,
    el nombre del tema si es uno solo, o el título que muestra la app (hint)."""
    audio = [f for f in files if f["path"].rsplit(".", 1)[-1].lower() in AUDIO_EXT]
    lst = audio or files
    withdir = [f for f in lst if "/" in f["path"]]
    tops = {f["path"].split("/", 1)[0] for f in withdir}
    if len(lst) == 1:
        name = re.sub(r"\.[^.]+$", "", lst[0]["path"].split("/")[-1])
    elif len(tops) == 1 and len(withdir) == len(lst):
        name = tops.pop()
    else:
        name = (hint or "").strip() or (meta.get("title") if meta else "") or ""
    # saca saltos de línea/comillas/separadores para que sirva de nombre de archivo y de header
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", name).strip(" .")[:120]
    return f"{name or 'tempmusic-' + job_id}.zip"


# ---------- configuración ----------
CONFIGS = {"yt-dlp": YTDLP_CONF, "beatportdl": BP_CONF, "tidal": TIDAL_CONF,
           "spotdl": SPOTDL_ARGS, "scdl": SCDL_CONF}
PW_LINE = re.compile(r"^(\s*password\s*:\s*).*$", re.M)
SC_TOKEN_LINE = re.compile(r"^(\s*auth_token\s*=[ \t]*)(\S.*)$", re.M)


def scdl_token(text):
    cp = configparser.RawConfigParser()
    cp.read_string(text)
    return cp.get("scdl", "auth_token", fallback="").strip()


def mask_secrets(name, text):
    """La contraseña de Beatport y el token de SoundCloud nunca salen del servidor una vez guardados."""
    if name == "beatportdl":
        return PW_LINE.sub(lambda m: f'{m.group(1)}"{MASK}"', text)
    if name == "scdl":
        return SC_TOKEN_LINE.sub(lambda m: f"{m.group(1)}{MASK}", text)
    return text


def restore_secrets(name, text):
    if name == "beatportdl":
        try:
            new_pw = (yaml.safe_load(text) or {}).get("password")
        except Exception:
            return text
        if new_pw == MASK:
            old_pw = (yaml.safe_load(BP_CONF.read_text()) or {}).get("password", "")
            return PW_LINE.sub(lambda m: f"{m.group(1)}{json.dumps(old_pw)}", text, count=1)
    if name == "scdl" and scdl_token(text) == MASK:
        try:
            old = scdl_token(SCDL_CONF.read_text())
        except Exception:
            old = ""
        return SC_TOKEN_LINE.sub(lambda m: f"{m.group(1)}{old}", text, count=1)
    return text


@app.get("/api/config/<name>")
def get_config(name):
    if name not in CONFIGS:
        abort(404)
    f = CONFIGS[name]
    return jsonify(content=mask_secrets(name, f.read_text() if f.exists() else ""))


@app.put("/api/config/<name>")
def put_config(name):
    if name not in CONFIGS:
        abort(404)
    content = (request.get_json(silent=True) or {}).get("content", "")
    try:
        if name == "beatportdl":
            if not isinstance(yaml.safe_load(content) or {}, dict):
                raise ValueError("debe ser un mapa YAML")
        elif name == "tidal":
            if not isinstance(json.loads(content), dict):
                raise ValueError("debe ser un objeto JSON")
        elif name == "scdl":
            cp = configparser.RawConfigParser()
            cp.read_string(content)
            if not cp.has_section("scdl"):
                raise ValueError("falta la sección [scdl]")
        elif name == "spotdl":
            args_from = [shlex.split(l) for l in content.splitlines() if l.strip() and not l.strip().startswith("#")]
            if any(a in ("--output", "-o") for line in args_from for a in line):
                raise ValueError("no pongas --output: la carpeta la maneja la app")
    except Exception as e:  # noqa: BLE001
        return jsonify(error=f"Formato inválido: {e}"), 400
    CONFIGS[name].write_text(restore_secrets(name, content))
    return jsonify(ok=True)


# ---------- login de Tidal (flujo PKCE: se abre un link y se pega la URL del "Oops") ----------
tidal_login = {"proc": None, "lines": [], "lock": threading.Lock()}


def _read_login(proc, lines):
    for line in proc.stdout:
        lines.append(ANSI.sub("", line).strip())


def _kill_login():
    proc = tidal_login["proc"]
    if proc and proc.poll() is None:
        proc.kill()
    tidal_login["proc"] = None


@app.get("/api/tidal/status")
def tidal_status():
    return jsonify(logged_in=tidal_logged_in())


@app.post("/api/tidal/login/start")
def tidal_login_start():
    with tidal_login["lock"]:
        _kill_login()
        proc = subprocess.Popen(["tidaler", "login"], env=TIDAL_ENV, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        lines = []
        tidal_login.update(proc=proc, lines=lines)
        threading.Thread(target=_read_login, args=(proc, lines), daemon=True).start()
        deadline = time.time() + 25
        while time.time() < deadline:
            url = next((l for l in lines if l.startswith("https://login.tidal.com/")), None)
            if url:
                return jsonify(url=url)
            if proc.poll() is not None:
                time.sleep(0.3)
                return jsonify(logged_in=tidal_logged_in(), output="\n".join(lines)[-500:])
            time.sleep(0.2)
        _kill_login()
        return jsonify(error="No pude obtener el link de login de Tidal"), 502


@app.post("/api/tidal/login/finish")
def tidal_login_finish():
    pasted = ((request.get_json(silent=True) or {}).get("url") or "").strip()
    if not pasted.startswith("https://tidal.com/") or "code=" not in pasted:
        return jsonify(error="Pegá la URL completa de la página 'Oops' (empieza con https://tidal.com/…code=…)"), 400
    with tidal_login["lock"]:
        proc = tidal_login["proc"]
        if not proc or proc.poll() is not None:
            return jsonify(error="Primero tocá «Iniciar sesión en Tidal»"), 409
        proc.stdin.write(pasted + "\n")
        proc.stdin.flush()
        try:
            proc.wait(timeout=45)
        except subprocess.TimeoutExpired:
            _kill_login()
            return jsonify(error="Tidal no respondió a tiempo"), 504
        out = "\n".join(tidal_login["lines"])[-500:]
        tidal_login["proc"] = None
        ok = tidal_logged_in()
        return jsonify(ok=ok, output=out), (200 if ok else 400)


@app.post("/api/tidal/logout")
def tidal_logout():
    subprocess.run(["tidaler", "logout"], env=TIDAL_ENV, stdin=subprocess.DEVNULL,
                   capture_output=True, timeout=60)
    TIDAL_TOKEN.unlink(missing_ok=True)
    return jsonify(ok=True)


@app.get("/api/bandcamp")
def bandcamp_get():
    fmt, has_cookies = bc_settings()
    return jsonify(format=fmt, formats=BC_FORMATS, has_cookies=has_cookies)


@app.put("/api/bandcamp")
def bandcamp_put():
    """Las cookies nunca se devuelven: sólo se reemplazan (cookies no vacío) o se borran (clear_cookies)."""
    body = request.get_json(silent=True) or {}
    fmt = body.get("format", "flac")
    if fmt not in BC_FORMATS:
        return jsonify(error=f"Formato inválido: {fmt}"), 400
    BC_CONF.write_text(json.dumps({"format": fmt}))
    if body.get("clear_cookies"):
        BC_COOKIES.unlink(missing_ok=True)
    elif (body.get("cookies") or "").strip():
        BC_COOKIES.write_text(body["cookies"].strip() + "\n")
        BC_COOKIES.chmod(0o600)
    return jsonify(ok=True, has_cookies=bc_settings()[1])


# ---------- buscador ----------
@app.get("/api/search")
def search():
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify(error="Escribí algo para buscar"), 400
    want = [s for s in (request.args.get("sources") or "").split(",") if s in SEARCH_SOURCES]
    want = want or list(SEARCH_SOURCES)
    results, errors = [], {}
    with ThreadPoolExecutor(max_workers=len(want)) as ex:
        futs = [ex.submit(_safe_search, s, q) for s in want]
        try:
            for fut in as_completed(futs, timeout=SLSK_SEARCH_WAIT + 50):
                source, items, err = fut.result()
                results += items
                if err:
                    errors[source] = err
        except TimeoutError:
            errors["_"] = "Algunas fuentes tardaron demasiado"
    return jsonify(query=q, results=results, errors=errors)


# ---------- Soulseek (credenciales + estado del daemon) ----------
@app.get("/api/soulseek")
def soulseek_get():
    user, pw = slsk_creds()
    return jsonify(username=user, has_password=bool(pw),
                   installed=bool(SLSK_BIN), running=slsk_running())


@app.put("/api/soulseek")
def soulseek_put():
    body = request.get_json(silent=True) or {}
    if body.get("clear"):
        SLSK_CREDS.unlink(missing_ok=True)
        ensure_slsk_daemon(restart=True)
        return jsonify(ok=True, username="", has_password=False, running=slsk_running())
    user = (body.get("username") or "").strip()
    pw = body.get("password")
    _, cur_pw = slsk_creds()
    if pw in (None, "", MASK):   # clave vacía/enmascarada: se mantiene la guardada
        pw = cur_pw
    if not user:
        return jsonify(error="Falta el usuario de Soulseek"), 400
    if not pw:
        return jsonify(error="Falta la clave de Soulseek"), 400
    SLSK_CREDS.write_text(json.dumps({"username": user, "password": pw}))
    SLSK_CREDS.chmod(0o600)
    ensure_slsk_daemon(restart=True)
    slsk_wait_socket(timeout=8)
    return jsonify(ok=True, username=user, has_password=True,
                   installed=bool(SLSK_BIN), running=slsk_running())


UPDATES = [  # (comando, descripción). scdl y spotDL viven en venvs propios (ver Dockerfile).
    (["pip", "install", "-U", "--no-cache-dir", "yt-dlp[default]", "tidaler", "bandcampsync"], "yt-dlp/tidaler/bandcampsync"),
    (["/opt/scdl/bin/pip", "install", "-U", "--no-cache-dir", "scdl"], "scdl"),
    (["/opt/spotdl/bin/pip", "install", "-U", "--no-cache-dir", "spotdl"], "spotDL"),
]


@app.post("/api/update-ytdlp")
def update_ytdlp():
    ok, out = True, ""
    for cmd, name in UPDATES:
        if not Path(cmd[0]).exists() and not shutil.which(cmd[0]):
            continue
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        ok = ok and r.returncode == 0
        out += f"[{name}] " + (r.stdout[-300:] + r.stderr[-300:]).strip() + "\n"
    v = subprocess.run(["yt-dlp", "--version"], capture_output=True, text=True).stdout.strip()
    return jsonify(ok=ok, version=v, output=out[-1500:])


@app.get("/api/info")
def info():
    v = subprocess.run(["yt-dlp", "--version"], capture_output=True, text=True).stdout.strip()
    return jsonify(ytdlp=v, ttl_hours=TTL / 3600)


setup()
recover_interrupted()
ensure_slsk_daemon()  # arranca el daemon de Soulseek si ya hay credenciales guardadas
threading.Thread(target=cleanup_loop, daemon=True).start()
