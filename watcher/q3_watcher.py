#!/usr/bin/env python3
"""
Watcher de los servers Quake 3 (CPMA/ioq3ded), parte de q3a-server-launcher. Corre con red host junto a los servers.
Toda la configuración sale de variables de entorno (ver watcher/README.md); los valores por defecto son los del
server donde nació (8 servers CPMA en 27960-27967, Quake 3 montado en /game).

1) Alias de rotación siempre al día, en los 8 servers: lee el qconsole.log de cada uno y, cada vez que carga un
   mapa (línea "Server: <mapa>" de ioquake3, venga de /rcon vstr next, de la rotación de CPMA, de un callvote o de
   un reinicio), pone por rcon: actual = mapa[N/total], mapa_actual, siguiente/next/nextmap = vN+1,
   anterior/prev = vN-1 y volver = el mapa REAL de antes. Así "vstr next/prev/volver" parten del mapa verdadero.
   La lista y el orden salen de cpma/cfg-maps/nextmap_<modo>.cfg (la cadena vstr v1..vN).

2) AAS de bots automático: si un server escribe "Fatal: aas file maps/X.aas is out of date" o "can't open
   maps/X.aas", busca X.bsp (suelto en baseq3/maps o adentro de los pk3 de baseq3/cpma, gana el último en orden como
   hace el juego), lo compila con bspc (tools/bspc-ttimo, github TTimo/bspc), deja maps/X.aas suelto en baseq3 (los
   archivos sueltos le ganan a los pk3 en ioq3) y, si el server sigue en ese mapa, lo recarga para que los bots lo
   tomen. Un intento por mapa: el resultado queda en tools/aas_generados.json (borrar la entrada para reintentar).
   También compila cuando el AAS carga pero está mal hecho (AAS viejo adentro del pk3: el log tira muchos
   "X not reachable for bots" y los bots quedan quietos), a partir de Q3_AAS_INALCANZABLES avisos en una carga.
   A pedido: el panel (pestaña Watcher → Compilar AAS) anota {mapa, modo} en tools/aas_pedidos.json; el watcher lo
   levanta en segundos, borra la entrada del registro y lo compila de nuevo (y recarga el mapa si se está jugando).

3) Salud del server CTF: cada HEALTHCHECK_INTERVAL s le manda "getstatus"; si no contesta varias veces seguidas
   lo reinicia por el canal SSH acotado (pct exec 101 -- docker restart quake3_ctf).

4) IPs fijas de los master servers: ioq3 resuelve por DNS los sv_master en CADA heartbeat (cada 5 min y en cada
   cambio de mapa) dentro del hilo del juego; si el DNS tarda (caché fría), el server se congela 0,5-6 s ("Hitch
   warning"). Por eso las cfg tienen `seta sv_masterN "IP:puerto"   // nombre`. Cada MASTERS_INTERVALO s (y al
   arrancar), en un hilo aparte, resuelve cada nombre; si la IP de la cfg ya no es una de las suyas, la cambia en
   todas las cpma/cfg/*server*.cfg y en vivo por rcon en todos los servers. Q3_MASTERS="" lo apaga.

5) Modo de juego correcto: cada server tiene su modo en la cfg (`seta mode_start "TDM"`). CPMA puede quedar en
   otro (un voto de los jugadores, o un mapa con modo propio si server_useMapModes vuelve a 1) y, una vez
   cambiado, lo arrastra de mapa en mapa: solo vuelve con un reinicio del server. Cada MODO_INTERVALO s compara
   mode_current con el de la cfg; si difiere y NO hay humanos (todos ping 0) durante MODO_VACIO_CHEQUEOS
   revisiones seguidas, lo reinicia por el panel (POST /api/reiniciar?modo=X, el panel tiene el socket de
   Docker), como mucho una vez cada MODO_ENFRIAMIENTO s por server. Con humanos no se toca: si lo votaron, se
   respeta hasta que el server quede vacío. Q3_MODO=0 lo apaga.

6) Un solo overtime: CPMA con "overtime 1" (timed) juega períodos de overtime hasta que alguien gane; con bots
   que no anotan, un CTF quedó 60 minutos en overtime 0 a 0. Cada OT_INTERVALO s mira Score_Time de cada server
   (getstatus: "OT mm:ss" = tiempo total de partida); cuando pasó el primer período de overtime (Q3_OT_SEGUNDOS,
   300 por equipo; Q3_OT_SEGUNDOS_1V1, 120 en 1v1/FFA, que CPMA usa de 2 min) y sigue el overtime (o sea, empatado),
   manda por rcon "callvote overtime 2" (sin overtime: termina empatado en el momento). Cuando arranca la partida
   siguiente vuelve a "callvote overtime 1". Solo actúa si el server está en overtime por tiempo (1); si alguien
   votó muerte súbita (0) o sin overtime (2), no lo toca. Q3_OT_UNICO=0 lo apaga.

7) Retomar la rotación (2026-12-07): cada vez que un server carga un mapa de su cadena, guarda en
   tools/rotacion_estado.json en qué mapa (vN) va. Si el server se reinicia (el qconsole.log vuelve a empezar), en
   vez de arrancar de nuevo desde el mapa de la cfg, vuelve por rcon al mapa donde estaba (vstr vN). Freno contra
   loops: si el mismo mapa ya se retomó hace menos de Q3_RETOMAR_FRENO s (un mapa que tira el server), arranca normal.
   Q3_RETOMAR=0 lo apaga.

8) Logs de partidas por día (2026-12-08): una vez por día, a partir de Q3_LOGS_HORA (5 de la mañana, hora del
   container), cada instances/<server>/<mod>/games.log se comprime en <mod>/logs/games-<fecha>.log.gz (lo jugado hasta
   esa mañana) y se vacía (el server lo tiene abierto en modo append, sigue escribiendo al final sin problema). Se
   guardan Q3_LOGS_DIAS días (30); los más viejos se borran. qconsole.log NO se toca (lo lee este mismo watcher).
   La web de Yim Game (player-kinds) lee los games.log de forma incremental y detecta solo el vaciado.
   Q3_LOGS=0 lo apaga.

(Antes este script también forzaba la rotación de CTF, pero buscaba "Map:" -que ioq3 no escribe- y nunca actuó;
 CPMA rota bien solo, así que esa parte se sacó.)
"""
import glob
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import zipfile

def _servers(texto):
    """"ctf:27964,tdm:27963" -> {"ctf": 27964, "tdm": 27963}"""
    return {m.strip(): int(p) for m, p in (x.split(":") for x in texto.split(",") if ":" in x)}


SERVERS = _servers(os.environ.get("Q3_SERVERS", "ctf:27964,tdm:27963,ft:27966,ra3:27967,2v2:27962,ca:27965,ffa:27960,1v1:27961,ntf:27978"))
BASE = os.environ.get("Q3_BASE", "/game")                       # carpeta de Quake 3 (baseq3, cpma, instances)
LOG = BASE + os.environ.get("Q3_LOG", "/instances/srv_{modo}/cpma/qconsole.log")
CADENA = BASE + os.environ.get("Q3_CADENA", "/cpma/cfg-maps/nextmap_{modo}.cfg")
CFG = BASE + os.environ.get("Q3_CFG", "/cpma/cfg/yimq3a-cpma-{modo}-server-gemini.cfg")   # de acá sale la rconpassword
# Team Arena fijos (2026-12-08): fs_game missionpack, sus rutas son otras. Rotación = la que arma el generador.
SERVERS_TA = _servers(os.environ.get("Q3_SERVERS_TA", "oneflag:27975,overload:27976,harvester:27977"))
SERVERS.update(SERVERS_TA)
TA = set(SERVERS_TA)


def ruta_log(modo):
    return f"{BASE}/instances/srv_ta_{modo}/missionpack/qconsole.log" if modo in TA else LOG.format(modo=modo)


def ruta_cadena(modo):
    return f"{BASE}/missionpack/cfg-maps/nextmap_ta_{modo}.cfg" if modo in TA else CADENA.format(modo=modo)


def ruta_cfg(modo):
    return f"{BASE}/missionpack/cfg/yimq3a-ta-server.cfg" if modo in TA else CFG.format(modo=modo)
RCON_HOST = os.environ.get("Q3_RCON_HOST", "127.0.0.1")
SERVER_RE = re.compile(r"^Server: (\S+)\s*$")
AAS_RE = re.compile(r"(?:aas file maps/([^\s.]+)\.aas is out of date|can't open maps/([^\s.]+)\.aas)", re.I)

# --- retomar la rotación donde quedó después de un reinicio (Q3_RETOMAR=0 lo apaga) ---
RETOMAR = os.environ.get("Q3_RETOMAR", "1") != "0"
RETOMAR_FRENO = int(os.environ.get("Q3_RETOMAR_FRENO", "300"))
ESTADO_ROT = BASE + "/tools/rotacion_estado.json"
_estado_lock = threading.Lock()


def _estado_rot():
    try:
        return json.load(open(ESTADO_ROT))
    except (OSError, ValueError):
        return {}


def _guardar_estado_rot(modo, datos):
    with _estado_lock:
        e = _estado_rot()
        e[modo] = {**e.get(modo, {}), **datos}
        tmp = ESTADO_ROT + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(e, fh, indent=1)
        os.replace(tmp, ESTADO_ROT)


# --- AAS automático (Q3_AAS=0 lo apaga) ---
AAS_ACTIVO = os.environ.get("Q3_AAS", "1") != "0"
BSPC = os.environ.get("Q3_BSPC", BASE + "/tools/bspc-ttimo")   # ver watcher/build_bspc.sh
AAS_TRABAJO = BASE + "/tools/trabajo"
AAS_REGISTRO = BASE + "/tools/aas_generados.json"
AAS_DESTINO = BASE + "/baseq3/maps"
AAS_PEDIDOS = BASE + "/tools/aas_pedidos.json"

# --- logs de partidas comprimidos por día (Q3_LOGS=0 lo apaga) ---
LOGS_ACTIVO = os.environ.get("Q3_LOGS", "1") != "0"
LOGS_HORA = int(os.environ.get("Q3_LOGS_HORA", "5"))
LOGS_DIAS = int(os.environ.get("Q3_LOGS_DIAS", "30"))
LOGS_ESTADO = BASE + "/tools/logs_rotados.json"                  # lo escribe el panel (botón «Compilar AAS»)
AAS_INALCANZABLES = int(os.environ.get("Q3_AAS_INALCANZABLES", "8"))   # avisos "not reachable" = AAS mal hecho
AAS_CARGADO_RE = re.compile(r"loaded maps/([^\s.]+)\.aas", re.I)
# --- conexiones de humanos (2026-12-13): los bots no pasan por el challenge, así que «Client N connecting with X challenge
# ping» es siempre una persona; el nombre sale del ClientUserinfoChanged de ese cliente. Se anotan en tools/conexiones.jsonl
# y el aviso de Telegram (q3_humanos.py en el 104) las lee por el panel (/api/conexiones): avisa CADA conexión, aunque dure segundos.
CONEXION_RE = re.compile(r"^Client (\d+) connecting with (\d+) challenge ping")
USERINFO_RE = re.compile(r"^ClientUserinfoChanged: (\d+) n\\([^\\]*)")
CONEXIONES = BASE + "/tools/conexiones.jsonl"
_conex_lock = threading.Lock()


def anotar_conexion(modo, puerto, nombre, ping):
    limpio = re.sub(r"\^(x[0-9a-fA-F]{6}|.)", "", nombre).strip()
    fila = {"t": round(time.time(), 3), "modo": modo, "puerto": puerto, "nombre": limpio, "ping": ping}
    with _conex_lock:
        try:
            with open(CONEXIONES, "a", encoding="utf-8") as f:
                f.write(json.dumps(fila, ensure_ascii=False) + "\n")
            if os.path.getsize(CONEXIONES) > 512 * 1024:             # se queda con las últimas 2000
                lineas = open(CONEXIONES, encoding="utf-8").read().splitlines()[-2000:]
                with open(CONEXIONES, "r+", encoding="utf-8") as f:
                    f.seek(0); f.write("\n".join(lineas) + "\n"); f.truncate()
        except OSError as e:
            print(f"[conexiones] no pude anotar: {e}", flush=True)
    print(f"[conexiones] {modo}: entró {limpio} (ping {ping})", flush=True)
_aas_lock = threading.Lock()

# --- salud de un server (por defecto CTF): si no contesta, lo reinicia por ssh. Sin key no hace nada ---
SALUD_SERVER = os.environ.get("Q3_SALUD_SERVER", "ctf")
SSH_KEY_PATH = os.environ.get("Q3_SSH_KEY", "/root/.ssh/watcher_key")
SSH_HOST = os.environ.get("Q3_SSH_HOST", "192.168.0.200")      # forced command del lado del host: "restart-ctf"
HEALTHCHECK_INTERVAL = 30

# --- IPs fijas de los master servers (sv_master1..N, en ese orden) ---
MASTERS = [m.strip() for m in os.environ.get(
    "Q3_MASTERS", "master.quake3arena.com,directory.ioquake3.org,master.quakeservers.net:27950,"
                  "master.maverickservers.com:27950,dpmaster.deathmask.net:27950").split(",") if m.strip()]
MASTERS_CFGS = BASE + os.environ.get("Q3_MASTERS_CFGS", "/cpma/cfg/*server*.cfg")
MASTERS_INTERVALO = int(os.environ.get("Q3_MASTERS_INTERVALO", str(6 * 3600)))
# --- modo de juego correcto (ver 5) ---
MODO_ACTIVO = os.environ.get("Q3_MODO", "1") != "0"
PANEL_URL = os.environ.get("Q3_PANEL_URL", "http://127.0.0.1:3020")
MODO_INTERVALO = int(os.environ.get("Q3_MODO_INTERVALO", "60"))
MODO_VACIO_CHEQUEOS = int(os.environ.get("Q3_MODO_VACIO_CHEQUEOS", "2"))
MODO_ENFRIAMIENTO = int(os.environ.get("Q3_MODO_ENFRIAMIENTO", "900"))
MASTER_RE = re.compile(r'(?im)^\s*seta\s+sv_master(\d)\s+"([^":]+)(?::(\d+))?"[^\r\n]*')
HEALTHCHECK_FAILS_TO_RESTART = 3

# 6) un solo overtime
OT_ACTIVO = os.environ.get("Q3_OT_UNICO", "1") != "0"
OT_SEGUNDOS = int(os.environ.get("Q3_OT_SEGUNDOS", "300"))            # un período de overtime (modos por equipo)
OT_SEGUNDOS_1V1 = int(os.environ.get("Q3_OT_SEGUNDOS_1V1", "120"))    # 1v1 / FFA: CPMA usa rondas de 2 min
OT_INTERVALO = int(os.environ.get("Q3_OT_INTERVALO", "5"))
OT_MODOS_CORTOS = {"1V1", "FFA", "HM"}
RESTART_COOLDOWN = 90


# --- mapas baneados (2026-12-13): lista única tools/mapas_baneados.json (la arma el panel → Watcher) ---
# El watcher los saca de cada rotación (cfg-maps/nextmap_<modo>.cfg, renumerando la cadena), los marca -1 en las listas
# de CPMA (no se pueden votar), y si un server los está jugando o los carga (voto, a mano) pasa al próximo de la lista.
BANEADOS = BASE + "/tools/mapas_baneados.json"
BANEO_ACTIVO = os.environ.get("Q3_BANEADOS", "1") != "0"
_ban_cache = {"mt": None, "set": set()}


def baneados():
    """{nombre en minúsculas} de los mapas baneados (sin .bsp)."""
    try:
        mt = os.path.getmtime(BANEADOS)
    except OSError:
        return set()
    if mt != _ban_cache["mt"]:
        try:
            datos = json.load(open(BANEADOS))
            lista = datos.get("mapas", []) if isinstance(datos, dict) else datos
            _ban_cache["set"] = {str(x.get("mapa") if isinstance(x, dict) else x).lower().removesuffix(".bsp") for x in lista}
        except (OSError, ValueError):
            pass
        _ban_cache["mt"] = mt
    return _ban_cache["set"]


def _respaldo(ruta):
    """Copia a cfg-maps/_respaldo/ antes de tocar el archivo (igual que el generador)."""
    try:
        d = os.path.join(os.path.dirname(ruta), "_respaldo")
        os.makedirs(d, exist_ok=True)
        with open(ruta, "rb") as a, open(os.path.join(d, os.path.basename(ruta) + time.strftime(".%Y%m%d-%H%M%S")), "wb") as b:
            b.write(a.read())
    except OSError as e:
        print(f"[baneo] no pude respaldar {ruta}: {e}", flush=True)


def _escribir(ruta, texto):
    with open(ruta, "r+" if os.path.exists(ruta) else "w", encoding="utf-8") as f:   # r+: no cambiarle el dueño en el share
        f.seek(0); f.write(texto); f.truncate()


def armar_cadena(modo, mapas, ini=None, nota=""):
    """Misma cadena vstr que arma el generador (generar_nextmap), con la lista ya filtrada."""
    n = len(mapas)
    sig = lambda i: f"v{i % n + 1}"
    ant = lambda i: f"v{(i - 2) % n + 1}"
    out = [f"// Rotación manual (vstr chain) para {modo.upper()} -- {n} mapas, {nota or 'regenerada por el watcher'} {time.strftime('%Y-%m-%d %H:%M')}",
           "// /rcon vstr siguiente   (o next / nextmap)  -> pasa al próximo mapa de la lista",
           "// /rcon actual                               -> en qué mapa y número estás, ej. basesiege[1/42]",
           "// /rcon vstr v7                              -> salta directo al mapa número 7",
           "// /rcon vstr volver                          -> vuelve al mapa de antes del último salto",
           "// /rcon vstr anterior   (o prev)             -> el anterior en la lista", ""]
    for i, mp in enumerate(mapas, 1):
        out.append(f'set v{i} "vstr aca ; map {mp} ; set actual {mp}[{i}/{n}] ; set mapa_actual {mp} ; '
                   f'set siguiente vstr {sig(i)} ; set next vstr {sig(i)} ; set nextmap vstr {sig(i)} ; '
                   f'set anterior vstr {ant(i)} ; set prev vstr {ant(i)} ; set aca set volver vstr v{i}"')
    i0 = next((k for k, x in enumerate(mapas, 1) if ini and x.lower() == ini.lower()), 0)
    out += ["", f"// arranque: el server inicia en {ini or '?'}" + ("" if i0 else " (no está en la lista: el próximo es v1)"),
            f'set actual "{ini}[{i0}/{n}]"' if i0 else f'set actual "{ini or "?"}"',
            f'set mapa_actual "{ini or ""}"',
            *[f'set {c} "vstr {sig(i0) if i0 else "v1"}"' for c in ("siguiente", "next", "nextmap")],
            *[f'set {c} "vstr {ant(i0) if i0 else "v" + str(n)}"' for c in ("anterior", "prev")],
            f'set aca "set volver vstr v{i0}"' if i0 else 'set aca ""',
            f'set volver "vstr v{i0 if i0 else 1}"', ""]
    return "\n".join(out)


def marcar_listas_cpma(ban):
    """En las listas de mapas de CPMA (ctfmaps.cfg, tdmmaps.txt…) el baneado queda con minplayers -1 = no rota ni se vota."""
    for carpeta in (f"{BASE}/cpma/cfg-maps", f"{BASE}/missionpack/cfg-maps"):
        try:
            nombres = [x for x in os.listdir(carpeta) if x.endswith(("maps.cfg", "maps.txt")) and not x.startswith("nextmap_")]
        except OSError:
            continue
        for nombre in nombres:
            ruta = os.path.join(carpeta, nombre)
            try:
                lineas = open(ruta, errors="replace").read().split("\n")
            except OSError:
                continue
            cambio = False
            for i, l in enumerate(lineas):
                p = l.split()
                if len(p) >= 2 and p[0].lower() in ban and p[1] != "-1" and re.fullmatch(r"-?\d+", p[1]):
                    lineas[i] = re.sub(r"^(\s*\S+\s+)-?\d+", r"\g<1>-1", l, count=1)   # solo la 2ª columna (minplayers)
                    cambio = True
            if cambio:
                _respaldo(ruta)
                _escribir(ruta, "\n".join(lineas))
                print(f"[baneo] {nombre}: baneados marcados con -1 (no se pueden votar)", flush=True)


def aplicar_baneos(servers):
    """Saca los baneados de cada cadena; si un server está jugando uno (esté o no en su lista), pasa al próximo."""
    ban = baneados()
    if not ban:
        return
    for s in servers:
        ruta = ruta_cadena(s.modo)
        viejos = None
        try:
            txt = open(ruta, errors="replace").read()
            pares = sorted((int(a), b) for a, b in re.findall(r'^set v(\d+) "(?:vstr aca ; )?map (\S+)', txt, re.M))
            viejos = [m for _, m in pares]
            nuevos = [m for m in viejos if m.lower() not in ban]
            if len(nuevos) < len(viejos) and not nuevos:
                print(f"[baneo] {s.modo}: todos los mapas de la lista están baneados: no la toco", flush=True)
            elif len(nuevos) < len(viejos):
                quitados = [m for m in viejos if m.lower() in ban]
                ini = (re.search(r"^// arranque: el server inicia en (\S+)", txt, re.M) or [None, None])[1]
                ini = None if (not ini or ini == "?" or ini.lower() in ban) else ini
                _respaldo(ruta)
                _escribir(ruta, armar_cadena(s.modo, nuevos, ini, f"sin baneados ({', '.join(quitados)})"))
                print(f"[baneo] {s.modo}: saqué de la rotación {', '.join(quitados)} ({len(viejos)} → {len(nuevos)} mapas)", flush=True)
                s.cargar()
                rel = ruta.split("/missionpack/")[-1] if s.modo in TA else ruta.split("/cpma/")[-1]
                if s.password and rcon(s.port, s.password, f"exec {rel}"):
                    actual = s.mapa_corriendo()
                    if actual and actual.lower() not in ban:
                        s.sincronizar(actual, esperar=False)   # alias next/prev con la numeración nueva
            else:
                viejos = None                              # la lista no cambió
        except OSError:
            pass
        s.cargar()
        if not s.password:
            continue
        actual = s.mapa_corriendo()                         # lo está jugando (aunque no esté en la lista): al próximo
        if actual and actual.lower() in ban:
            saltar_baneado(s, actual, viejos)
    marcar_listas_cpma(ban)                                 # aunque no esté en ninguna rotación: que no se pueda votar


def saltar_baneado(s, mapa, lista_vieja=None):
    """El server está en un baneado: va al próximo de la lista (el que seguía en la rotación, o el siguiente al último guardado)."""
    s.cargar()
    if not s.mapas or not s.password:
        return False
    vieja = lista_vieja or []
    i = next((k for k, x in enumerate(vieja) if x.lower() == mapa.lower()), None)
    destino = None
    if i is not None:                                       # el que le seguía en la lista de antes y sigue en la nueva
        nuevos = {x.lower(): k for k, x in enumerate(s.mapas)}
        for paso in range(1, len(vieja) + 1):
            cand = vieja[(i + paso) % len(vieja)].lower()
            if cand in nuevos:
                destino = nuevos[cand]
                break
    if destino is None:                                     # lo cargaron de afuera (voto, a mano): el siguiente al último guardado
        g = _estado_rot().get(s.modo) or {}
        n = next((k for k, x in enumerate(s.mapas) if x.lower() == str(g.get("mapa") or "").lower()), None)
        destino = (n + 1) % len(s.mapas) if n is not None else 0
    rcon(s.port, s.password, f"vstr v{destino + 1}")
    print(f"[baneo] {s.modo}: {mapa} está baneado → paso a {s.mapas[destino]} [{destino + 1}/{len(s.mapas)}]", flush=True)
    return True


def vigilar_baneados(servers):
    """Cada vez que cambia la lista de baneados o se regenera una rotación, los vuelve a sacar."""
    firma = None
    while True:
        try:
            mt = [os.path.getmtime(BANEADOS) if os.path.exists(BANEADOS) else 0] + \
                 [os.path.getmtime(ruta_cadena(s.modo)) if os.path.exists(ruta_cadena(s.modo)) else 0 for s in servers]
            if mt != firma:
                firma = mt
                aplicar_baneos(servers)
                firma = [os.path.getmtime(BANEADOS) if os.path.exists(BANEADOS) else 0] + \
                        [os.path.getmtime(ruta_cadena(s.modo)) if os.path.exists(ruta_cadena(s.modo)) else 0 for s in servers]
        except Exception as e:
            print(f"[baneo] error: {e}", flush=True)
        time.sleep(5)


def rcon(port, password, command):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(2)
    try:
        s.sendto(b"\xff\xff\xff\xffrcon " + password.encode() + b" " + command.encode(), (RCON_HOST, port))
        try:
            return s.recvfrom(16384)[0][4:].decode(errors="replace")
        except socket.timeout:
            return ""
    finally:
        s.close()


def vivo(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(3)
    try:
        s.sendto(b"\xff\xff\xff\xffgetstatus", (RCON_HOST, port))
        return s.recvfrom(4096)[0].startswith(b"\xff\xff\xff\xffstatusResponse")
    except OSError:
        return False
    finally:
        s.close()


def reiniciar_ctf():
    if not os.path.exists(SSH_KEY_PATH):
        print("[salud] no encuentro la key ssh, no puedo reiniciar", flush=True)
        return
    r = subprocess.run(["ssh", "-i", SSH_KEY_PATH, "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=10",
                        "-o", "BatchMode=yes", f"root@{SSH_HOST}", "restart-ctf"], capture_output=True, text=True, timeout=30)
    print(f"[salud] reinicio pedido: exit={r.returncode} {r.stdout.strip()} {r.stderr.strip()[:120]}", flush=True)


class Server:
    def __init__(self, modo, port):
        self.modo, self.port = modo, port
        self.log = ruta_log(modo)
        self.pos = os.path.getsize(self.log) if os.path.exists(self.log) else 0   # no releer historia vieja
        self.anterior = None          # mapa real de antes (para "volver")
        self.mapas, self.mtime_cadena, self.password = [], 0, ""
        self.reinicio = False         # el log volvió a empezar: el próximo mapa es el de arranque de la cfg
        self.cabeza = self._cabeza()  # 1ª línea del log ("logfile opened on <fecha>"): cambia en cada arranque
        self.aas_mapa, self.inalcanzables = None, 0      # AAS que acaba de cargar y cuántos "not reachable" tiró

    def cargar(self):
        """Relee la cadena y la contraseña si cambiaron (por si se regenera nextmap_<modo>.cfg)."""
        ruta = ruta_cadena(self.modo)
        try:
            mt = os.path.getmtime(ruta)
        except OSError:
            return
        try:
            mt_cfg = os.path.getmtime(ruta_cfg(self.modo))
        except OSError:
            mt_cfg = 0
        if mt_cfg != getattr(self, "mtime_cfg", None):     # cambiaron la rconpassword (panel → 🔑 Rcon)
            self.mtime_cfg = mt_cfg
            try:
                m = re.search(r'rconpassword\s+"([^"]+)"', open(ruta_cfg(self.modo), errors="replace").read())
                self.password = m.group(1) if m else self.password
            except OSError:
                pass
        if mt != self.mtime_cadena:
            txt = open(ruta, errors="replace").read()
            pares = sorted((int(a), b) for a, b in re.findall(r'^set v(\d+) "(?:vstr aca ; )?map (\S+)', txt, re.M))
            self.mapas, self.mtime_cadena = [m for _, m in pares], mt
            m = re.search(r'rconpassword\s+"([^"]+)"', open(ruta_cfg(self.modo), errors="replace").read())
            self.password = m.group(1) if m else ""
            print(f"[{self.modo}] {len(self.mapas)} mapas en la cadena", flush=True)

    def nuevos_mapas(self):
        """Eventos nuevos del log: ("mapa", nombre) cuando carga un mapa, ("aas", nombre) cuando a los bots les falta el AAS."""
        if not os.path.exists(self.log):
            return []
        tam = os.path.getsize(self.log)
        cab = self._cabeza()
        if tam < self.pos or (cab and self.cabeza and cab != self.cabeza):   # log nuevo (reinicio del server)
            self.pos = 0
            self.reinicio = True
        self.cabeza = cab or self.cabeza
        with open(self.log, "r", errors="replace") as f:
            f.seek(self.pos)
            lineas = f.readlines()
            self.pos = f.tell()
        eventos = []
        pend = getattr(self, "conectando", {})
        for l in lineas:
            c = CONEXION_RE.match(l.strip())
            if c:                                   # el n° es el del challenge, no el del jugador: lo da el ClientConnect siguiente
                pend["_ping"] = int(c.group(2))
                continue
            cc = re.match(r"^ClientConnect: (\d+)", l.strip())
            if cc and "_ping" in pend:
                pend[cc.group(1)] = pend.pop("_ping")
                continue
            u = USERINFO_RE.match(l.strip())
            if u and u.group(1) in pend:
                anotar_conexion(self.modo, self.port, u.group(2), pend.pop(u.group(1)))
                continue
            if "Common Initialization Complete" in l:   # arranque del server (aunque el log nuevo ya sea más largo que el viejo)
                self.reinicio = True
                pend.clear()
                continue
            m = SERVER_RE.match(l.strip())
            if m:
                eventos.append(("mapa", m.group(1)))
                continue
            a = AAS_RE.search(l)
            if a:
                eventos.append(("aas", a.group(1) or a.group(2)))
                continue
            c = AAS_CARGADO_RE.search(l)
            if c:
                self.aas_mapa, self.inalcanzables = c.group(1), 0
            elif self.aas_mapa and "not reachable for bots" in l:
                self.inalcanzables += 1
                if self.inalcanzables == AAS_INALCANZABLES:   # una vez por carga; el registro evita repetir
                    print(f"[aas] {self.modo}: {self.aas_mapa}.aas carga pero los bots no llegan a "
                          f"{AAS_INALCANZABLES}+ ítems: lo recompilo", flush=True)
                    eventos.append(("aas", self.aas_mapa))
        self.conectando = pend
        return eventos

    def recargar_si_sigue(self, mapa):
        """Recarga el mapa para que el botlib lea el AAS nuevo (map_restart no lo relee). Con vstr si está en la cadena."""
        actual = self.mapa_corriendo()
        if not actual or actual.lower() != mapa.lower():
            print(f"[aas] {self.modo}: ya no está en {mapa} (está en {actual}), queda listo para la próxima", flush=True)
            return
        idx = next((i for i, x in enumerate(self.mapas) if x.lower() == mapa.lower()), None)
        rcon(self.port, self.password, f"vstr v{idx + 1}" if idx is not None else f"map {mapa}")
        print(f"[aas] {self.modo}: recargué {mapa} para que los bots usen el AAS nuevo", flush=True)

    def _cabeza(self):
        try:
            with open(self.log, "r", errors="replace") as f:
                return f.readline(200).strip()
        except OSError:
            return ""

    def retomar(self, mapa_arranque):
        """Después de un reinicio: volver al mapa de la rotación donde estaba. True si mandó el cambio."""
        if not RETOMAR:
            return False
        g = _estado_rot().get(self.modo) or {}
        guardado = g.get("mapa")
        if not guardado or guardado.lower() == mapa_arranque.lower():
            return False
        idx = next((i for i, x in enumerate(self.mapas) if x.lower() == guardado.lower()), None)
        if idx is None:
            print(f"[retomar] {self.modo}: {guardado} ya no está en la cadena, arranca normal en {mapa_arranque}", flush=True)
            return False
        if g.get("retomado") == guardado and time.time() - g.get("retomado_t", 0) < RETOMAR_FRENO:
            print(f"[retomar] {self.modo}: ya retomé {guardado} hace menos de {RETOMAR_FRENO}s (¿ese mapa tira el server?): "
                  f"arranca normal en {mapa_arranque}", flush=True)
            return False
        _guardar_estado_rot(self.modo, {"retomado": guardado, "retomado_t": time.time()})
        rcon(self.port, self.password, f"vstr v{idx + 1}")
        print(f"[retomar] {self.modo}: se reinició (arrancó en {mapa_arranque}); vuelvo a {guardado} [{idx + 1}/{len(self.mapas)}]", flush=True)
        return True

    def mapa_corriendo(self):
        r = rcon(self.port, self.password, "mapname")
        m = re.search(r'"mapname" is:"([^"^]+)', r)
        return m.group(1) if m else None

    def sincronizar(self, mapa, esperar=True):
        self.cargar()
        if not self.password or not self.mapas:
            return
        if esperar:
            time.sleep(3)                  # que termine de cargar el mapa antes de setear cvars
        n = len(self.mapas)
        idx = next((i for i, x in enumerate(self.mapas) if x.lower() == mapa.lower()), None)
        if self.reinicio:
            self.reinicio = False
            if self.retomar(mapa):
                return                     # el server carga el mapa guardado y eso vuelve a pasar por acá
        if BANEO_ACTIVO and mapa.lower() in baneados():   # baneado (voto, a mano, arranque): al próximo de la lista
            if saltar_baneado(self, mapa):
                return
        if idx is not None and RETOMAR:
            _guardar_estado_rot(self.modo, {"mapa": self.mapas[idx], "n": idx + 1, "total": n,
                                            "cuando": time.strftime("%Y-%m-%d %H:%M:%S")})
        cmds = []
        if idx is not None:
            sig, ant = f"v{(idx + 1) % n + 1}", f"v{(idx - 1) % n + 1}"
            cmds += [f"set actual {self.mapas[idx]}[{idx + 1}/{n}]", f"set mapa_actual {self.mapas[idx]}",
                     f"set siguiente vstr {sig}", f"set next vstr {sig}", f"set nextmap vstr {sig}",
                     f"set anterior vstr {ant}", f"set prev vstr {ant}", f"set aca set volver vstr v{idx + 1}"]
        else:
            cmds += [f"set actual {mapa}[fuera_de_lista]", f"set mapa_actual {mapa}",
                     "set siguiente vstr v1", "set next vstr v1", "set nextmap vstr v1",
                     f"set anterior vstr v{n}", f"set prev vstr v{n}", 'set aca ""']
        ia = next((i for i, x in enumerate(self.mapas) if self.anterior and x.lower() == self.anterior.lower()), None)
        if ia is not None and (idx is None or ia != idx):
            cmds.append(f"set volver vstr v{ia + 1}")          # el mapa real de antes
        for c in cmds:                     # por rcon el ";" no separa comandos: uno por uno
            rcon(self.port, self.password, c)
        print(f"[{self.modo}] cargó {mapa} -> actual={idx + 1 if idx is not None else '?'}/{n}"
              f" volver={self.anterior or '-'}", flush=True)
        self.anterior = mapa


def _registro():
    try:
        return json.load(open(AAS_REGISTRO))
    except (OSError, ValueError):
        return {}


def buscar_bsp(mapa, modo=None):
    """Devuelve (origen, bytes) del .bsp que usa el juego: suelto en baseq3/maps o el del pk3 que gana (último alfabético).
    Busca en la carpeta del server (instances/srv_<modo>/baseq3, enlaces que arma el panel), en baseq3 y cpma, y si no
    aparece, en ftp/ (donde quedan los pk3 desde la carpeta por modo)."""
    suelto = os.path.join(AAS_DESTINO, mapa + ".bsp")
    if os.path.exists(suelto):
        return suelto, open(suelto, "rb").read()
    encontrado = None
    grupos = ([[f"instances/srv_{modo}/baseq3"]] if modo else []) + [["baseq3", "cpma"], ["ftp"]]
    for grupo in grupos:                    # el primer grupo donde aparece manda (cpma le gana a baseq3)
        for carpeta in grupo:
            for pk3 in sorted(glob.glob(f"{BASE}/{carpeta}/*.pk3") + glob.glob(f"{BASE}/{carpeta}/*.PK3"), key=str.lower):
                try:
                    with zipfile.ZipFile(pk3) as z:
                        for n in z.namelist():
                            if n.lower() == f"maps/{mapa.lower()}.bsp":
                                encontrado = (pk3, n)
                except (zipfile.BadZipFile, OSError):
                    pass
        if encontrado:
            break
    if not encontrado:
        return None, None
    with zipfile.ZipFile(encontrado[0]) as z:
        return f"{os.path.basename(encontrado[0])}/{encontrado[1]}", z.read(encontrado[1])


def generar_aas(servidor, mapa):
    """Compila el AAS de un mapa (un intento por mapa) y recarga el mapa si el server sigue ahí."""
    with _aas_lock:
        reg = _registro()
        if mapa.lower() in reg:
            return
        reg[mapa.lower()] = {"estado": "compilando", "server": servidor.modo, "fecha": time.strftime("%Y-%m-%d %H:%M")}
        json.dump(reg, open(AAS_REGISTRO, "w"), indent=1)
    t0 = time.time()
    try:
        origen, datos = buscar_bsp(mapa, servidor.modo)
        if not datos:
            raise RuntimeError("no encontré el .bsp en baseq3/maps ni en los pk3")
        os.makedirs(f"{AAS_TRABAJO}/maps", exist_ok=True)
        bsp = f"{AAS_TRABAJO}/maps/{mapa}.bsp"
        open(bsp, "wb").write(datos)
        print(f"[aas] {servidor.modo}: compilando {mapa}.aas desde {origen}…", flush=True)
        r = subprocess.run(["nice", "-n", "10", BSPC, "-bsp2aas", bsp, "-threads", "4", "-forcesidesvisible"], cwd=AAS_TRABAJO,
                           capture_output=True, text=True, timeout=900)
        aas = bsp[:-4] + ".aas"
        if r.returncode != 0 or not os.path.exists(aas):
            raise RuntimeError(f"bspc falló (exit {r.returncode}): {(r.stdout + r.stderr)[-200:]}")
        areas = (re.findall(r"numareas = (\d+)", r.stdout) or ["?"])[-1]
        shutil.copyfile(aas, os.path.join(AAS_DESTINO, mapa + ".aas"))
        os.remove(bsp); os.remove(aas)
        estado = {"estado": "ok", "origen": origen, "areas": areas, "segundos": round(time.time() - t0)}
        print(f"[aas] {servidor.modo}: {mapa}.aas listo ({areas} áreas, {estado['segundos']}s)", flush=True)
    except Exception as e:
        estado = {"estado": "error", "detalle": str(e)[:300]}
        print(f"[aas] {servidor.modo}: no pude generar {mapa}.aas: {e}", flush=True)
    with _aas_lock:
        reg = _registro()
        reg[mapa.lower()] = dict(reg.get(mapa.lower(), {}), **estado)
        json.dump(reg, open(AAS_REGISTRO, "w"), indent=1)
    if estado["estado"] == "ok":
        try:
            servidor.recargar_si_sigue(mapa)
        except Exception as e:
            print(f"[aas] {servidor.modo}: no pude recargar {mapa}: {e}", flush=True)


def actualizar_masters(servers):
    """Resuelve los nombres de los masters y, si alguno cambió de IP, lo cambia en las cfg y en vivo."""
    cambios = {}
    for i, entrada in enumerate(MASTERS, start=1):
        nombre, _, puerto = entrada.partition(":")
        try:
            ips = sorted({a[4][0] for a in socket.getaddrinfo(nombre, int(puerto or 27950), socket.AF_INET,
                                                               socket.SOCK_DGRAM)})
        except OSError as e:
            print(f"[masters] no pude resolver {nombre}: {e} (dejo la IP que estaba)", flush=True)
            continue
        cambios[i] = (nombre, ips, puerto or "27950")
    modificados = {}
    for archivo in glob.glob(MASTERS_CFGS):
        try:
            texto = open(archivo, encoding="latin1").read()
        except OSError:
            continue
        nuevo = texto
        for m in MASTER_RE.finditer(texto):
            i = int(m.group(1))
            if i not in cambios or m.group(2) in cambios[i][1]:
                continue                                    # sin datos, o la IP sigue siendo válida
            nombre, ips, puerto = cambios[i]
            nuevo = nuevo.replace(m.group(0), f'seta sv_master{i} "{ips[0]}:{puerto}"   // {nombre}')
            modificados[i] = (nombre, m.group(2), ips[0], puerto)
        if nuevo != texto:
            with open(archivo, "r+", encoding="latin1") as f:   # r+ para no cambiarle el dueño en el share
                f.write(nuevo)
                f.truncate()
    for i, (nombre, vieja, ip, puerto) in modificados.items():
        print(f"[masters] {nombre}: {vieja} -> {ip}", flush=True)
        for s in servers:
            if s.password:
                rcon(s.port, s.password, f"set sv_master{i} {ip}:{puerto}")
    if not modificados:
        print(f"[masters] IPs al día ({len(cambios)}/{len(MASTERS)} resueltas)", flush=True)


def estado_modo(port):
    """(mode_current, humanos) por getstatus; (None, None) si no contesta."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(1.5)
    try:
        sock.sendto(b"\xff\xff\xff\xffgetstatus\n", (RCON_HOST, port))
        datos = sock.recv(65535).decode("latin1")
    except OSError:
        return None, None
    finally:
        sock.close()
    lineas = datos.split("\n")
    partes = lineas[1].split("\\")[1:] if len(lineas) > 1 else []
    info = dict(zip(partes[0::2], partes[1::2]))
    humanos = sum(1 for l in lineas[2:] if re.match(r'^-?\d+ [1-9]\d* "', l.strip()))
    return info.get("mode_current"), humanos


def modo_esperado(modo):
    try:
        m = re.search(r'(?im)^\s*seta?\s+mode_start\s+"?([^"\s]+)', open(CFG.format(modo=modo), errors="replace").read())
        return m.group(1).upper() if m else None
    except OSError:
        return None


def vigilar_modos(servers):
    vacios, ultimo_reinicio, avisado = {}, {}, {}
    while True:
        time.sleep(MODO_INTERVALO)
        for s in servers:
            if s.modo in TA:                 # mode_current es de CPMA
                continue
            try:
                esperado = modo_esperado(s.modo)
                actual, humanos = estado_modo(s.port)
                if not esperado or actual is None:          # sin modo en la cfg, o CPMA no lo informa (RA3)
                    continue
                if actual.upper() == esperado:
                    vacios[s.modo] = 0
                    avisado.pop(s.modo, None)
                    continue
                if humanos:
                    vacios[s.modo] = 0
                    if not avisado.get(s.modo):
                        print(f"[modo] {s.modo}: está en {actual} (debería {esperado}) pero hay {humanos} humano(s): "
                              f"lo respeto hasta que quede vacío", flush=True)
                        avisado[s.modo] = True
                    continue
                vacios[s.modo] = vacios.get(s.modo, 0) + 1
                if vacios[s.modo] < MODO_VACIO_CHEQUEOS:
                    continue
                if time.time() - ultimo_reinicio.get(s.modo, 0) < MODO_ENFRIAMIENTO:
                    continue
                print(f"[modo] {s.modo}: está en {actual} y debería {esperado}, sin humanos: lo reinicio", flush=True)
                ultimo_reinicio[s.modo] = time.time()
                vacios[s.modo] = 0
                import urllib.request
                req = urllib.request.Request(f"{PANEL_URL}/api/reiniciar?modo={s.modo}", method="POST")
                with urllib.request.urlopen(req, timeout=30) as r:
                    print(f"[modo] {s.modo}: {r.read().decode()[:120]}", flush=True)
            except Exception as e:
                print(f"[modo] {s.modo}: error: {e}", flush=True)


def info_partida(port):
    """Serverinfo por getstatus (dict) o None si no contesta."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(1.5)
    try:
        sock.sendto(b"\xff\xff\xff\xffgetstatus\n", (RCON_HOST, port))
        lineas = sock.recv(65535).decode("latin1").split("\n")
    except OSError:
        return None
    finally:
        sock.close()
    partes = lineas[1].split("\\")[1:] if len(lineas) > 1 else []
    return dict(zip(partes[0::2], partes[1::2]))


def segundos_partida(score_time):
    """'OT 61:00' / '17:31' -> segundos jugados (None si es Warmup u otra cosa)."""
    m = re.search(r"(\d+):(\d\d)", score_time or "")
    return int(m.group(1)) * 60 + int(m.group(2)) if m else None


def valor_overtime(s):
    r = re.sub(r"\^.", "", rcon(s.port, s.password, "overtime"))
    m = re.search(r'is:\s*"(\d)"', r)
    return m.group(1) if m else None


def _respuesta(r):
    """Texto de una respuesta de rcon, sin el "print" del protocolo ni colores."""
    return re.sub(r"\s+", " ", re.sub(r"\^.", "", re.sub(r"^print\s*", "", r or ""))).strip()[:80]


def vigilar_overtime(servers):
    cortados = {}            # modo -> (mapa, valor a devolver) cuando el watcher terminó un overtime
    while True:
        time.sleep(OT_INTERVALO)
        for s in servers:
            if s.modo in TA:                 # overtime de CPMA: no aplica a Team Arena
                continue
            try:
                info = info_partida(s.port)
                if not info or not s.password:
                    continue
                mapa, reloj = info.get("mapname"), info.get("Score_Time", "")
                jugado = segundos_partida(reloj)
                if s.modo in cortados:
                    mapa_corte, valor = cortados[s.modo]
                    # partida nueva: otro mapa, o el mismo mapa de nuevo (warmup o reloj en el primer minuto)
                    if mapa != mapa_corte or reloj.lower().startswith("warmup") or (jugado is not None and jugado < 60 and not reloj.startswith("OT")):
                        r = rcon(s.port, s.password, f"callvote overtime {valor}")
                        print(f"[overtime] {s.modo}: partida nueva en {mapa}: vuelve el overtime {valor} ({_respuesta(r)})",
                              flush=True)
                        del cortados[s.modo]
                    continue
                if not reloj.startswith("OT") or jugado is None:
                    continue
                limite = float(info.get("timelimit") or 0) * 60
                periodo = OT_SEGUNDOS_1V1 if (info.get("mode_current") or s.modo).upper() in OT_MODOS_CORTOS else OT_SEGUNDOS
                if not limite or jugado - limite < periodo + 2:
                    continue                                  # todavía en el primer período de overtime
                if valor_overtime(s) != "1":
                    continue                                  # muerte súbita o sin overtime: no es cosa nuestra
                r = rcon(s.port, s.password, "callvote overtime 2")
                marcador = f"{info['Score_Red']}-{info['Score_Blue']}, " if "Score_Red" in info else ""
                print(f"[overtime] {s.modo}: {mapa} sigue empatado después de un overtime ({marcador}{reloj}): "
                      f"termina ({_respuesta(r)})", flush=True)
                cortados[s.modo] = (mapa, "1")
            except Exception as e:
                print(f"[overtime] {s.modo}: error: {e}", flush=True)


def vigilar_masters(servers):
    while True:
        try:
            actualizar_masters(servers)
        except Exception as e:
            print(f"[masters] error: {e}", flush=True)
        time.sleep(MASTERS_INTERVALO)


def rotar_logs(forzar=False):
    """Comprime cada games.log del día en <mod>/logs/games-<fecha>.log.gz, lo vacía y borra los de más de LOGS_DIAS."""
    import gzip
    hoy = time.strftime("%Y-%m-%d")
    try:
        estado = json.load(open(LOGS_ESTADO))
    except (OSError, ValueError):
        estado = {}
    if not forzar and (estado.get("ultimo") == hoy or int(time.strftime("%H")) < LOGS_HORA):
        return
    hechos, liberado = [], 0
    for log in sorted(glob.glob(f"{BASE}/instances/*/*/games.log")):
        try:
            tam = os.path.getsize(log)
            if tam == 0 or os.path.islink(log):
                continue
            carpeta = os.path.join(os.path.dirname(log), "logs")
            os.makedirs(carpeta, exist_ok=True)
            try:
                os.chmod(carpeta, 0o777)
            except OSError:
                pass
            destino = os.path.join(carpeta, f"games-{hoy}.log.gz")
            if os.path.exists(destino):                     # ya rotado hoy (p. ej. un reinicio del watcher)
                continue
            tmp = destino + ".tmp"
            with open(log, "rb") as fin, gzip.open(tmp, "wb", compresslevel=6) as fout:
                faltan = tam
                while faltan > 0:
                    b = fin.read(min(4 << 20, faltan))
                    if not b:
                        break
                    fout.write(b)
                    faltan -= len(b)
            os.replace(tmp, destino)
            with open(log, "r+b") as fh:                     # vaciar sin perder lo escrito mientras se comprimía
                fh.seek(tam)
                cola = fh.read()
                fh.seek(0)
                fh.truncate()
                fh.write(cola)
            liberado += tam - len(cola) - os.path.getsize(destino)
            hechos.append(os.path.relpath(destino, BASE))
        except Exception as e:                               # noqa: BLE001 — un log que falla no frena al resto
            print(f"[logs] no pude rotar {log}: {e}", flush=True)
    borrados = 0
    limite = time.time() - LOGS_DIAS * 86400
    for viejo in glob.glob(f"{BASE}/instances/*/*/logs/games-*.log.gz"):
        try:
            if os.path.getmtime(viejo) < limite:
                os.remove(viejo)
                borrados += 1
        except OSError:
            pass
    estado.update(ultimo=hoy, archivos=hechos, liberado_mb=round(liberado / 1048576, 1), borrados=borrados)
    tmp = LOGS_ESTADO + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(estado, fh, indent=1)
    os.replace(tmp, LOGS_ESTADO)
    print(f"[logs] {len(hechos)} games.log comprimidos ({estado['liberado_mb']} MB liberados), "
          f"{borrados} de más de {LOGS_DIAS} días borrados", flush=True)


def vigilar_logs():
    while True:
        try:
            rotar_logs()
        except Exception as e:                               # noqa: BLE001
            print(f"[logs] error: {e}", flush=True)
        time.sleep(600)


def atender_pedidos(servers):
    """Pedidos del panel (tools/aas_pedidos.json = [{"mapa", "modo"}]): recompila aunque ya esté en el registro."""
    if not os.path.exists(AAS_PEDIDOS):
        return
    with _aas_lock:
        try:
            with open(AAS_PEDIDOS, "r+") as f:           # r+ para no cambiarle el dueño en el share
                pedidos = json.loads(f.read() or "[]")
                f.seek(0); f.write("[]"); f.truncate()
        except (OSError, ValueError):
            return
        reg = _registro()
        nuevos = []
        for p in pedidos if isinstance(pedidos, list) else []:
            mapa = str(p.get("mapa") or "")
            if not re.fullmatch(r"[\w\-]{1,64}", mapa) or reg.get(mapa.lower(), {}).get("estado") == "compilando":
                continue
            reg.pop(mapa.lower(), None)
            nuevos.append((mapa, p.get("modo")))
        if nuevos:
            json.dump(reg, open(AAS_REGISTRO, "w"), indent=1)
    por_modo = {s.modo: s for s in servers}
    for mapa, modo in nuevos:
        s = por_modo.get(modo) or por_modo.get("ctf") or servers[0]
        print(f"[aas] pedido del panel: compilar {mapa} ({s.modo})", flush=True)
        threading.Thread(target=generar_aas, args=(s, mapa), daemon=True).start()


def main():
    servers = [Server(m, p) for m, p in SERVERS.items()]
    for s in servers:
        s.cargar()
        try:
            actual = s.mapa_corriendo()
            if actual:
                s.sincronizar(actual, esperar=False)
        except Exception as e:
            print(f"[{s.modo}] no pude leer el mapa actual: {e}", flush=True)
    print("[watcher] sincronizando alias en", ", ".join(SERVERS), flush=True)
    if MASTERS:
        threading.Thread(target=vigilar_masters, args=(servers,), daemon=True).start()
    if MODO_ACTIVO:
        threading.Thread(target=vigilar_modos, args=(servers,), daemon=True).start()
    if OT_ACTIVO:
        threading.Thread(target=vigilar_overtime, args=(servers,), daemon=True).start()
    if LOGS_ACTIVO:
        threading.Thread(target=vigilar_logs, daemon=True).start()
    if BANEO_ACTIVO:
        threading.Thread(target=vigilar_baneados, args=(servers,), daemon=True).start()
    fallos, ultimo_chequeo, gracia = 0, 0.0, 0.0
    while True:
        time.sleep(2)
        if AAS_ACTIVO and os.path.exists(BSPC):
            try:
                atender_pedidos(servers)
            except Exception as e:
                print(f"[aas] error con los pedidos del panel: {e}", flush=True)
        for s in servers:
            try:
                for tipo, mapa in s.nuevos_mapas():
                    if tipo == "mapa":
                        s.sincronizar(mapa)
                    elif AAS_ACTIVO and mapa.lower() not in _registro() and os.path.exists(BSPC):
                        threading.Thread(target=generar_aas, args=(s, mapa), daemon=True).start()
            except Exception as e:
                print(f"[{s.modo}] error: {e}", flush=True)
        ahora = time.time()
        if ahora >= gracia and ahora - ultimo_chequeo >= HEALTHCHECK_INTERVAL:
            ultimo_chequeo = ahora
            if SALUD_SERVER not in SERVERS or vivo(SERVERS[SALUD_SERVER]):
                fallos = 0
            else:
                fallos += 1
                print(f"[salud] {SALUD_SERVER} no responde ({fallos}/{HEALTHCHECK_FAILS_TO_RESTART})", flush=True)
                if fallos >= HEALTHCHECK_FAILS_TO_RESTART:
                    reiniciar_ctf()
                    fallos, gracia = 0, ahora + RESTART_COOLDOWN


if __name__ == "__main__":
    main()
