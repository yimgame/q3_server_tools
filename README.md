# q3_server_tools

Herramientas que acompañan a los servers de Quake 3 (ioq3ded + CPMA) de **The Meg & Yim**: todo lo que corre al
lado de los servers para que anden solos. Viven en el LXC 101 (Docker, administrado con Portainer) y leen/escriben
la carpeta del juego `\\192.168.0.200\gamesrv\Quake3` (`/mnt/ssd-jellyfin/gamesrv/Quake3`).

## Panel unificado → http://192.168.0.202:3020

Una sola página con solapas: **Servers** (los 8 fijos y los bajo demanda en vivo: mapa, jugadores 👤 humanos /
🤖 bots, siguiente/anterior/volver de mapa, reiniciar), **Launcher** y **Generador** (las apps de siempre, embebidas),
**Watcher** (estado, log, AAS generados, IPs de los masters), **FTP** (pk3 de baseq3 ↔ carpeta `ftp` con un click, contados por tipo de mapa como el generador; baseq3 tiene que quedar lejos de los 1024 pk3 que soporta Quake 3; el panel monta el juego en lectura/escritura solo por esto), **FastDL** (pk3 servidos, prueba de descarga LAN y
pública, últimas descargas) y **Compose** (los composes de este repo). Código en [`panel/`](panel/app.py): Python
sin dependencias, habla con Docker por el socket y con los servers por UDP. Solo LAN (sin login, como el launcher).

## Qué hay acá

| Carpeta | Qué es | Cómo corre |
|---|---|---|
| [`watcher/`](watcher/README.md) | **Watcher**: alias de rotación next/prev/volver en los 8 servers, AAS de bots automático con bspc, salud del CTF (lo reinicia si no contesta) e IPs fijas de los master servers (evita los cortes "Hitch warning") | container `quake3_ctf_nextmap_watcher` del stack `quake3_server`, monta esta carpeta en `/watcher` (solo lectura) |
| [`stacks/quake3-servers.yml`](stacks/quake3-servers.yml) | Los 8 servers fijos (FFA 27960, 1v1 27961, 2v2 27962, TDM 27963, CTF 27964, CA 27965, FT 27966, RA3 27967) + el watcher | stack Portainer **34** `quake3_server` |
| [`stacks/q3-fastdl.yml`](stacks/q3-fastdl.yml) | FastDL: nginx que sirve los `.pk3` (`sv_dlURL` = `http://q3dl.thrallguards.com.ar`) | stack Portainer **40** `q3-fastdl` |
| [`stacks/q3-map-config-generator.yml`](stacks/q3-map-config-generator.yml) | Generador de listas de mapas / `nextmap_<modo>.cfg` (:5050) | stack Portainer **39** |
| [`stacks/q3-launcher.yml`](stacks/q3-launcher.yml) | Launcher web (:3010), servers bajo demanda 28060-28067 | container suelto (el stack 41 de Portainer quedó desactualizado) |
| [`panel/`](panel/app.py) + [`stacks/q3-panel.yml`](stacks/q3-panel.yml) | Panel unificado (:3020) | stack Portainer **58** `q3-panel` |
| [`launcher/`](launcher/README.md) | **Launcher** web (:3010): servers bajo demanda 28060-28067, consola en vivo, rotación. Node 22 + TypeScript (`tsx`). Datos (`maps.db`, miniaturas) en `gamesrv/Quake3/launcher-data`, fuera del repo | container `q3-launcher` (monta esta carpeta en `/app`) |
| [`generador/`](generador/README.md) | **Generador** de listas de mapas y `nextmap_<modo>.cfg` (:5050), Flask | container `q3-map-config-generator` (monta esta carpeta en `/app`) |
| [`mapserver/`](mapserver/cnq3_mapserver.py) | Servidor de mapas compatible con CNQ3 (:8000) | container `q3-cnq3-mapserver` |
| [`comun/`](comun/q3tools.css) | **Diseño común** (colores, tarjetas, botones, barra superior) de panel, launcher y generador | cada app lo sirve en `/comun/` |
| [`docker-compose.yml`](docker-compose.yml) | **Todo el proyecto en un solo compose** (14 servicios) | **stack Portainer 59 `q3_server_tools`** |

**Desde 2026-10-31 todo corre como UN SOLO stack de Portainer, `q3_server_tools` (id 59), con el
[`docker-compose.yml`](docker-compose.yml) de este repo**: arranca y para todo junto, y cada pieza sigue en su propio
container (el panel puede reiniciar una sola). Los `stacks/*.yml` quedan como referencia de cada parte por separado
(eran los stacks 34, 39, 40, 41 y 58).

## Un baseq3 por modo (desde 2026-11-12)

Cada uno de los 8 servers fijos carga **solo los pk3 de su modo**, en vez de un `baseq3` compartido por todos:

- `fs_basepath /q3` → **base mínima** compartida (`gamesrv/q3`, montada solo lectura): pk3 del juego (pak0-8,
  Team Arena), de CPMA (`z-cpma-pak153`, `z-gfxdef`, los `map_cpm*`; sin `map_cpm2.pk3` el server se cae con
  "map_cpm2.pk3 is missing or corrupt") y `zzzzzzzz-FragginTimes.pk3`.
- `fs_homepath /game/instances/srv_<modo>` → la carpeta de siempre del server (logs, stats, estado del watcher), con
  un `baseq3/` lleno de **enlaces simbólicos relativos** a la biblioteca (`Quake3/baseq3` y `Quake3/ftp`). No se copia
  nada. También se enlazan `baseq3/maps` (AAS que genera el watcher), `scripts` y `botfiles`, y en `cpma/` la cfg
  viva (`cfg`, `cfg-maps`, `modes`, `motd.txt`, ...).

Se arma desde el panel: **FTP → elegir modo → "Armar server"** (y después reiniciar ese server) o **"Armar prueba"**
(`modes/<modo>`, para el server de prueba `stacks/q3-ctf-test.yml` en :27970, que no se anuncia a los masters:
sus ajustes van en `modes/ctf/cpma/prueba.cfg` porque la cfg real pisa los `+set`). Prioridad al llenar:

1. **Siempre**: bots, modelos (md3) y otros recursos que están en `Quake3/baseq3` (hoy 161 pk3).
2. **Obligatorio**: los mapas de la rotación (`nextmap_<modo>.cfg` y listas `.cfg`) y el mapa con el que arranca la
   cfg del server (FT arranca con QLDM7, que no está en su rotación), más sus **dependencias**.
3. **Relleno**: mapas de las listas del modo (`*maps.txt`), después los del tipo que están en `baseq3`, después los de `ftp`.

**Dependencias** ([`panel/dependencias.py`](panel/dependencias.py)): muchos mapas usan texturas, shaders o sonidos de
OTRO pk3. Se leen los `.bsp` (lump de shaders + entidades) y lo que no está en la base ni en el modo se busca en la
biblioteca, sumando la menor cantidad de pk3 que lo cubra. No cuentan los `misc_model` ni `textures/common/*` (solo se
usan al compilar el mapa). El detalle queda en `instances/srv_<modo>/_dependencias.json`; lo de `"sin_origen"` son
recursos que no existen en ningún pk3 (errores de los mapas, en el server viejo tampoco se veían).

**FastDL**: nginx busca cada pk3 en `baseq3` y si no está en `ftp` (`try_files`), así se pueden bajar los mapas que
solo viven en la biblioteca. Los clientes ioquake3 usan `sv_dlURL` (HTTP) con `cl_allowDownload 1`; CNQ3 NO usa HTTP:
con `cl_allowDownload -1` baja por UDP del propio server (con `1` busca en los map servers de CNQ3 y falla).

Para volver al esquema viejo: `fs_basepath /game` en el compose **y** sacar los enlaces de `instances/srv_*/baseq3`
(si no, cada pk3 se carga dos veces).

## Límite de pk3, arenas y sv_pure

Hay tres techos distintos; el generador respeta los dos que aplican hoy (`LIMITE_PK3` y `LIMITE_ARENAS` en `panel/app.py`).

**1. `sv_pure 1` → ~220 pk3 en total.** `sv_pure` es un anti-trampa: el server le dice al cliente qué pk3 puede usar
(nadie mete un pk3 propio con paredes transparentes o modelos fosforescentes). Esa lista viaja en el *systeminfo*,
que el motor limita a **8192 bytes** (`BIG_INFO_STRING`): van `sv_paks` (checksum de cada pk3, ~11 caracteres) y
`sv_pakNames` (nombre de cada pk3, 15-25 caracteres) → ~35 bytes por pk3 → 8192 / 35 ≈ 230, menos el resto de las
variables ≈ **220 pk3**. Si se pasa, el motor no corta la lista: **descarta la variable entera** ("BIG Info string
length exceeded" en el log), el cliente se queda sin la lista, queda "impuro" y lo patean (según el mapa). Eso eran
las desconexiones de octubre 2026 (medido: 269 pk3 → ~8,9 KB). Con este esquema no da: base (~54) + siempre (161) ya
son ~215 antes del primer mapa.

**Por eso los servers corren con `sv_pure 0`** (`seta sv_pure 0` en `cpma/cfg/yimq3a-cpma-*-server-gemini.cfg`;
en ioq3 gana la cfg sobre el `+set sv_pure 1` del compose). Con `pure 0` esas listas no se mandan y la cantidad de pk3
deja de importar para el info string. Para una comunidad como la nuestra pesa más tener rotaciones grandes y los
modelos propios que el anti-trampa; CPMA igual puede forzar modelos/colores de los enemigos. **Si algún día se vuelve
a `sv_pure 1`, bajar `LIMITE_PK3` a ~200.**

**2. `MAX_PAKFILES` = 1024 pk3 por carpeta** (motor): los que sobran, en orden alfabético, ni se cargan.
`LIMITE_PK3` = 900 en total (base + modo) deja margen.

**3. `MAX_ARENAS` = 1024 fichas de arena** (qagame): cada mapa trae su ficha en `scripts/*.arena` (o en
`scripts/arenas.txt`) y el juego carga como mucho 1024; las demás se ignoran con "Max infos exceeded" y esos mapas
quedan sin ficha (los bots sacan datos de ahí). El conteo imita al juego: cada `.arena` cuenta una vez aunque esté en
varios pk3, y `arenas.txt` uno solo. **En la práctica este es el techo que manda** (FFA y 1v1 lo pasaban con 850 pk3):
`LIMITE_ARENAS` = 1000.

Resultado (2026-11-12): FFA 736 pk3, 1v1 822, 2v2 806, TDM 806, CTF 572 (todos los CTF), CA 230, FT 243, RA3 249.
Rotaciones completas en todos; quedan afuera (en `ftp`) unos 517 pk3 FFA, 92 de 1v1 y 28 de TDM. Ningún server
muestra "Info string length exceeded" ni "Max infos exceeded".

## Repos relacionados

- **Launcher** y **generador**: desde 2026-12-05 viven en este repo (`launcher/` y `generador/`). Los repos de antes
  quedan como historia: [yimgame/q3a-server-launcher](https://github.com/yimgame/q3a-server-launcher) y
  [yimgame/Quake-3-Map-List-Config-Generator](https://github.com/yimgame/Quake-3-Map-List-Config-Generator). Este último
  sigue siendo la **versión de escritorio para Windows** (GUI + .exe); acá está solo la versión web del server.
- **Sitio Yim Game** (ranking, partidas, demos): [yimgame/Gaming-Platform](https://github.com/yimgame/Gaming-Platform).
- **Aviso por Telegram cuando entra un humano** (`q3_humanos.py`) y el monitoreo general: repo de administración del
  homelab (LXC 104), porque usan sus credenciales.

## Configuración y secretos

Todas las variables están en [`.env.example`](.env.example) con valores de ejemplo (copiarlo a `.env`, que está
en `.gitignore`). Nada de claves en este repo. La rcon password está en las cfg del juego (`cpma/cfg/*server*.cfg`) y en los `.env`
de quien la usa; el watcher la lee de la cfg. La key SSH del watcher (`Quake3/scripts/pve_ctf_watcher_key`) es de un
forced command del host que solo puede reiniciar el server CTF; nunca va al repo (`.gitignore`).

## Historia

- 2026-10-26: se crea este repo; el watcher se mueve acá desde `q3_server_launcher/watcher`; panel unificado (:3020);
  compose unificado validado con `docker compose config`.
- 2026-10-31: migrado a un único stack de Portainer (`q3_server_tools`, id 59); se borraron los stacks 34, 39, 40, 41 y 58.
- Los scripts viejos de `Quake3/scripts` (`ctf_nextmap_watcher.py`, `generar_nextmap.py`, `aplicar_nextmap.py`)
  quedaron reemplazados por el watcher y ya no corren.
- 2026-11-12: un baseq3 por modo (base mínima `gamesrv/q3` + enlaces), dependencias entre pk3, FastDL con `ftp` de
  segundo origen, límites de pk3/arenas documentados arriba. Solapa FTP del panel con lectura/escritura.
- 2026-12-05: launcher y generador integrados al repo (`launcher/`, `generador/`), mismo diseño en las tres apps
  (`comun/`), número de mapa N/total en las tarjetas del panel con lista para saltar, mapserver CNQ3 en el compose.
