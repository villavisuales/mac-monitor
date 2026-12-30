# Manual de Mac Monitor

Dashboard de métricas del Mac (GPU, CPU, RAM, discos, red, procesos y modelos de IA en RAM) accesible
desde el iPhone u otros equipos vía Tailscale.

## URLs

- **HTTPS (recomendada, sin puerto):** `https://<nombre del Mac>.<tu tailnet>.ts.net` — la sirve `tailscale serve` con certificado de Let's Encrypt; solo
  funciona dentro del tailnet.
- **Directa:** `http://<IP de Tailscale>:8899` (aparece en el log al arrancar).

El servidor enlaza a la IP de Tailscale **y** a `127.0.0.1:8899` (este último
lo usa `tailscale serve`). No se expone a la LAN ni a Internet:
si Tailscale no está listo al arrancar, escucha solo en `127.0.0.1` y se
reinicia al aparecer. Rechaza con 403 las peticiones cuyo `Host` no sea local,
la IP de Tailscale o el nombre de este Mac en Tailscale (lo averigua solo).

## Instalar en otro Mac

Necesita macOS y Python 3.9 o posterior (`xcode-select --install`). Opcionales:
Tailscale con sesión iniciada, para abrirlo desde el iPhone; oMLX instalado con
Homebrew, para la sección de modelos y sus botones.

1. Clona o descarga este repositorio en el Mac.
2. En Terminal, dentro de la carpeta: `sh instalar.sh`. Copia todo a `~/monitordash`,
   prepara Python, pasa las pruebas, crea el servicio y muestra la dirección. La
   primera vez descarga `psutil` y `cryptography` de Internet.
3. Activa los avisos al pie de la web, en cada dispositivo. Los límites se cambian en
   `~/monitordash/alerts.json`.

La dirección HTTPS exige tener activados MagicDNS y los certificados HTTPS en la
consola de Tailscale (DNS). El monitor pone su página en la dirección HTTPS del Mac:
si ese Mac ya usa `tailscale serve` para otra cosa, lo sustituiría.

Para actualizar una instalación, repite el paso 2: conserva los ajustes, la contraseña y el historial.
Para quitarla: `launchctl bootout gui/$(id -u)/com.villavisuales.monitordash`,
`tailscale serve --https=443 off`, y borra el plist y la carpeta.

## Aspecto

Al pie de la página se elige entre **Cristal** (2026; predeterminado), **Aqua** (Mac OS X,
2001), **Mac OS 9** (1999) y **Macintosh** (blanco y negro, 1984). Vale también para Archivos.
Cada dispositivo recuerda el suyo; claro u oscuro sigue al sistema.

En Cristal y Aqua, los paneles se reordenan arrastrándolos por el título (con el dedo, mantén pulsado un
momento; con teclado, espacio y flechas). Cada dispositivo guarda su orden, y el del móvil va aparte.

### Movimiento

Solo en Cristal y Aqua. Macintosh y Mac OS 9 se quedan quietos, sin arrastre y con el orden de siempre.

`movimiento.js` reúne NumberFlow (cifras), Motion (muelles), dnd kit (arrastrar) y
bezier-easing (ola de la gráfica); licencias en `LICENCIAS.md`. Va incluido: no hace falta Internet
ni compilar. Para actualizarlo, con Node y en una carpeta aparte:

```sh
npm i number-flow motion @dnd-kit/dom @dnd-kit/collision bezier-easing esbuild
cat > entrada.js <<'JS'
import NumberFlow from 'number-flow';
import {animate, spring, stagger} from 'motion';
import {DragDropManager, Droppable, Accessibility} from '@dnd-kit/dom';
import {Sortable} from '@dnd-kit/dom/sortable';
import {pointerIntersection} from '@dnd-kit/collision';
import bezier from 'bezier-easing';
window.Mov = {NumberFlow, animate, spring, stagger, DragDropManager, Droppable, Accessibility, Sortable, pointerIntersection, bezier};
JS
npx esbuild entrada.js --bundle --minify --format=iife --target=safari16.4,chrome120 --outfile=movimiento.js
```

## Servicio (launchd)

Etiqueta: `com.villavisuales.monitordash` (usuario, arranca con el Mac).

```sh
# reiniciar tras editar server.py / index.html
launchctl kickstart -k gui/$(id -u)/com.villavisuales.monitordash

# detener / arrancar
launchctl bootout gui/$(id -u)/com.villavisuales.monitordash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.villavisuales.monitordash.plist

# log
tail -f ~/Library/Logs/monitordash.log
```

## Archivos

| Archivo | Qué es |
|---|---|
| `server.py` | servidor HTTP (stdlib + psutil), muestreador de historial y motor de alertas |
| `archivos.py`, `archivos.html` | gestor de archivos (comparte estilos con `index.html`) |
| `avisos.py`, `sw.js` | avisos de la propia web |
| `archivos.json`, `avisos.json` | contraseña y dispositivos: secretos, no se copian |
| `index.html` | página (se lee al arrancar el proceso; reinicia el servicio tras editarla) |
| `test_server.py` | pruebas: `.venv/bin/python -m unittest test_server` (no envían avisos) |
| `instalar.sh` | instala o actualiza el monitor en un Mac |
| `CLAUDE.md` | guía para futuras sesiones de Claude |
| `icon.png` | icono de la pantalla de inicio del iPhone (se lee al arrancar) |
| `alerts.json` | configuración de alertas (se relee en cada muestra, sin reiniciar) |
| `history.db` | SQLite con las muestras y los eventos de discos (se crea sola) |
| `.venv/` | entorno con psutil y cryptography |

## Variables de entorno

- `DASH_PORT` — puerto (por defecto `8899`). Si se define, el monitor no toca
  `tailscale serve` (así una instancia de prueba no se queda con la dirección HTTPS).
- `DASH_HOST` — fuerza el bind (p. ej. `0.0.0.0`); si se usa, no se toca
  `tailscale serve` ni el watchdog de IP.
- `DASH_DB` — ruta de la base de datos (por defecto `./history.db`).

## API

- `GET /api/metrics` — snapshot en vivo.
- `GET /api/history?range=1h|24h|7d` — puntos promediados del historial
  (1 h → media de 30 s; 24 h → 5 min; 7 d → 30 min). Retención: 7 días.
- `GET /api/services` — estado de los servicios controlables (puerto
  escuchando + job en launchd) y modelos instalados, con `loaded`/`loading` (`models`; `null` si
  oMLX no respondió).
- `POST /api/control` — `{"service": "omlx", "action": "start|stop|restart"}` o
  `{"service": "omlx", "action": "load"|"unload", "model": "<id>"}` o
  `{"service": "omlx", "action": "clear_cache"}`.
- `/api/files/*` — gestor de archivos; exige sesión (`archivos.py`).
- `GET /api/push`, `POST /api/push` — avisos: `{"action": "on|off|test", …}`.
- `POST /api/disks` — `{"action": "forget", "name": …}`: olvida un disco desconectado hasta que vuelva a conectarse.
- `GET /api/disks` — estado de los volúmenes externos y su histórico de
  desconexiones (tabla `disk_events`, sin purga).

## GPU

Se lee de `ioreg` (`Device Utilization %` del driver), sin sudo. El historial de
GPU empieza el 2026-12-24. El total de red es lo acumulado desde que arrancó el
monitor, solo por Ethernet y Wi-Fi.

## Modelos instalados

La lista se lee de oMLX cada 2 s; no hay nombres escritos en el código.

| Estado | Significado |
|---|---|
| Trabajando (punto verde que late) | tiene peticiones en curso o en cola (`/admin/api/activity`) |
| En RAM, en reposo | cargado, sin hacer nada |
| Cargándose | oMLX lo está leyendo |
| Sin cargar | instalado, no ocupa RAM |

**Añadir o quitar modelos.** Si lo descargas o lo borras desde oMLX, la web se
actualiza sola. Si copias o borras la carpeta a mano, pulsa «Reiniciar» en
*Servidor oMLX* (corta cualquier respuesta en curso): oMLX busca modelos al arrancar.

- Los auxiliares (los que aceleran a otro, como DFlash) y los marcados como ocultos
  en oMLX solo salen si están ocupando RAM.
- Para que un modelo tampoco aparezca al elegir en `claude-local`, márcalo como oculto
  en sus ajustes, en el panel de oMLX.
- «Cargar en RAM» pide confirmación si ya hay otro cargado, porque oMLX puede
  retirarlo (con `single_model_mode`, siempre que esté inactivo).
- «Liberar RAM» no borra archivos. Pide confirmación porque corta la respuesta en curso.
- «Liberar caché» vacía la caché en disco de oMLX (la carpeta `ssd_cache_dir` de su
  configuración) con la orden del propio oMLX. No toca modelos ni otros archivos y conserva
  `vision_features`. Pide confirmación y se niega si oMLX está respondiendo. El tamaño se
  mide cada 20 s; si el disco no está conectado, la fila no aparece.
- Con oMLX detenido se muestra la última lista vista desde que arrancó el monitor.
- En un Mac sin oMLX (sin `~/.omlx/settings.json`) la sección no aparece.

La clave, la dirección y el puerto de oMLX se leen de `~/.omlx/settings.json` en cada
consulta; la clave no se copia ni llega al navegador.

## Archivos

En `/archivos` (botón «Archivos» de la portada): navegar, buscar, ver fotos, vídeos,
PDF, texto y Markdown, copiar la ruta de la carpeta en el Mac, subir, descargar (carpetas en ZIP), copiar, mover, renombrar y borrar.

- **Qué se ve:** Documentos, Descargas y los discos externos conectados. Se cambia en
  `FOLDERS`, en `archivos.py`. No se ve lo oculto ni los enlaces que salen de ahí.
- **Markdown:** los `.md` se abren con formato (títulos, listas, tareas, tablas, código, citas,
  imágenes de la misma carpeta y enlaces entre notas); «Ver texto original» enseña el archivo tal cual.
  Solo lectura. No ejecuta HTML, y las imágenes de internet salen como enlace.
- **Contraseña:** se crea la primera vez que se entra. Se guarda solo su hash, en
  `archivos.json`. La sesión dura 30 días por dispositivo; tras 5 fallos hay que esperar
  un minuto. **Si la olvidas,** borra `~/monitordash/archivos.json` en el Mac y crea otra.
- **Seguridad de los datos:** nunca se sobrescribe (se guarda como «nombre 2») y borrar es
  mover a la Papelera. Al mover a otro disco se copia, y el original va a la Papelera.
- **Permiso de macOS:** la primera vez pregunta en la pantalla del Mac si Python puede
  acceder a esas carpetas. Se revisa en Ajustes del Sistema → Privacidad y seguridad →
  Archivos y carpetas. El log dice al arrancar a cuáles puede entrar. Una actualización de
  Python puede hacer que lo pregunte de nuevo.

## Avisos de la propia web

Al pie de la portada, «Activar» en cada dispositivo. En iPhone (iOS 16.4 o posterior) hay
que abrirla desde el icono de la pantalla de inicio. Llegan aunque la web esté cerrada y
sin Tailscale en el iPhone. El texto viaja cifrado por el servicio de Apple, Google o
Mozilla. La clave y los dispositivos están en `avisos.json` (secreto).

## Control de servicios (oMLX)

La sección **Modelos instalados** del dashboard permite arrancar / detener / reiniciar
oMLX (`brew services omlx`, job `sh.brew.omlx`) sin tocar la terminal.

- Detener, Reiniciar, Liberar RAM y Liberar caché piden **confirmación** en un diálogo.
- Solo se aceptan los servicios y acciones de la lista blanca (`_SERVICES` /
  `_CONTROL_ACTIONS` en `server.py`); no hay comandos arbitrarios.
- El POST exige `Content-Type: application/json` (bloqueo CSRF: un formulario
  de otra web no puede enviarlo y `fetch` con JSON fuerza un preflight que el
  servidor no responde). Una operación a la vez (lock → 409 si hay otra en curso).
- Para añadir otro servicio, basta una entrada nueva en `_SERVICES`
  (label, formula de brew, daemon de launchd y puerto).
- ⚠️ Reiniciar/detener oMLX interrumpe las sesiones de Claude Code que
  dependan de ese modelo hasta que el servicio vuelva a estar arriba.

## Desconexiones de discos

Se vigila cualquier almacenamiento externo: discos y pendrives USB o Thunderbolt y
tarjetas de memoria. No cuentan los discos internos, los de red ni las imágenes de disco
(`.dmg`) que montan los instaladores. El servidor mira cada 5 s y registra en SQLite (`disk_events`)
cada vez que uno desaparece (`disconnect`) o reaparece
(`connect`). La sección **Discos** del dashboard muestra el
total por volumen, cuándo fue la última y los eventos recientes.

- El histórico **no se purga** (las filas son diminutas): sirve para contar
  desconexiones a largo plazo, p. ej. un SSD que se suelta.
- Si el servidor se reinicia mientras un disco sigue desconectado, la línea
  base reconcilia con el último evento guardado y no cuenta doble.
- Un disco se reconoce por su nombre: si lo cambias, cuenta como otro.
- Sacar un pendrive a propósito también avisa: el Mac no distingue el motivo.
- La portada lo señala como problema durante 24 horas; en **Discos** sigue apareciendo
  30 días. Al volver a conectarlo reaparece con su historial.
- Si falla el envío, el aviso se guarda y se reintenta cada 30 s (se pierde si
  se reinicia el servicio entretanto).
- **Aviso** en cada desconexión/reconexión *en vivo* (no en la línea
  base del arranque, para no avisar de eventos ya antiguos). El título lleva el
  volumen y el suceso; el cuerpo, el número total de desconexiones acumuladas.
  Respeta el flag `enabled` de `alerts.json` y se queda en el log si no hay dispositivos.

## Alertas

Llegan a los dispositivos que hayan activado los avisos (ver «Avisos de la propia web»).
Sin ninguno, solo se registran en el log. Se ajustan en `alerts.json`.

Reglas (con histéresis: salta al cruzar el umbral, avisa de recuperado al
volver por debajo):

| Clave | Por defecto | Qué hace |
|---|---|---|
| `enabled` | `true` | activa/desactiva todo |
| `ram_high` / `ram_recover` | `90` / `80` | avisa si la RAM ≥ 90 %; recuperada al < 80 % |
| `disk_free_low` / `disk_free_recover` | `10` / `15` | avisa si al disco interno le quedan ≤ 10 % libres; recuperado con ≥ 15 % |

## HTTPS / tailscale serve

Al arrancar, el servidor ejecuta `tailscale serve --bg http://127.0.0.1:8899`
(idempotente; reintenta cada minuto si Tailscale aún no está listo). El
destino es siempre loopback porque `tailscaled` no puede alcanzar la IP
Tailscale del propio nodo. Si borras la configuración a mano
(`tailscale serve reset`), reinicia el servicio para que la reaplique.
