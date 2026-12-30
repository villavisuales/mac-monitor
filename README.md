# Mac Monitor

> Mac Monitor is a homemade web panel to watch a Mac from an iPhone or a computer.
> It shows live GPU, CPU, RAM and disk use, local AI models, and a file manager.
> It is free, open source, and private: it only listens on the Mac and on the owner's Tailscale network.

Hice Mac Monitor para vigilar mi Mac desde el iPhone o desde el ordenador, sin instalar otra aplicación.

![Los cuatro aspectos](docs/portada.png)

## Qué hace

- Muestra en vivo el uso de GPU, CPU, RAM y disco, además de la red.
- Lista los procesos que más memoria ocupan y guarda gráficas de 5 minutos a 7 días.
- Muestra los modelos de IA locales de oMLX: cuáles están instalados, cuáles están en RAM y cuál está trabajando. Puedo cargarlos o liberarlos con un botón.
- Incluye un gestor de archivos con contraseña para subir, descargar, buscar, mover y renombrar archivos. Al borrar, el archivo va a la Papelera.
- Abre las notas Markdown (`.md`) con formato: títulos, listas, tareas, tablas, código, imágenes y enlaces entre notas.
- Envía avisos al móvil desde la propia web (Web Push), sin otra app: RAM alta, disco casi lleno y disco externo desconectado.

## Novedades de la 1.2

- **Cristal**, un aspecto nuevo, con paneles de vidrio y depósitos que se llenan según el uso. Es el que sale al abrirlo por primera vez.
- **Movimiento en Cristal y Aqua:** las cifras grandes ruedan, las gráficas cambian con una ola y los paneles se pliegan con suavidad.
- **Paneles a tu gusto en Cristal y Aqua:** se arrastran por el título para cambiar su orden.
- **Macintosh y Mac OS 9** siguen quietos, como siempre.
- **Olvidar un disco** que no vas a volver a conectar, para que deje de avisar.
- **Liberar la caché en disco de oMLX** con un botón.

## Los cuatro aspectos

Las imágenes usan datos de ejemplo.

Cambio el aspecto con un toque, al pie de la página. También hay modo claro y oscuro; en los tres clásicos el oscuro es inventado, porque aquellos sistemas no lo tenían.

### Macintosh (1984)

Blanco y negro, píxeles y tramas, con un ordenador que sonríe.

![Macintosh](docs/macintosh.png)

### Mac OS 9 (1999)

Gris Platinum con relieve y barras de título rayadas.

![Mac OS 9](docs/macos9.png)

### Aqua, Mac OS X (2001)

Botones de gelatina, semáforo rojo-amarillo-verde y rayas finas.

![Aqua](docs/aqua.png)

### Cristal (2026)

Paneles de vidrio sobre un fondo de color que cambia cuando el Mac trabaja mucho.

![Cristal](docs/cristal.png)

Cristal es el que más gasta con la página abierta. En mi Mac, un 9 % de un solo núcleo, frente al 5 % de Aqua.

## Requisitos

- macOS con Python 3.9 o posterior.
- Opcionales: Tailscale y oMLX.
- Técnica: Python (biblioteca estándar, psutil y cryptography), con HTML, CSS y JavaScript sin frameworks ni compilación. El movimiento usa NumberFlow, Motion, dnd kit y bezier-easing, ya incluidos en `movimiento.js`.

## Instalación

Clona el proyecto:

```bash
git clone https://github.com/villavisuales/mac-monitor.git
```

Entra en la carpeta y lanza el instalador:

```bash
cd mac-monitor
sh instalar.sh
```

Al terminar, ábrelo en http://127.0.0.1:8899. El instalador copia todo a `~/monitordash` y crea un servicio que arranca con el Mac. El [manual](docs/MANUAL.md) explica cómo quitarlo y el resto de detalles.

Si ya usas `tailscale serve` en ese Mac para otra cosa, el panel sustituirá esa configuración.

## Avisos en el móvil

Al pie de la página hay un botón para activar los avisos. Púlsalo en cada dispositivo.

En el iPhone, antes hay que añadir la página a la pantalla de inicio, y hace falta HTTPS, que da Tailscale.

Los límites de los avisos están en `~/monitordash/alerts.json`.

## Seguridad y privacidad

Solo escucha en el propio Mac y en la red de Tailscale del dueño.

No hay cuentas ni nube. El gestor de archivos pide contraseña.

## Pruebas

Hay 36 pruebas automáticas. Se lanzan dentro de `~/monitordash` con:

```bash
.venv/bin/python -m unittest test_server
```

## Aviso de marcas

Mac Monitor no es un producto de Apple ni está afiliado a Apple. Mac, Macintosh, Mac OS y Aqua son marcas de Apple y aquí solo indican en qué época se inspiran esos aspectos. El logotipo y los iconos son dibujos propios. He probado el proyecto en un solo Mac con Apple Silicon.

## Licencia

El código es [MIT](LICENSE) y está hecho con ayuda de Claude Code. La letra Jersey 20 incluida en la página es de The Soft Type Project Authors, con licencia [SIL OFL 1.1](docs/LICENCIA-Jersey20.txt). Las bibliotecas de `movimiento.js` son MIT; sus avisos están en [LICENCIAS.md](LICENCIAS.md).
