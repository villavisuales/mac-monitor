"""Avisos de la propia web (Web Push) a los dispositivos que los activen.

El texto va cifrado de extremo a extremo (RFC 8291): Apple, Google o Mozilla
solo lo transportan. La clave propia y los dispositivos se guardan en
avisos.json (secreto). Requiere `cryptography`; sin ella queda desactivado.
"""

import base64
import json
import os
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, utils
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    AVAILABLE = True
except ImportError:
    AVAILABLE = False

PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "avisos.json")
# Solo se envía a los servicios de los navegadores, nunca a otra dirección.
_HOSTS = ("push.apple.com", "fcm.googleapis.com", "push.services.mozilla.com",
          "notify.windows.com")
_MAX_DEVICES = 20
_lock = threading.Lock()


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def write_private(path, data):
    """Escribe JSON de una vez y legible solo por el usuario."""
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def _load():
    """Configuración; crea la clave la primera vez. Llamar con _lock."""
    try:
        with open(PATH, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        key = ec.generate_private_key(ec.SECP256R1())
        cfg = {"key": b64(key.private_numbers().private_value
                          .to_bytes(32, "big")), "devices": []}
        write_private(PATH, cfg)
        return cfg


def _private(raw):
    return ec.derive_private_key(int.from_bytes(raw, "big"), ec.SECP256R1())


def _public(key):
    return key.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint)


def _endpoint_ok(url):
    if not isinstance(url, str) or len(url) > 1000:
        return False
    u = urllib.parse.urlsplit(url)
    host = u.hostname or ""
    return u.scheme == "https" and u.netloc == host and \
        any(host == h or host.endswith("." + h) for h in _HOSTS)


def public_key():
    with _lock:
        return b64(_public(_private(unb64(_load()["key"]))))


def subscribe(sub):
    """Guarda un dispositivo; False si los datos no son válidos."""
    try:
        dev = {"endpoint": sub["endpoint"], "p256dh": sub["keys"]["p256dh"],
               "auth": sub["keys"]["auth"]}
        ec.EllipticCurvePublicKey.from_encoded_point(
            ec.SECP256R1(), unb64(dev["p256dh"]))
        if not _endpoint_ok(dev["endpoint"]) or len(unb64(dev["auth"])) != 16:
            return False
    except (KeyError, TypeError, ValueError):
        return False
    with _lock:
        cfg = _load()
        rest = [d for d in cfg["devices"] if d["endpoint"] != dev["endpoint"]]
        cfg["devices"] = (rest + [dev])[-_MAX_DEVICES:]
        write_private(PATH, cfg)
    return True


def unsubscribe(endpoint):
    with _lock:
        cfg = _load()
        cfg["devices"] = [d for d in cfg["devices"]
                          if d["endpoint"] != endpoint]
        write_private(PATH, cfg)


def _hkdf(salt, info, length, secret):
    return HKDF(hashes.SHA256(), length, salt, info).derive(secret)


def encrypt(text, p256dh, auth, _key=None, _salt=None):
    """Cuerpo aes128gcm (RFC 8291). _key y _salt solo para las pruebas."""
    key = _key or ec.generate_private_key(ec.SECP256R1())
    salt = _salt or os.urandom(16)
    theirs, ours = unb64(p256dh), _public(key)
    shared = key.exchange(ec.ECDH(), ec.EllipticCurvePublicKey
                          .from_encoded_point(ec.SECP256R1(), theirs))
    ikm = _hkdf(unb64(auth), b"WebPush: info\0" + theirs + ours, 32, shared)
    cek = _hkdf(salt, b"Content-Encoding: aes128gcm\0", 16, ikm)
    nonce = _hkdf(salt, b"Content-Encoding: nonce\0", 12, ikm)
    return salt + struct.pack("!IB", 4096, len(ours)) + ours + \
        AESGCM(cek).encrypt(nonce, text + b"\x02", None)


def _vapid(key, endpoint):
    u = urllib.parse.urlsplit(endpoint)
    # `sub` es un contacto obligatorio; se usa uno genérico por privacidad.
    claims = {"aud": f"https://{u.netloc}", "exp": int(time.time()) + 43200,
              "sub": "mailto:monitordash@example.com"}
    signed = ".".join(b64(json.dumps(x, separators=(",", ":")).encode())
                      for x in ({"typ": "JWT", "alg": "ES256"}, claims))
    r, s = utils.decode_dss_signature(
        key.sign(signed.encode(), ec.ECDSA(hashes.SHA256())))
    sig = b64(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return f"vapid t={signed}.{sig}, k={b64(_public(key))}"


def send(title, body, only=None):
    """Envía a todos los dispositivos (o a uno). Devuelve (enviados, fallos)
    y olvida los que ya no existen."""
    if not AVAILABLE or not os.path.exists(PATH):
        return 0, 0
    with _lock:
        cfg = _load()
    key = _private(unb64(cfg["key"]))
    text = json.dumps({"title": title, "body": body}).encode()
    sent = failed = 0
    for d in cfg["devices"]:
        if only and d["endpoint"] != only:
            continue
        try:
            req = urllib.request.Request(
                d["endpoint"], data=encrypt(text, d["p256dh"], d["auth"]),
                headers={"Authorization": _vapid(key, d["endpoint"]),
                         "Content-Encoding": "aes128gcm",
                         "Content-Type": "application/octet-stream",
                         "TTL": "86400", "Urgency": "high"})
            with urllib.request.urlopen(req, timeout=10):
                sent += 1
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):           # desactivado en el dispositivo
                unsubscribe(d["endpoint"])
            else:
                failed += 1
                print(f"[macmonitor][aviso web] error {e.code}: "
                      f"{e.read(200)!r}", flush=True)
        except Exception as e:                 # noqa: BLE001
            failed += 1
            print(f"[macmonitor][aviso web] {type(e).__name__}", flush=True)
    return sent, failed
