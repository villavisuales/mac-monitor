"""Pruebas de avisos, discos, GPU y acceso. No envían pushes ni tocan history.db.
Uso: .venv/bin/python -m unittest test_server"""
import io
import json
import os
import re
import plistlib
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from unittest import mock

import archivos
import avisos
import server as s

NOTIFY = s._notify                          # el de verdad: Base lo sustituye


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.sent, self.online = [], True

        def push(title, body=""):
            if self.online:
                self.sent.append(title)
            return self.online
        cfg = dict(s.ALERT_DEFAULTS)
        for k, v in {"DB_PATH": os.path.join(tmp.name, "t.db"),
                     "_notify": push,
                     "_load_alert_cfg": lambda: dict(cfg)}.items():
            p = mock.patch.object(s, k, v)
            p.start()
            self.addCleanup(p.stop)
        # Nunca los dispositivos, la contraseña ni las carpetas reales.
        for m, k, v in ((avisos, "PATH", os.path.join(tmp.name, "av.json")),
                        (archivos, "PATH", os.path.join(tmp.name, "ar.json")),
                        (archivos, "roots", lambda: {})):
            p = mock.patch.object(m, k, v)
            p.start()
            self.addCleanup(p.stop)


class Alertas(Base):
    def test_umbral_e_histeresis(self):
        e, cfg = s.AlertEngine(), s.ALERT_DEFAULTS
        for ram in (89, 90, 95, 85, 79, 79):
            e.check(ram, 50, cfg)
        self.assertEqual([t[0] for t in self.sent], ["⚠", "✓"])

    def test_reintenta_si_falla_el_envio(self):
        e, cfg = s.AlertEngine(), s.ALERT_DEFAULTS
        self.online = False
        e.check(95, 50, cfg)
        self.online = True
        e.check(95, 50, cfg)
        e.check(95, 50, cfg)
        self.assertEqual(len(self.sent), 1)


class Discos(Base):
    def setUp(self):
        super().setUp()
        s.history_init()
        self.vols = {"SSD"}
        p = mock.patch.object(s.psutil, "disk_partitions", lambda all: [
            mock.Mock(mountpoint="/Volumes/" + v, device="/dev/" + v)
            for v in self.vols])
        p.start()
        self.addCleanup(p.stop)
        # diskutil simulado: «Instalador» es una imagen de disco.
        p = mock.patch.object(archivos.subprocess, "run", lambda cmd, **k: mock.Mock(
            stdout=plistlib.dumps({
                "RemovableMediaOrExternalDevice": "Interno" not in cmd[-1],
                "BusProtocol": "Disk Image" if "Instalador" in cmd[-1]
                else "USB"})))
        p.start()
        self.addCleanup(p.stop)
        archivos._external.clear()
        self.addCleanup(archivos._external.clear)
        self.w = s.DiskWatcher()
        self.step()

    def step(self):
        self.w._check()
        self.w._retry_at = 0
        self.w._flush()

    def test_avisa_de_cualquier_disco_externo(self):
        self.vols = {"SSD", "PENDRIVE"}
        self.step()
        self.vols = {"SSD"}
        self.step()
        self.assertEqual(self.sent, ["✓ Conectado: PENDRIVE",
                                     "⚠ Desconectado: PENDRIVE"])
        con = s._db()
        con.execute("UPDATE disk_events SET ts = ts - 31 * 86400")
        con.commit()
        con.close()
        self.assertEqual([v["name"] for v in s.disks_status()["volumes"]], ["SSD"])

    def test_olvidar_un_disco_hasta_que_vuelva(self):
        self.assertEqual(s.forget_disk("SSD")[0], 409)      # conectado
        self.vols = set()
        self.step()
        self.assertEqual(s.forget_disk("SSD")[0], 200)
        self.assertEqual(s.forget_disk("SSD")[0], 404)
        self.w = s.DiskWatcher()                            # y tras reiniciar
        self.step()
        self.assertEqual(s.disks_status(), {"volumes": [], "recent": []})
        self.vols = {"SSD"}
        self.step()
        v = s.disks_status()["volumes"][0]
        self.assertEqual((v["mounted"], v["disconnects"]), (True, 1))
        self.vols = set()
        self.step()
        self.assertEqual(self.sent[-1], "⚠ Desconectado: SSD")

    def test_no_avisa_de_imagenes_ni_internos(self):
        self.vols = {"SSD", "Instalador", "Interno"}
        self.step()
        self.vols = set()
        self.step()
        self.vols = {"SSD"}
        self.step()
        self.assertEqual(self.sent, ["⚠ Desconectado: SSD", "✓ Conectado: SSD"])
        self.assertEqual([v["name"] for v in s.disks_status()["volumes"]], ["SSD"])

    def test_sin_red_guarda_los_avisos_en_orden(self):
        self.online = False
        self.vols = set()
        self.step()
        self.vols = {"SSD"}
        self.step()
        self.online = True
        self.step()
        self.assertEqual(self.sent, ["⚠ Desconectado: SSD", "✓ Conectado: SSD"])

    def test_reinicio_no_cuenta_doble(self):
        self.vols = set()
        self.step()
        self.w = s.DiskWatcher()
        self.step()
        self.assertEqual(s.disks_status()["volumes"][0]["disconnects"], 1)


class Datos(Base):
    def test_cpu_no_depende_del_hilo(self):
        t = s.psutil.cpu_times()
        times = [t._replace(idle=t.idle + i, user=t.user + i) for i in range(4)]
        c = s.Collector()
        with mock.patch.object(s.psutil, "cpu_times", lambda: times.pop(0)):
            got = []
            for _ in range(2):
                th = threading.Thread(target=lambda: got.append(c._rates()[1]))
                th.start()
                th.join()
        self.assertEqual(got, [50.0, 50.0])

    def test_gpu(self):
        g = s._parse_gpu('"In use system memory (driver)"=0,"Device Utilization %"=93,'
                         '"In use system memory"=1987 "gpu-core-count" = 40')
        self.assertEqual(g, {"percent": 93, "mem_used": 1987, "cores": 40})
        self.assertIsNone(s._parse_gpu(""))

    def test_migra_base_sin_gpu(self):
        con = sqlite3.connect(s.DB_PATH)
        con.execute("CREATE TABLE samples(ts REAL NOT NULL, cpu REAL, load1 REAL,"
                    " ram_pct REAL, ram_used INT, disk_pct REAL, disk_used INT,"
                    " disk_total INT, rx REAL, tx REAL)")
        con.execute("INSERT INTO samples VALUES (?,1,1,1,1,1,1,1,1,1)",
                    (s.time.time(),))
        con.commit()
        con.close()
        s.history_init()
        s.history_init()
        self.assertIsNone(s.history_query("1h")["points"][0]["gpu"])
        with mock.patch.object(s, "gpu_stats", lambda: {"percent": 50}):
            s.HistorySampler()._sample()
        self.assertTrue(any(p["gpu"] for p in s.history_query("1h")["points"]))


class Acceso(Base):
    def test_sin_tailscale_no_abre_la_lan(self):
        with mock.patch.object(s, "tailscale_ipv4", lambda: ""), \
                mock.patch.object(s.time, "sleep"):
            self.assertEqual(s.resolve_host(), "127.0.0.1")

    def test_host_y_rutas(self):
        s.history_init()
        srv = s.Server(("127.0.0.1", 0), s.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        def code(path, host, data=None):
            req = urllib.request.Request(
                f"http://127.0.0.1:{srv.server_port}{path}", data=data,
                headers={"Host": host, "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req) as r:
                    json.load(r)
                    return r.status
            except urllib.error.HTTPError as e:
                return e.code
        with mock.patch.object(s, "tailscale_name",
                               lambda: "mac.red.ts.net"):
            self.assertEqual(code("/api/disks", "mac.red.ts.net"), 200)
            self.assertEqual(code("/api/disks", "otro.red.ts.net"), 403)
        self.assertEqual(code("/api/disks", "127.0.0.1:8899"), 200)
        self.assertEqual(code("/api/disks", "evil.example"), 403)
        bad = b'{"service":"x","action":"stop"}'
        self.assertEqual(code("/api/control", "evil.example", bad), 403)
        self.assertEqual(code("/api/control", "localhost", bad), 400)
        self.assertEqual(code("/api/history?range=9", "localhost"), 400)
        self.assertEqual(code("/nada", "localhost"), 404)


class Tailscale(Base):
    def test_usa_el_modo_cli_y_lee_el_nombre(self):
        out = mock.Mock(stdout='{"Self": {"DNSName": "Mac.red.ts.net."}}')
        with mock.patch.object(s, "_dns", {"name": "", "ts": 0.0}), \
                mock.patch.object(s.subprocess, "run",
                                  return_value=out) as run:
            self.assertEqual(s.tailscale_name(), "mac.red.ts.net")
        self.assertEqual(run.call_args.kwargs["env"]["TAILSCALE_BE_CLI"], "1")


class Modelos(Base):
    def setUp(self):
        super().setUp()
        self.addCleanup(setattr, s, "_last_models", s._last_models)

    def fake(self, calls, fail=None, activity=True):
        def omlx(path, method="GET", timeout=None):
            if method == "POST":
                calls.append(path)
                if fail:
                    raise fail
                return {"status": "unloading"}
            if path == "/admin/api/activity":
                if not activity:
                    raise OSError
                return {"active_models": {"models": [
                    {"id": "org/a", "active_requests": 2,
                     "waiting_requests": 1}]}}
            return {"models": [
                {"id": "b", "loaded": False, "resident_estimated_size": 9},
                {"id": "oculto", "loaded": False, "is_hidden": True},
                {"id": "auxiliar", "loaded": False, "is_helper": True},
                {"id": "org/a", "loaded": True, "actual_size": 7}]}
        return mock.patch.object(s, "_omlx", omlx)

    def test_lista_todos_y_libera_solo_lo_cargado(self):
        calls = []
        with self.fake(calls):
            self.assertEqual(
                [(m["id"], m["loaded"], m["bytes"])
                 for m in s.installed_models()],
                [("org/a", True, 7), ("b", False, 9)])
            self.assertEqual(s.unload_model("b")[0], 400)
            self.assertEqual(s.unload_model("org/a"),
                             (200, {"ok": True, "pending": True}))
        self.assertEqual(calls, ["/v1/models/org%2Fa/unload"])

    def test_indica_que_modelo_trabaja(self):
        def seen():
            return [(m["id"], m["active"], m["waiting"])
                    for m in s.installed_models()]
        with self.fake([]):
            self.assertEqual(seen(), [("org/a", 2, 1), ("b", 0, 0)])
        with self.fake([], activity=False):   # sin ese dato, la lista sigue
            self.assertEqual(seen(), [("org/a", 0, 0), ("b", 0, 0)])

    def test_carga_solo_lo_instalado(self):
        calls = []
        with self.fake(calls):
            self.assertEqual(s.load_model("otro")[0], 400)
            self.assertEqual(s.load_model("b"),
                             (200, {"ok": True, "pending": False}))
        self.assertEqual(calls, ["/v1/models/b/load"])

    def test_carga_que_no_cabe_o_tarda(self):
        full = urllib.error.HTTPError("", 507, "", {}, None)
        with self.fake([], full):
            code, out = s.load_model("b")
        self.assertEqual((code, out["error"]),
                         (502, "no cabe en la RAM disponible"))
        with self.fake([], TimeoutError()):
            self.assertEqual(s.load_model("b"),
                             (200, {"ok": True, "pending": True}))

    def test_direccion_y_mac_sin_omlx(self):
        self.assertEqual(s._omlx_address(
            {"server": {"host": "0.0.0.0", "port": 9000}}),
            ("127.0.0.1", 9000))
        with mock.patch.object(s, "OMLX_SETTINGS", "/no/existe"):
            self.assertFalse(
                s.services_status()["services"]["omlx"]["installed"])

    def test_omlx_caido(self):
        with mock.patch.object(s, "OMLX_SETTINGS", "/no/existe"):
            self.assertEqual(s.unload_model("a")[0], 502)
            self.assertEqual(s.load_model("a")[0], 502)


class Cache(Base):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = os.path.join(tmp.name, "cache")
        for name in ("0/a.safetensors", "_gdn_sidecars/x/b.safetensors",
                     "0/otro.txt", "vision_features/0/c.safetensors"):
            path = os.path.join(self.root, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(b"12345")
        cfg = os.path.join(tmp.name, "settings.json")
        with open(cfg, "w", encoding="utf-8") as f:
            json.dump({"cache": {"ssd_cache_dir": self.root}}, f)
        for p in (mock.patch.object(s, "OMLX_SETTINGS", cfg),
                  mock.patch.dict(s._cache_seen, ts=0.0, info=None)):
            p.start()
            self.addCleanup(p.stop)

    def fake(self, calls, active=0, fail=None):
        def omlx(path, method="GET", timeout=None):
            if method == "GET":
                return {"active_models": {"total_active_requests": active,
                                          "total_waiting_requests": 0}}
            calls.append(path)
            if fail:
                raise fail
            os.remove(os.path.join(self.root, "0/a.safetensors"))
            return {"status": "ok"}
        return mock.patch.object(s, "_omlx", omlx)

    def test_mide_solo_lo_que_se_borra_y_dice_lo_liberado(self):
        calls = []
        self.assertEqual(s.cache_info()["bytes"], 10)
        with self.fake(calls):
            self.assertEqual(s.clear_cache(),
                             (200, {"ok": True, "pending": False, "freed": 5}))
        self.assertEqual(calls, ["/admin/api/ssd-cache/clear"])
        self.assertEqual(s.cache_info()["bytes"], 5)

    def test_no_borra_si_trabaja_o_falta_el_disco(self):
        calls = []
        with self.fake(calls, active=1):
            self.assertEqual(s.clear_cache()[0], 409)
        with self.fake(calls), mock.patch.object(
                s, "_cache_dir", lambda: "/Volumes/no-existe/cache"):
            self.assertEqual(s.clear_cache()[0], 502)
            self.assertIsNone(s.cache_info())
        self.assertEqual(calls, [])

    def test_errores_de_omlx(self):
        with self.fake([], fail=TimeoutError()):
            self.assertEqual(s.clear_cache(),
                             (200, {"ok": True, "pending": True}))
        with self.fake([], fail=urllib.error.HTTPError("", 503, "", {}, None)):
            self.assertEqual(s.clear_cache()[0], 502)



@unittest.skipUnless(avisos.AVAILABLE, "sin cryptography")
class AvisosWeb(Base):
    SUB = {"endpoint": "https://web.push.apple.com/abc", "keys": {
        "p256dh": "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTB"
                  "Hm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4",
        "auth": "BTBZMqHH6r4Tts7J_aSIgg"}}

    def test_cifrado_igual_al_ejemplo_del_rfc_8291(self):
        body = avisos.encrypt(
            b"When I grow up, I want to be a watermelon",
            self.SUB["keys"]["p256dh"], self.SUB["keys"]["auth"],
            avisos._private(avisos.unb64(
                "yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw")),
            avisos.unb64("DGv6ra1nlYgDCS1FRnbzlw"))
        self.assertEqual(
            avisos.b64(body),
            "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27ml"
            "mlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6cVPT"
            "pK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN")

    def test_solo_servicios_de_avisos_y_archivo_privado(self):
        for bad in ("http://web.push.apple.com/a", "https://evil.example/a",
                    "https://xpush.apple.com/a", "https://127.0.0.1/a",
                    "https://a@web.push.apple.com/a"):
            self.assertFalse(avisos.subscribe({**self.SUB, "endpoint": bad}))
        self.assertTrue(avisos.subscribe(self.SUB))
        self.assertTrue(avisos.subscribe(self.SUB))
        self.assertEqual(len(avisos._load()["devices"]), 1)
        self.assertEqual(os.stat(avisos.PATH).st_mode & 0o777, 0o600)

    def test_olvida_dispositivos_dados_de_baja(self):
        avisos.subscribe(self.SUB)
        gone = urllib.error.HTTPError("", 410, "", {}, None)
        with mock.patch.object(avisos.urllib.request, "urlopen",
                               side_effect=gone):
            self.assertEqual(avisos.send("t", "b"), (0, 0))
        self.assertEqual(avisos._load()["devices"], [])

    def test_reintenta_solo_si_no_llego_a_nadie(self):
        for web, ok in (((1, 0), True), ((1, 1), True),
                        ((0, 1), False), ((0, 0), True)):
            with mock.patch.object(avisos, "send", return_value=web):
                self.assertEqual(NOTIFY("t"), ok, web)


class Archivos(Base):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = os.path.realpath(tmp.name)
        self.base = os.path.join(self.dir, "raiz")
        os.makedirs(os.path.join(self.base, "sub", ".oculta"))
        self.write("raiz/a.txt", "hola mundo")
        self.write("raiz/.clave", "secreto")
        self.write("raiz/sub/.oculta/x", "secreto")
        self.write("raiz/sub/Foto Ñ.txt", "foto")
        self.write("fuera.txt", "secreto")
        os.symlink(os.path.join(self.dir, "fuera.txt"),
                   os.path.join(self.base, "enlace"))
        os.symlink(self.dir, os.path.join(self.base, "salida"))
        os.symlink(os.path.join(self.base, ".clave"),
                   os.path.join(self.base, "atajo"))
        self.trashed = []
        for k, v in {"roots": lambda: {"t": ("Prueba", self.base)},
                     "trash": self.trashed.append,
                     "_tries": {"n": 0, "until": 0.0}}.items():
            p = mock.patch.object(archivos, k, v)
            p.start()
            self.addCleanup(p.stop)
        srv = s.Server(("127.0.0.1", 0), s.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.url = f"http://127.0.0.1:{srv.server_port}/api/files/"
        self.cookie = ""

    def write(self, rel, text):
        with open(os.path.join(self.dir, rel), "w") as f:
            f.write(text)

    def read(self, rel):
        with open(os.path.join(self.base, rel)) as f:
            return f.read()

    def call(self, name, data=None, method=None, **headers):
        if isinstance(data, dict):
            data = json.dumps(data).encode()
            headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(
            self.url + name, data=data, method=method, headers={
                "Cookie": self.cookie,
                **{k.replace("_", "-"): v for k, v in headers.items()}})
        try:
            with urllib.request.urlopen(req) as r:
                self.headers, body, code = r.headers, r.read(), r.status
        except urllib.error.HTTPError as e:
            self.headers, body, code = e.headers, e.read(), e.code
        new = self.headers.get("Set-Cookie")
        if new:
            self.cookie = new.split(";")[0]
        try:
            return code, json.loads(body)
        except ValueError:
            return code, body

    def enter(self):
        self.assertEqual(self.call("setup", {"password": "contraseña"})[0],
                         200)

    def test_nada_sin_contrasena(self):
        self.enter()
        good, self.cookie = self.cookie, ""
        for cookie in ("", "archivos=inventada"):
            self.cookie = cookie
            for n in ("roots", "list?p=t", "get?p=t/a.txt", "zip?p=t",
                      "text?p=t/a.txt", "search?p=t&q=ho", "thumb?p=t/a.txt",
                      "size?p=t", "job?id=1"):
                self.assertEqual(self.call(n)[0], 401, n)
            for n in ("mkdir", "rename", "do", "cancel", "password"):
                self.assertEqual(self.call(n, {"p": "t"})[0], 401, n)
            self.assertEqual(self.call("upload?p=t&name=z", b"x", "PUT",
                                       X_Archivos="1")[0], 401)
        self.cookie = good
        self.assertEqual(self.call("roots")[0], 200)
        self.assertEqual(self.call("logout", {})[0], 200)
        self.cookie = good                     # la sesión cerrada no revive
        self.assertEqual(self.call("roots")[0], 401)

    def test_contrasena_intentos_y_cambio(self):
        self.assertEqual(self.call("setup", {"password": "corta"})[0], 400)
        self.enter()
        self.assertIn("HttpOnly", self.headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", self.headers["Set-Cookie"])
        old = self.cookie
        self.assertEqual(self.call("setup", {"password": "otra-nueva"})[0],
                         409)
        self.assertEqual(self.call(
            "password", {"old": "mal", "password": "otra-nueva"})[0], 403)
        self.assertEqual(self.call(
            "password", {"old": "contraseña", "password": "otra-nueva"})[0],
            200)
        new, self.cookie = self.cookie, old
        self.assertEqual(self.call("roots")[0], 401)
        self.cookie = new
        with open(archivos.PATH) as f:
            saved = f.read()
        self.assertNotIn("otra-nueva", saved)
        self.assertNotIn(new.split("=")[1], saved)
        self.assertEqual(os.stat(archivos.PATH).st_mode & 0o777, 0o600)
        codes = [self.call("login", {"password": "mal-mal-mal"})[0]
                 for _ in range(6)]
        self.assertEqual(codes, [403] * 5 + [429])
        self.assertEqual(self.call("login", {"password": "otra-nueva"})[0],
                         429)

    def test_no_se_sale_ni_ve_lo_oculto(self):
        self.enter()
        q = urllib.parse.quote
        for p in ("t/../fuera.txt", "t/%2e%2e/fuera.txt", "t/enlace",
                  "t/salida", "t/salida/fuera.txt", "t/.clave", "t/atajo",
                  "t/sub/.oculta/x", "t/a\0", "x/a.txt", "/etc/passwd", ""):
            code, body = self.call("get?p=" + (p if "%" in p else q(p)))
            self.assertIn(code, (400, 403, 404), p)
            self.assertNotIn("secreto", str(body))
        names = {x["n"] for x in self.call("list?p=t")[1]["items"]}
        self.assertEqual(self.call("list?p=t/sub")[1]["path"],
                         os.path.join(self.base, "sub"))
        self.assertNotIn(".clave", names)
        self.assertEqual(self.call("list?p=t/salida")[0], 403)
        self.assertEqual(self.call("search?p=t&q=clave")[1]["items"], [])
        self.call("zip?p=t/sub&p=t/a.txt&p=" + q("t/a.txt"))
        _, body = self.call("zip?p=t")
        z = zipfile.ZipFile(io.BytesIO(body))
        self.assertIsNone(z.testzip())
        self.assertEqual({n for n in z.namelist() if not n.endswith("/")},
                         {"raiz/a.txt", "raiz/sub/Foto Ñ.txt"})
        for name in ("../x", ".x", "a/b", "", "a:b", "x\n"):
            code = self.call("mkdir", {"p": "t", "name": name})[0]
            self.assertEqual(code, 200 if name == "x\n" else 400, name)
        self.assertEqual(self.call("rename", {"p": "t", "name": "y"})[0], 400)
        self.assertEqual(self.call(
            "do", {"action": "trash", "items": ["t"]})[0], 400)
        self.assertEqual(self.trashed, [])

    def test_otra_web_no_puede_dar_ordenes(self):
        self.enter()
        self.assertEqual(self.call("mkdir", b'{"p":"t","name":"z"}',
                                   Content_Type="text/plain")[0], 415)
        self.assertEqual(self.call("upload?p=t&name=z", b"x", "PUT")[0], 415)
        self.assertEqual(self.call("roots", Host="evil.example")[0], 403)
        self.assertEqual(self.call("upload?p=t&name=z", b"x", "PUT",
                                   X_Archivos="1", Host="evil.example")[0],
                         403)

    def test_descarga_por_partes_y_tipos_seguros(self):
        self.enter()
        self.assertEqual(self.call("get?p=t/a.txt"), (200, b"hola mundo"))
        for rng, want in (("bytes=0-3", b"hola"), ("bytes=5-", b"mundo"),
                          ("bytes=-2", b"do"), ("bytes=8-99", b"do")):
            self.assertEqual(self.call("get?p=t/a.txt", Range=rng),
                             (206, want))
        self.assertEqual(self.call("get?p=t/a.txt", Range="bytes=50-")[0],
                         416)
        self.write("raiz/p.html", "<script>1</script>")
        self.call("get?p=t/p.html")
        self.assertTrue(self.headers["Content-Disposition"]
                        .startswith("attachment"))
        self.assertEqual(self.headers["X-Content-Type-Options"], "nosniff")
        self.write("raiz/p.svg", "<svg/>")
        self.call("get?p=t/p.svg")
        self.assertIn("sandbox", self.headers["Content-Security-Policy"])

    def test_nunca_sobrescribe(self):
        self.enter()
        up = lambda: self.call("upload?p=t&name=a.txt&m=1000",  # noqa: E731
                               b"nuevo", "PUT", X_Archivos="1")
        self.assertEqual(up(), (200, {"name": "a 2.txt"}))
        self.assertEqual(up(), (200, {"name": "a 3.txt"}))
        self.assertEqual((self.read("a.txt"), self.read("a 2.txt")),
                         ("hola mundo", "nuevo"))
        self.assertEqual(os.stat(os.path.join(self.base, "a 2.txt")).st_mtime,
                         1000)
        self.assertEqual(self.call(
            "rename", {"p": "t/a 2.txt", "name": "a.txt"})[0], 409)
        self.assertEqual(self.call(
            "rename", {"p": "t/a 2.txt", "name": "A 2.TXT"})[0], 200)
        self.assertEqual(self.read("a.txt"), "hola mundo")
        self.assertEqual([n for n in os.listdir(self.base)
                          if n.startswith(".monitordash")], [])

    def test_copiar_mover_y_borrar(self):
        self.enter()

        def do(action, items, dest=None):
            code, j = self.call("do", {"action": action, "items": items,
                                       "dest": dest})
            self.assertEqual(code, 200, j)
            archivos.get_job(j["id"]).finished.wait(20)
            return self.call("job?id=" + j["id"])[1]
        self.write("raiz/sub/a.txt", "otro")
        self.assertEqual(do("copy", ["t/a.txt", "t/sub"], "t")["state"], "ok")
        self.assertEqual(self.read("a 2.txt"), "hola mundo")
        self.assertEqual(self.read("sub 2/a.txt"), "otro")
        self.assertEqual(do("move", ["t/a.txt"], "t/sub")["state"], "ok")
        self.assertEqual((self.read("sub/a.txt"), self.read("sub/a 2.txt")),
                         ("otro", "hola mundo"))
        self.assertFalse(os.path.exists(os.path.join(self.base, "a.txt")))
        for action in ("copy", "move"):        # dentro de sí misma
            self.assertEqual(do(action, ["t/sub"], "t/SUB")["state"], "error")
        self.assertTrue(os.path.isdir(os.path.join(self.base, "sub")))
        self.assertEqual(do("trash", ["t/enlace"])["state"], "ok")
        self.assertEqual(self.trashed, [os.path.join(self.base, "enlace")])

    def test_subida_cortada_no_deja_restos(self):
        self.enter()
        with self.assertRaises(archivos.Fail):
            archivos.upload("t", "b.bin", 100, io.BytesIO(b"corto"))
        self.assertFalse(any("b.bin" in n or n.startswith(".monitordash")
                             for n in os.listdir(self.base)))



class Paginas(unittest.TestCase):
    def get(self, path):
        h = s.Handler.__new__(s.Handler)
        h.path, h.headers, got = path, {"Host": "localhost"}, []
        h._send = lambda *a: got.append(a)
        h.do_GET()
        return got[0]

    def test_movimiento_se_sirve_con_su_huella(self):
        url = re.search(r'src="(/movimiento\.js\?v=[0-9a-f]{10})"',
                        self.get("/")[2].decode())[1]
        code, kind, body, cache = self.get(url)
        self.assertEqual((code, body), (200, s.MOVE))
        self.assertIn("javascript", kind)
        self.assertIn("immutable", cache)

    def test_los_dos_aspectos_por_defecto_coinciden(self):
        for path in ("/", "/archivos"):
            page = self.get(path)[2].decode()
            self.assertIn('data-theme="mac" data-os="c"', page)
            self.assertIn("[data-theme=mac][data-os=c]", page)


if __name__ == "__main__":
    unittest.main()
