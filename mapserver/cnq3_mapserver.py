#!/usr/bin/env python3
"""Servidor de mapas compatible con CNQ3 (reemplazo local de maps.playmorepromode.com:8000).

CNQ3 (cl_allowDownload 1) pide los mapas que le faltan a un servidor fijo en su código
(maps.playmorepromode.com:8000, caído desde 2026-11). Con una reescritura de DNS en la LAN
(AdGuard: maps.playmorepromode.com -> este host) los clientes CNQ3 bajan de acá.

Protocolo (código de CNQ3, code/client/cl_download.cpp):
  GET /map?n=<mapa>&m=<crc32>     o   GET /map?n=<mapa>&p=<checksums>     o   GET /pak?<checksum>
  respuesta: "HTTP/1.1 200", Content-Length, Content-Disposition: attachment; filename="<x>.pk3"
  (X-CNQ3-CRC32 es opcional; si no viene, CNQ3 no verifica).
Los pedidos por checksum de pak (/pak?) no se resuelven: 404 (el cliente sigue sin el mapa).

Índice: recorre los pk3 de MAPSERVER_DIRS (por defecto /q3/baseq3 y /q3/ftp, lo mismo que el FastDL),
lee solo el directorio de cada zip y arma mapa -> pk3. Para cada mapa elige el pk3 más chico que lo
contiene, salteando los packs gigantes (zzzz-*) y los "pack-*" de dependencias si hay otro.
Se reindexa cada MAPSERVER_REINDEX segundos (y al arrancar).
"""
import json
import os
import re
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

DIRS = [d.strip() for d in os.environ.get("MAPSERVER_DIRS", "/q3/baseq3,/q3/ftp").split(",") if d.strip()]
PUERTO = int(os.environ.get("MAPSERVER_PORT", "8000"))
REINDEX = int(os.environ.get("MAPSERVER_REINDEX", "1800"))
BLOQUE = 1 << 20

indice = {}            # mapa (minúsculas) -> ruta del pk3
lock = threading.Lock()


def prioridad(ruta, tam):
    """Menor = mejor: primero el pk3 propio del mapa, después los pack-*, al final los mappacks zzzz-*."""
    n = os.path.basename(ruta).lower()
    clase = 2 if n.startswith("zzzz") else (1 if n.startswith("pack-") else 0)
    return (clase, tam)


def indexar():
    nuevo, mejor, vistos = {}, {}, 0
    for d in DIRS:
        if not os.path.isdir(d):
            continue
        for nombre in os.listdir(d):
            if not nombre.lower().endswith(".pk3"):
                continue
            ruta = os.path.join(d, nombre)
            try:
                tam = os.path.getsize(ruta)
                with zipfile.ZipFile(ruta) as z:
                    mapas = {m.group(1).lower() for x in z.namelist()
                             if (m := re.fullmatch(r"maps/([^/]+)\.bsp", x, re.I))}
            except Exception:
                continue
            vistos += 1
            for mapa in mapas:
                p = prioridad(ruta, tam)
                if mapa not in mejor or p < mejor[mapa]:
                    mejor[mapa], nuevo[mapa] = p, ruta
    with lock:
        indice.clear()
        indice.update(nuevo)
    print(f"[indice] {len(nuevo)} mapas en {vistos} pk3 ({', '.join(DIRS)})", flush=True)


def bucle_indice():
    while True:
        time.sleep(REINDEX)
        try:
            indexar()
        except Exception as e:
            print(f"[indice] error: {e}", flush=True)


class Pedido(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"          # CNQ3 lee la línea de estado con "HTTP/1.1 %s"
    server_version = "cnq3-mapserver-yim/1"

    def log_message(self, fmt, *args):
        print(f"[{self.client_address[0]}] {fmt % args}", flush=True)

    def _no(self, codigo, texto):
        cuerpo = texto.encode()
        self.send_response(codigo)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(cuerpo)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(cuerpo)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/estado":
            with lock:
                return self._no(200, json.dumps({"mapas": len(indice)}))
        if u.path != "/map":
            return self._no(404, "Solo se atienden pedidos por nombre de mapa (/map?n=)")
        mapa = unquote((parse_qs(u.query).get("n") or [""])[0]).strip().lower()
        if not re.fullmatch(r"[a-z0-9_.+()\[\]-]{1,64}", mapa or "-"):
            return self._no(400, "Nombre de mapa inválido")
        with lock:
            ruta = indice.get(mapa)
        if not ruta or not os.path.isfile(ruta):
            return self._no(404, f"No tenemos el mapa {mapa}")
        tam = os.path.getsize(ruta)
        nombre = os.path.basename(ruta)
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(tam))
        self.send_header("Content-Disposition", f'attachment; filename="{nombre}"')
        self.send_header("Connection", "close")
        self.end_headers()
        print(f"[descarga] {mapa} -> {nombre} ({tam // 1024} KB) a {self.client_address[0]}", flush=True)
        with open(ruta, "rb") as f:
            while True:
                b = f.read(BLOQUE)
                if not b:
                    break
                self.wfile.write(b)


if __name__ == "__main__":
    indexar()
    threading.Thread(target=bucle_indice, daemon=True).start()
    print(f"[cnq3-mapserver] escuchando en :{PUERTO}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PUERTO), Pedido).serve_forever()
