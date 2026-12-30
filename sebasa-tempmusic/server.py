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
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote, urlparse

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

META = "_job.json"
LOG = "_log.txt"
HIDDEN = {META, LOG}
MASK = "********"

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
    for d in (CONFIG, DOWNLOADS, INCOMING, DATA / "home", TIDAL_DIR, SCDL_CONF.parent):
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
    except Exception as e:  # noqa: BLE001
        log(p, f"ERROR: {e}")
        meta["status"], meta["error"] = "error", str(e)
    meta["finished"] = int(time.time())
    write_meta(p, meta)
    with jobs_lock:
        running.discard(job_id)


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
    name = zip_name(files, job_id)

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


def zip_name(files, job_id):
    """Nombre del .zip: la carpeta de la playlist/álbum si todos los archivos están en una sola."""
    tops = {f["path"].split("/", 1)[0] for f in files}
    name = tops.pop() if len(tops) == 1 and "/" in files[0]["path"] else ""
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
threading.Thread(target=cleanup_loop, daemon=True).start()
