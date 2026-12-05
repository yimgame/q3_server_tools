"""Dependencias entre pk3 para las carpetas por modo (modes/<modo>/baseq3).

Muchos mapas usan texturas, shaders o sonidos que vienen en OTRO pk3 (packs de texturas, mapas de los que se
copiaron recursos, packs z-*). En el baseq3 viejo andaba porque estaba todo cargado; en una carpeta por modo hay
que sumarlos. Se lee cada .bsp de los pk3 del modo (lump de shaders + entidades) y lo que no esté en la base
mínima ni en el modo se busca en la biblioteca (baseq3 + ftp), eligiendo la menor cantidad de pk3 que lo cubra.

No cuenta lo que solo se usa al compilar el mapa: misc_model (queda horneado en el BSP) y textures/common/*.
"""
import os
import re
import struct
import zipfile

IMG = (".tga", ".jpg", ".jpeg", ".png", ".dds")
SONIDO = (".wav", ".ogg", ".mp3")
_cache = {}                                   # ruta -> (mtime, tamaño, recursos, mapas)
_cache_refs = {}                              # ruta -> (mtime, tamaño, {recursos que piden sus .bsp: {mapas}})


def _shaders(txt):
    txt = re.sub(r"//[^\n]*", "", txt)
    out, prof, tok = set(), 0, ""
    for m in re.finditer(r"\{|\}|[^\s{}]+", txt):
        t = m.group(0)
        if t == "{":
            if prof == 0 and tok:
                out.add(tok.lower())
            prof += 1
        elif t == "}":
            prof = max(0, prof - 1)
        elif prof == 0:
            tok = t
    return out


def indexar(ruta):
    """Recursos que aporta un pk3 (rutas, imágenes sin extensión, shaders) y sus .bsp."""
    st = os.stat(ruta)
    c = _cache.get(ruta)
    if c and c[0] == st.st_mtime and c[1] == st.st_size:
        return c[2], c[3]
    recursos, mapas = set(), []
    try:
        with zipfile.ZipFile(ruta) as z:
            for n in z.namelist():
                l = n.lower().replace("\\", "/")
                recursos.add(l)
                base, ext = os.path.splitext(l)
                if ext in IMG or ext in SONIDO:
                    recursos.add(base)
                if l.startswith("scripts/") and l.endswith(".shader"):
                    try:
                        recursos |= _shaders(z.read(n).decode("latin-1"))
                    except Exception:
                        pass
                if re.match(r"maps/[^/]+\.bsp$", l):
                    mapas.append(n)
    except (OSError, zipfile.BadZipFile):
        pass
    _cache[ruta] = (st.st_mtime, st.st_size, recursos, mapas)
    return recursos, mapas


def _refs_bsp(data):
    if data[:4] != b"IBSP":
        return set()
    lumps = [struct.unpack_from("<ii", data, 8 + 8 * i) for i in range(17)]
    refs = set()
    off, ln = lumps[1]
    for i in range(ln // 72):
        nombre = data[off + 72 * i: off + 72 * i + 64].split(b"\0")[0].decode("latin-1").lower()
        if nombre and nombre != "noshader" and not nombre.startswith("textures/common/"):
            refs.add(nombre)
    off, ln = lumps[0]
    for ent in re.findall(r"\{([^{}]*)\}", data[off:off + ln].decode("latin-1", "replace")):
        if re.search(r'"classname"\s+"misc_model"', ent, re.I):
            continue
        for _, v in re.findall(r'"(model2?|noise|music)"\s+"([^"]+)"', ent, re.I):
            v = v.lower().replace("\\", "/").split()[0]
            if not v.startswith("*"):
                refs.add(os.path.splitext(v)[0] if v.endswith(SONIDO) else v)
    return refs


_cache_arenas = {}


def arenas(ruta):
    """Fichas de arena de un pk3: {archivo (scripts/x.arena o scripts/arenas.txt): cantidad}."""
    st = os.stat(ruta)
    c = _cache_arenas.get(ruta)
    if c and c[0] == st.st_mtime and c[1] == st.st_size:
        return c[2]
    res = {}
    try:
        with zipfile.ZipFile(ruta) as z:
            for nombre in z.namelist():
                l = nombre.lower().replace("\\", "/")
                if l.startswith("scripts/") and (l.endswith(".arena") or l == "scripts/arenas.txt"):
                    try:
                        res[l] = len(re.findall(rb"\{", re.sub(rb"//[^\n]*", b"", z.read(nombre))))
                    except Exception:
                        pass
    except (OSError, zipfile.BadZipFile):
        pass
    _cache_arenas[ruta] = (st.st_mtime, st.st_size, res)
    return res


def contar_arenas(rutas):
    """Como qagame: cada scripts/*.arena cuenta una vez aunque esté en varios pk3 (y arenas.txt, uno solo)."""
    vistos = {}
    for r in rutas:
        for nombre, n in arenas(r).items():
            vistos[nombre] = max(vistos.get(nombre, 0), n)
    return sum(vistos.values())


def pk3s(carpeta):
    try:
        return [os.path.join(carpeta, f) for f in sorted(os.listdir(carpeta)) if f.lower().endswith(".pk3")]
    except OSError:
        return []


def refs_pk3(ruta):
    """Recursos que piden los .bsp de un pk3 -> {mapas que los piden} (cacheado por mtime/tamaño)."""
    st = os.stat(ruta)
    c = _cache_refs.get(ruta)
    if c and c[0] == st.st_mtime and c[1] == st.st_size:
        return c[2]
    res = {}
    _, mapas = indexar(ruta)
    if mapas:
        try:
            with zipfile.ZipFile(ruta) as z:
                for n in mapas:
                    try:
                        refs = _refs_bsp(z.read(n))
                    except Exception:
                        continue
                    for ref in refs:
                        res.setdefault(ref, set()).add(os.path.basename(n)[:-4])
        except (OSError, zipfile.BadZipFile):
            pass
    _cache_refs[ruta] = (st.st_mtime, st.st_size, res)
    return res


def resolver(modo_pk3, base_pk3, biblioteca_pk3):
    """-> {"agregar": [rutas de la biblioteca], "sin_origen": {mapa: [recursos]}, "cubre": {pk3: n refs}}"""
    disponible = set()
    for r in base_pk3 + modo_pk3:
        disponible |= indexar(r)[0]
    faltan = {}                                       # recurso -> {mapas}
    for r in modo_pk3:
        for ref, mapas in refs_pk3(r).items():
            if ref not in disponible:
                faltan.setdefault(ref, set()).update(mapas)
    en_modo = {os.path.basename(r).lower() for r in base_pk3 + modo_pk3}
    candidatos = {}                                   # pk3 de biblioteca -> recursos faltantes que aporta
    for r in biblioteca_pk3:
        if os.path.basename(r).lower() in en_modo:
            continue
        aporta = indexar(r)[0] & faltan.keys()
        if aporta:
            candidatos.setdefault(os.path.basename(r).lower(), (r, aporta))
    pendientes, agregar, cubre = set(faltan), [], {}
    while pendientes and candidatos:                  # cobertura voraz: el pk3 que más tapa, a igualdad el más chico
        nombre, (ruta, aporta) = max(candidatos.items(),
                                     key=lambda kv: (len(kv[1][1] & pendientes), -os.path.getsize(kv[1][0])))
        tapa = aporta & pendientes
        if not tapa:
            break
        agregar.append(ruta)
        cubre[os.path.basename(ruta)] = len(tapa)
        pendientes -= tapa
        del candidatos[nombre]
    sin_origen = {}
    for ref in pendientes:
        for m in faltan[ref]:
            sin_origen.setdefault(m, []).append(ref)
    return {"agregar": agregar, "cubre": cubre, "sin_origen": {m: sorted(v) for m, v in sorted(sin_origen.items())}}
