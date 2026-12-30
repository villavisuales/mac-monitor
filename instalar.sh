#!/bin/sh
# Instala o actualiza Mac Monitor en este Mac, para el usuario actual.
#   sh instalar.sh                 instala en ~/monitordash y arranca el servicio
#   sh instalar.sh --sin-servicio  solo copia los archivos y prepara Python
# Nunca pisa alerts.json, archivos.json, avisos.json ni history.db. MONITORDASH_DIR cambia el destino.
set -eu
SRC=$(cd "$(dirname "$0")" && pwd -P)
DEST=${MONITORDASH_DIR:-$HOME/monitordash}
LABEL=com.villavisuales.monitordash
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

[ "$(uname)" = Darwin ] || { echo "Solo funciona en macOS."; exit 1; }
PY=$(command -v python3 || true)
[ -n "$PY" ] && "$PY" -c 'import sys; sys.exit(sys.version_info < (3, 9))' || {
  echo "Falta Python 3.9 o posterior. Instálalo con: xcode-select --install"; exit 1; }

mkdir -p "$DEST"
DEST=$(cd "$DEST" && pwd -P)
if [ "$SRC" != "$DEST" ]; then
  for f in server.py archivos.py avisos.py index.html archivos.html movimiento.js LICENCIAS.md sw.js \
           icon.png test_server.py instalar.sh README.md; do
    cp "$SRC/$f" "$DEST/$f"
  done
  for f in CLAUDE.md estado.md PRODUCT.md DESIGN.md; do   # documentos internos, si están
    if [ -f "$SRC/$f" ]; then cp "$SRC/$f" "$DEST/$f"; fi
  done
fi
if [ ! -f "$DEST/alerts.json" ]; then
  (umask 077; cat > "$DEST/alerts.json" <<JSON
{
  "enabled": true,
  "ram_high": 90,
  "ram_recover": 80,
  "disk_free_low": 10,
  "disk_free_recover": 15
}
JSON
  )
fi
[ -x "$DEST/.venv/bin/python" ] || "$PY" -m venv "$DEST/.venv"
"$DEST/.venv/bin/python" -c 'import psutil, cryptography' 2>/dev/null ||
  "$DEST/.venv/bin/python" -m pip install --quiet 'psutil>=7,<8' cryptography
(cd "$DEST" && .venv/bin/python -m unittest -b test_server)

[ "${1:-}" = --sin-servicio ] && { echo "Listo en $DEST (sin servicio)."; exit 0; }

mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
"$DEST/.venv/bin/python" - "$DEST" "$LABEL" "$PLIST" <<'PY'
import os, plistlib, sys
dest, label, path = sys.argv[1:]
log = os.path.expanduser("~/Library/Logs/monitordash.log")
with open(path, "wb") as f:
    plistlib.dump({"Label": label, "WorkingDirectory": dest,
                   "ProgramArguments": [dest + "/.venv/bin/python",
                                        dest + "/server.py"],
                   "RunAtLoad": True, "KeepAlive": True,
                   "ThrottleInterval": 10, "ProcessType": "Background",
                   "StandardOutPath": log, "StandardErrorPath": log}, f)
PY
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
for i in 1 2 3 4 5; do
  launchctl bootstrap "gui/$(id -u)" "$PLIST" 2>/dev/null && break
  [ "$i" = 5 ] && { echo "launchd no aceptó el servicio: $PLIST"; exit 1; }
  sleep 1
done
for i in 1 2 3 4 5 6 7 8 9 10; do
  curl -fs -o /dev/null http://127.0.0.1:8899/ && break
  [ "$i" = 10 ] && { echo "No responde. Mira ~/Library/Logs/monitordash.log"; exit 1; }
  sleep 1
done
echo "En marcha: http://127.0.0.1:8899"
echo "Si macOS pregunta si Python puede acceder a tus carpetas, permítelo (gestor de archivos)."
"$DEST/.venv/bin/python" -c 'import sys; sys.path.insert(0, sys.argv[1]); import server
n = server.tailscale_name(); print("Desde el iPhone: https://" + n if n else "Conecta Tailscale para abrirlo desde el iPhone.")' "$DEST"
