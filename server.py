#!/usr/bin/env python3
"""
Mac Monitor — dashboard de métricas del sistema.

Sirve estas rutas en el puerto 8899 (configurable con DASH_PORT):
  /              página HTML (tema oscuro, móvil)
  /api/metrics   JSON con las métricas en vivo
  /api/history   historial agregado (?range=1h|24h|7d, SQLite)
  /api/services  estado de los servicios controlables (oMLX)
  /api/control   POST {"service", "action": start|stop|restart} o
                 {"service": "omlx", "action": "load"|"unload", "model": id} o
                 {"service": "omlx", "action": "clear_cache"}
  /archivos      gestor de archivos (archivos.py; /api/files/*, con contraseña)
  /api/push      avisos de la propia web (avisos.py)
  /api/disks     estado e histórico de desconexiones de discos externos

Además: control de servicios oMLX desde la UI (brew services), muestreador
de historial (cada 30 s), vigilancia de desconexiones de discos externos,
motor de alertas con umbrales (alerts.json, avisos web) y `tailscale
serve` apuntando al nombre MagicDNS con HTTPS (se re-aplica solo si cambia
la IP).

Por defecto se enlaza a la IPv4 de Tailscale (solo red privada del tailnet).
Se puede forzar con DASH_HOST (p. ej. DASH_HOST=0.0.0.0).
Requiere: psutil y cryptography (venv en .venv/)
"""

import ipaddress
import hashlib
import json
import os
import platform
import re
import socket
import socketserver
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psutil

import archivos
import avisos

PORT = int(os.environ.get("DASH_PORT", "8899"))
_FORCED_HOST = os.environ.get("DASH_HOST", "")

_HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(_HERE, "index.html"), encoding="utf-8") as _f:
    HTML = _f.read()
with open(os.path.join(_HERE, "movimiento.js"), "rb") as _f:
    MOVE = _f.read()
# La huella en la dirección permite guardarlo en caché sin servir uno viejo.
HTML = HTML.replace('"/movimiento.js"', '"/movimiento.js?v=%s"'
                    % hashlib.sha256(MOVE).hexdigest()[:10])
with open(os.path.join(_HERE, "sw.js"), "rb") as _f:
    SW = _f.read()


def _files_page():
    """archivos.html con los estilos y utilidades de index.html, para que las
    dos páginas compartan aspecto sin duplicarlo."""
    with open(os.path.join(_HERE, "archivos.html"), encoding="utf-8") as f:
        page = f.read()
    css = HTML[HTML.index("<style>"):HTML.index("</style>")] + "</style>"
    js = "\n".join(re.findall(r"//<comun>\n(.*?)//</comun>", HTML, re.S))
    icon = re.search(r'<link rel="icon".*', HTML)[0]
    return page.replace("<!--ICONO-->", icon).replace("<!--ESTILO-->", css) \
        .replace("/*COMUN*/", js)


FILES_HTML = _files_page()
MANIFEST = json.dumps({
    "name": "Mac Monitor", "short_name": "Mac Monitor", "lang": "es",
    "id": "/", "start_url": "/", "scope": "/", "display": "standalone",
    "background_color": "#dce8f3", "theme_color": "#dce8f3",
    "icons": [{"src": "/apple-touch-icon.png", "sizes": "180x180",
               "type": "image/png"}]})
with open(os.path.join(_HERE, "icon.png"), "rb") as _f:
    ICON = _f.read()


# ---------------------------------------------------------------- utilities

def _tailscale_cli():
    """Ruta del CLI (no está en el PATH de launchd), o ""."""
    return next((p for p in (
        "/usr/local/bin/tailscale", "/opt/homebrew/bin/tailscale",
        "/Applications/Tailscale.app/Contents/MacOS/Tailscale")
        if os.path.exists(p)), "")


def _tailscale(*args, timeout=30):
    """Ejecuta el CLI. Sin TAILSCALE_BE_CLI, bajo launchd el binario de la app
    intenta abrir la interfaz gráfica, no hace nada y aun así devuelve 0."""
    return subprocess.run([_tailscale_cli(), *args], capture_output=True,
                          text=True, timeout=timeout,
                          env={**os.environ, "TAILSCALE_BE_CLI": "1"})


_dns = {"name": "", "ts": 0.0}


def tailscale_name():
    """Nombre HTTPS de este Mac (mac.tailnet.ts.net), o "". Se pregunta a
    Tailscale una vez; si falla, no se reintenta hasta pasados 10 s."""
    now = time.time()
    if not _dns["name"] and now - _dns["ts"] > 10:
        _dns["ts"] = now
        try:
            r = _tailscale("status", "--json", "--peers=false", timeout=5)
            _dns["name"] = json.loads(r.stdout)["Self"]["DNSName"] \
                .rstrip(".").lower()
        except (OSError, ValueError, KeyError, TypeError, AttributeError,
                subprocess.SubprocessError) as e:
            print(f"[macmonitor] nombre de Tailscale: {type(e).__name__}",
                  flush=True)
    return _dns["name"]


def tailscale_ipv4():
    """IPv4 del nodo en el tailnet (rango CGNAT 100.64.0.0/10), o "".

    Se busca en las interfaces de red (utun de Tailscale) en vez de usar
    el CLI `tailscale`, que puede no estar en el PATH bajo launchd.
    """
    try:
        net = ipaddress.ip_network("100.64.0.0/10")
        fallback = ""
        for iface, addrs in psutil.net_if_addrs().items():
            for a in addrs:
                if a.family != socket.AF_INET:
                    continue
                try:
                    if ipaddress.ip_address(a.address) not in net:
                        continue
                except ValueError:
                    continue
                if iface.startswith("utun"):     # interfaz de Tailscale
                    return a.address
                if not fallback:
                    fallback = a.address
        return fallback
    except Exception:
        return ""


def resolve_host():
    if _FORCED_HOST:
        return _FORCED_HOST
    for _ in range(6):          # espera hasta ~30 s a que Tailscale arranque
        ip = tailscale_ipv4()
        if ip:
            return ip
        time.sleep(5)
    return "127.0.0.1"          # sin Tailscale: solo este Mac, nunca la LAN


def _sysctl(key):
    try:
        return subprocess.run(["sysctl", "-n", key],
                              capture_output=True, text=True,
                              timeout=3).stdout.strip()
    except Exception:
        return ""


def vm_stat_compressed():
    """Bytes ocupados por el compresor de memoria (vm_stat)."""
    try:
        r = subprocess.run(["vm_stat"], capture_output=True,
                           text=True, timeout=5)
        m = re.search(r"Pages occupied by compressor:\s+([\d.,]+)", r.stdout)
        if m:
            return int(re.sub(r"[^0-9]", "", m.group(1))) * 16384
    except Exception:
        pass
    return 0


def net_counters():
    """(enviados, recibidos) por Ethernet y Wi-Fi. Sin loopback, que no es red,
    ni utun, que contaría dos veces lo que pasa por Tailscale."""
    nics = [c for n, c in psutil.net_io_counters(pernic=True).items()
            if n.startswith("en")]
    return sum(c.bytes_sent for c in nics), sum(c.bytes_recv for c in nics)


def _parse_gpu(text):
    """Extrae uso, memoria y núcleos de la salida de ioreg; None si no hay."""
    def num(key):
        m = re.search(r'"%s"\s*=\s*(\d+)' % re.escape(key), text)
        return int(m.group(1)) if m else None
    pct = num("Device Utilization %")
    if pct is None:
        return None
    return {"percent": min(pct, 100), "mem_used": num("In use system memory"),
            "cores": num("gpu-core-count")}


def gpu_stats():
    """Uso de la GPU de Apple Silicon según el driver (sin sudo), o None."""
    try:
        return _parse_gpu(subprocess.run(
            ["/usr/sbin/ioreg", "-r", "-d", "1", "-w", "0",
             "-c", "IOAccelerator"],
            capture_output=True, text=True, timeout=3).stdout)
    except (OSError, subprocess.SubprocessError):
        return None


# ---------------------------------------------------------------- collector

class Collector:
    def __init__(self):
        self._lock = threading.Lock()
        self._base = None                     # (ts, cpu_times, net_counters)
        self._net0 = net_counters()
        self._snap = None                     # última respuesta
        self.host = {
            "name": socket.gethostname(),
            "model": _sysctl("hw.model"),
            "chip": _sysctl("machdep.cpu.brand_string"),
            "cores": psutil.cpu_count(),
            "os": platform.mac_ver()[0],
            "ram_total": psutil.virtual_memory().total,
        }

    # -- discos -----------------------------------------------------------
    @staticmethod
    def _disks():
        out = []
        for part in psutil.disk_partitions(all=False):
            mp = part.mountpoint
            if mp == "/":
                label, internal = "Interno", True
            elif mp.startswith("/Volumes/"):
                label = os.path.basename(mp)
                internal = False
                if label == "Recovery":
                    continue
            else:
                continue
            try:
                du = psutil.disk_usage(mp)
            except OSError:
                continue
            # En APFS, df/psutil reportan el uso del snapshot del volumen
            # montado; el uso real del contenedor es total - libre.
            used = du.total - du.free
            out.append({
                "label": label, "mount": mp, "internal": internal,
                "total": du.total, "used": used, "free": du.free,
                "percent": round(used / du.total * 100, 1) if du.total else 0,
            })
        out.sort(key=lambda d: (not d["internal"], -d["total"]))
        return out

    # -- snapshot ----------------------------------------------------------
    def snapshot(self):
        """Métricas en vivo; varios clientes comparten la misma lectura."""
        with self._lock:
            if self._snap is None or time.time() - self._snap["ts"] >= 1:
                self._snap = self._measure()
            return self._snap

    def _rates(self):
        """(ts, % CPU, contadores de red, B/s entrada, B/s salida) desde la
        lectura anterior. psutil.cpu_percent no sirve aquí: guarda su base por
        hilo y cada petición HTTP llega en uno distinto."""
        def read():
            return time.time(), psutil.cpu_times(), net_counters()
        if self._base is None or time.time() - self._base[0] > 10:
            self._base = read()               # base vieja: mide un instante
            time.sleep(0.3)
        t0, c0, n0 = self._base
        t1, c1, n1 = self._base = read()
        total, dt = sum(c1) - sum(c0), max(t1 - t0, 0.001)
        cpu = 100 * (1 - (c1.idle - c0.idle) / total) if total > 0 else 0.0
        return (t1, round(min(max(cpu, 0), 100), 1), n1,
                max(n1[1] - n0[1], 0) / dt, max(n1[0] - n0[0], 0) / dt)

    def _measure(self):
        now, cpu_pct, net_c, rx_rate, tx_rate = self._rates()

        vm = psutil.virtual_memory()
        sw = psutil.swap_memory()
        compressed = vm_stat_compressed()

        mem = {
            "total": vm.total,
            "used": vm.used,
            "available": vm.available,
            "percent": vm.percent,
            "active": vm.active,
            "inactive": vm.inactive,
            "wired_compressed": vm.wired + compressed,
            "free": vm.free,
            "swap_used": sw.used,
            "swap_total": sw.total,
        }

        load1, load5, load15 = os.getloadavg()
        cpu = {
            "percent": cpu_pct,
            "load1": load1, "load5": load5, "load15": load15,
        }

        net = {
            "rx_rate": rx_rate, "tx_rate": tx_rate,
            # macOS reinicia estos contadores cada 4 GB: solo es fiable lo
            # acumulado desde que arrancó este proceso.
            "rx_total": max(net_c[1] - self._net0[1], 0),
            "tx_total": max(net_c[0] - self._net0[0], 0),
        }

        # procesos por memoria
        procs = []
        for p in psutil.process_iter(["pid", "name", "memory_info"]):
            try:
                mi = p.info.get("memory_info")
                if mi is None:
                    continue
                procs.append({"pid": p.info["pid"],
                              "name": p.info.get("name") or "?",
                              "rss": mi.rss})
            except (psutil.NoSuchProcess, psutil.AccessDenied,
                    psutil.ZombieProcess):
                continue
        procs.sort(key=lambda x: x["rss"], reverse=True)

        return {
            "ts": now,
            "boot": psutil.boot_time(),
            "host": self.host,
            "cpu": cpu,
            "gpu": gpu_stats(),
            "mem": mem,
            "disks": self._disks(),
            "net": net,
            "procs": procs[:8],
        }


# ---------------------------------------------------------------- historial

DB_PATH = os.environ.get("DASH_DB", os.path.join(_HERE, "history.db"))
ALERTS_PATH = os.path.join(_HERE, "alerts.json")
HIST_INTERVAL = 30                     # segundos entre muestras
HIST_RETENTION = 7 * 86400             # se conservan 7 días
HIST_PRUNE_EVERY = 6 * 3600            # limpieza cada 6 h
# rango -> (ventana en segundos, bucket en segundos)
HIST_RANGES = {"1h": (3600, 30), "24h": (86400, 300), "7d": (7 * 86400, 1800)}


def _db():
    con = sqlite3.connect(DB_PATH, timeout=5)
    con.execute("PRAGMA journal_mode=WAL")
    return con


def history_init():
    con = _db()
    con.execute("""CREATE TABLE IF NOT EXISTS samples(
        ts REAL NOT NULL, cpu REAL, load1 REAL,
        ram_pct REAL, ram_used INT,
        disk_pct REAL, disk_used INT, disk_total INT,
        rx REAL, tx REAL)""")
    cols = {r[1] for r in con.execute("PRAGMA table_info(samples)")}
    if "gpu" not in cols:                 # bases anteriores a la GPU
        con.execute("ALTER TABLE samples ADD COLUMN gpu REAL")
    con.execute("CREATE INDEX IF NOT EXISTS ix_samples_ts ON samples(ts)")
    con.execute("""CREATE TABLE IF NOT EXISTS disk_events(
        id INTEGER PRIMARY KEY, ts REAL NOT NULL,
        vol TEXT NOT NULL, event TEXT NOT NULL)""")
    con.execute("CREATE TABLE IF NOT EXISTS external_disks("
                "vol TEXT PRIMARY KEY)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_disk_events_ts"
                " ON disk_events(ts)")
    con.commit()
    con.close()


def history_query(rng):
    """Puntos promediados de un rango; None si el rango es desconocido."""
    spec = HIST_RANGES.get(rng)
    if not spec:
        return None
    span, step = spec
    con = _db()
    try:
        # CAST a entero antes de dividir: con floats el redondeo rompe los
        # buckets (cada muestra caería en el suyo propio).
        rows = con.execute(
            "SELECT CAST(ts/? AS INTEGER)*? AS b, AVG(cpu), AVG(load1),"
            " AVG(ram_pct), AVG(ram_used), AVG(disk_pct), AVG(disk_used),"
            " AVG(disk_total), AVG(rx), AVG(tx), COUNT(*),"
            " AVG(gpu) FROM samples"
            " WHERE ts >= ? GROUP BY b ORDER BY b",
            (step, step, time.time() - span)).fetchall()
    finally:
        con.close()
    return {"step": step, "points": [{
        "t": int(r[0]),
        "cpu": round(r[1], 1), "load": round(r[2], 2),
        "ram": round(r[3], 1), "ram_used": int(r[4]),
        "disk": round(r[5], 1), "disk_used": int(r[6]),
        "disk_total": int(r[7]),
        "rx": round(r[8], 1), "tx": round(r[9], 1),
        "n": int(r[10]),
        "gpu": None if r[11] is None else round(r[11], 1),
    } for r in rows]}


class HistorySampler(threading.Thread):
    """Registra una muestra cada HIST_INTERVAL segundos en SQLite."""

    def __init__(self):
        super().__init__()
        self.daemon = True
        self._last_net = None

    def run(self):
        # Bases de CPU y red; aquí porque psutil guarda la de CPU por hilo.
        psutil.cpu_percent(interval=None)
        self._last_net = (time.time(), *net_counters())
        engine = AlertEngine()
        last_prune = time.time()
        while True:
            time.sleep(HIST_INTERVAL)
            vals = None
            try:
                vals = self._sample()
            except Exception as e:             # noqa: BLE001
                print(f"[macmonitor] history: {e}", flush=True)
            if vals:
                try:
                    engine.check(vals[0], vals[1], _load_alert_cfg())
                except Exception as e:         # noqa: BLE001
                    print(f"[macmonitor] alerts: {e}", flush=True)
            if time.time() - last_prune > HIST_PRUNE_EVERY:
                last_prune = time.time()
                try:
                    self._prune()
                except Exception as e:         # noqa: BLE001
                    print(f"[macmonitor] history prune: {e}", flush=True)

    def _sample(self):
        now = time.time()
        vm = psutil.virtual_memory()
        du = psutil.disk_usage("/")
        used = du.total - du.free             # misma corrección APFS
        disk_pct = round(used / du.total * 100, 1) if du.total else 0.0
        sent, recv = net_counters()
        rx = tx = 0.0
        if self._last_net is not None:
            ts0, s0, r0 = self._last_net
            dt = max(now - ts0, 0.001)
            rx = max(recv - r0, 0) / dt
            tx = max(sent - s0, 0) / dt
        self._last_net = (now, sent, recv)
        gpu = gpu_stats()
        con = _db()
        try:
            con.execute("INSERT INTO samples (ts, cpu, load1, ram_pct,"
                        " ram_used, disk_pct, disk_used, disk_total, rx, tx,"
                        " gpu) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (now, psutil.cpu_percent(interval=None),
                         os.getloadavg()[0], vm.percent, vm.used,
                         disk_pct, used, du.total, rx, tx,
                         gpu["percent"] if gpu else None))
            con.commit()
        finally:
            con.close()
        return vm.percent, disk_pct

    def _prune(self):
        con = _db()
        try:
            con.execute("DELETE FROM samples WHERE ts < ?",
                        (time.time() - HIST_RETENTION,))
            con.commit()
        finally:
            con.close()


# ------------------------------------------------- vigilancia de discos

# Cada DISK_WATCH_INTERVAL segundos se mira qué almacenamiento externo hay
# conectado; cuando uno desaparece o aparece se registra un evento en la tabla
# disk_events. El histórico no se purga: las filas son diminutas y permiten
# contar desconexiones a largo plazo. La tabla external_disks recuerda qué
# nombres son discos de verdad (hay eventos antiguos de imágenes de disco).
DISK_WATCH_INTERVAL = 5
DISK_FORGET = 30 * 86400                  # deja de listarse tras 30 días fuera


def disks_status():
    """Discos externos: si están conectados ahora y su histórico."""
    cur = set(archivos.external_volumes())
    con = _db()
    try:
        known = {r[0] for r in con.execute("SELECT vol FROM external_disks")}
        rows = con.execute(
            "SELECT vol, COUNT(*), SUM(event = 'disconnect'),"
            " MAX(CASE WHEN event = 'disconnect' THEN ts END),"
            " MAX(CASE WHEN event = 'connect' THEN ts END)"
            " FROM disk_events GROUP BY vol").fetchall()
        recent = con.execute(
            "SELECT ts, vol, event FROM disk_events"
            " ORDER BY ts DESC").fetchall()
    finally:
        con.close()
    vols = {r[0]: {"name": r[0], "mounted": r[0] in cur,
                   "events": r[1], "disconnects": r[2] or 0,
                   "last_disconnect": r[3], "last_connect": r[4]}
            for r in rows if r[0] in known}
    for name in cur - set(vols):          # recién conectado, sin eventos
        vols[name] = {"name": name, "mounted": True, "events": 0,
                      "disconnects": 0, "last_disconnect": None,
                      "last_connect": None}
    old = time.time() - DISK_FORGET
    order = sorted((v for v in vols.values()
                    if v["mounted"] or (v["last_disconnect"] or 0) > old),
                   key=lambda v: (-v["disconnects"], v["name"]))
    return {"volumes": order,
            "recent": [{"ts": r[0], "vol": r[1], "event": r[2]}
                       for r in recent if r[1] in known][:20]}


def forget_disk(name):
    """Deja de mostrar un disco que ya no se usa. Su histórico se conserva y,
    si se vuelve a conectar, DiskWatcher lo apunta otra vez."""
    if name in archivos.external_volumes():
        return 409, {"error": "ese disco está conectado"}
    con = _db()
    try:
        n = con.execute("DELETE FROM external_disks WHERE vol = ?",
                        (name,)).rowcount
        con.commit()
    finally:
        con.close()
    return (200, {"ok": True}) if n else (404, {"error": "disco desconocido"})


class DiskWatcher(threading.Thread):
    """Registra desconexiones y conexiones de almacenamiento externo."""

    def __init__(self):
        super().__init__()
        self.daemon = True
        self._state = None                # None = línea base pendiente
        self._pending = []                # avisos (vol, evento, ts) por enviar
        self._retry_at = 0.0

    def run(self):
        while True:
            time.sleep(DISK_WATCH_INTERVAL)
            try:
                self._check()
                self._flush()
            except Exception as e:             # noqa: BLE001
                print(f"[macmonitor] diskwatch: {e}", flush=True)

    def _record(self, con, ts, vol, event):
        con.execute("INSERT INTO disk_events (ts, vol, event) VALUES (?,?,?)",
                    (ts, vol, event))

    def _flush(self):
        """Envía en orden los avisos pendientes; si falla, reintenta en 30 s."""
        if not self._pending or time.time() < self._retry_at:
            return
        cfg = _load_alert_cfg()
        if not cfg.get("enabled", True):
            self._pending.clear()
            return
        while self._pending:
            vol, event, ts = self._pending[0]
            at = time.strftime("%H:%M", time.localtime(ts))
            if event == "disconnect":
                con = _db()
                try:
                    n = con.execute(
                        "SELECT COUNT(*) FROM disk_events"
                        " WHERE vol=? AND event='disconnect'",
                        (vol,)).fetchone()[0]
                finally:
                    con.close()
                title = f"⚠ Desconectado: {vol}"
                body = (f"A las {at} · {n} "
                        f"{'desconexión' if n == 1 else 'desconexiones'}"
                        f" en total")
            else:
                title, body = f"✓ Conectado: {vol}", f"A las {at}"
            if not _notify(title, body):
                self._retry_at = time.time() + 30
                return
            self._pending.pop(0)

    def _check(self):
        now = time.time()
        cur = set(archivos.external_volumes())
        con = _db()
        notify = []                    # transiciones a avisar tras el commit
        try:
            if cur != self._state:
                con.executemany("INSERT OR IGNORE INTO external_disks VALUES (?)",
                                [(v,) for v in cur])
            if self._state is None:
                # Línea base tras un arranque: reconcilia con el último evento
                # guardado (el servidor pudo reiniciarse con un disco ya
                # desconectado) y toma referencia de lo que está montado.
                # Sin push: el evento pudo ocurrir hace horas.
                last = dict(con.execute(
                    "SELECT vol, event FROM disk_events de"
                    " WHERE ts = (SELECT MAX(ts) FROM disk_events"
                    "             WHERE vol = de.vol)").fetchall())
                known = {r[0] for r in
                         con.execute("SELECT vol FROM external_disks")}
                for vol, ev in last.items():
                    if vol in known and (ev == "connect") != (vol in cur):
                        self._record(con, now, vol,
                                     "disconnect" if ev == "connect"
                                     else "connect")
                for vol in cur - set(last):
                    self._record(con, now, vol, "connect")
                self._state = cur
                con.commit()
                return
            for vol in sorted(self._state - cur):
                self._record(con, now, vol, "disconnect")
                print(f"[macmonitor] disco desconectado: {vol}", flush=True)
                notify.append((vol, "disconnect", now))
            for vol in sorted(cur - self._state):
                self._record(con, now, vol, "connect")
                print(f"[macmonitor] disco conectado: {vol}", flush=True)
                notify.append((vol, "connect", now))
            if cur != self._state:
                con.commit()
            self._state = cur
        finally:
            con.close()
        self._pending += notify


# ---------------------------------------------------------------- alertas

ALERT_DEFAULTS = {"enabled": True,
                  "ram_high": 90, "ram_recover": 80,
                  "disk_free_low": 10, "disk_free_recover": 15}

_ALERT_NUM = ("ram_high", "ram_recover", "disk_free_low", "disk_free_recover")


def _load_alert_cfg():
    """Lee alerts.json en cada muestra (editable sin reiniciar)."""
    cfg = dict(ALERT_DEFAULTS)
    try:
        with open(ALERTS_PATH, encoding="utf-8") as f:
            cfg.update(json.load(f))
    except (OSError, ValueError, TypeError) as e:
        print(f"[macmonitor] alerts.json no se pudo leer: {e}", flush=True)
    for k in _ALERT_NUM:                     # tolera basura en el JSON
        try:
            cfg[k] = float(cfg[k])
        except (TypeError, ValueError):
            cfg[k] = ALERT_DEFAULTS[k]
    return cfg


def _notify(title, body="Mac Monitor"):
    """Avisa a los dispositivos que activaron los avisos en la web. False
    (reintentar) solo si había a quién avisar y no llegó a nadie: así no se
    repite en los que sí."""
    sent, failed = avisos.send(title, body)
    print(f"[macmonitor][alerta] {title} ({sent} enviados, {failed} fallos)",
          flush=True)
    return sent > 0 or not failed


class AlertEngine:
    """Alertas con histéresis: salta al cruzar el umbral y se recupera
    por debajo (RAM salta al 90 %, se recupera al 80 %). Sin
    dispositivos con avisos, solo deja registro en el log."""

    def __init__(self):
        self.fired = {}

    def check(self, ram_pct, disk_pct, cfg):
        if not cfg.get("enabled", True):
            return
        free_pct = 100.0 - disk_pct
        rules = {
            "ram": (ram_pct >= cfg["ram_high"],
                    ram_pct < cfg["ram_recover"],
                    f"RAM al {ram_pct:.0f}% (límite {cfg['ram_high']:.0f}%)",
                    f"RAM normalizada ({ram_pct:.0f}%)"),
            "disk": (free_pct <= cfg["disk_free_low"],
                     free_pct >= cfg["disk_free_recover"],
                     f"Disco interno al {disk_pct:.0f}% "
                     f"({free_pct:.0f}% libres)",
                     f"Disco interno recuperado ({free_pct:.0f}% libres)"),
        }
        for key, (fire, ok, fire_msg, ok_msg) in rules.items():
            was = self.fired.get(key, False)
            # El estado solo cambia si el push salió: si falla la red se
            # reintenta en la siguiente muestra.
            if fire and not was:
                self.fired[key] = _notify("⚠ " + fire_msg)
            elif ok and was:
                self.fired[key] = not _notify("✓ " + ok_msg)


# ------------------------------------------------- control de servicios

# Servicios que la UI puede arrancar / detener / reiniciar. Todos se
# gestionan con `brew services` (launchd, dominio gui del usuario), así
# que el estado se lee de launchctl y de un sondeo TCP al puerto.
_SERVICES = {
    "omlx": {"label": "oMLX", "formula": "omlx",
             "daemon": "sh.brew.omlx", "port": 8000},
}
OMLX_SETTINGS = os.path.expanduser("~/.omlx/settings.json")
_CONTROL_ACTIONS = ("start", "stop", "restart")
LOAD_TIMEOUT = 240                        # un modelo grande tarda en leerse
_control_lock = threading.Lock()          # una operación a la vez
_brew_cache = ""


def _brew_path():
    """Ruta de brew (el PATH de launchd no incluye /opt/homebrew/bin)."""
    global _brew_cache
    if not _brew_cache:
        for p in ("/opt/homebrew/bin/brew", "/usr/local/bin/brew"):
            if os.path.isfile(p) and os.access(p, os.X_OK):
                _brew_cache = p
                break
    return _brew_cache


def _omlx_address(cfg):
    host = cfg["server"]["host"]
    if host in ("", "0.0.0.0", "::"):
        host = "127.0.0.1"
    return host, int(cfg["server"]["port"])


def _omlx(path, method="GET", timeout=None):
    """Petición al API de oMLX. La clave se lee de su propia configuración en
    cada llamada; nunca se guarda, se registra ni se envía al navegador."""
    with open(OMLX_SETTINGS, encoding="utf-8") as f:
        cfg = json.load(f)
    host, port = _omlx_address(cfg)
    req = urllib.request.Request(
        f"http://{host}:{port}{path}", method=method,
        headers={"Authorization": "Bearer " + (cfg["auth"]["api_key"] or "")})
    with urllib.request.urlopen(req, timeout=timeout or (30 if method == "POST" else 4)) as r:
        return json.load(r)


_last_models = []         # última lista vista, para cuando oMLX está detenido


def _requests_by_model():
    """{modelo: (peticiones en curso, en cola)}; vacío si oMLX no lo da."""
    try:
        return {m["id"]: (m.get("active_requests") or 0,
                          m.get("waiting_requests") or 0)
                for m in _omlx("/admin/api/activity")["active_models"]["models"]}
    except (OSError, ValueError, KeyError, TypeError):
        return {}                         # sin indicador, pero con lista


def installed_models():
    """Modelos instalados en oMLX, primero los que están en RAM. `bytes` es lo
    que ocupan o, si no están cargados, lo que oMLX estima que ocuparían."""
    global _last_models
    reqs = _requests_by_model()
    _last_models = sorted(
        ({"id": m["id"],
          "bytes": m.get("actual_size") or m.get("resident_estimated_size"),
          "loaded": bool(m.get("loaded")),
          "loading": bool(m.get("is_loading")),
          "helper": bool(m.get("is_helper")),
          "active": reqs.get(m["id"], (0, 0))[0],
          "waiting": reqs.get(m["id"], (0, 0))[1],
          "last_access": m.get("last_access")}
         for m in _omlx("/v1/models/status")["models"]
         # Ocultos en oMLX y auxiliares: solo si están gastando RAM.
         if m.get("loaded") or m.get("is_loading")
         or not (m.get("is_hidden") or m.get("is_helper"))),
        key=lambda m: (not (m["loaded"] or m["loading"]), m["helper"],
                       m["id"].lower()))
    return _last_models


def load_model(model_id):
    """Carga un modelo instalado en RAM; (código, respuesta). Espera a que
    termine. oMLX decide si antes tiene que retirar otro modelo inactivo."""
    try:
        if model_id not in [m["id"] for m in installed_models()]:
            return 400, {"error": "ese modelo no está instalado"}
        _omlx("/v1/models/%s/load" % urllib.parse.quote(model_id, safe=""),
              "POST", timeout=LOAD_TIMEOUT)
    except urllib.error.HTTPError as e:
        print(f"[macmonitor] control: cargar {model_id} → {e.code}", flush=True)
        return 502, {"error": {
            507: "no cabe en la RAM disponible",
            409: "oMLX está ocupado con otro modelo; prueba en un momento",
        }.get(e.code, f"oMLX respondió con el error {e.code}")}
    except TimeoutError:                  # oMLX sigue cargando por su cuenta
        return 200, {"ok": True, "pending": True}
    except (OSError, ValueError, KeyError) as e:
        print(f"[macmonitor] load: {type(e).__name__}", flush=True)
        return 502, {"error": "no se pudo hablar con oMLX"}
    print(f"[macmonitor] control: cargar {model_id} → ok", flush=True)
    return 200, {"ok": True, "pending": False}


def unload_model(model_id):
    """Libera un modelo de la RAM; (código, respuesta). No borra archivos."""
    try:
        if model_id not in [m["id"] for m in installed_models()
                            if m["loaded"]]:
            return 400, {"error": "ese modelo ya no está en RAM"}
        out = _omlx("/v1/models/%s/unload"
                    % urllib.parse.quote(model_id, safe=""), "POST")
    except urllib.error.HTTPError as e:
        return 502, {"error": f"oMLX respondió con el error {e.code}"}
    except (OSError, ValueError, KeyError) as e:
        print(f"[macmonitor] unload: {type(e).__name__}", flush=True)
        return 502, {"error": "no se pudo hablar con oMLX"}
    print(f"[macmonitor] control: liberar {model_id} → {out.get('status')}",
          flush=True)
    return 200, {"ok": True, "pending": out.get("status") == "unloading"}


def _cache_dir():
    """Carpeta de la caché en disco de oMLX, según su configuración."""
    with open(OMLX_SETTINGS, encoding="utf-8") as f:
        path = json.load(f).get("cache", {}).get("ssd_cache_dir")
    return os.path.realpath(os.path.expanduser(
        path or os.path.join(os.path.dirname(OMLX_SETTINGS), "cache")))


def _cache_bytes(root):
    """Lo que ocupan los archivos que oMLX borra al vaciar su caché: bloques
    (carpetas 0-f) y _gdn_sidecars. No cuenta lo que esa orden conserva."""
    os.stat(root)                         # disco desconectado = error, no 0
    total = 0
    for sub in [*"0123456789abcdef", "_gdn_sidecars"]:
        for folder, _, files in os.walk(os.path.join(root, sub)):
            for name in files:
                if name.endswith(".safetensors"):
                    try:
                        total += os.lstat(os.path.join(folder, name)).st_size
                    except FileNotFoundError:
                        pass              # oMLX la acaba de retirar
    return total


_cache_seen = {"ts": 0.0, "info": None}   # la web pregunta cada 2 s


def cache_info(fresh=False):
    """{"bytes", "volume"} de la caché en disco; None si no se puede leer.
    `volume` es el disco externo donde está, o None si es el interno."""
    if fresh or time.time() - _cache_seen["ts"] > 20:
        try:
            root = _cache_dir()
            parts = root.split(os.sep)
            info = {"bytes": _cache_bytes(root),
                    "volume": parts[2] if parts[1] == "Volumes" else None}
        except (OSError, ValueError, AttributeError, TypeError):
            info = None
        _cache_seen.update(ts=time.time(), info=info)
    return _cache_seen["info"]


def clear_cache():
    """Vacía la caché en disco con la orden del propio oMLX, que así no se
    queda con un índice de archivos borrados; (código, respuesta)."""
    before = cache_info(fresh=True)
    if before is None:
        return 502, {"error": "no se encuentra la caché; ¿está conectado el disco?"}
    try:
        now = _omlx("/admin/api/activity")["active_models"]
        if now["total_active_requests"] or now["total_waiting_requests"]:
            return 409, {"error": "oMLX está respondiendo; prueba cuando termine"}
        _omlx("/admin/api/ssd-cache/clear", "POST", timeout=90)
    except urllib.error.HTTPError as e:
        print(f"[macmonitor] control: vaciar caché → {e.code}", flush=True)
        return 502, {"error": f"oMLX respondió con el error {e.code}"}
    except TimeoutError:                  # oMLX sigue borrando por su cuenta
        return 200, {"ok": True, "pending": True}
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(f"[macmonitor] vaciar caché: {type(e).__name__}", flush=True)
        return 502, {"error": "no se pudo hablar con oMLX"}
    after = cache_info(fresh=True)
    freed = max(0, before["bytes"] - after["bytes"]) if after else None
    print(f"[macmonitor] control: vaciar caché → {freed} bytes", flush=True)
    return 200, {"ok": True, "pending": False, "freed": freed}


def services_status():
    """Estado de cada servicio: si su puerto responde (sondeo TCP de 1 s)
    y el estado del job en launchd."""
    out = {}
    for key, svc in _SERVICES.items():
        host, port, installed = "127.0.0.1", svc["port"], True
        if key == "omlx":                 # su dirección la dice su configuración
            try:
                with open(OMLX_SETTINGS, encoding="utf-8") as f:
                    host, port = _omlx_address(json.load(f))
            except FileNotFoundError:
                installed = False         # este Mac no tiene oMLX
            except (OSError, ValueError, KeyError, TypeError):
                pass
        listening = False
        try:
            with socket.create_connection((host, port), timeout=1):
                listening = True
        except OSError:
            pass
        state = "stopped"                 # job no cargado = detenido
        try:
            r = subprocess.run(["launchctl", "print",
                                "gui/%d/%s" % (os.getuid(), svc["daemon"])],
                               capture_output=True, text=True, timeout=5)
            if r.returncode == 0:
                m = re.search(r"^\s*state = (.+)$", r.stdout, re.M)
                state = m.group(1).strip() if m else "unknown"
        except Exception:                             # noqa: BLE001
            pass
        out[key] = {"label": svc["label"], "port": port,
                    "installed": installed, "listening": listening, "service": state}
    models = [{**m, "loaded": False, "loading": False, "active": 0,
               "waiting": 0} for m in _last_models]
    if out["omlx"]["listening"]:
        try:
            models = installed_models()
        except (OSError, ValueError, KeyError) as e:
            print(f"[macmonitor] modelos: {type(e).__name__}", flush=True)
            models = None                 # None = no se pudo consultar
    return {"services": out, "models": models,
            "cache": cache_info() if out["omlx"]["installed"] else None}


# ---------------------------------------------------------------- HTTP

class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64      # con 5, varias pestañas a la vez se cortaban

    def server_bind(self):
        # HTTPServer resuelve aquí el nombre DNS de la IP: puede bloquear el
        # arranque más de 30 s y no se usa para nada.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class Handler(BaseHTTPRequestHandler):
    server_version = "MacMonitor/1.0"
    collector = None

    def _host_ok(self):
        """Solo nombres propios: bloquea DNS rebinding desde otras webs."""
        host = (self.headers.get("Host") or "").lower()
        name = host.rsplit(":", 1)[0]
        if _FORCED_HOST or name in ("localhost", "127.0.0.1") \
                or name == tailscale_ipv4() \
                or name.endswith(".ts.net") and name == tailscale_name():
            return True
        self._json(403, {"error": "host no permitido"})
        return False

    def do_GET(self):
        if not self._host_ok():
            return
        url = urllib.parse.urlsplit(self.path)
        if url.path in ("/", "/index.html"):
            self._send(200, "text/html; charset=utf-8",
                       HTML.encode("utf-8"), "no-cache")
            return
        if url.path in ("/apple-touch-icon.png", "/favicon.ico"):
            self._send(200, "image/png", ICON, "max-age=86400")
            return
        if url.path == "/archivos":
            self._send(200, "text/html; charset=utf-8",
                       FILES_HTML.encode("utf-8"), "no-cache")
            return
        if url.path == "/sw.js":
            self._send(200, "text/javascript; charset=utf-8", SW, "no-cache")
            return
        if url.path == "/movimiento.js":
            self._send(200, "text/javascript; charset=utf-8", MOVE,
                       "max-age=31536000, immutable")
            return
        if url.path == "/manifest.webmanifest":
            self._send(200, "application/manifest+json", MANIFEST.encode(),
                       "no-cache")
            return
        if url.path.startswith("/api/files/"):
            archivos.handle(self, url)
            return
        rng = urllib.parse.parse_qs(url.query).get("range", ["24h"])[0]
        route = {
            "/api/metrics": lambda: self.collector.snapshot(),
            "/api/history": lambda: history_query(rng),
            "/api/services": services_status,
            "/api/disks": disks_status,
            "/api/push": lambda: {"key": avisos.public_key()
                                  if avisos.AVAILABLE else None},
        }.get(url.path)
        if not route:
            self._json(404, {"error": "no encontrado"})
            return
        try:
            data = route()
        except Exception as e:                         # noqa: BLE001
            self._json(500, {"error": str(e)})
            return
        if data is None:
            self._json(400, {"error": "range debe ser 1h, 24h o 7d"})
        else:
            self._json(200, data)

    def do_PUT(self):
        url = urllib.parse.urlsplit(self.path)
        if not self._host_ok():
            return
        if url.path == "/api/files/upload":
            archivos.handle(self, url)
        else:
            self._json(404, {"error": "no encontrado"})

    def _push(self, d):
        """Activa, desactiva o prueba los avisos de un dispositivo."""
        if not avisos.AVAILABLE:
            self._json(501, {"error": "falta instalar cryptography"})
        elif d.get("action") == "on" and isinstance(d.get("sub"), dict):
            ok = avisos.subscribe(d["sub"])
            self._json(200 if ok else 400, {"ok": True} if ok else
                       {"error": "este navegador no es compatible"})
        elif d.get("action") == "off":
            avisos.unsubscribe(d.get("endpoint"))
            self._json(200, {"ok": True})
        elif d.get("action") == "test" and d.get("endpoint"):
            sent, _ = avisos.send("✓ Avisos activados",
                                  "Así te avisará tu Mac.", d["endpoint"])
            self._json(200 if sent else 502, {"ok": True} if sent else
                       {"error": "el servicio de avisos no lo aceptó"})
        else:
            self._json(400, {"error": "acción no válida"})

    def do_POST(self):
        if not self._host_ok():
            return
        path = self.path.split("?", 1)[0]
        if path.startswith("/api/files/"):
            archivos.handle(self, urllib.parse.urlsplit(self.path))
            return
        if path not in ("/api/control", "/api/push", "/api/disks"):
            self._send(404, "text/plain; charset=utf-8",
                       b"no encontrado", "no-store")
            return
        # Solo JSON: un formulario de otra web solo sabe enviar
        # urlencoded/multipart/text-plain, y un fetch con application/json
        # fuerza un preflight OPTIONS que este servidor no responde → así
        # se bloquea el CSRF sin necesidad de tokens.
        ctype = (self.headers.get("Content-Type") or "") \
            .split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            self._send(415, "application/json",
                       b'{"error": "Content-Type debe ser application/json"}',
                       "no-store")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if not 0 < length <= 2048:
            self._send(400, "application/json",
                       '{"error": "cuerpo no válido"}'.encode("utf-8"),
                       "no-store")
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._send(400, "application/json",
                       '{"error": "JSON no válido"}'.encode("utf-8"),
                       "no-store")
            return
        if not isinstance(payload, dict):
            self._send(400, "application/json",
                       '{"error": "JSON no válido"}'.encode("utf-8"),
                       "no-store")
            return
        if path == "/api/push":
            self._push(payload)
            return
        if path == "/api/disks":
            name = payload.get("name")
            if payload.get("action") != "forget" or not isinstance(name, str):
                self._json(400, {"error": "acción no permitida"})
                return
            self._json(*forget_disk(name))
            return
        svc = _SERVICES.get(str(payload.get("service")))
        action = payload.get("action")
        model = payload.get("model")
        on_model = {"load": load_model, "unload": unload_model}.get(
            action if isinstance(action, str) and isinstance(model, str) else "")
        if not svc or not (on_model or action == "clear_cache"
                           or action in _CONTROL_ACTIONS):
            self._send(400, "application/json",
                       '{"error": "servicio o acción no permitida"}'
                       .encode("utf-8"), "no-store")
            return
        if not _control_lock.acquire(blocking=False):
            self._send(409, "application/json",
                       '{"error": "otra operación en curso"}'
                       .encode("utf-8"), "no-store")
            return
        try:
            if on_model:
                self._json(*on_model(model))
                return
            if action == "clear_cache":
                self._json(*clear_cache())
                return
            brew = _brew_path()
            if not brew:
                raise RuntimeError("brew no encontrado en el sistema")
            env = dict(os.environ)
            env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:" + \
                env.get("PATH", "")
            r = subprocess.run([brew, "services", action, svc["formula"]],
                               capture_output=True, text=True, timeout=90,
                               env=env)
            out = ((r.stdout or "") + (r.stderr or "")).strip()
            last = out.splitlines()[-1].strip() if out else ""
            print("[macmonitor] control: %s %s → rc=%d%s" %
                  (svc["formula"], action, r.returncode,
                   " · " + last if last else ""), flush=True)
            ok = r.returncode == 0
            self._send(200 if ok else 500, "application/json; charset=utf-8",
                       json.dumps({"ok": ok, "service": payload["service"],
                                   "action": action,
                                   "detail": last}).encode("utf-8"),
                       "no-store")
        except subprocess.TimeoutExpired:
            self._send(504, "application/json",
                       '{"error": "brew no respondió en 90 s"}'
                       .encode("utf-8"), "no-store")
        except Exception as e:                         # noqa: BLE001
            self._send(500, "application/json",
                       json.dumps({"error": str(e)}).encode(), "no-store")
        finally:
            _control_lock.release()

    def _json(self, code, data):
        self._send(code, "application/json; charset=utf-8",
                   json.dumps(data).encode("utf-8"), "no-store")

    def _send(self, code, ctype, body, cache):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):                 # silencio en consola
        pass


# ---------------------------------------------------------------- serve

_serve = {"done": False, "err": "", "ts": 0.0}


def ensure_serve():
    """Apunta `tailscale serve` (HTTPS 443 → nombre MagicDNS) al loopback
    donde el servidor también escucha. tailscaled no puede alcanzar la IP
    Tailscale del propio nodo (la conexión no entra), por eso el destino
    es siempre 127.0.0.1. Es idempotente: repetir el comando reemplaza la
    configuración. Reintenta cada minuto hasta lograrlo (p. ej. si al
    arrancar el Mac Tailscale aún no estaba listo)."""
    if _serve["done"] or _FORCED_HOST or "DASH_PORT" in os.environ:
        return                            # una instancia de prueba no la toca
    if not _tailscale_cli():
        return
    try:
        r = _tailscale("serve", "--bg", f"http://127.0.0.1:{PORT}")
        out = ((r.stdout or "") + (r.stderr or "")).strip()
        if r.returncode == 0:
            _serve["done"] = True
            print(f"[macmonitor] tailscale serve: HTTPS 443 → "
                  f"http://127.0.0.1:{PORT} (MagicDNS)", flush=True)
            return
        msg = out.splitlines()[0] if out else f"rc={r.returncode}"
    except Exception as e:                 # noqa: BLE001
        msg = str(e)
    now = time.time()
    if msg != _serve["err"] or now - _serve["ts"] > 600:
        print(f"[macmonitor] tailscale serve falló: {msg} (reintentando)",
              flush=True)
    _serve["err"], _serve["ts"] = msg, now


# ---------------------------------------------------------------- watchdog

def _ip_watchdog(bound_host):
    """Si aparece o cambia la IP de Tailscale, termina para que launchd
    reinicie el servidor y re-enlace (p. ej. si al arrancar el Mac Tailscale
    aún no estaba conectado y se quedó solo en 127.0.0.1)."""
    while True:
        time.sleep(60)
        ensure_serve()                     # reintenta si falló al arrancar
        ip = tailscale_ipv4()
        if ip and ip != bound_host:
            print(f"[macmonitor] IP de Tailscale "
                  f"({bound_host} -> {ip}); reiniciando", flush=True)
            os._exit(1)


# ---------------------------------------------------------------- main

def main():
    host = resolve_host()
    Handler.collector = Collector()
    httpd = Server((host, PORT), Handler)

    # También en loopback: `tailscale serve` diala 127.0.0.1 (no alcanza la
    # IP Tailscale del propio nodo). Best-effort: si el puerto ya está tomado
    # en loopback por otra cosa, el servidor principal sigue funcionando.
    if host not in ("127.0.0.1", "::1", "localhost", "0.0.0.0"):
        try:
            loop = Server(("127.0.0.1", PORT), Handler)
            threading.Thread(target=loop.serve_forever, daemon=True).start()
        except OSError as e:
            print(f"[macmonitor] loopback:{PORT} no disponible: {e}",
                  flush=True)

    history_init()
    HistorySampler().start()
    DiskWatcher().start()
    threading.Thread(target=archivos.probe, daemon=True).start()

    if not _FORCED_HOST:
        threading.Thread(target=_ip_watchdog, args=(host,),
                         daemon=True).start()
    ensure_serve()

    print(f"[macmonitor] escuchando en http://{host}:{PORT}/", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()