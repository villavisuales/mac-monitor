"""Gestor de archivos del panel, protegido con contraseña.

Solo llega a las carpetas de FOLDERS y a los discos externos. Lo oculto
(empieza por punto o lo oculta el Finder) y los enlaces que salen de esas
carpetas no se sirven. Nada se sobrescribe y borrar es mover a la Papelera.
La contraseña (hash) y las sesiones viven en archivos.json; borrarlo permite
crear otra contraseña.
"""

import collections
import ctypes
import errno
import hashlib
import hmac
import json
import os
import plistlib
import queue
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import unicodedata
import urllib.parse
import zipfile
from http.cookies import CookieError, SimpleCookie

import psutil

from avisos import write_private

FOLDERS = (("doc", "Documentos", "~/Documents"),
           ("des", "Descargas", "~/Downloads"))
PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                    "archivos.json")
SESSION_DAYS = 30
MAX_ENTRIES = 5000
_TMP = ".monitordash-"                    # temporales propios, ocultos


class Fail(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code, self.msg = code, msg


# ---------------------------------------------------------- contraseña

_auth_lock = threading.Lock()
_tries = {"n": 0, "until": 0.0}


def _auth():
    try:
        with open(PATH, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def _hash(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt,
                               600_000).hex()


def _digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _new_session(cfg):
    token, now = secrets.token_urlsafe(32), time.time()
    cfg["sessions"] = {k: v for k, v in cfg["sessions"].items() if v > now}
    cfg["sessions"][_digest(token)] = now + SESSION_DAYS * 86400
    write_private(PATH, cfg)
    return token


def _check_new(password):
    if not isinstance(password, str) or not 8 <= len(password) <= 200:
        raise Fail(400, "la contraseña necesita al menos 8 caracteres")


def set_password(password, old=None):
    """Crea la contraseña, o la cambia si `old` es la actual (y cierra las
    demás sesiones). Devuelve una sesión nueva."""
    _check_new(password)
    with _auth_lock:
        cfg = _auth()
        if cfg:
            if old is None:
                raise Fail(409, "ya hay una contraseña creada")
            _verify(cfg, old)
        salt = os.urandom(16)
        return _new_session({"salt": salt.hex(), "sessions": {},
                             "hash": _hash(password, salt)})


def _verify(cfg, password):
    wait = _tries["until"] - time.time()
    if wait > 0:
        raise Fail(429, f"demasiados intentos; espera {int(wait) + 1} s")
    if not isinstance(password, str) or len(password) > 200 or \
            not hmac.compare_digest(
                _hash(password, bytes.fromhex(cfg["salt"])), cfg["hash"]):
        _tries["n"] += 1
        if _tries["n"] % 5 == 0:
            _tries["until"] = time.time() + 60
        raise Fail(403, "contraseña incorrecta")
    _tries.update(n=0, until=0.0)


def login(password):
    with _auth_lock:
        cfg = _auth()
        if not cfg:
            raise Fail(409, "todavía no hay contraseña")
        _verify(cfg, password)
        return _new_session(cfg)


def session_ok(token):
    cfg = _auth()
    return bool(cfg and token and
                cfg["sessions"].get(_digest(token), 0) > time.time())


def logout(token):
    with _auth_lock:
        cfg = _auth()
        if cfg and cfg["sessions"].pop(_digest(token), None):
            write_private(PATH, cfg)


# --------------------------------------------------------------- rutas

_external = {}


def _is_external(part):
    """Un disco, pendrive o tarjeta de verdad: ni interno, ni de red, ni la
    imagen de disco (.dmg) que monta un instalador."""
    if not part.device.startswith("/dev/"):
        return False
    key = (part.mountpoint, part.device)
    if key not in _external:
        try:
            r = subprocess.run(["/usr/sbin/diskutil", "info", "-plist",
                                part.mountpoint], capture_output=True,
                               timeout=10)
            d = plistlib.loads(r.stdout)
            _external[key] = bool(d["RemovableMediaOrExternalDevice"]) \
                and d.get("BusProtocol") != "Disk Image"
        except Exception:                      # noqa: BLE001
            return False                       # ante la duda, no se muestra
    return _external[key]


def external_volumes():
    """{nombre: ruta} del almacenamiento externo conectado ahora."""
    out = {}
    for part in psutil.disk_partitions(all=False):
        name = part.mountpoint[len("/Volumes/"):]
        if part.mountpoint.startswith("/Volumes/") and "/" not in name \
                and not name.startswith(".") and _is_external(part):
            out[name] = part.mountpoint
    return out


def roots():
    """{id: (nombre, ruta)} de lo que se puede ver ahora mismo."""
    out = {i: (n, os.path.expanduser(p)) for i, n, p in FOLDERS}
    out.update({"vol:" + n: (n, p) for n, p in external_volumes().items()})
    return out


def _inside(path, base):
    return path == base or path.startswith(base.rstrip("/") + "/")


def _visible(path, base):
    return _inside(path, base) and not any(
        x.startswith(".") for x in path[len(base):].split("/"))


def locate(p, follow=True):
    """Ruta real de «id/sub/carpeta». Con follow=False no sigue un enlace
    final: es lo que hace falta para renombrarlo o borrarlo a él."""
    rid, _, rel = str(p or "").partition("/")
    root = roots().get(rid)
    if not root:
        raise Fail(404, "esa carpeta o disco no está disponible")
    base = os.path.realpath(root[1])
    parts = [x for x in rel.split("/") if x]
    if any(x.startswith(".") or "\0" in x for x in parts):
        raise Fail(403, "ruta no permitida")
    if not parts:
        if not follow:
            raise Fail(400, "la carpeta principal no se puede cambiar")
        return base
    parent = os.path.realpath(os.path.join(base, *parts[:-1]))
    full = os.path.join(parent, parts[-1])
    if follow:
        full = os.path.realpath(full)
    if not _visible(full, base):
        raise Fail(403, "ruta no permitida")
    if not os.path.lexists(full):
        raise Fail(404, "ya no existe")
    return full


def _directory(p):
    path = locate(p)
    if not os.path.isdir(path):
        raise Fail(400, "no es una carpeta")
    return path


def clean_name(name):
    if not isinstance(name, str):
        raise Fail(400, "nombre no válido")
    name = name.strip()
    if not name or name.startswith(".") or re.search(r"[/:\x00-\x1f\x7f]", name) \
            or len(name.encode()) > 240:
        raise Fail(400, "nombre no válido: sin «/» ni «:», y sin empezar por punto")
    return name


def _explain(e):
    """Mensaje claro para un error del sistema de archivos."""
    if e.errno == errno.EPERM:
        return Fail(403, "macOS no deja al monitor entrar aquí. Dale permiso en el "
                         "Mac: Ajustes del Sistema, Privacidad y seguridad, "
                         "Archivos y carpetas")
    return {
        errno.EACCES: Fail(403, "no tienes permiso para hacer eso"),
        errno.ENOENT: Fail(404, "ya no existe"),
        errno.EEXIST: Fail(409, "ya hay algo con ese nombre"),
        errno.ENOTEMPTY: Fail(409, "ya hay algo con ese nombre"),
        errno.ENOSPC: Fail(507, "no queda espacio en el disco"),
        errno.EROFS: Fail(403, "ese disco es de solo lectura"),
    }.get(e.errno, Fail(500, f"error del disco: {e.strerror}"))


# ------------------------------------------------------------ consulta

# Tipos que el navegador muestra sin poder ejecutar nada. El resto se descarga.
_TYPES = {
    "image": {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
              "gif": "image/gif", "webp": "image/webp", "avif": "image/avif",
              "heic": "image/heic", "heif": "image/heif", "bmp": "image/bmp",
              "tif": "image/tiff", "tiff": "image/tiff"},
    "video": {"mp4": "video/mp4", "m4v": "video/mp4",
              "mov": "video/quicktime", "webm": "video/webm"},
    "audio": {"mp3": "audio/mpeg", "m4a": "audio/mp4", "aac": "audio/aac",
              "wav": "audio/wav", "flac": "audio/flac", "ogg": "audio/ogg",
              "aif": "audio/aiff", "aiff": "audio/aiff"},
    "pdf": {"pdf": "application/pdf"},
}
_TEXT = set("txt md markdown log csv tsv json jsonl yaml yml toml ini conf cfg "
            "xml html htm css js mjs ts tsx jsx py sh zsh rb go rs c h cpp "
            "swift java php sql srt vtt tex plist svg".split())


def _kind(name):
    ext = name.rpartition(".")[2].lower() if "." in name else ""
    for kind, types in _TYPES.items():
        if ext in types:
            return kind, types[ext]
    return ("text" if ext in _TEXT else "file"), "application/octet-stream"


def _entry(path, name):
    st = os.lstat(path)
    if st.st_flags & stat.UF_HIDDEN:
        return None
    link = stat.S_ISLNK(st.st_mode)
    if link:
        try:
            st = os.stat(path)
        except OSError:
            pass
    folder = stat.S_ISDIR(st.st_mode)
    return {"n": name, "d": folder, "l": link, "m": int(st.st_mtime),
            "s": None if folder else st.st_size,
            "k": "folder" if folder else _kind(name)[0]}


def _entries(path):
    out = []
    with os.scandir(path) as it:
        for e in it:
            if e.name.startswith(".") or e.name == "Icon\r":
                continue
            try:
                x = _entry(e.path, e.name)
            except OSError:
                continue
            if x:
                out.append(x)
            if len(out) >= MAX_ENTRIES:
                break
    return out


def list_roots():
    out = []
    for rid, (name, path) in roots().items():
        try:
            u = shutil.disk_usage(path)
            out.append({"id": rid, "name": name, "free": u.free,
                        "total": u.total})
        except OSError:
            continue
    return {"roots": out}


def list_dir(p):
    path = _directory(p)
    items = _entries(path)
    return {"path": path, "items": items, "cut": len(items) >= MAX_ENTRIES,
            "writable": os.access(path, os.W_OK)}


def search(p, text, seconds=8, limit=200):
    """Busca por nombre dentro de una carpeta y sus subcarpetas."""
    text = str(text or "").strip().casefold()
    if len(text) < 2:
        raise Fail(400, "escribe al menos 2 letras")
    base, end, out = _directory(p), time.monotonic() + seconds, []
    norm = lambda s: unicodedata.normalize("NFC", s).casefold()  # noqa: E731
    text = norm(text)
    for folder, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in dirs + files:
            if name.startswith(".") or text not in norm(name):
                continue
            full = os.path.join(folder, name)
            try:
                x = _entry(full, name)
            except OSError:
                continue
            if x:
                rel = os.path.relpath(folder, base)
                out.append({**x, "in": "" if rel == "." else rel})
            if len(out) >= limit:
                return {"items": out, "cut": True}
        if time.monotonic() > end:
            return {"items": out, "cut": True}
    return {"items": out, "cut": False}


def folder_size(p):
    try:
        r = subprocess.run(["/usr/bin/du", "-sk", locate(p)], timeout=25,
                           capture_output=True, text=True)
        return {"bytes": int(r.stdout.split()[0]) * 1024}
    except (subprocess.TimeoutExpired, ValueError, IndexError):
        raise Fail(504, "es demasiado grande para calcularlo ahora") from None


def read_text(p, limit=300_000):
    with open(_regular(p), "rb") as f:
        data = f.read(limit + 1)
    return {"text": data[:limit].decode("utf-8", "replace"),
            "cut": len(data) > limit}


def _regular(p):
    path = locate(p)
    if not stat.S_ISREG(os.stat(path).st_mode):
        raise Fail(400, "no es un archivo")
    return path


# ---------------------------------------------------------- miniaturas

_thumbs, _thumbs_lock = collections.OrderedDict(), threading.Lock()
_thumb_slots = threading.Semaphore(3)


def thumb(p, size):
    path = _regular(p)
    st, kind = os.stat(path), _kind(path)[0]
    if kind not in ("image", "video", "pdf") or \
            kind == "image" and st.st_size > 300 << 20:
        raise Fail(404, "sin miniatura")
    key = (path, st.st_mtime_ns, st.st_size, size)
    with _thumbs_lock:
        if key in _thumbs:
            _thumbs.move_to_end(key)
            return _thumbs[key]
    with _thumb_slots, tempfile.TemporaryDirectory() as tmp:
        src = path
        try:
            if kind != "image":
                subprocess.run(["/usr/bin/qlmanage", "-t", "-s", str(size),
                                "-o", tmp, path], capture_output=True,
                               timeout=15)
                made = os.listdir(tmp)
                if not made:
                    raise Fail(404, "sin miniatura")
                src = os.path.join(tmp, made[0])
            out = os.path.join(tmp, "out.jpg")
            subprocess.run(["/usr/bin/sips", "-s", "format", "jpeg", "-Z",
                            str(size), src, "--out", out],
                           capture_output=True, timeout=20)
            with open(out, "rb") as f:
                data = f.read()
        except (OSError, subprocess.TimeoutExpired):
            raise Fail(404, "sin miniatura") from None
    with _thumbs_lock:
        _thumbs[key] = data
        while sum(map(len, _thumbs.values())) > 40 << 20:
            _thumbs.popitem(last=False)
    return data


# ------------------------------------------------------------- cambios

_libc = ctypes.CDLL(None, use_errno=True)


def rename_new(src, dst):
    """Renombra sin pisar nunca lo que ya exista en el destino."""
    if _libc.renamex_np(os.fsencode(src), os.fsencode(dst), 4) == 0:  # EXCL
        return
    err = ctypes.get_errno()
    if err not in (errno.ENOTSUP, errno.EINVAL):
        raise OSError(err, os.strerror(err), dst)
    if os.path.lexists(dst):               # discos sin esa función (exFAT)
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), dst)
    os.rename(src, dst)


def place(src, folder, name):
    """Coloca src en folder; si el nombre está cogido usa «nombre 2»."""
    stem, dot, ext = name.rpartition(".")
    if not stem or len(ext) > 10 or os.path.isdir(src):
        stem, dot, ext = name, "", ""
    for n in range(1, 1000):
        final = name if n == 1 else f"{stem} {n}{dot}{ext}"
        try:
            rename_new(src, os.path.join(folder, final))
            return final
        except FileExistsError:
            continue
    raise Fail(409, "ya hay demasiados con ese nombre")


def mkdir(p, name):
    name = clean_name(name)
    os.mkdir(os.path.join(_directory(p), name))
    return {"name": name}


def rename(p, name):
    path, name = locate(p, follow=False), clean_name(name)
    new = os.path.join(os.path.dirname(path), name)
    if os.path.lexists(new) and os.path.samestat(os.lstat(path),
                                                 os.lstat(new)):
        os.rename(path, new)               # solo cambian mayúsculas
    else:
        rename_new(path, new)
    print("[macmonitor] archivos: renombrado", flush=True)
    return {"name": name}


def upload(p, name, length, stream, mtime=None):
    folder, name = _directory(p), clean_name(name)
    if shutil.disk_usage(folder).free < length + (500 << 20):
        raise Fail(507, "no queda espacio en el disco")
    tmp = os.path.join(folder, _TMP + secrets.token_hex(8))
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        with os.fdopen(fd, "wb") as f:
            left = length
            while left:
                block = stream.read(min(left, 1 << 20))
                if not block:
                    raise Fail(400, "la subida se cortó")
                f.write(block)
                left -= len(block)
        if mtime and 0 < mtime < time.time() + 86400:
            os.utime(tmp, (mtime, mtime))
        final = place(tmp, folder, name)
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)
    print("[macmonitor] archivos: subida completada", flush=True)
    return {"name": final}


_TRASH = """function run(a){ObjC.import('Foundation');
const m=$.NSFileManager.defaultManager;
return a.map(p=>m.trashItemAtURLResultingItemURLError(
$.NSURL.fileURLWithPath(p),null,null)?'1':'0').join('')}"""


def trash(path):
    r = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e",
                        _TRASH, path], capture_output=True, text=True,
                       timeout=120)
    if r.stdout.strip() != "1":
        raise Fail(500, "no se pudo mover a la Papelera; no se ha borrado")


class Job:
    """Copiar, mover o tirar varios elementos, de uno en uno."""

    def __init__(self, action, paths, dest):
        self.id, self.action = secrets.token_hex(8), action
        self.paths, self.dest = paths, dest
        self.done, self.state, self.errors = 0, "run", []
        self.current, self.proc, self.stop = "", None, False
        self.finished = threading.Event()

    def info(self):
        return {"id": self.id, "action": self.action, "done": self.done,
                "total": len(self.paths), "state": self.state,
                "current": self.current, "errors": self.errors[:20]}

    def cancel(self):
        self.stop = True
        proc = self.proc
        if proc and proc.poll() is None:
            proc.terminate()

    def _copy(self, src):
        """Copia a un temporal oculto y, solo si acabó bien, lo coloca."""
        box = os.path.join(self.dest, _TMP + secrets.token_hex(8))
        os.mkdir(box, 0o700)
        tmp = os.path.join(box, os.path.basename(src))
        try:
            self.proc = subprocess.Popen(
                ["/bin/cp", "-Rpc", src, tmp], stderr=subprocess.PIPE,
                stdout=subprocess.DEVNULL, text=True)
            if self.stop:
                self.proc.terminate()
            err = self.proc.communicate()[1]
            if self.stop:
                raise Fail(499, "cancelado")
            if self.proc.returncode:
                raise Fail(507, "no queda espacio en el disco") \
                    if "No space" in err else \
                    Fail(500, "no se pudo copiar entero; no se ha guardado nada")
            place(tmp, self.dest, os.path.basename(src))
        finally:
            self.proc = None
            shutil.rmtree(box, ignore_errors=True)

    def _one(self, src):
        if self.action == "trash":
            trash(src)
            return
        real = os.path.realpath(src)
        if os.path.isdir(real) and not os.path.islink(src):
            up = self.dest                 # por identidad: ignora mayúsculas
            while up != "/":
                if os.path.samefile(up, real):
                    raise Fail(400, "no cabe dentro de sí misma")
                up = os.path.dirname(up)
        if self.action == "copy":
            self._copy(src)
        elif os.path.dirname(src) == self.dest:
            raise Fail(400, "ya está en esa carpeta")
        elif os.lstat(src).st_dev == os.stat(self.dest).st_dev:
            place(src, self.dest, os.path.basename(src))
        else:                              # otro disco: copiar y tirar
            self._copy(src)
            trash(src)

    def run(self):
        for src in self.paths:
            if self.stop:
                break
            self.current = os.path.basename(src)
            try:
                self._one(src)
                self.done += 1
            except Fail as e:
                self.errors.append(f"{self.current}: {e.msg}")
            except OSError as e:
                self.errors.append(f"{self.current}: {_explain(e).msg}")
            except Exception as e:             # noqa: BLE001
                self.errors.append(f"{self.current}: {type(e).__name__}")
        self.state = "cancel" if self.stop else \
            "error" if self.errors else "ok"
        print(f"[macmonitor] archivos: {self.action} {self.done} de "
              f"{len(self.paths)} ({self.state})", flush=True)
        self.finished.set()


_jobs, _queue = collections.OrderedDict(), queue.Queue()
_worker_lock = threading.Lock()
_worker = None


def _work():
    while True:
        _queue.get().run()


def start_job(action, items, dest):
    global _worker
    if action not in ("copy", "move", "trash") or \
            not isinstance(items, list) or not 0 < len(items) <= 1000:
        raise Fail(400, "acción no válida")
    paths = [locate(p, follow=False) for p in items]
    job = Job(action, paths, None if action == "trash" else _directory(dest))
    with _worker_lock:
        if not _worker:
            _worker = threading.Thread(target=_work, daemon=True)
            _worker.start()
        _jobs[job.id] = job
        for k in [k for k, j in _jobs.items() if j.state != "run"][:-20]:
            del _jobs[k]
    _queue.put(job)
    job.finished.wait(1.5)                 # lo normal es que ya esté
    return job.info()


def get_job(jid):
    job = _jobs.get(str(jid))
    if not job:
        raise Fail(404, "esa tarea ya no existe")
    return job


# ---------------------------------------------------------------- HTTP

def _disposition(kind, name):
    return f"{kind}; filename*=UTF-8''" + urllib.parse.quote(name, safe="")


def _send_file(h, p, download):
    path = _regular(p)
    name = os.path.basename(path)
    kind, ctype = _kind(name)
    svg = name.lower().endswith(".svg")
    if svg:
        ctype = "image/svg+xml"
    with open(path, "rb") as f:
        size = os.fstat(f.fileno()).st_size
        start, end, code = 0, size - 1, 200
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", h.headers.get("Range") or "")
        if m and (m[1] or m[2]):
            if m[1]:
                start = int(m[1])
                end = min(int(m[2]), end) if m[2] else end
            else:
                start = max(0, size - int(m[2]))
            if start > end:
                h.send_response(416)
                h.send_header("Content-Range", f"bytes */{size}")
                h.send_header("Content-Length", "0")
                h.end_headers()
                return
            code = 206
        inline = not download and (kind in _TYPES or svg)
        h.send_response(code)
        h.send_header("Content-Type", ctype)
        h.send_header("Content-Length", str(end - start + 1))
        h.send_header("Accept-Ranges", "bytes")
        if code == 206:
            h.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        h.send_header("Content-Disposition", _disposition(
            "inline" if inline else "attachment", name))
        h.send_header("Cache-Control", "private, no-store")
        h.send_header("X-Content-Type-Options", "nosniff")
        if svg:                            # un SVG puede llevar scripts
            h.send_header("Content-Security-Policy",
                          "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:")
        h.end_headers()
        h.streaming = True
        f.seek(start)
        left = end - start + 1
        while left > 0:
            block = f.read(min(left, 1 << 20))
            if not block:
                break
            h.wfile.write(block)
            left -= len(block)


def _send_zip(h, items):
    if not 0 < len(items) <= 1000:
        raise Fail(400, "nada que descargar")
    paths = [locate(p) for p in items]
    allowed = [os.path.realpath(r[1]) for r in roots().values()]
    name = (os.path.basename(paths[0]) if len(paths) == 1 else "Archivos") \
        + ".zip"
    h.send_response(200)
    h.send_header("Content-Type", "application/zip")
    h.send_header("Content-Disposition", _disposition("attachment", name))
    h.send_header("Cache-Control", "private, no-store")
    h.end_headers()
    h.streaming = True

    def add(z, full, arc):
        real = os.path.realpath(full)
        if not any(_visible(real, b) for b in allowed) or \
                not os.path.isfile(real):
            return                         # enlaces hacia fuera, tuberías…
        try:
            z.write(real, arc)
        except PermissionError:
            return

    with zipfile.ZipFile(h.wfile, "w", zipfile.ZIP_STORED,
                         strict_timestamps=False) as z:
        used = set()
        for path in paths:
            top, n = os.path.basename(path), 2
            while top in used:
                top, n = f"{os.path.basename(path)} {n}", n + 1
            used.add(top)
            if not os.path.isdir(path):
                add(z, path, top)
                continue
            z.writestr(top + "/", "")
            for folder, dirs, files in os.walk(path):
                dirs[:] = [d for d in dirs if not d.startswith(".")]
                rel = os.path.relpath(folder, path)
                arc = top if rel == "." else f"{top}/{rel}"
                for d in dirs:
                    z.writestr(f"{arc}/{d}/", "")
                for f in files:
                    if not f.startswith("."):
                        add(z, os.path.join(folder, f), f"{arc}/{f}")


def _token(h):
    try:
        c = SimpleCookie(h.headers.get("Cookie") or "").get("archivos")
    except CookieError:
        return ""
    return c.value if c else ""


def _cookie(h, token, age):
    secure = "; Secure" if h.headers.get("X-Forwarded-Proto") == "https" else ""
    return (f"archivos={token}; Path=/api/files; Max-Age={age}; HttpOnly; "
            f"SameSite=Strict{secure}")


def _reply(h, data, cookie=None, code=200):
    body = json.dumps(data).encode()
    h.send_response(code)
    h.send_header("Content-Type", "application/json; charset=utf-8")
    h.send_header("Content-Length", str(len(body)))
    h.send_header("Cache-Control", "no-store")
    if cookie:
        h.send_header("Set-Cookie", cookie)
    h.end_headers()
    h.wfile.write(body)


def _body(h):
    """JSON obligatorio: otra web no puede enviarlo sin permiso (CSRF)."""
    if (h.headers.get("Content-Type") or "").split(";")[0].strip().lower() \
            != "application/json":
        raise Fail(415, "se esperaba JSON")
    try:
        n = int(h.headers.get("Content-Length") or 0)
        data = json.loads(h.rfile.read(n)) if 0 < n <= 1 << 20 else None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise Fail(400, "petición no válida")
    return data


def _get(h, name, q):
    one = lambda k: q.get(k, [""])[0]          # noqa: E731
    if name == "get":
        return _send_file(h, one("p"), bool(one("dl")))
    if name == "zip":
        return _send_zip(h, q.get("p", []))
    if name == "thumb":
        h._send(200, "image/jpeg",
                thumb(one("p"), 1600 if one("s") == "1600" else 240),
                "private, max-age=3600")
        return None
    route = {"roots": list_roots, "list": lambda: list_dir(one("p")),
             "search": lambda: search(one("p"), one("q")),
             "size": lambda: folder_size(one("p")),
             "text": lambda: read_text(one("p")),
             "job": lambda: get_job(one("id")).info()}.get(name)
    if not route:
        raise Fail(404, "no encontrado")
    return _reply(h, route())


def _post(h, name):
    d = _body(h)
    route = {"mkdir": lambda: mkdir(d.get("p"), d.get("name")),
             "rename": lambda: rename(d.get("p"), d.get("name")),
             "do": lambda: start_job(d.get("action"), d.get("items"),
                                     d.get("dest")),
             "cancel": lambda: get_job(d.get("id")).cancel() or {"ok": True},
             }.get(name)
    if not route:
        raise Fail(404, "no encontrado")
    _reply(h, route())


def _put(h, q):
    if h.headers.get("X-Archivos") != "1":     # igual que el JSON: anti-CSRF
        raise Fail(415, "petición no válida")
    try:
        length = int(h.headers.get("Content-Length", ""))
        mtime = float(q.get("m", ["0"])[0])
        if length < 0:
            raise ValueError
    except ValueError:
        raise Fail(411, "falta el tamaño del archivo") from None
    h.connection.settimeout(90)
    _reply(h, upload(q.get("p", [""])[0], q.get("name", [""])[0], length,
                     h.rfile, mtime))


def handle(h, url):
    """Atiende /api/files/*. Todo exige sesión menos entrar."""
    name = url.path[len("/api/files/"):]
    h.streaming = False                    # ya se están enviando los datos
    q = urllib.parse.parse_qs(url.query)
    try:
        try:
            token = _token(h)
            if name == "session" and h.command == "GET":
                return _reply(h, {"configured": _auth() is not None,
                                  "logged": session_ok(token)})
            if name in ("setup", "login") and h.command == "POST":
                d = _body(h)
                new = (set_password if name == "setup" else login)(
                    d.get("password"))
                return _reply(h, {"ok": True},
                              _cookie(h, new, SESSION_DAYS * 86400))
            if not session_ok(token):
                raise Fail(401, "hay que entrar con la contraseña")
            if h.command == "GET":
                return _get(h, name, q)
            if name == "upload" and h.command == "PUT":
                return _put(h, q)
            if name == "logout" and h.command == "POST":
                logout(token)
                return _reply(h, {"ok": True}, _cookie(h, "", 0))
            if name == "password" and h.command == "POST":
                d = _body(h)
                new = set_password(d.get("password"), str(d.get("old")))
                return _reply(h, {"ok": True},
                              _cookie(h, new, SESSION_DAYS * 86400))
            if h.command == "POST":
                return _post(h, name)
            raise Fail(405, "no permitido")
        except (BrokenPipeError, ConnectionError, TimeoutError):
            h.close_connection = True          # el navegador se fue
        except OSError as e:
            raise _explain(e) from None
    except Fail as e:
        if h.streaming:                    # tarde para avisar: se corta
            print(f"[macmonitor] archivos: descarga cortada: {e.msg}",
                  flush=True)
            h.close_connection = True
        else:
            _reply(h, {"error": e.msg}, code=e.code)
    return None


def probe():
    """Al arrancar: provoca la pregunta de permiso de macOS en un momento
    previsible y deja en el log a qué carpetas se puede entrar."""
    for name, path in roots().values():
        try:
            with os.scandir(path) as it:
                next(it, None)
            ok = "sí"
        except OSError as e:
            ok = f"no ({e.strerror})"
        print(f"[macmonitor] archivos: acceso a {name}: {ok}", flush=True)
