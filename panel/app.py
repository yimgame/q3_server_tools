#!/usr/bin/env python3
"""
Panel unificado de los servers de Quake 3 (q3_server_tools). Solo biblioteca estándar de Python.

Solapas: Servers (estado en vivo de los 8 fijos + los bajo demanda, humanos/bots, reiniciar, next/prev),
Launcher y Generador (las apps existentes embebidas), Watcher (estado, log, AAS generados, masters),
FTP (pk3 entre baseq3 y la carpeta ftp, por tipo de mapa), FastDL (estado, pk3 servidos, prueba de descarga) y Compose (los stacks de este repo).

Habla con Docker por el socket (montado en /var/run/docker.sock) y con los servers por UDP (getstatus / rcon).
La rcon password se lee de la cfg de cada server (igual que el watcher): nunca está en este código.
Pensado para la LAN (sin login, igual que el launcher): no publicarlo a internet.
"""
import glob
from datetime import datetime
import http.client
import json
import os
import re
import secrets
import socket
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import dependencias

BASE = os.environ.get("Q3_BASE", "/game")
HOST = os.environ.get("Q3_HOST", "192.168.0.202")
PUERTO = int(os.environ.get("PANEL_PORT", "3020"))
REPO = os.environ.get("REPO_DIR", "/repo")
CFG = BASE + "/cpma/cfg/yimq3a-cpma-{modo}-server-gemini.cfg"
FASTDL_PUBLICO = os.environ.get("FASTDL_URL", "http://q3dl.thrallguards.com.ar")
LAUNCHER_URL = os.environ.get("LAUNCHER_URL", f"http://{HOST}:3010")   # nombre largo y miniatura de cada mapa
ESTATICOS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

# los 8 servers fijos: modo -> (puerto, container)
FIJOS = {
    "ffa": (27960, "quake3_ffa"), "1v1": (27961, "quake3_1v1"), "2v2": (27962, "quake3_2v2"),
    "tdm": (27963, "quake3_tdm"), "ctf": (27964, "quake3_ctf"), "ca": (27965, "quake3_clan_arena"),
    "ft": (27966, "quake3_freeze_tag"), "ra3": (27967, "quake3_rocket_arena"),
    # NTF = Not Team Fortress (CTF con clases), stack aparte q3-ntf (2026-12-08); comparte los mapas del CTF
    "ntf": (27978, "quake3_ntf"),
    # Team Arena (fs_game missionpack), stack aparte q3-team-arena (2026-12-08)
    "oneflag": (27975, "quake3_ta_oneflag"), "overload": (27976, "quake3_ta_overload"), "harvester": (27977, "quake3_ta_harvester"),
}
TA = {"oneflag", "overload", "harvester"}


def cfg_de(modo):
    return BASE + "/missionpack/cfg/yimq3a-ta-server.cfg" if modo in TA else CFG.format(modo=modo)
BAJO_DEMANDA = range(28060, 28072)   # 28068-28070: modos de Team Arena · 28071: NTF
# containers que el panel puede reiniciar (nada más)
REINICIABLES = {c for _, c in FIJOS.values()} | {"quake3_ctf_nextmap_watcher", "q3-fastdl", "q3-launcher",
                                                   "q3-map-config-generator"}
COLOR_RE = re.compile(r"\^(x[0-9a-fA-F]{6}|.)")


CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")   # p. ej. \x19 que rodea los nombres en el chat de equipo de TA


def limpio(s):
    return CONTROL_RE.sub("", COLOR_RE.sub("", s or ""))


# ------------------------------------------------------------------ Docker por el socket
class _UnixConn(http.client.HTTPConnection):
    def __init__(self):
        super().__init__("localhost", timeout=20)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(20)
        self.sock.connect("/var/run/docker.sock")


def docker(metodo, ruta, crudo=False):
    c = _UnixConn()
    try:
        c.request(metodo, ruta)
        r = c.getresponse()
        datos = r.read()
        if r.status >= 400:
            raise RuntimeError(f"docker {r.status}: {datos[:200]!r}")
        return datos if crudo else (json.loads(datos) if datos else None)
    finally:
        c.close()


def docker_logs(nombre, lineas=150, desde=None):
    extra = f"&since={desde}" if desde else ""
    b = docker("GET", f"/containers/{nombre}/logs?stdout=1&stderr=1&tail={lineas}&timestamps=1{extra}", crudo=True)
    out, i = [], 0
    while i + 8 <= len(b):                         # flujo multiplexado de Docker (sin TTY)
        n = int.from_bytes(b[i + 4:i + 8], "big")
        out.append(b[i + 8:i + 8 + n])
        i += 8 + n
    texto = b"".join(out).decode("utf-8", "replace") if out else b.decode("utf-8", "replace")
    return texto.splitlines()


def estado_containers():
    try:
        cs = docker("GET", "/containers/json?all=1")
    except Exception:
        return {}
    res = {}
    for c in cs:
        nombre = c["Names"][0].lstrip("/")
        res[nombre] = {"estado": c["State"], "detalle": c["Status"], "imagen": c["Image"]}
    return res


# ------------------------------------------------------------------ Quake 3 por UDP
def udp(puerto, mensaje, espera=1.2):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(espera)
    try:
        s.sendto(b"\xff\xff\xff\xff" + mensaje, (HOST, puerto))
        return s.recv(65535).decode("latin1")
    except OSError:
        return None
    finally:
        s.close()


def getstatus(puerto):
    t0 = time.time()
    r = udp(puerto, b"getstatus\n")
    if not r:
        return None
    lineas = r.split("\n")
    partes = lineas[1].split("\\")[1:] if len(lineas) > 1 else []
    info = dict(zip(partes[0::2], partes[1::2]))
    jugadores = []
    for l in lineas[2:]:
        m = re.match(r'^(-?\d+) (\d+) "(.*)"$', l.strip())
        if m:
            ping = int(m.group(2))
            jugadores.append({"nombre": limpio(m.group(3)), "score": int(m.group(1)), "ping": ping,
                              "bot": ping == 0})
    jugadores.sort(key=lambda j: (j["bot"], -j["score"]))
    return {"puerto": puerto, "host": limpio(info.get("sv_hostname", "")), "mapa": info.get("mapname", ""),
            "max": int(info.get("sv_maxclients", "0") or 0), "jugadores": jugadores,
            "humanos": sum(1 for j in jugadores if not j["bot"]), "bots": sum(1 for j in jugadores if j["bot"]),
            "respuesta_ms": round((time.time() - t0) * 1000)}


def rcon_password(modo):
    try:
        m = re.search(r'rconpassword\s+"([^"]+)"', open(cfg_de(modo), errors="replace").read(), re.I)
        return m.group(1) if m else ""
    except OSError:
        return ""


def rcon(modo, comando):
    puerto = FIJOS[modo][0]
    pw = rcon_password(modo)
    if not pw:
        raise RuntimeError("no encontré la rcon password en la cfg")
    r = udp(puerto, f"rcon {pw} {comando}".encode(), 2)
    return (r or "").replace("\xff\xff\xff\xffprint\n", "").strip()



# ------------------------------------------------------------------ log de partidas de cada server (2026-12-08)
# games.log de la instancia (el watcher lo comprime una vez por día en <mod>/logs/games-<fecha>.log.gz, 30 días).
LOG_GZ_RE = re.compile(r"games-\d{4}-\d{2}-\d{2}\.log\.gz")


def dir_instancia(modo):
    if modo not in FIJOS:
        raise ValueError("modo inválido")
    return os.path.join(BASE, "instances", f"srv_ta_{modo}", "missionpack") if modo in TA else \
        os.path.join(BASE, "instances", f"srv_{modo}", "cpma")


def api_log(modo, n=400):
    d = dir_instancia(modo)
    ruta = os.path.join(d, "games.log")
    lineas, tam = [], 0
    try:
        tam = os.path.getsize(ruta)
        with open(ruta, "rb") as f:
            f.seek(max(0, tam - 400_000))
            lineas = f.read().decode("latin-1").splitlines()[-max(50, min(n, 3000)):]
    except OSError:
        pass
    archivos = []
    for f in sorted(glob.glob(os.path.join(d, "logs", "games-*.log.gz")), reverse=True):
        archivos.append({"nombre": os.path.basename(f), "mb": round(os.path.getsize(f) / 1048576, 2)})
    return {"modo": modo, "lineas": [limpio(l) for l in lineas], "tam_kb": round(tam / 1024), "archivos": archivos}



# ------------------------------------------------------------------ consola de cada server fijo (2026-12-08)
# Lo que muestra el server (la salida del container, igual que la consola del launcher) y comandos por rcon.
def api_consola(modo, desde=""):
    if modo not in FIJOS:
        raise ValueError("modo inválido")
    try:
        t = float(desde) if desde else None
    except ValueError:
        t = None
    lineas = docker_logs(FIJOS[modo][1], 300 if t is None else 2000, int(t) if t else None)
    out, ultimo = [], t or 0
    for l in lineas:
        marca, _, texto = l.partition(" ")
        try:
            ts = datetime.fromisoformat(marca.replace("Z", "+00:00")[:26] + "+00:00" if "." in marca else marca.replace("Z", "+00:00")).timestamp()
        except ValueError:
            ts = 0
        if t and ts and ts <= t:
            continue
        ultimo = max(ultimo, ts)
        out.append(limpio(texto))
    return {"lineas": out, "desde": ultimo}


def consola_comando(modo, comando):
    comando = (comando or "").strip()
    if modo not in FIJOS or not comando or len(comando) > 300 or "\n" in comando:
        raise ValueError("comando inválido")
    if re.match(r"(?i)\s*rconpassword\b", comando):
        raise ValueError("la clave rcon se cambia desde la solapa 🔑 Rcon (así se actualiza en todos lados)")
    return {"ok": True, "respuesta": limpio(rcon(modo, comando))}


# ------------------------------------------------------------------ rconpassword de TODOS los servers (2026-12-08)
# Una sola clave para los 8 fijos, los que lanza el launcher (CPMA y Team Arena) y el watcher/generador/launcher,
# que la leen de las cfg. Cambiarla acá reemplaza la clave actual en cada .cfg que la tenga (cfg de CPMA, la de Team
# Arena y los q3config_server.cfg de cada instancia; las cfg con OTRA clave no se tocan) y la cambia en vivo en los
# servers prendidos, sin reiniciarlos. Hace falta saber la clave actual.
RCON_RE = re.compile(r'(?im)^(\s*(?:seta?\s+|sets\s+)?rconpassword\s+)("?)([^"\s]+)("?)')
CLAVE_OK = re.compile(r"[A-Za-z0-9_.@#%+=!\-]{8,40}")


def _archivos_rcon():
    pat = ["*/cfg/*.cfg", "*/*.cfg", "*.cfg", "instances/*/*/*.cfg"]
    vistos = set()
    for p in pat:
        for f in glob.glob(os.path.join(BASE, p)):
            r = os.path.realpath(f)
            if ".bak" in f or r in vistos or not os.path.isfile(f):
                continue
            vistos.add(r)
            yield f


def api_rcon_estado():
    actual = rcon_password("ctf")
    con, otras = [], 0
    for f in _archivos_rcon():
        try:
            t = open(f, errors="replace").read()
        except OSError:
            continue
        claves = {m.group(3) for m in RCON_RE.finditer(t)}
        if actual and actual in claves:
            con.append(os.path.relpath(f, BASE))
        elif claves:
            otras += 1
    servidores = []
    for p in [v[0] for v in FIJOS.values()] + list(BAJO_DEMANDA):
        e = getstatus(p)
        if e:
            servidores.append({"puerto": p, "host": e["host"], "mapa": e["mapa"]})
    return {"cargada": bool(actual), "archivos": sorted(con), "otras": otras, "servidores": servidores}


def cambiar_rcon(actual, nueva):
    vigente = rcon_password("ctf")
    if not vigente or not secrets.compare_digest(str(actual or ""), vigente):
        raise ValueError("La clave actual no coincide.")
    if not CLAVE_OK.fullmatch(nueva or ""):
        raise ValueError("La clave nueva: 8 a 40 caracteres, letras, números y _ . @ # % + = ! - (sin espacios ni comillas).")
    if nueva == vigente:
        raise ValueError("La clave nueva es igual a la actual.")
    respaldo = os.path.join(BASE, "tools", "rcon_respaldo-" + time.strftime("%Y%m%d-%H%M%S"))
    cambiados = []
    for f in _archivos_rcon():
        try:
            t = open(f, errors="replace").read()
        except OSError:
            continue
        if not any(m.group(3) == vigente for m in RCON_RE.finditer(t)):
            continue
        rel = os.path.relpath(f, BASE)
        os.makedirs(os.path.dirname(os.path.join(respaldo, rel)), exist_ok=True)
        open(os.path.join(respaldo, rel), "w").write(t)
        nuevo = RCON_RE.sub(lambda m: f'{m.group(1)}"{nueva}"' if m.group(3) == vigente else m.group(0), t)
        with open(f, "r+") as fh:                          # r+ para no cambiarle el dueño en el share
            fh.write(nuevo)
            fh.truncate()
        cambiados.append(rel)
    en_vivo = []
    for p in [v[0] for v in FIJOS.values()] + list(BAJO_DEMANDA):
        if not getstatus(p):
            continue
        udp(p, f'rcon {vigente} rconpassword "{nueva}"'.encode(), 2)
        r = udp(p, f"rcon {nueva} echo rcon-ok".encode(), 2) or ""
        en_vivo.append({"puerto": p, "ok": "rcon-ok" in r})
    print(f"[rcon] clave cambiada en {len(cambiados)} archivos y {sum(x['ok'] for x in en_vivo)}/{len(en_vivo)} servers "
          f"(respaldo {respaldo})", flush=True)
    return {"ok": True, "archivos": cambiados, "en_vivo": en_vivo, "respaldo": os.path.relpath(respaldo, BASE)}


# ------------------------------------------------------------------ datos de cada solapa
def mapas_launcher():
    """puerto -> {longname, levelshot} desde el launcher (mismo dato que muestra él). Si no contesta, nada."""
    try:
        with urllib.request.urlopen(LAUNCHER_URL + "/api/servers", timeout=3) as r:
            return {int(x["port"]): {"longname": x.get("longname") or "", "levelshot": x.get("levelshot") or ""}
                    for x in json.loads(r.read()) if x.get("port")}
    except Exception:
        return {}


_rot_cache, _info_mapas = {}, {"t": 0, "d": {}}


def rotacion(modo):
    """[(n, bsp), ...] de cpma/cfg-maps/nextmap_<modo>.cfg (la cadena vN que usan vstr next/prev y el watcher)."""
    ruta = (os.path.join(BASE, "missionpack", "cfg-maps", f"nextmap_ta_{modo}.cfg") if modo in TA
            else os.path.join(BASE, "cpma", "cfg-maps", f"nextmap_{modo}.cfg"))
    try:
        mt = os.path.getmtime(ruta)
    except OSError:
        return []
    c = _rot_cache.get(modo)
    if c and c[0] == mt:
        return c[1]
    txt = open(ruta, errors="replace").read()
    lista = sorted((int(n), m) for n, m in re.findall(r'^set v(\d+) "[^"\n]*?\bmap\s+([^\s;"]+)', txt, re.M))
    _rot_cache[modo] = (mt, lista)
    return lista


def posicion(modo, mapa):
    lista = rotacion(modo)
    pos = next((n for n, m in lista if m.lower() == (mapa or "").lower()), 0)
    return {"pos": pos, "total": len(lista)}


def info_mapas():
    """bsp -> {longname, levelshot} desde /api/maps del launcher (cache 10 min; si no contesta, lo último que hubo)."""
    if time.time() - _info_mapas["t"] < 600 and _info_mapas["d"]:
        return _info_mapas["d"]
    try:
        with urllib.request.urlopen(LAUNCHER_URL + "/api/maps", timeout=10) as r:
            d = {}
            for x in json.loads(r.read()).values():
                b = (x.get("bsp") or "").lower()
                if b and (b not in d or (not d[b]["levelshot"] and x.get("levelshot"))):
                    d[b] = {"longname": x.get("longname") or "", "levelshot": x.get("levelshot") or ""}
            _info_mapas.update(t=time.time(), d=d)
    except Exception:
        pass
    return _info_mapas["d"]


def api_rotacion(modo):
    if modo not in FIJOS:
        raise ValueError("modo inválido")
    e = getstatus(FIJOS[modo][0])
    actual = e["mapa"] if e else ""
    info = info_mapas()
    mapas = []
    for n, m in rotacion(modo):
        i = info.get(m.lower(), {})
        mapas.append({"n": n, "bsp": m, "longname": i.get("longname") if i.get("longname") and i.get("longname") != m else "",
                      "levelshot": LAUNCHER_URL + i["levelshot"] if i.get("levelshot") else ""})
    return {"modo": modo, "actual": actual, "online": bool(e), **posicion(modo, actual), "mapas": mapas}


def api_servers():
    cont = estado_containers()
    extra = mapas_launcher()
    resultado = {"fijos": [], "bajo_demanda": []}
    hilos, datos = [], {}

    def consultar(p):
        datos[p] = getstatus(p)
    for p in [v[0] for v in FIJOS.values()] + list(BAJO_DEMANDA):
        h = threading.Thread(target=consultar, args=(p,))
        h.start()
        hilos.append(h)
    for h in hilos:
        h.join()
    for p, e in datos.items():
        if e:
            info = extra.get(p, {})
            e["longname"] = info.get("longname") if info.get("longname") and info.get("longname") != e["mapa"] else ""
            e["levelshot"] = LAUNCHER_URL + info["levelshot"] if info.get("levelshot") else ""
    for modo, (p, nombre) in FIJOS.items():
        e = datos.get(p)
        resultado["fijos"].append({"modo": modo, "container": nombre, "docker": cont.get(nombre),
                                   "estado": e, "rotacion": posicion(modo, e["mapa"]) if e else None})
    for p in BAJO_DEMANDA:
        if datos.get(p):
            resultado["bajo_demanda"].append({"puerto": p, "estado": datos[p]})
    return resultado


def api_watcher():
    nombre = "quake3_ctf_nextmap_watcher"
    cont = estado_containers().get(nombre)
    try:
        log = docker_logs(nombre, 200)
    except Exception as e:
        log = [f"(no pude leer el log: {e})"]
    try:
        aas = json.load(open(BASE + "/tools/aas_generados.json"))
    except Exception:
        aas = {}
    aas_lista = sorted(({"mapa": k, **(v if isinstance(v, dict) else {"resultado": v})} for k, v in aas.items()),
                       key=lambda x: str(x.get("cuando") or x.get("fecha") or ""), reverse=True)
    masters = []
    try:
        texto = open(CFG.format(modo="ctf"), errors="replace").read()
        masters = [{"n": m.group(1), "ip": m.group(2), "nombre": (m.group(3) or "").strip()} for m in
                   re.finditer(r'(?im)^\s*seta\s+sv_master(\d)\s+"([^"]+)"\s*(?://\s*(.*))?$', texto)]
    except OSError:
        pass
    return {"docker": cont, "log": log, "aas": aas_lista[:60], "aas_total": len(aas), "masters": masters,
            "pedidos": _aas_pedidos()}


# ------------------------------------------------------------------ AAS de bots a pedido
# El panel no compila: anota el pedido en tools/aas_pedidos.json y el watcher (que tiene bspc) lo levanta en segundos,
# lo compila, lo deja en baseq3/maps y recarga el mapa si ese server lo está jugando.
AAS_PEDIDOS = BASE + "/tools/aas_pedidos.json"
MAPA_RE = re.compile(r"[\w\-]{1,64}")
_aas_lock = threading.Lock()


def _aas_pedidos():
    try:
        p = json.load(open(AAS_PEDIDOS))
        return p if isinstance(p, list) else []
    except (OSError, ValueError):
        return []


def api_aas_mapas(modo):
    """Mapas de la rotación del server con el estado de su AAS (generado por el watcher o el que trae el pk3)."""
    if modo not in FIJOS:
        raise ValueError("modo inválido")
    try:
        reg = json.load(open(BASE + "/tools/aas_generados.json"))
    except (OSError, ValueError):
        reg = {}
    e = getstatus(FIJOS[modo][0])
    pedidos = {str(p.get("mapa", "")).lower() for p in _aas_pedidos()}
    mapas = [{"n": n, "mapa": m, "aas": reg.get(m.lower()), "en_cola": m.lower() in pedidos} for n, m in rotacion(modo)]
    return {"modo": modo, "actual": e["mapa"] if e else "", "humanos": e.get("humanos", 0) if e else 0, "mapas": mapas}


# ------------------------------------------------------------------ mapas baneados (2026-12-13)
# El panel solo edita la lista; el watcher la aplica en segundos (saca de las rotaciones, salta si lo están jugando).
BANEADOS = BASE + "/tools/mapas_baneados.json"
_ban_lock = threading.Lock()


def _baneados():
    try:
        d = json.load(open(BANEADOS))
        return d.get("mapas", []) if isinstance(d, dict) else []
    except (OSError, ValueError):
        return []


def api_baneados():
    lista = _baneados()
    ban = {str(x.get("mapa", "")).lower() for x in lista}
    en = {}
    for modo in FIJOS:                               # dónde siguen en rotación (hasta que el watcher los saque)
        for _, m in rotacion(modo):
            if m.lower() in ban:
                en.setdefault(m.lower(), []).append(modo)
    return {"mapas": [{**x, "en_rotacion": en.get(str(x.get("mapa", "")).lower(), [])} for x in lista]}


def banear(mapa, motivo="", quitar=False):
    mapa = (mapa or "").strip().removesuffix(".bsp").removesuffix(".BSP")
    if not MAPA_RE.fullmatch(mapa):
        raise ValueError("Nombre de mapa inválido (ej. q3sg1a o q3sg1a.bsp)")
    with _ban_lock:
        lista = [x for x in _baneados() if str(x.get("mapa", "")).lower() != mapa.lower()]
        if not quitar:
            lista.append({"mapa": mapa, "motivo": (motivo or "").strip()[:200], "cuando": time.strftime("%Y-%m-%d %H:%M:%S")})
        lista.sort(key=lambda x: str(x.get("mapa", "")).lower())
        modo_archivo = "r+" if os.path.exists(BANEADOS) else "w"   # r+ para no cambiarle el dueño en el share
        with open(BANEADOS, modo_archivo) as f:
            f.seek(0); f.write(json.dumps({"mapas": lista}, indent=1, ensure_ascii=False)); f.truncate()
    if quitar:
        return {"ok": True, "mensaje": f"{mapa}: ya no está baneado. Vuelve a las rotaciones cuando las regeneres en el Generador."}
    return {"ok": True, "mensaje": f"{mapa}: baneado. El watcher lo saca de las rotaciones en unos segundos (y si lo están jugando, pasa al próximo)."}


def aas_compilar(mapa, modo):
    if not MAPA_RE.fullmatch(mapa or "") or modo not in FIJOS:
        raise ValueError("mapa o server inválido")
    with _aas_lock:
        pedidos = [p for p in _aas_pedidos() if str(p.get("mapa", "")).lower() != mapa.lower()]
        pedidos.append({"mapa": mapa, "modo": modo, "cuando": time.strftime("%Y-%m-%d %H:%M:%S")})
        modo_archivo = "r+" if os.path.exists(AAS_PEDIDOS) else "w"   # r+ para no cambiarle el dueño en el share
        with open(AAS_PEDIDOS, modo_archivo) as f:
            f.seek(0); f.write(json.dumps(pedidos, indent=1)); f.truncate()
    return {"ok": True, "mensaje": f"{mapa}: pedido al watcher, compila en unos segundos"}


def api_fastdl():
    cont = estado_containers().get("q3-fastdl")
    pk3 = glob.glob(BASE + "/baseq3/*.pk3")
    total = sum(os.path.getsize(f) for f in pk3 if os.path.exists(f))
    recientes = sorted(pk3, key=lambda f: os.path.getmtime(f), reverse=True)[:12]
    prueba = {}
    if recientes:
        archivo = os.path.basename(recientes[0])
        for etiqueta, url in (("LAN", f"http://{HOST}:8091/baseq3/{archivo}"),
                              ("Público", f"{FASTDL_PUBLICO}/baseq3/{archivo}")):
            t0 = time.time()
            try:
                req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "q3-panel"})
                with urllib.request.urlopen(req, timeout=8) as r:
                    prueba[etiqueta] = {"url": url, "codigo": r.status, "ms": round((time.time() - t0) * 1000)}
            except Exception as e:
                prueba[etiqueta] = {"url": url, "error": str(e)[:120]}
    try:
        log = [l for l in docker_logs("q3-fastdl", 300) if ".pk3" in l][-40:]
    except Exception:
        log = []
    return {"docker": cont, "pk3": len(pk3), "total_gb": round(total / 2 ** 30, 2),
            "recientes": [{"archivo": os.path.basename(f), "mb": round(os.path.getsize(f) / 2 ** 20, 1),
                           "fecha": time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(f)))}
                          for f in recientes], "prueba": prueba, "log": log}


# ------------------------------------------------------------------ FTP: pk3 entre baseq3 y la carpeta ftp
# Quake 3 carga TODOS los pk3 de baseq3 al arrancar: ioq3 corta en MAX_PAKFILES (1024) por carpeta (los que sobran,
# en orden alfabético, ni se ven) y además lista cada pk3 cargado en el info string del server ("BIG Info string
# length exceeded" ya aparece en los qconsole.log con ~460 pk3). Por eso la mayoría vive en ftp y el launcher
# copia a baseq3 solo lo que hace falta. Cuentan TODOS los pk3: mapas, bots (bot-*) y modelos (md3-*) por igual.
DIR_BASEQ3 = BASE + "/baseq3"
DIR_FTP = BASE + "/ftp"
DIRS_PK3 = {"baseq3": DIR_BASEQ3, "ftp": DIR_FTP}
MAX_PAKFILES = 1024
AVISO_PK3 = 400            # estimación: el info string empieza a desbordar cerca de ahí (observado con 464)
PROTEGIDO_RE = re.compile(r"^pak\d+.*\.pk3$", re.I)       # pak0..pak8 del juego original: nunca se mueven
LOG_MOVIDOS = DIR_FTP + "/_movidos-panel.txt"
# misma idea que el generador: tourney=1v1, team=tdm; un mapa puede estar en varios tipos
CAT_DE_TIPO = {"ctf": "ctf", "ctfs": "ctf", "cctf": "ctf", "ntf": "ctf", "ffa": "ffa", "tdm": "tdm", "team": "tdm",
               "2v2": "tdm", "tourney": "1v1", "1v1": "1v1", "da": "1v1", "ca": "ca", "ft": "ft", "ftag": "ft",
               "ra": "ra3", "ra3": "ra3", "arena": "ra3"}
CATEGORIAS = [("ctf", "CTF"), ("ffa", "FFA"), ("tdm", "TDM"), ("1v1", "1v1 Duelo"), ("ca", "Clan Arena"),
              ("ft", "Freeze Tag"), ("ra3", "Rocket Arena"), ("sin_tipo", "Mapas sin tipo"), ("bots", "Bots"),
              ("modelos", "Modelos (md3)"), ("recursos", "Otros pk3 sin mapas")]
_cache_mapas = {"t": 0, "d": {}}
_lock_mover = threading.Lock()


def mapas_por_pk3():
    """pk3 (minúsculas) -> [(bsp, tipo)] según el índice del launcher (cache 60 s). Si no contesta, vacío."""
    if time.time() - _cache_mapas["t"] < 60 and _cache_mapas["d"]:
        return _cache_mapas["d"]
    try:
        with urllib.request.urlopen(LAUNCHER_URL + "/api/maps", timeout=10) as r:
            filas = json.loads(r.read()).values()
    except Exception:
        return _cache_mapas["d"]
    d = {}
    for f in filas:
        d.setdefault(f["pk3"].lower(), []).append((f["bsp"], (f.get("type") or "").lower()))
    _cache_mapas.update(t=time.time(), d=d)
    return d


def en_rotacion():
    """Mapas que usan hoy las listas de rotación de los servers (cpma/cfg-maps/*maps.cfg): moverlos rompe la rotación."""
    res = set()
    for f in glob.glob(BASE + "/cpma/cfg-maps/*maps.cfg"):
        try:
            for l in open(f, errors="replace"):
                l = l.strip()
                if l and not l.startswith("//") and not l.startswith("#"):
                    res.add(l.split()[0].lower())
        except OSError:
            pass
    return res


def categorias_pk3(nombre, mapas):
    if mapas:
        cats = {CAT_DE_TIPO[t] for _, tipos in mapas for t in tipos.split() if t in CAT_DE_TIPO}
        return sorted(cats) or ["sin_tipo"]
    n = nombre.lower()
    if re.match(r"^bot[-_( ]", n):
        return ["bots"]
    if re.match(r"^(md3|models?|players?|skins?)[-_ .]", n):
        return ["modelos"]
    return ["recursos"]


def api_ftp():
    por_pk3, rotacion = mapas_por_pk3(), en_rotacion()
    vistos = {}
    lista, cuentas = [], {u: {c: [0, set()] for c, _ in CATEGORIAS} for u in DIRS_PK3}   # ubic -> cat -> [pk3, bsp]
    totales = {u: [0, 0] for u in DIRS_PK3}
    for ubic, carpeta in DIRS_PK3.items():
        try:
            entradas = [e for e in os.scandir(carpeta) if e.is_file() and e.name.lower().endswith(".pk3")]
        except OSError:
            continue
        for e in entradas:
            mapas = por_pk3.get(e.name.lower(), [])
            cats = categorias_pk3(e.name, mapas)
            tam = e.stat().st_size
            totales[ubic][0] += 1
            totales[ubic][1] += tam
            for c in cats:
                cuentas[ubic][c][0] += 1
                cuentas[ubic][c][1].update(b for b, tipos in mapas if c in {CAT_DE_TIPO.get(t) for t in tipos.split()} or c == "sin_tipo")
            nombres = [b for b, _ in mapas]
            previo = vistos.get(e.name.lower())
            if previo:                         # está en las dos carpetas (copia o hardlink)
                previo["u"] = "ambos"
                previo["igual"] = previo.pop("_tam") == tam
                continue
            vistos[e.name.lower()] = {"a": e.name, "u": ubic, "mb": round(tam / 2 ** 20, 1), "c": cats, "m": len(nombres),
                                      "ej": nombres[:5], "rot": any(b.lower() in rotacion for b in nombres),
                                      "prot": bool(PROTEGIDO_RE.match(e.name)), "_tam": tam}
    lista = list(vistos.values())
    for x in lista:
        x.pop("_tam", None)
    lista.sort(key=lambda x: x["a"].lower())
    return {"limite": MAX_PAKFILES, "aviso": AVISO_PK3, "launcher_ok": bool(por_pk3),
            "totales": {u: {"pk3": t[0], "gb": round(t[1] / 2 ** 30, 2)} for u, t in totales.items()},
            "categorias": [{"id": c, "nombre": n, **{u: {"pk3": cuentas[u][c][0], "mapas": len(cuentas[u][c][1])}
                                                       for u in DIRS_PK3}} for c, n in CATEGORIAS],
            "pk3": lista}


def mover_pk3(archivos, destino):
    """Mueve pk3 entre baseq3 y ftp. Nunca pisa, nunca sale de esas dos carpetas, no toca pak0-8."""
    if destino not in DIRS_PK3 or not isinstance(archivos, list):
        raise ValueError("pedido inválido")
    origen = "ftp" if destino == "baseq3" else "baseq3"
    movidos, saltados = [], []
    with _lock_mover:
        cupo = MAX_PAKFILES - sum(1 for f in os.listdir(DIR_BASEQ3) if f.lower().endswith(".pk3")) if destino == "baseq3" else None
        for nombre in archivos[:600]:
            src, dst = os.path.join(DIRS_PK3[origen], str(nombre)), os.path.join(DIRS_PK3[destino], str(nombre))
            if os.path.basename(str(nombre)) != nombre or not nombre.lower().endswith(".pk3"):
                saltados.append([nombre, "nombre inválido"])
            elif PROTEGIDO_RE.match(nombre):
                saltados.append([nombre, "pk3 base del juego, no se mueve"])
            elif not os.path.isfile(src):
                saltados.append([nombre, f"no está en {origen}"])
            elif os.path.exists(dst):
                if destino == "ftp" and os.path.getsize(src) == os.path.getsize(dst):
                    os.remove(src)              # ya hay una copia idéntica en ftp: alcanza con sacarlo de baseq3
                    movidos.append(nombre)
                else:
                    saltados.append([nombre, f"ya existe en {destino}" + ("" if destino == "baseq3" else " con otro tamaño")])
            elif cupo is not None and cupo <= 0:
                saltados.append([nombre, f"baseq3 llegó al máximo de {MAX_PAKFILES} pk3"])
            else:
                try:
                    os.rename(src, dst)
                except OSError:
                    import shutil
                    shutil.move(src, dst)
                movidos.append(nombre)
                if cupo is not None:
                    cupo -= 1
        if movidos:
            try:
                with open(LOG_MOVIDOS, "a", encoding="utf-8") as lg:
                    cuando = time.strftime("%Y-%m-%d %H:%M:%S")
                    lg.writelines(f"{origen}/{n} -> {destino}/{n}  # {cuando}\n" for n in movidos)
            except OSError:
                pass
    return {"ok": True, "movidos": movidos, "saltados": saltados,
            "mensaje": f"{len(movidos)} pk3 → {destino}" + (f" ({len(saltados)} omitidos)" if saltados else "")}


# ------------------------------------------------------------------ carpeta de juego por modo (fs_homepath)
# Cada server corre con fs_basepath = base mínima compartida (gamesrv/q3: pk3 del juego y de CPMA) y fs_homepath =
# instances/srv_<modo> (la misma carpeta de siempre: logs, stats y estado del watcher no se mueven), cuyo baseq3/ tiene
# SOLO los pk3 de ese modo como enlaces simbólicos relativos a la biblioteca (ftp y baseq3). La cfg viva de cpma
# (cfg, cfg-maps, ...) se enlaza desde /game/cpma. "prueba" arma en modes/<modo> (server de prueba :27970).
#
# Límite de pk3 (ver README, "Límite de pk3 y sv_pure"): los servers corren con sv_pure 0 (cpma/cfg), así que la
# lista de pk3 NO viaja en el systeminfo y el único techo es MAX_PAKFILES = 1024 por carpeta. Con sv_pure 1 el
# systeminfo (tope 8192 bytes) lleva checksum + nombre de cada pk3 (~35 bytes c/u) y desborda cerca de 220 pk3
# ("BIG Info string length exceeded" -> clientes pateados como impuros): si se vuelve a pure 1, bajar esto a ~200.
DIR_MODOS = BASE + "/modes"
DIR_INSTANCIAS = BASE + "/instances"
LIMITE_PK3 = int(os.environ.get("Q3_LIMITE_PK3", "900"))      # total cargado por server: base + carpeta del modo
# Otro techo, del juego (qagame): MAX_ARENAS = 1024 fichas de arena (scripts/*.arena de cada pk3); las que sobran se
# ignoran ("Max infos exceeded") y esos mapas quedan sin ficha (los bots usan datos de ahí). Se deja margen.
LIMITE_ARENAS = int(os.environ.get("Q3_LIMITE_ARENAS", "1000"))
# modo -> (categorías de mapas, listas obligatorias (la rotación), listas que suben la prioridad) en cpma/cfg-maps
MODOS = {
    "ffa": (["ffa"], ["nextmap_ffa.cfg"], ["ffamaps.txt"]),
    "1v1": (["1v1"], ["nextmap_1v1.cfg"], ["1v1maps.txt", "tourneymaps.txt"]),
    "2v2": (["tdm"], ["nextmap_2v2.cfg"], ["2v2maps.txt"]),
    "tdm": (["tdm"], ["nextmap_tdm.cfg", "tdmmaps.cfg"], ["tdmmaps.txt", "teammaps.txt"]),
    "ctf": (["ctf"], ["nextmap_ctf.cfg", "ctfmaps.cfg"], ["ctfmaps.txt"]),
    "ca": (["ca"], ["nextmap_ca.cfg"], ["camaps.txt"]),
    "ft": (["ft"], ["nextmap_ft.cfg"], []),
    "ra3": (["ra3"], ["nextmap_ra3.cfg"], ["ra3maps.txt"]),
}
SIEMPRE_CATS = {"bots", "modelos", "recursos"}   # los de baseq3 entran en todos los modos (hoy los tienen todos)
CPMA_COMPARTIDO = ["cfg", "cfg-maps", "cfg-ra3", "modes", "motd.txt", "default.cfg", "z-gfxdef.cfg"]
# sueltos de baseq3 que usa el server: maps/ (los .aas que genera el watcher, .bsp sueltos), scripts/ (bots y arenas)
BASEQ3_COMPARTIDO = ["maps", "scripts", "botfiles"]
# Base mínima compartida (gamesrv/q3, montada solo lectura): lo que ya está ahí no se enlaza en el modo.
# Ahí van los pk3 del juego y del mod (pak0-8, map_cpm*, z-cpma-pak153, ...): sin map_cpm2.pk3 el server se cae
# al cargar el primer mapa ("map_cpm2.pk3 is missing or corrupt").
BASE_MIN = os.environ.get("Q3_BASE_MIN", "/q3")
_lock_armar = threading.Lock()


def mapas_de_lista(archivo):
    """Mapas de una lista de cpma/cfg-maps: nextmap_*.cfg (cadena de `map X`) o una por línea (mapa [min max ...])."""
    try:
        txt = open(os.path.join(BASE, "cpma", "cfg-maps", archivo), errors="replace").read()
    except OSError:
        return []
    if archivo.startswith("nextmap_") or archivo.endswith("-server-gemini.cfg"):
        txt = re.sub(r"//[^\n]*", "", txt)
        return [m.lower() for m in re.findall(r"\bmap\s+([^\s;\"']+)", txt)]
    return [l.split()[0].lower() for l in txt.splitlines()
            if l.strip() and not l.lstrip().startswith(("#", "//"))]


def carpeta_modo(modo, donde):
    return os.path.join(DIR_MODOS, modo) if donde == "prueba" else os.path.join(DIR_INSTANCIAS, "srv_" + modo)


def armar_modo(modo, simular=False, donde="prueba"):
    if modo not in MODOS:
        raise ValueError(f"modo desconocido: {modo}")
    if donde not in ("prueba", "server"):
        raise ValueError("donde tiene que ser prueba o server")
    if not os.path.isdir(os.path.join(BASE_MIN, "baseq3")):
        raise ValueError(f"no está la base mínima en {BASE_MIN}/baseq3 (falta el montaje en el compose)")
    cats, obligatorias, preferidas = MODOS[modo]
    base_pk3 = dependencias.pk3s(os.path.join(BASE_MIN, "baseq3")) + dependencias.pk3s(os.path.join(BASE_MIN, "cpma"))
    en_base = {os.path.basename(r).lower() for r in base_pk3}
    info = {p["a"].lower(): p for p in api_ftp()["pk3"] if not p["prot"] and p["a"].lower() not in en_base}

    def ruta(p):                                      # ftp primero; ojo, el mismo nombre puede variar en mayúsculas
        for d in ((DIR_FTP, DIR_BASEQ3) if p["u"] in ("ftp", "ambos") else (DIR_BASEQ3,)):
            if os.path.exists(os.path.join(d, p["a"])):
                return os.path.join(d, p["a"])
        return os.path.join(DIR_BASEQ3, p["a"])

    pk3_de_mapa = {}                                  # bsp -> [pk3], el de baseq3 primero (es el que se usa hoy)
    for pk3, mapas in mapas_por_pk3().items():
        if pk3 in info:
            for bsp, _ in mapas:
                pk3_de_mapa.setdefault(bsp.lower(), []).append(pk3)
    for v in pk3_de_mapa.values():
        v.sort(key=lambda k: (info[k]["u"] == "ftp", k))
    mapas_base = set()
    for r in base_pk3:
        mapas_base |= {os.path.basename(n)[:-4].lower() for n in dependencias.indexar(r)[1]}

    elegidos, motivo = [], {}

    def sumar(pk3, por):
        if pk3 not in motivo:
            motivo[pk3] = por
            elegidos.append(pk3)

    for k, p in sorted(info.items()):
        if p["u"] != "ftp" and SIEMPRE_CATS & set(p["c"]):
            sumar(k, "siempre")
    # obligatorio: la rotación y el mapa con el que arranca la cfg del server (puede no estar en la rotación)
    rotacion = [m for a in obligatorias + [f"../cfg/yimq3a-cpma-{modo}-server-gemini.cfg"] for m in mapas_de_lista(a)]
    sin_pk3 = sorted({m for m in rotacion if m not in mapas_base and m not in pk3_de_mapa})
    for m in rotacion:
        if m in pk3_de_mapa and m not in mapas_base:
            sumar(pk3_de_mapa[m][0], "rotación")
    biblioteca = [r for r in dependencias.pk3s(DIR_BASEQ3) + dependencias.pk3s(DIR_FTP)
                  if not PROTEGIDO_RE.match(os.path.basename(r))]
    dep = dependencias.resolver([ruta(info[k]) for k in elegidos], base_pk3, biblioteca)
    fijos = len(elegidos) + len(dep["agregar"])
    # relleno: mapas de las listas del modo, después los del tipo que están en baseq3, después los de ftp
    extra = []
    for m in (m for a in preferidas for m in mapas_de_lista(a)):
        if m in pk3_de_mapa and m not in mapas_base:
            extra.append(pk3_de_mapa[m][0])
    tipo = [k for k, p in info.items() if set(cats) & set(p["c"])]
    extra += sorted(tipo, key=lambda k: (info[k]["u"] == "ftp", -info[k]["m"], k))
    extra = [k for k in dict.fromkeys(extra) if k not in motivo]
    cupo = LIMITE_PK3 - len(base_pk3) - fijos
    relleno = extra[:max(0, int(cupo * 0.9))]         # 10% de margen para las dependencias del relleno
    while True:
        rutas = [ruta(info[k]) for k in elegidos + relleno]
        dep = dependencias.resolver(rutas, base_pk3, biblioteca)
        total = len(base_pk3) + len(rutas) + len(dep["agregar"])
        n_arenas = dependencias.contar_arenas(base_pk3 + rutas + dep["agregar"])
        if (total <= LIMITE_PK3 and n_arenas <= LIMITE_ARENAS) or not relleno:
            break
        sobran = max(total - LIMITE_PK3, 0)
        if n_arenas > LIMITE_ARENAS:                  # sacar del final del relleno hasta cubrir las arenas que sobran
            exceso, k = n_arenas - LIMITE_ARENAS, 0
            for x in reversed(relleno):
                k += 1
                exceso -= sum(dependencias.arenas(ruta(info[x])).values())
                if exceso <= 0:
                    break
            sobran = max(sobran, k)
        relleno = relleno[:-sobran]
    for k in relleno:
        motivo[k] = "relleno"
    rutas += dep["agregar"]
    destino = carpeta_modo(modo, donde)
    dbase, dcpma = os.path.join(destino, "baseq3"), os.path.join(destino, "cpma")
    cuenta = {}
    for v in motivo.values():
        cuenta[v] = cuenta.get(v, 0) + 1
    resumen = {"modo": modo, "donde": donde, "carpeta": destino, "pk3": len(rutas), "base": len(base_pk3),
               "total_cargado": len(base_pk3) + len(rutas), "limite": LIMITE_PK3,
               "arenas": n_arenas, "limite_arenas": LIMITE_ARENAS,
               "por_motivo": {**cuenta, "dependencia": len(dep["agregar"])},
               "mapas_rotacion": len(set(rotacion)), "rotacion_sin_pk3": sin_pk3,
               "tipo_disponibles": len(tipo), "tipo_afuera": len([k for k in tipo if k not in motivo]),
               "mb": round(sum(os.path.getsize(r) for r in rutas) / 2 ** 20),
               "mapas_con_faltantes": len(dep["sin_origen"])}
    if total > LIMITE_PK3 or n_arenas > LIMITE_ARENAS:
        resumen["aviso"] = (f"supera el límite ({total}/{LIMITE_PK3} pk3, {n_arenas}/{LIMITE_ARENAS} arenas) "
                            "aun sin relleno: achicar la rotación")
    if simular:
        return resumen
    with _lock_armar:
        os.makedirs(dbase, exist_ok=True)
        os.makedirs(dcpma, exist_ok=True)
        for f in os.scandir(dbase):                   # rehacer: solo se borran enlaces, nunca archivos reales
            if f.is_symlink():
                os.remove(f.path)
        for origen in rutas:
            enlace = os.path.join(dbase, os.path.basename(origen))
            if not os.path.lexists(enlace):
                os.symlink(os.path.relpath(origen, dbase), enlace)
        for sub, nombres, carpeta in (("cpma", CPMA_COMPARTIDO, dcpma), ("baseq3", BASEQ3_COMPARTIDO, dbase)):
            for nombre in nombres:
                vivo, enlace = os.path.join(BASE, sub, nombre), os.path.join(carpeta, nombre)
                if os.path.exists(vivo) and not os.path.lexists(enlace):
                    os.symlink(os.path.relpath(vivo, carpeta), enlace)
        with open(os.path.join(destino, "_dependencias.json"), "w", encoding="utf-8") as f:   # detalle para revisar
            json.dump({**resumen, "dependencias": dep["cubre"], "sin_origen": dep["sin_origen"],
                       "pk3": {os.path.basename(r): motivo.get(os.path.basename(r).lower(), "dependencia") for r in rutas}},
                      f, ensure_ascii=False, indent=1)
    return {"ok": True, **resumen,
            "mensaje": f"{modo}: {len(rutas)} pk3 enlazados en {os.path.relpath(dbase, BASE)} "
                       f"({len(base_pk3) + len(rutas)}/{LIMITE_PK3} cargados con la base)"}


def api_compose():
    archivos = sorted(glob.glob(REPO + "/docker-compose.yml") + glob.glob(REPO + "/stacks/*.yml"))
    return [{"archivo": os.path.relpath(f, REPO), "texto": open(f, errors="replace").read()} for f in archivos]


# ------------------------------------------------------------------ HTTP
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, datos, codigo=200):
        b = json.dumps(datos, ensure_ascii=False).encode()
        self.send_response(codigo)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        ruta = urlparse(self.path).path
        try:
            if ruta == "/api/servers":
                return self._json(api_servers())
            if ruta == "/api/rcon":
                return self._json(api_rcon_estado())
            if ruta == "/api/consola":
                q = parse_qs(urlparse(self.path).query)
                return self._json(api_consola(q.get("modo", [""])[0], q.get("desde", [""])[0]))
            if ruta == "/api/log":
                q = parse_qs(urlparse(self.path).query)
                return self._json(api_log(q.get("modo", [""])[0], int(q.get("n", ["400"])[0] or 400)))
            if ruta == "/api/log/bajar":                    # un día comprimido (.log.gz)
                q = parse_qs(urlparse(self.path).query)
                nombre = q.get("archivo", [""])[0]
                if not LOG_GZ_RE.fullmatch(nombre):
                    return self._json({"error": "archivo inválido"}, 400)
                modo = q.get("modo", [""])[0]
                f = os.path.join(dir_instancia(modo), "logs", nombre)
                if not os.path.isfile(f):
                    return self._json({"error": "no existe"}, 404)
                self.send_response(200)
                self.send_header("Content-Type", "application/gzip")
                self.send_header("Content-Disposition", f'attachment; filename="{modo}-{nombre}"')
                self.send_header("Content-Length", str(os.path.getsize(f)))
                self.end_headers()
                with open(f, "rb") as fh:
                    while True:
                        b = fh.read(1 << 20)
                        if not b:
                            break
                        self.wfile.write(b)
                return
            if ruta == "/api/watcher":
                return self._json(api_watcher())
            if ruta == "/api/fastdl":
                return self._json(api_fastdl())
            if ruta == "/api/ftp":
                return self._json(api_ftp())
            if ruta == "/api/compose":
                return self._json(api_compose())
            if ruta == "/api/conexiones":            # las anota el watcher; las lee el aviso de Telegram del 104
                desde = float(parse_qs(urlparse(self.path).query).get("desde", ["0"])[0] or 0)
                try:
                    filas = [json.loads(l) for l in open(BASE + "/tools/conexiones.jsonl", encoding="utf-8") if l.strip()]
                except (OSError, ValueError):
                    filas = []
                return self._json({"conexiones": [f for f in filas if f.get("t", 0) > desde][-200:], "ahora": time.time()})
            if ruta == "/api/baneados":
                return self._json(api_baneados())
            if ruta == "/api/aas/mapas":
                return self._json(api_aas_mapas(parse_qs(urlparse(self.path).query).get("modo", [""])[0]))
            if ruta == "/api/rotacion":
                return self._json(api_rotacion(parse_qs(urlparse(self.path).query).get("modo", [""])[0]))
        except Exception as e:
            return self._json({"error": str(e)}, 500)
        if ruta.startswith("/comun/"):                       # diseño común (comun/ del repo)
            base = os.path.realpath(os.path.join(REPO, "comun"))
            f = os.path.realpath(os.path.join(base, ruta[len("/comun/"):]))
            if not f.startswith(base + os.sep) or not os.path.isfile(f):
                self.send_error(404)
                return
            b = open(f, "rb").read()
            self.send_response(200)
            self.send_header("Content-Type", "text/css; charset=utf-8" if f.endswith(".css") else "application/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
            return
        archivo = "index.html" if ruta in ("/", "/index.html") else None
        if not archivo:
            self.send_error(404)
            return
        b = open(os.path.join(ESTATICOS, archivo), "rb").read()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_POST(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            if u.path == "/api/reiniciar":
                # por container, o por modo (lo usa el watcher para devolver un server vacío a su modo)
                nombre = q.get("container", "") or FIJOS.get(q.get("modo", ""), (0, ""))[1]
                if nombre not in REINICIABLES:
                    return self._json({"error": "ese container no se reinicia desde acá"}, 400)
                docker("POST", f"/containers/{nombre}/restart?t=5")
                return self._json({"ok": True, "mensaje": f"{nombre} reiniciado"})
            if u.path == "/api/baneados":
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                return self._json(banear(q.get("mapa", ""), q.get("motivo", ""), q.get("accion") == "quitar"))
            if u.path == "/api/aas/compilar":
                return self._json(aas_compilar(q.get("mapa", ""), q.get("modo", "")))
            if u.path == "/api/consola":
                largo = int(self.headers.get("Content-Length") or 0)
                cuerpo = json.loads(self.rfile.read(min(largo, 10_000)) or b"{}")
                try:
                    return self._json(consola_comando(cuerpo.get("modo", ""), cuerpo.get("comando", "")))
                except ValueError as e:
                    return self._json({"error": str(e)}, 400)
            if u.path == "/api/rcon":
                largo = int(self.headers.get("Content-Length") or 0)
                cuerpo = json.loads(self.rfile.read(min(largo, 10_000)) or b"{}")
                try:
                    return self._json(cambiar_rcon(cuerpo.get("actual"), cuerpo.get("nueva")))
                except ValueError as e:
                    return self._json({"error": str(e)}, 400)
            if u.path == "/api/ftp/mover":
                largo = int(self.headers.get("Content-Length") or 0)
                cuerpo = json.loads(self.rfile.read(min(largo, 1_000_000)) or b"{}")
                return self._json(mover_pk3(cuerpo.get("archivos"), cuerpo.get("destino")))
            if u.path == "/api/modos/armar":
                return self._json(armar_modo(q.get("modo", ""), q.get("simular") == "1", q.get("donde", "prueba")))
            if u.path == "/api/mapa":
                modo, accion = q.get("modo", ""), q.get("accion", "")
                comandos = {"siguiente": "vstr next", "anterior": "vstr prev", "volver": "vstr volver",
                            "reiniciar": "map_restart"}
                if modo in FIJOS and accion == "ir":            # salto directo al mapa N de la rotación
                    n = int(q.get("n", "0") or 0)
                    if n not in {x for x, _ in rotacion(modo)}:
                        return self._json({"error": "ese número no está en la rotación"}, 400)
                    return self._json({"ok": True, "respuesta": rcon(modo, f"vstr v{n}")})
                if modo not in FIJOS or accion not in comandos:
                    return self._json({"error": "pedido inválido"}, 400)
                return self._json({"ok": True, "respuesta": rcon(modo, comandos[accion])})
        except Exception as e:
            return self._json({"error": str(e)}, 500)
        self.send_error(404)


if __name__ == "__main__":
    print(f"Panel Q3 en http://0.0.0.0:{PUERTO}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PUERTO), Handler).serve_forever()
