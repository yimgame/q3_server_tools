import 'dotenv/config';
import express from 'express';
import { createServer } from 'http';
import { Server } from 'socket.io';
import { existsSync, mkdirSync, readdirSync, copyFileSync, unlinkSync, createWriteStream, readFileSync, renameSync, writeFileSync, openSync, readSync, closeSync, fstatSync, statSync } from 'fs';
import { deflateSync } from 'zlib';
import AdmZip from 'adm-zip';
import axios from 'axios';
import * as cheerio from 'cheerio';
import path from 'path';
import { fileURLToPath } from 'url';
import Docker from 'dockerode';
import dgram from 'dgram';
import { DatabaseSync } from 'node:sqlite';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
// Datos (no código, no van al repo): maps.db, miniaturas y temporales. En el stack: LAUNCHER_DATA_DIR=/data
// (gamesrv/Quake3/launcher-data). Sin la variable, todo queda al lado del código como antes.
const DATA_DIR = process.env.LAUNCHER_DATA_DIR || __dirname;
const OLD_JSON_DB_PATH = path.join(DATA_DIR, 'maps_db.json'); // solo para la migración única
const SQLITE_DB_PATH = path.join(DATA_DIR, 'maps.db');
const PREVIEWS_PATH = process.env.LAUNCHER_DATA_DIR ? path.join(DATA_DIR, 'previews') : path.join(__dirname, 'public', 'previews');
// diseño común de Q3 Server Tools (comun/ del repo)
const COMUN_DIR = process.env.COMUN_DIR || path.join(__dirname, '..', 'comun');

if (!existsSync(PREVIEWS_PATH)) mkdirSync(PREVIEWS_PATH, { recursive: true });

// --- BASE DE DATOS DE MAPAS (SQLite) ---
// Antes esto era un JSON gigante cargado entero en memoria (mapsCache), lo que
// generaba bugs feos: una búsqueda pisando el progreso de un escaneo en curso
// (pasó de verdad, ver comentario en /api/maps más abajo), y nada de escritura
// concurrente segura. SQLite maneja lecturas/escrituras concurrentes de forma
// nativa sin que tengamos que inventar nuestra propia sincronización.
const db = new DatabaseSync(SQLITE_DB_PATH);
db.exec(`
    CREATE TABLE IF NOT EXISTS maps (
        bsp TEXT NOT NULL,
        pk3 TEXT NOT NULL,
        loc TEXT,
        longname TEXT,
        type TEXT,
        levelshot TEXT,
        PRIMARY KEY (bsp, pk3)
    );
    -- Registro de qué pk3 ya fueron escaneados, tengan o no mapas adentro.
    -- Sin esto, un pk3 sin ningún .arena (texturas, sonidos, etc.) nunca
    -- aparece en "maps" y el censo lo vuelve a marcar como "nuevo" para
    -- siempre en cada arranque -- pasó de verdad, 632 pk3 reescaneados en cada
    -- restart sin necesidad.
    CREATE TABLE IF NOT EXISTS scanned_pk3 (
        pk3 TEXT PRIMARY KEY
    );
`);

const stmtUpsertMap = db.prepare(`
    INSERT INTO maps (bsp, pk3, loc, longname, type, levelshot) VALUES (?, ?, ?, ?, ?, ?)
    ON CONFLICT(bsp, pk3) DO UPDATE SET loc=excluded.loc, longname=excluded.longname,
        type=excluded.type, levelshot=excluded.levelshot
`);
const stmtFindByBsp = db.prepare(`SELECT * FROM maps WHERE bsp = ? LIMIT 1`);
const stmtExistsKey = db.prepare(`SELECT 1 FROM maps WHERE bsp = ? AND pk3 = ? LIMIT 1`);
const stmtAllMaps = db.prepare(`SELECT * FROM maps`);
const stmtDistinctPk3 = db.prepare(`SELECT pk3 FROM scanned_pk3`);
const stmtCountMaps = db.prepare(`SELECT COUNT(*) as c FROM maps`);
const stmtMarkScanned = db.prepare(`INSERT OR IGNORE INTO scanned_pk3 (pk3) VALUES (?)`);

function upsertMap(m: { bsp: string; pk3: string; loc?: string; longname?: string; type?: string; levelshot?: string | null }) {
    stmtUpsertMap.run(m.bsp.toLowerCase(), (m.pk3 || '').toLowerCase(), m.loc || null, m.longname || null, m.type || null, m.levelshot || null);
}

// Busca por nombre técnico (bsp) sin importar de qué pk3 vino -- se usa para lanzar
// el server (donde solo tenemos el bsp que eligió el usuario) y para info en vivo.
// Si hay varias entradas con el mismo bsp, devuelve la primera que encuentre.
function findMapByBsp(bsp: string): any | null {
    const target = (bsp || '').toLowerCase();
    if (!target) return null;
    return stmtFindByBsp.get(target) || null;
}

function mapExists(bsp: string, pk3: string): boolean {
    return !!stmtExistsKey.get((bsp || '').toLowerCase(), (pk3 || '').toLowerCase());
}

// Migración única desde el maps_db.json viejo (si existe y la tabla está vacía).
{
    const alreadyHasData = (stmtCountMaps.get() as any).c > 0;
    if (!alreadyHasData && existsSync(OLD_JSON_DB_PATH)) {
        const oldData = JSON.parse(readFileSync(OLD_JSON_DB_PATH, 'utf8'));
        let migrated = 0;
        const insertMany = db.prepare(`INSERT OR IGNORE INTO maps (bsp, pk3, loc, longname, type, levelshot) VALUES (?, ?, ?, ?, ?, ?)`);
        for (const v of Object.values(oldData) as any[]) {
            if (!v?.bsp) continue;
            insertMany.run((v.bsp || '').toLowerCase(), (v.pk3 || '').toLowerCase(), v.loc || null, v.longname || null, v.type || null, v.levelshot || null);
            if (v.pk3) stmtMarkScanned.run((v.pk3 || '').toLowerCase());
            migrated++;
        }
        console.log(`[Migración] ${migrated} mapas importados de maps_db.json a SQLite (maps.db).`);
    }
}

// --- CONFIG (.env) ---
// Q3_PATH: ruta del volumen de Quake3 vista DESDE ESTE container (para escanear/bajar mapas).
// Q3_HOST_PATH: la MISMA ruta pero vista desde el HOST del Docker (para los binds de los containers
//               que este launcher crea vía el socket de Docker -- son rutas distintas a propósito).
// rcon de los servers fijos: en .env (gitignorado), nunca en el código (el repo es público)
const RCON_PASSWORD = process.env.Q3_RCON_PASSWORD || "";
// La clave rcon sale de la cfg del CTF (la misma de todos los servers; se cambia desde el panel → 🔑 Rcon).
// Q3_RCON_PASSWORD del .env queda solo de respaldo si no se puede leer la cfg.
let rconCache = { mtime: -1, clave: '' };
function rconClave(): string {
    try {
        const f = path.join(process.env.Q3_PATH || '/quake3', 'cpma', 'cfg', 'yimq3a-cpma-ctf-server-gemini.cfg');
        const mt = statSync(f).mtimeMs;
        if (mt !== rconCache.mtime) {
            const m = readFileSync(f, 'latin1').match(/rconpassword\s+"([^"]+)"/i);
            rconCache = { mtime: mt, clave: m ? m[1] : '' };
        }
        return rconCache.clave || RCON_PASSWORD;
    } catch {
        return RCON_PASSWORD;
    }
}
const { Q3_PATH, Q3_HOST_PATH, Q3_HOST_IP, BASEQ3_PATH, LOCAL_MAPS_FTP, SERVER_DL_URL, MAP_CONFIGS_PATH, MOD_CONFIGS_PATH } = process.env;

const docker = new Docker({ socketPath: '/var/run/docker.sock' });
const Q3_IMAGE = 'ubuntu:24.04';

const app = express();
// 1. Servir archivos estáticos (fotos, css, js) desde la carpeta 'public'
app.use('/previews', express.static(PREVIEWS_PATH));
app.use('/comun', express.static(COMUN_DIR));
app.use(express.static(path.join(__dirname, 'public')));

// 1.5. Exponer carpetas de mapas y mods para que los clientes del juego puedan descargarlos (FastDL)
if (Q3_PATH) {
    const mods = ['baseq3', 'cpma', 'missionpack', 'osp', 'arena', 'alliance', 'DeFRaG', 'excessiveplus', 'invacion'];
    for (const modFolder of mods) {
        const modPath = path.join(Q3_PATH, modFolder);
        if (existsSync(modPath)) {
            app.use(`/${modFolder}`, (req, res, next) => {
                // Filtro de seguridad: Solo permitir descargar archivos .pk3
                const cleanPath = req.path.split('?')[0].toLowerCase();
                if (cleanPath.endsWith('.pk3')) {
                    next();
                } else {
                    res.status(403).send('Acceso denegado: Solo se permiten descargas de mapas (.pk3)');
                }
            }, express.static(modPath));
        }
    }
}

const httpServer = createServer(app);
const io = new Server(httpServer);

// Perfiles de modo -> puerto/carpeta propios, para NO chocar con los 6 servers fijos
// (FFA/1v1/2v2/TDM/CTF/CA) que ya corren en 27960-27965 con sus propias carpetas srv_*.
// Este launcher usa 28060+ y carpetas launcher_* para instancias bajo demanda, totalmente aparte.
const PROFILES: any = {
    '1v1': { port: 28060, mode: 1, cfg: 'yimq3a-cpma-1v1-server-gemini.cfg', mapCfg: '1v1maps.cfg', folder: 'launcher_1v1' },
    'ffa': { port: 28061, mode: 0, cfg: 'yimq3a-cpma-ffa-server-gemini.cfg', mapCfg: 'ffamaps.cfg', folder: 'launcher_ffa' },
    'tdm': { port: 28062, mode: 3, cfg: 'yimq3a-cpma-tdm-server-gemini.cfg', mapCfg: 'tdmmaps.cfg', folder: 'launcher_tdm' },
    'ctf': { port: 28063, mode: 4, cfg: 'yimq3a-cpma-ctf-server-gemini.cfg', mapCfg: 'ctfmaps.cfg', folder: 'launcher_ctf' },
    'ca': { port: 28064, mode: 5, cfg: 'yimq3a-cpma-ca-server-gemini.cfg', mapCfg: 'camaps.cfg', folder: 'launcher_ca' },
    // ftag/ctfs/ra apuntaban a cfgs inexistentes (y ra usaba mode 8 = 2v2). Corregido 2026-10-04.
    'ftag': { port: 28065, mode: 6, cfg: 'yimq3a-cpma-ft-server-gemini.cfg', mapCfg: 'tdmmaps.cfg', folder: 'launcher_ftag' },
    'ctfs': { port: 28066, mode: 7, cfg: 'yimq3a-cpma-ctfs-server-gemini.cfg', mapCfg: 'ctfmaps.cfg', folder: 'launcher_ctfs' },
    'ra': { port: 28067, mode: 5, cfg: 'yimq3a-cpma-ra3-server-gemini.cfg', mapCfg: 'ra3maps.txt', folder: 'launcher_ra' },
    // NTF = Not Team Fortress de CPMA (CTF con clases: scout/fighter/sniper/tank), en mapas de CTF. 2026-12-08
    'ntf': { port: 28071, mode: 4, cfg: 'yimq3a-cpma-ntf-server-gemini.cfg', mapCfg: 'ntfmaps.cfg', folder: 'launcher_ntf' },
    // Team Arena (fs_game missionpack, 2026-12-07): sus modos propios. FFA/1v1/TDM/CTF usan los perfiles de arriba
    // (mismo g_gametype en TA); estos tres solo existen en TA. Siempre con TA_CFG, nunca con las cfg de CPMA.
    'ta_oneflag': { port: 28068, mode: 5, cfg: 'yimq3a-ta-server.cfg', mapCfg: '', folder: 'launcher_ta_oneflag', soloTA: true },
    'ta_overload': { port: 28069, mode: 6, cfg: 'yimq3a-ta-server.cfg', mapCfg: '', folder: 'launcher_ta_overload', soloTA: true },
    'ta_harvester': { port: 28070, mode: 7, cfg: 'yimq3a-ta-server.cfg', mapCfg: '', folder: 'launcher_ta_harvester', soloTA: true }
};

// --- Team Arena (missionpack) ---
// Game types de TA: 0 FFA, 1 Tournament, 3 TDM, 4 CTF, 5 One Flag CTF, 6 Overload, 7 Harvester.
// Su qagame viene en missionpack/pak1-3.pk3 (vm/qagame.qvm) y la cfg del server es missionpack/cfg/TA_CFG
// (la plantilla está en launcher/ta/). Los mapas oficiales están en missionpack/PAK0.PK3 (350 MB: no se abre
// con AdmZip, que carga el archivo entero en memoria) -> lista fija; los pk3 chicos de missionpack se escanean.
const TA_CFG = 'yimq3a-ta-server.cfg';
const TA_MODOS: Record<string, string> = {
    'ffa': 'ffa', '1v1': 'tourney', 'tdm': 'team', 'ctf': 'ctf', 'ta_oneflag': 'oneflag', 'ta_overload': 'overload', 'ta_harvester': 'harvester'
};
const TA_OFICIALES: [string, string, string][] = [
    ['mpterra1', 'Overdose', 'ctf oneflag harvester overload'], ['mpterra2', 'Distant Screams', 'ctf oneflag harvester overload'],
    ['mpterra3', 'Final Strike', 'ctf oneflag harvester overload'], ['mpq3tourney6', 'Beyond Reality', 'ctf oneflag harvester overload'],
    ['mpteam1', 'Base Seige', 'ctf oneflag harvester overload'], ['mpteam2', 'Fallout Bunker', 'ctf oneflag harvester overload'],
    ['mpteam3', 'Inner Sanctums', 'ctf oneflag harvester overload'], ['mpteam4', 'Scornforge', 'ctf oneflag harvester overload'],
    ['mpteam5', 'Teamwerkz', 'ctf oneflag harvester overload'], ['mpteam6', 'Vortex Portal', 'ctf oneflag harvester overload'],
    ['mpteam7', 'The Capture Chamber', 'ctf oneflag harvester overload'], ['mpteam8', "Assassin's Roost", 'ctf oneflag harvester overload'],
    ['mpq3ctf1', 'Dueling Keeps 2', 'ctf oneflag harvester overload'], ['mpq3ctf2', 'More Trouble', 'ctf oneflag harvester overload'],
    ['mpq3ctf3', 'Stronghold Return', 'ctf oneflag harvester overload'], ['mpq3ctf4', 'Chaos in Space', 'ctf oneflag harvester overload'],
    ['mptourney1', 'The House of Decay', 'tourney ffa team'], ['mptourney2', 'Death Factory', 'tourney ffa team'],
    ['mptourney3', 'Temple of Pain', 'tourney ffa team'], ['mptourney4', 'Evil Playground', 'tourney ffa team'],
];
let taCache: { t: number; mapas: any[] } = { t: 0, mapas: [] };
function taMapas(): any[] {
    if (Date.now() - taCache.t < 10 * 60 * 1000 && taCache.mapas.length) return taCache.mapas;
    const dir = path.join(Q3_PATH || '/game', 'missionpack');
    const previa = (bsp: string) => { for (const ext of ['.png', '.jpg']) if (existsSync(path.join(PREVIEWS_PATH, bsp + ext))) return `/previews/${bsp}${ext}`; return null; };
    const mapas: any[] = TA_OFICIALES.map(([bsp, longname, type]) => ({ bsp, longname, type, pk3: 'PAK0.PK3', loc: 'missionpack', levelshot: previa(bsp) }));
    let archivos: string[] = [];
    try { archivos = readdirSync(dir).filter(f => /\.pk3$/i.test(f)); } catch { }
    // miniaturas de los oficiales (mapmedia-TA.pk3) y mapas de los pk3 chicos (los *_ta de la comunidad)
    for (const f of archivos) {
        const full = path.join(dir, f);
        try {
            if (statSync(full).size > 60 * 1024 * 1024) continue;
            const zip = new AdmZip(full);
            for (const m of mapas) {
                if (m.levelshot) continue;
                const e = findLevelshotEntry(zip, m.bsp);
                if (e) m.levelshot = `/previews/${extractLevelshot(zip, e, m.bsp)}`;
            }
            for (const e of zip.getEntries().filter(x => x.entryName.toLowerCase().endsWith('.arena'))) {
                for (const b of e.getData().toString('latin1').split('{').slice(1)) {
                    const bsp = (b.match(/map\s+"([^"]+)"/i) || [])[1];
                    if (!bsp || mapas.some(m => m.bsp === bsp.toLowerCase())) continue;
                    const sh = findLevelshotEntry(zip, bsp.toLowerCase());
                    mapas.push({ bsp: bsp.toLowerCase(), longname: (b.match(/longname\s+"([^"]+)"/i) || [])[1] || bsp,
                                 type: ((b.match(/type\s+"([^"]+)"/i) || [])[1] || '').replace(/obelisk/g, 'overload').replace(/\s+/g, ' ').trim(),
                                 pk3: f, loc: 'missionpack', levelshot: sh ? `/previews/${extractLevelshot(zip, sh, bsp.toLowerCase())}` : null });
                }
            }
        } catch (e: any) { console.error(`[TA] no pude leer ${f}:`, e.message); }
    }
    taCache = { t: Date.now(), mapas };
    return mapas;
}

// Los 8 servers FIJOS y permanentes (stack "quake3_server" en Portainer, container_name
// quake3_<modo>, puertos 27960-27967) -- corren siempre, no los lanza/mata este launcher,
// pero sí los queremos LISTAR y poder administrarles el mapa (via rcon UDP, no via stdin
// de Docker como con los que sí lanzamos nosotros). Cada uno tiene su propio chain de
// rotación manual en cfg-maps/nextmap_<modo>.cfg (ver /api/nextmap/:mode más abajo).
const PERMANENT_SERVERS: any = {
    'ffa': { port: 27960, containerName: 'quake3_ffa', rconPassword: RCON_PASSWORD, label: 'FFA' },
    '1v1': { port: 27961, containerName: 'quake3_1v1', rconPassword: RCON_PASSWORD, label: '1v1' },
    '2v2': { port: 27962, containerName: 'quake3_2v2', rconPassword: RCON_PASSWORD, label: '2v2' },
    'tdm': { port: 27963, containerName: 'quake3_tdm', rconPassword: RCON_PASSWORD, label: 'TDM' },
    'ctf': { port: 27964, containerName: 'quake3_ctf', rconPassword: RCON_PASSWORD, label: 'CTF' },
    'ca': { port: 27965, containerName: 'quake3_clan_arena', rconPassword: RCON_PASSWORD, label: 'CA' },
    // Agregados 2026-10-04. Claves 'ft'/'ra3' (no 'ftag'/'ra', que son los perfiles a pedido de
    // arriba) para que coincidan con cfg-maps/nextmap_ft.cfg y nextmap_ra3.cfg.
    'ft': { port: 27966, containerName: 'quake3_freeze_tag', rconPassword: RCON_PASSWORD, label: 'Freeze Tag' },
    'ra3': { port: 27967, containerName: 'quake3_rocket_arena', rconPassword: RCON_PASSWORD, label: 'Rocket Arena' },
    'ntf': { port: 27978, containerName: 'quake3_ntf', rconPassword: RCON_PASSWORD, label: 'NTF (Not Team Fortress)' },
    // Team Arena fijos (stack q3-team-arena, 2026-12-08)
    'oneflag': { port: 27975, containerName: 'quake3_ta_oneflag', rconPassword: RCON_PASSWORD, label: 'TA One Flag' },
    'overload': { port: 27976, containerName: 'quake3_ta_overload', rconPassword: RCON_PASSWORD, label: 'TA Overload' },
    'harvester': { port: 27977, containerName: 'quake3_ta_harvester', rconPassword: RCON_PASSWORD, label: 'TA Harvester' }
};

// Info del último mapa lanzado por modo (bsp/longname/levelshot), para mostrar
// en la lista de servers activos sin tener que re-parsear el pk3 cada vez.
const currentMatches: Record<string, any> = {};

// Últimos parámetros de lanzamiento por modo (para poder "reiniciar" sin que el
// usuario tenga que volver a elegir mapa/mod desde cero).
const lastLaunchParams: Record<string, { modName: string; mapBsp: string }> = {};

// Stream de stdin ya adjuntado a cada container corriendo, para poder mandarle
// comandos de consola (rcon-like) sin tener que abrir un attach nuevo por cada
// comando.
const stdinStreams: Record<string, any> = {};

function closeStdinStream(modeKey: string) {
    const s = stdinStreams[modeKey];
    if (s) {
        try { s.end(); } catch (e) { }
        delete stdinStreams[modeKey];
    }
}

// Consulta en vivo "getstatus" (protocolo nativo Quake3) al server dado.
// Devuelve hostname/map/jugadores reales, o null si no contesta.
function queryGameServer(port: number, timeoutMs = 1500): Promise<any | null> {
    return new Promise((resolve) => {
        const socket = dgram.createSocket('udp4');
        let done = false;
        const finish = (result: any | null) => {
            if (done) return;
            done = true;
            try { socket.close(); } catch (e) { }
            resolve(result);
        };

        const timer = setTimeout(() => finish(null), timeoutMs);

        socket.on('message', (msg) => {
            clearTimeout(timer);
            try {
                const text = msg.toString('utf8');
                const lines = text.split('\n').filter(l => l.length > 0);
                // Línea 0: cabecera OOB + "statusResponse". Línea 1: \key\value\key\value...
                const infoLine = lines[1] || '';
                const parts = infoLine.split('\\').filter(p => p.length > 0);
                const info: Record<string, string> = {};
                for (let i = 0; i < parts.length - 1; i += 2) info[parts[i]] = parts[i + 1];

                const players = lines.slice(2).map(l => {
                    const m = l.match(/^(-?\d+)\s+(-?\d+)\s+"(.*)"$/);
                    if (!m) return null;
                    return { score: parseInt(m[1], 10), ping: parseInt(m[2], 10), name: m[3] };
                }).filter(Boolean);

                finish({ hostname: info.sv_hostname, map: info.mapname, gametype: info.g_gametype, players });
            } catch (e) {
                finish(null);
            }
        });

        socket.on('error', () => finish(null));

        // Ojo: este launcher corre en red bridge, pero los servers de juego usan
        // network_mode: host -> viven en el namespace de red del HOST, no en el
        // nuestro. "127.0.0.1" acá sería nuestro propio loopback, no el del host.
        const packet = Buffer.concat([Buffer.from([0xff, 0xff, 0xff, 0xff]), Buffer.from('getstatus')]);
        socket.send(packet, port, Q3_HOST_IP);
    });
}

// Manda un comando por RCON nativo de Quake3 (protocolo OOB UDP) a un server
// que NO lanzamos nosotros -- se usa para administrar los 6 servers fijos
// (PERMANENT_SERVERS), que no tienen un stdin de Docker adjuntado como los
// que sí crea este launcher. No valida la respuesta más allá de esperarla
// (o no) con timeout corto -- no todos los comandos de Q3 contestan texto.
function sendRcon(port: number, password: string, command: string, timeoutMs = 2000): Promise<string | null> {
    return new Promise((resolve) => {
        const socket = dgram.createSocket('udp4');
        let done = false;
        const finish = (result: string | null) => {
            if (done) return;
            done = true;
            try { socket.close(); } catch (e) { }
            resolve(result);
        };
        const timer = setTimeout(() => finish(null), timeoutMs);
        socket.on('message', (msg) => {
            clearTimeout(timer);
            finish(msg.toString('utf8'));
        });
        socket.on('error', () => finish(null));
        const packet = Buffer.concat([Buffer.from([0xff, 0xff, 0xff, 0xff]), Buffer.from(`rcon ${password} ${command}`)]);
        socket.send(packet, port, Q3_HOST_IP);
    });
}

// Solo dejamos pasar caracteres seguros para lo que termina en un comando de shell dentro del container nuevo
function sanitize(value: string, fallback: string): string {
    const cleaned = (value || '').replace(/[^a-zA-Z0-9_.\-]/g, '');
    return cleaned || fallback;
}

// Extrae un levelshot del zip y lo deja en disco con el MISMO nombre en
// minúsculas que usamos como clave en la DB (technicalName.ext). AdmZip
// preserva el casing original del archivo dentro del zip al extraer (ej.
// "Q3DM17Remix.jpg"), pero la DB siempre guarda la ruta en minúsculas
// ("q3dm17remix.jpg") -- en un filesystem case-sensitive (Linux) eso son
// dos archivos distintos, y el frontend terminaba pidiendo uno que no
// existía (broken image). Renombramos después de extraer para que coincidan.
// --- MINIATURAS: se aceptan levelshots .jpg/.jpeg/.png y también .tga (muchos packs viejos, ej. los
// q3wpak, solo traen TGA). El navegador no muestra TGA: se convierte a PNG al extraer (sin dependencias).
const EXT_LEVELSHOT = ['.jpg', '.jpeg', '.png', '.tga'];
function findLevelshotEntry(zip: AdmZip, technicalName: string): any | null {
    const entries = zip.getEntries();
    for (const ext of EXT_LEVELSHOT) {
        const e = entries.find(x => x.entryName.toLowerCase() === `levelshots/${technicalName}${ext}`);
        if (e) return e;
    }
    return null;
}

const CRC_TABLE = (() => {
    const t = new Uint32Array(256);
    for (let n = 0; n < 256; n++) {
        let c = n;
        for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
        t[n] = c >>> 0;
    }
    return t;
})();
function crc32(buf: Buffer): number {
    let c = 0xffffffff;
    for (let i = 0; i < buf.length; i++) c = CRC_TABLE[(c ^ buf[i]) & 0xff] ^ (c >>> 8);
    return (c ^ 0xffffffff) >>> 0;
}
function pngChunk(tipo: string, datos: Buffer): Buffer {
    const len = Buffer.alloc(4); len.writeUInt32BE(datos.length);
    const td = Buffer.concat([Buffer.from(tipo, 'latin1'), datos]);
    const crc = Buffer.alloc(4); crc.writeUInt32BE(crc32(td));
    return Buffer.concat([len, td, crc]);
}

/** TGA (sin comprimir o RLE; 8/24/32 bits) -> PNG RGBA. Tira Error si el TGA no es soportado. */
function tgaToPng(tga: Buffer): Buffer {
    const idLen = tga[0], cmapType = tga[1], tipo = tga[2];
    const cmapLen = tga.readUInt16LE(5), cmapBits = tga[7];
    const w = tga.readUInt16LE(12), h = tga.readUInt16LE(14), bpp = tga[16], desc = tga[17];
    if (![2, 3, 10, 11].includes(tipo) || ![8, 24, 32].includes(bpp) || !w || !h || w > 4096 || h > 4096) {
        throw new Error(`TGA no soportado (tipo ${tipo}, ${bpp} bits, ${w}x${h})`);
    }
    const bpx = bpp / 8, rle = tipo >= 9;
    let pos = 18 + idLen + (cmapType ? cmapLen * Math.ceil(cmapBits / 8) : 0);
    const px = Buffer.alloc(w * h * 4);
    const ponerPixel = (i: number, src: number) => {
        const o = i * 4;
        if (bpx === 1) { px[o] = px[o + 1] = px[o + 2] = tga[src]; px[o + 3] = 255; return; }
        px[o] = tga[src + 2]; px[o + 1] = tga[src + 1]; px[o + 2] = tga[src];        // BGR(A) -> RGB(A)
        px[o + 3] = bpx === 4 ? tga[src + 3] : 255;
    };
    const total = w * h;
    let i = 0;
    while (i < total) {
        if (pos >= tga.length) throw new Error('TGA cortado');
        if (!rle) { ponerPixel(i++, pos); pos += bpx; continue; }
        const cab = tga[pos++], n = (cab & 0x7f) + 1;
        if (cab & 0x80) { for (let k = 0; k < n && i < total; k++) ponerPixel(i++, pos); pos += bpx; }
        else { for (let k = 0; k < n && i < total; k++) { ponerPixel(i++, pos); pos += bpx; } }
    }
    // filas: TGA viene de abajo hacia arriba salvo que el bit 5 del descriptor diga lo contrario
    const arribaAbajo = (desc & 0x20) !== 0;
    const filas = Buffer.alloc((w * 4 + 1) * h);
    for (let y = 0; y < h; y++) {
        const ySrc = arribaAbajo ? y : h - 1 - y;
        filas[y * (w * 4 + 1)] = 0;
        px.copy(filas, y * (w * 4 + 1) + 1, ySrc * w * 4, (ySrc + 1) * w * 4);
    }
    const ihdr = Buffer.alloc(13);
    ihdr.writeUInt32BE(w, 0); ihdr.writeUInt32BE(h, 4); ihdr[8] = 8; ihdr[9] = 6; // 8 bits, RGBA
    return Buffer.concat([Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
        pngChunk('IHDR', ihdr), pngChunk('IDAT', deflateSync(filas, { level: 6 })), pngChunk('IEND', Buffer.alloc(0))]);
}

function extractLevelshot(zip: AdmZip, shotEntry: any, technicalName: string): string {
    const ext = path.extname(shotEntry.entryName).toLowerCase() || '.jpg';
    if (ext === '.tga') {
        const finalPng = `${technicalName}.png`;
        writeFileSync(path.join(PREVIEWS_PATH, finalPng), tgaToPng(shotEntry.getData()));
        return finalPng;
    }
    const finalName = `${technicalName}${ext}`;
    zip.extractEntryTo(shotEntry, PREVIEWS_PATH, false, true);
    const extractedPath = path.join(PREVIEWS_PATH, path.basename(shotEntry.entryName));
    const finalPath = path.join(PREVIEWS_PATH, finalName);
    if (extractedPath !== finalPath && existsSync(extractedPath)) {
        try {
            copyFileSync(extractedPath, finalPath);
            unlinkSync(extractedPath);
        } catch (e) { /* si falla el rename, seguimos con lo que se extrajo */ }
    }
    return finalName;
}

// Mapas que vienen sin .arena (ej. ra3map1-20, varios de Quake Live): sin esto
// el launcher no los ve aunque estén en baseq3. Devuelve los nombres técnicos
// de los maps/*.bsp del pk3.
function bspNamesInZip(zip: any): string[] {
    return zip.getEntries()
        .map((e: any) => e.entryName.toLowerCase())
        .filter((n: string) => n.startsWith('maps/') && n.endsWith('.bsp') && n.split('/').length === 2)
        .map((n: string) => n.slice(5, -4));
}

// --- ESCÁNER DE .ARENA (BUSCA NOMBRE LARGO -> NOMBRE TÉCNICO) ---
function scanPk3ForMap(pk3Path: string, query: string): any | null {
    try {
        const zip = new AdmZip(pk3Path);
        const arenaEntries = zip.getEntries().filter(e => e.entryName.toLowerCase().endsWith('.arena'));

        for (const entry of arenaEntries) {
            const content = entry.getData().toString('utf8');
            const blocks = content.split('{');
            for (const block of blocks) {
                if (block.toLowerCase().includes(query.toLowerCase())) {
                    const bspMatch = block.match(/map\s+"([^"]+)"/i) || block.match(/map\s+([^\s\n\r]+)/i);
                    const longMatch = block.match(/longname\s+"([^"]+)"/i);
                    const typeMatch = block.match(/type\s+"([^"]+)"/i) || block.match(/type\s+([^\s\n\r]+)/i);

                    if (bspMatch) {
                        const bsp = bspMatch[1] || bspMatch[0].split(/\s+/)[1].replace(/"/g, '');
                        const technicalName = bsp.trim().toLowerCase();

                        const shotEntry = findLevelshotEntry(zip, technicalName);
                        let levelshotFile: string | null = null;
                        if (shotEntry) {
                            levelshotFile = extractLevelshot(zip, shotEntry, technicalName);
                        }

                        return {
                            bsp: technicalName,
                            pk3: path.basename(pk3Path),
                            loc: 'baseq3',
                            longname: longMatch ? longMatch[1] : query,
                            type: typeMatch ? typeMatch[1].toLowerCase() : 'unknown',
                            levelshot: levelshotFile ? `/previews/${levelshotFile}` : null
                        };
                    }
                }
            }
        }
        // Plan B: pk3 sin .arena -> buscar el .bsp por nombre técnico exacto.
        const q = query.toLowerCase().trim();
        if (bspNamesInZip(zip).includes(q)) {
            const shotEntry = findLevelshotEntry(zip, q);
            const levelshotFile = shotEntry ? extractLevelshot(zip, shotEntry, q) : null;
            return { bsp: q, pk3: path.basename(pk3Path), loc: 'baseq3', longname: q, type: 'unknown',
                     levelshot: levelshotFile ? `/previews/${levelshotFile}` : null };
        }
    } catch (e) { console.error("Error PK3:", e); }
    return null;
}

// --- BUSCADOR FTP LOCAL ---
async function checkLocalFtp(query: string): Promise<any | null> {
    const ftpPathEnv = LOCAL_MAPS_FTP?.split(' ')[0];
    if (!ftpPathEnv || !existsSync(ftpPathEnv)) return null;
    try {
        const ftpFiles = readdirSync(ftpPathEnv).filter(f => f.toLowerCase().endsWith('.pk3'));
        for (const file of ftpFiles) {
            if (file.toLowerCase().includes(query.toLowerCase())) {
                const ftpFileFull = path.join(ftpPathEnv, file);
                const result = scanPk3ForMap(ftpFileFull, query);
                if (result) {
                    const destPath = path.join(BASEQ3_PATH!, file);
                    if (!existsSync(destPath)) copyFileSync(ftpFileFull, destPath); // no pisar existentes
                    return scanPk3ForMap(destPath, query);
                }
            }
        }
    } catch (e) { console.error("Error checkLocalFtp:", e); }
    return null;
}

// Guarda una descarga en baseq3 SOLO si es un pk3 de verdad con un mapa adentro.
// Incidente 2026-10-04: sst13.de responde 200 con una página HTML para mapas que
// no tiene; se guardaba como <mapa>.pk3 y encima PISABA el pk3 existente (con un
// hardlink, rompió también el original en arena/). Reglas:
//  - se baja a un temporal y se valida (zip válido + algún maps/*.bsp)
//  - nunca se sobrescribe un archivo que ya existe
//  - rename atómico (inodo nuevo, no se escribe sobre enlaces)
async function guardarPk3Seguro(stream: any, destino: string): Promise<boolean> {
    if (existsSync(destino)) {
        console.warn(`[Descarga] ${path.basename(destino)} ya existe, no se sobrescribe.`);
        return false;
    }
    const tmp = `${destino}.descargando`;
    await new Promise((ok, mal) => stream.pipe(createWriteStream(tmp)).on('finish', ok).on('error', mal));
    try {
        const cabecera = readFileSync(tmp).subarray(0, 2).toString('latin1');
        if (cabecera !== 'PK') throw new Error('no es un zip (¿página HTML?)');
        const zip = new AdmZip(tmp);
        if (bspNamesInZip(zip).length === 0) throw new Error('el zip no trae ningún maps/*.bsp');
        renameSync(tmp, destino);
        return true;
    } catch (e: any) {
        console.warn(`[Descarga] ${path.basename(destino)} descartado: ${e?.message || e}`);
        try { unlinkSync(tmp); } catch { }
        return false;
    }
}

// --- DESCARGA DESDE LVLWORLD ---
async function downloadFromLvL(mapName: string): Promise<any | null> {
    try {
        const query = mapName.trim();
        const formData = new URLSearchParams();
        formData.append('q', query);
        formData.append('m', '1');

        const { data: searchResults } = await axios.post('https://lvlworld.com/reworkSearch', formData);
        if (!searchResults || searchResults.length === 0) return null;

        const firstMatchId = searchResults[0].id;
        const mapPageRes = await axios.get(`https://lvlworld.com/review/id:${firstMatchId}`);
        const match = mapPageRes.data.match(/location="\/dl\/"\+\s*s\s*\+"\/(.*?)";/);
        if (!match) return null;

        const dlUrl = "https://lvlworld.com/dl/lvl/" + match[1];
        const dlRes = await axios.get(dlUrl, { maxRedirects: 0, validateStatus: null });
        if (dlRes.status !== 302 || !dlRes.headers.location) return null;

        const downloadUrl = dlRes.headers.location;

        const zipPath = path.join(DATA_DIR, 'temp.zip');
        const resp = await axios({ url: downloadUrl, responseType: 'stream', headers: { 'User-Agent': 'Mozilla/5.0' } });

        await new Promise(r => resp.data.pipe(createWriteStream(zipPath)).on('finish', r));

        const zip = new AdmZip(zipPath);
        let result = null;

        for (const e of zip.getEntries()) {
            if (e.entryName.toLowerCase().endsWith('.pk3')) {
                const fullPath = path.join(BASEQ3_PATH!, path.basename(e.entryName));
                if (existsSync(fullPath)) {   // nunca pisar un pk3 existente
                    console.warn(`[Descarga] ${path.basename(fullPath)} ya existe, no se sobrescribe.`);
                    continue;
                }
                zip.extractEntryTo(e, BASEQ3_PATH!, false, false);
                result = scanPk3ForMap(fullPath, query);
                if (result) result.fuente = downloadUrl;
            }
        }

        unlinkSync(zipPath);
        return result;
    } catch (e) { console.error("LvL download err:", e); return null; }
}

// --- DESCARGA DIRECTA HTTP MIRRORS ---
async function downloadFromDirectUrls(mapName: string): Promise<any | null> {
    const urlsToTry = [
        `https://sst13.de/${encodeURIComponent(mapName)}.pk3`
    ];

    for (const dUrl of urlsToTry) {
        try {
            const headRes = await axios.head(dUrl, { validateStatus: null, headers: { 'User-Agent': 'Mozilla/5.0' } });
            if (headRes.status === 200) {
                const pk3Name = `${mapName.toLowerCase()}.pk3`;
                const fullPath = path.join(BASEQ3_PATH!, pk3Name);
                const resp = await axios({ url: dUrl, responseType: 'stream', headers: { 'User-Agent': 'Mozilla/5.0' } });
                if (!(await guardarPk3Seguro(resp.data, fullPath))) continue;

                const result = scanPk3ForMap(fullPath, mapName);
                if (result) {
                    result.fuente = dUrl;
                    return result;
                }
            }
        } catch (e) {
            console.error("Direct URL error:", e);
        }
    }
    return null;
}

// --- DOCKER: lanzar / parar servers bajo demanda ---
// Importante: los binds de Docker se resuelven en el HOST, no dentro de este container.
// Por eso usamos Q3_HOST_PATH (la ruta real en el 101) para los Binds, aunque este mismo
// launcher use Q3_PATH (su propio mount interno) para leer/escribir mapas localmente.
async function stopModeContainer(modeKey: string): Promise<void> {
    const containerName = `q3launcher-${modeKey}`;
    delete currentMatches[modeKey];
    closeStdinStream(modeKey);
    try {
        const c = docker.getContainer(containerName);
        await c.remove({ force: true });
    } catch (e: any) {
        if (e.statusCode !== 404) console.error(`No se pudo remover ${containerName}:`, e.message);
    }
}

async function launchModeContainer(modeKey: string, profile: any, modName: string, mapBsp: string): Promise<string> {
    const containerName = `q3launcher-${modeKey}`;
    await stopModeContainer(modeKey); // limpia instancia previa del mismo modo, si había

    const safeMod = sanitize(modName, 'cpma');
    const safeMap = sanitize(mapBsp, 'q3dm1');
    const cfg = safeMod === 'missionpack' ? TA_CFG : profile.cfg;   // TA no usa las cfg de CPMA
    // Team Arena: rotación del generador (missionpack/cfg-maps/nextmap_<modo>.cfg). Al terminar la partida el
    // server hace "vstr nextmap": apuntamos el próximo al mapa que sigue al lanzado (o al v1 si no está en la lista).
    const rotacion: string[] = [], despuesDelMapa: string[] = [];
    if (safeMod === 'missionpack') {
        const archivo = path.join(Q3_PATH || '/quake3', 'missionpack', 'cfg-maps', `nextmap_${modeKey}.cfg`);
        if (existsSync(archivo)) {
            const vs = [...readFileSync(archivo, 'latin1').matchAll(/^set v(\d+) "[^"]*?\bmap\s+([^\s;"]+)/gm)].map(m => m[2].toLowerCase());
            const i = vs.indexOf(safeMap.toLowerCase());
            const sig = vs.length ? (i >= 0 ? (i + 1) % vs.length + 1 : 1) : 0;
            rotacion.push(`+exec cfg-maps/nextmap_${modeKey}.cfg`);
            // después del +map: al cargar un mapa el motor pone nextmap = "map_restart 0" y pisaría lo de antes
            if (sig) {
                despuesDelMapa.push(`+set nextmap '"vstr v${sig}"'`, `+set next '"vstr v${sig}"'`, `+set siguiente '"vstr v${sig}"'`);
                // El motor igual lo vuelve a poner en "map_restart 0" al cargar el mapa: se repite por rcon ya
                // arrancado (y después del reinicio del warmup). Probado 2026-12-08: por rcon se mantiene.
                for (const ms of [20000, 60000]) {
                    setTimeout(() => {
                        for (const c of ['nextmap', 'next', 'siguiente']) sendRcon(profile.port, rconClave(), `set ${c} "vstr v${sig}"`).catch(() => { });
                    }, ms);
                }
            }
        }
    }
    const homePath = `/game/instances/${profile.folder}`;

    // Ojo: chmod/mkdir son sentencias SEPARADAS (una por línea real), solo los
    // argumentos del binario van encadenados con continuación de línea "\".
    // Si se juntan todas con "\" quedan como UN solo comando y "|| true" se come
    // el resto de la línea como argumentos ignorados (no arranca nada).
    const argLines = [
        `+set fs_basepath /game`,
        `+set fs_homepath ${homePath}`,
        `+set fs_game ${safeMod}`,
        `+set dedicated 2`,
        `+set net_port ${profile.port}`,
        `+set sv_allowDownload 1`,
        `+set sv_dlURL '"${SERVER_DL_URL}"'`,
        `+set sv_pure 0`,
        `+set com_hunkMegs 512`,
        `+set com_zoneMegs 128`,
        `+set com_soundMegs 128`,
        `+set g_gametype ${profile.mode}`,
        `+exec cfg/${cfg}`,
        ...rotacion,
        `+map ${safeMap}`,
        ...despuesDelMapa
    ].join(' \\\n');

    const shellCmd = [
        `chmod +x /game/ioq3ded.x86_64 || true`,
        `mkdir -p ${homePath}`,
        `/game/ioq3ded.x86_64 \\\n${argLines}`
    ].join('\n');

    const container = await docker.createContainer({
        name: containerName,
        Image: Q3_IMAGE,
        Tty: false,
        OpenStdin: true, // deja el stdin abierto para poder mandarle comandos de consola
        StdinOnce: false,
        AttachStdin: true,
        Cmd: ['bash', '-lc', shellCmd],
        HostConfig: {
            NetworkMode: 'host',
            Binds: [`${Q3_HOST_PATH}:/game:rw`],
            RestartPolicy: { Name: 'unless-stopped' }
        }
    });
    await container.start();
    lastLaunchParams[modeKey] = { modName: safeMod, mapBsp: safeMap };

    // Nos adjuntamos al stdin del container para poder mandarle comandos de
    // consola después (ver socket 'send_command'). Si falla no es grave --
    // simplemente no vamos a poder mandar comandos a este server.
    try {
        const attachStream: any = await container.attach({ stream: true, stdin: true, stdout: false, stderr: false, hijack: true });
        stdinStreams[modeKey] = attachStream;
    } catch (e: any) {
        console.error(`No se pudo adjuntar stdin a ${containerName}:`, e.message);
    }

    return containerName;
}

async function killAllLauncherContainers(): Promise<string[]> {
    const killed: string[] = [];
    for (const modeKey of Object.keys(PROFILES)) {
        const name = `q3launcher-${modeKey}`;
        delete currentMatches[modeKey];
        closeStdinStream(modeKey);
        try {
            const c = docker.getContainer(name);
            await c.remove({ force: true });
            killed.push(name);
        } catch (e: any) {
            if (e.statusCode !== 404) console.error(`Error matando ${name}:`, e.message);
        }
    }
    return killed;
}

io.on('connection', (socket) => {
    socket.on('launch', async (data) => {
        const { mode, mapName } = data;
        const modeKey = PROFILES[mode] ? mode : 'ctf';
        const profile = PROFILES[modeKey];
        const q = (mapName || '').toLowerCase().trim();
        const esTA = data.mod === 'missionpack';
        if (esTA && !TA_MODOS[modeKey]) {
            socket.emit('status', `❌ Team Arena no tiene ese modo. Modos de TA: FFA, 1v1, TDM, CTF, One Flag CTF, Overload, Harvester.`);
            return;
        }
        if (!esTA && profile.soloTA) {
            socket.emit('status', `❌ One Flag / Overload / Harvester son de Team Arena: elegí el mod Team Arena.`);
            return;
        }
        // Team Arena: los mapas de missionpack se lanzan directo (no están en la base de baseq3 ni hay que bajarlos)
        const ta = esTA ? taMapas().find(m => m.bsp === q) : null;
        if (ta) {
            if (TA_MODOS[modeKey] && !ta.type.split(' ').includes(TA_MODOS[modeKey]))
                socket.emit('status', `⚠ ${ta.bsp} no declara el modo ${TA_MODOS[modeKey]} (${ta.type}); lo lanzo igual.`);
            socket.emit('map_found', ta);
            try {
                socket.emit('status', `🚀 Lanzando Team Arena "${modeKey}"...`);
                await launchModeContainer(modeKey, profile, 'missionpack', ta.bsp);
                currentMatches[modeKey] = { ...ta, launchedAt: Date.now() };
                socket.emit('status', `🚀 Servidor Online: ${ta.bsp} (puerto ${profile.port})`);
                socket.emit('server_launched', { connect: `${Q3_HOST_IP}:${profile.port}` });
            } catch (e: any) {
                socket.emit('status', `❌ Error lanzando el server: ${e.message}`);
            }
            return;
        }

        socket.emit('status', `🔍 Buscando "${mapName}"...`);

        // 1. Buscar en la DB por bsp (puede haber varias entradas del mismo bsp
        // en pk3 distintos, tomamos la primera; el archivo que realmente carga el
        // juego lo decide Quake3 por su propia prioridad de paks, no esta elección)
        let mapInfo = findMapByBsp(q);

        // La ubicación real se mira en disco, no en la DB: el panel (solapa FTP) mueve pk3 entre baseq3 y ftp
        // sin avisarle al launcher, así que mapInfo.loc puede estar desactualizado.
        if (mapInfo && existsSync(path.join(BASEQ3_PATH!, mapInfo.pk3))) mapInfo.loc = 'baseq3';
        else if (mapInfo) mapInfo.loc = 'ftp';
        if (mapInfo && mapInfo.loc === 'ftp') {
            socket.emit('status', `📂 Copiando ${mapInfo.pk3} desde FTP local...`);
            const ftpPathEnv = LOCAL_MAPS_FTP?.split(' ')[0];
            if (ftpPathEnv) {
                const srcPath = path.join(ftpPathEnv, mapInfo.pk3);
                const destPath = path.join(BASEQ3_PATH!, mapInfo.pk3);
                if (existsSync(srcPath)) {
                    // No pisar: si ya está en baseq3 (puede ser un hardlink) se usa el existente.
                    if (!existsSync(destPath)) copyFileSync(srcPath, destPath);
                    mapInfo.loc = 'baseq3';
                }
            }
        }

        // 2. Scan Local PK3s if not in Cache
        if (!mapInfo) {
            const pk3Files = readdirSync(BASEQ3_PATH!).filter(f => f.endsWith('.pk3'));
            for (const file of pk3Files) {
                mapInfo = scanPk3ForMap(path.join(BASEQ3_PATH!, file), q);
                if (mapInfo) break;
            }
        }

        // 3. FTP Local
        if (!mapInfo) {
            socket.emit('status', `📂 Buscando en servidor FTP local...`);
            mapInfo = await checkLocalFtp(q);
            if (mapInfo) socket.emit('status', `✅ Encontrado en Local FTP.`);
        }

        // 4. Download from LvLWorld if still not found
        if (!mapInfo) {
            socket.emit('status', `🌐 Buscando en LvLWorld...`);
            mapInfo = await downloadFromLvL(q);
            if (mapInfo) socket.emit('status', `✅ Descargado de LvLWorld.`);
        }

        // 5. Download from Direct URLs
        if (!mapInfo) {
            socket.emit('status', `🌐 Buscando en Espejos Directos...`);
            mapInfo = await downloadFromDirectUrls(q);
            if (mapInfo) socket.emit('status', `✅ Descargado desde Mirror Directo.`);
        }

        if (!mapInfo) {
            const searchLink = `https://www.google.com/search?q=quake+3+map+download+${encodeURIComponent(mapName.trim())}`;
            socket.emit('status', `❌ Mapa no encontrado.`);
            socket.emit('map_search_fallback', { mapName, url: searchLink });
            return;
        }

        // Guardar en DB
        upsertMap(mapInfo);

        // Búsqueda manual de un mapa que no estaba indexado: aprovechamos para
        // chequear si aparecieron pk3 nuevos en general (censo rápido, no bloquea
        // esta búsqueda -- fire and forget).
        quickCensusAndScan().catch(() => { });

        // Enviar info al Panel (Foto y Link)
        socket.emit('map_found', mapInfo);

        // --- LANZAR SERVIDOR (container Docker, bajo demanda, aparte de los 6 fijos) ---
        try {
            socket.emit('status', `🚀 Lanzando container para "${modeKey}"...`);
            await launchModeContainer(modeKey, profile, data.mod, mapInfo.bsp);
            currentMatches[modeKey] = { ...mapInfo, launchedAt: Date.now() };
            socket.emit('status', `🚀 Servidor Online: ${mapInfo.bsp} (puerto ${profile.port})`);
            socket.emit('server_launched', { connect: `${Q3_HOST_IP}:${profile.port}` });
        } catch (e: any) {
            console.error('Error lanzando container:', e);
            socket.emit('status', `❌ Error lanzando el server: ${e.message}`);
        }
    });

    socket.on('kill_all', async () => {
        socket.emit('status', '💀 Aniquilando servidores del launcher...');
        const killed = await killAllLauncherContainers();
        socket.emit('status', killed.length ? `💀 Aniquilados: ${killed.join(', ')}` : '💀 No había servidores del launcher corriendo.');
    });

    // --- CONSOLA EN VIVO POR SERVIDOR (modal) ---
    // Cada server de juego corre como PID 1 de su propio container, así que su
    // consola real (fragged, connected, chat, etc.) ES el stdout/stderr del
    // container -- no hace falta tailear ningún archivo de log. Un socket mira
    // como mucho un server a la vez (al abrir otro modal se corta el anterior).
    let consoleStream: any = null;
    function stopConsoleStream() {
        if (consoleStream) {
            try { consoleStream.destroy(); } catch (e) { }
            consoleStream = null;
        }
    }

    // id puede ser "ctf" (launcher efímero, container q3launcher-ctf) o "p_ctf"
    // (permanente, container quake3_ctf -- ver PERMANENT_SERVERS). El nombre real
    // del container de Docker se resuelve distinto en cada caso.
    function resolveContainerName(id: string): string | null {
        if (id.startsWith('p_')) {
            const modeKey = id.slice(2);
            return PERMANENT_SERVERS[modeKey]?.containerName || null;
        }
        return `q3launcher-${id}`;
    }

    socket.on('watch_console', async (id: string) => {
        stopConsoleStream();
        const containerName = resolveContainerName(id);
        if (!containerName) {
            socket.emit('console_line', { mode: id, text: '[Modo desconocido]' });
            return;
        }
        try {
            const container = docker.getContainer(containerName);
            const stream: any = await container.logs({ follow: true, stdout: true, stderr: true, tail: 150 });
            consoleStream = stream;
            const emitLine = (chunk: Buffer) => {
                socket.emit('console_line', { mode: id, text: chunk.toString('utf8') });
            };
            // demuxStream separa el multiplexado de Docker (stdout/stderr en un
            // mismo stream con headers) en dos streams de texto planos.
            container.modem.demuxStream(stream, { write: emitLine }, { write: emitLine });
            stream.on('error', () => { });
        } catch (e: any) {
            socket.emit('console_line', { mode: id, text: `[No se pudo conectar a la consola: ${e.message}]` });
        }
    });

    socket.on('unwatch_console', () => stopConsoleStream());
    socket.on('disconnect', () => stopConsoleStream());

    // Manda un comando de consola. Para servers que lanzamos nosotros va por
    // stdin (como siempre); para los permanentes ("p_<modo>") no tenemos stdin
    // adjuntado, así que va por rcon UDP nativo de Quake3 -- mismo efecto neto,
    // el jugador/admin no nota la diferencia.
    socket.on('send_command', async ({ mode, command }: { mode: string; command: string }) => {
        if (mode.startsWith('p_')) {
            const modeKey = mode.slice(2);
            const profile = PERMANENT_SERVERS[modeKey];
            if (!profile) {
                socket.emit('console_line', { mode, text: '[Modo desconocido]' });
                return;
            }
            const reply = await sendRcon(profile.port, rconClave(), command);
            socket.emit('console_line', { mode, text: reply ? reply.replace(/^\xff\xff\xff\xffprint\n?/, '') : `[Comando enviado, sin respuesta de texto: ${command}]` });
            return;
        }
        let stream = stdinStreams[mode];
        if (!stream) {
            // El launcher se reinició (deploy / reinicio del host) y el server siguió corriendo: la conexión de
            // stdin se pierde porque vive en memoria. Se vuelve a adjuntar al container; si no se puede, va por rcon.
            try {
                const c = docker.getContainer(`q3launcher-${mode}`);
                if ((await c.inspect()).State.Running) {
                    stream = await c.attach({ stream: true, stdin: true, stdout: false, stderr: false, hijack: true });
                    stdinStreams[mode] = stream;
                }
            } catch (e: any) { /* sin container o sin attach: rcon */ }
        }
        if (!stream) {
            const profile = PROFILES[mode];
            const reply = profile ? await sendRcon(profile.port, rconClave(), command) : null;
            socket.emit('console_line', { mode, text: reply ? reply.replace(/^\xff\xff\xff\xffprint\n?/, '')
                : (profile ? `[Comando enviado por rcon, sin respuesta de texto: ${command}]` : '[No hay conexión de consola activa a este server]') });
            return;
        }
        try {
            stream.write(command + '\n');
        } catch (e: any) {
            socket.emit('console_line', { mode, text: `[Error mandando comando: ${e.message}]` });
        }
    });

    // Reinicia el server con los mismos mapa/mod/modo con los que se lanzó la
    // última vez (así no hay que volver a elegir todo desde cero). Solo aplica
    // a los servers que lanza este launcher -- los permanentes los administra
    // el stack de Portainer, no tiene sentido "relanzarlos" desde acá con estos
    // parámetros efímeros.
    socket.on('restart_server', async (modeKey: string) => {
        if (modeKey.startsWith('p_')) {
            socket.emit('status', `❌ Los servers permanentes no se reinician desde acá (los administra Portainer).`);
            return;
        }
        const profile = PROFILES[modeKey];
        const last = lastLaunchParams[modeKey];
        if (!profile || !last) {
            socket.emit('status', `❌ No hay datos previos para reiniciar "${modeKey}".`);
            return;
        }
        socket.emit('status', `🔁 Reiniciando ${modeKey}...`);
        try {
            await launchModeContainer(modeKey, profile, last.modName, last.mapBsp);
            socket.emit('status', `✅ ${modeKey} reiniciado.`);
            socket.emit('server_restarted', modeKey);
        } catch (e: any) {
            socket.emit('status', `❌ Error reiniciando: ${e.message}`);
        }
    });

    // Apaga (borra) el container de este server puntual. Mismo criterio que
    // restart_server: no aplica a los permanentes.
    socket.on('stop_server', async (modeKey: string) => {
        if (modeKey.startsWith('p_')) {
            socket.emit('status', `❌ Los servers permanentes no se detienen desde acá (los administra Portainer).`);
            return;
        }
        socket.emit('status', `🛑 Deteniendo ${modeKey}...`);
        await stopModeContainer(modeKey);
        socket.emit('status', `🛑 ${modeKey} detenido.`);
        socket.emit('server_stopped', modeKey);
    });

    // Salta a un mapa puntual de la ronda de un server permanente (rcon directo,
    // acción deliberada de un click). Ver /api/permanent-servers/:mode/set-map
    // para el equivalente REST -- este socket existe para no tener que hacer un
    // fetch aparte desde el modal de nextmap.
    socket.on('set_permanent_map', async ({ mode, map }: { mode: string; map: string }) => {
        const profile = PERMANENT_SERVERS[mode];
        if (!profile) {
            socket.emit('status', `❌ Modo desconocido: ${mode}`);
            return;
        }
        const safeMap = sanitize(map, '');
        if (!safeMap) return;
        socket.emit('status', `🗺️ Cambiando ${mode.toUpperCase()} a ${safeMap}...`);
        await sendRcon(profile.port, rconClave(), `map ${safeMap}`);
        socket.emit('status', `✅ ${mode.toUpperCase()} → ${safeMap}`);
    });
});


// 2. Ruta principal (Asegurate que index.html esté en la misma carpeta que server.ts)
app.get('/', (req, res) => {
    res.sendFile(path.join(__dirname, 'index.html'));
});

// Ruta para el favicon
app.get('/favicon.ico', (req, res) => {
    res.sendFile(path.join(__dirname, 'favicon.ico'));
});

// API de mapas para la UI.
// SQLite lee directo del archivo en cada consulta (no hay una "copia en memoria"
// separada que se pueda pisar), así que una búsqueda nunca puede cortarle el
// paso a un escaneo en curso ni viceversa -- son lecturas/escrituras normales de
// la DB, cada una su propia transacción.
app.get('/api/ta-maps', (req, res) => {
    res.json(taMapas());
});

app.get('/api/maps', (req, res) => {
    const rows = stmtAllMaps.all() as any[];
    const out: Record<string, any> = {};
    for (const row of rows) {
        out[`${row.bsp}::${row.pk3}`] = row;
    }
    res.json(out);
    // Censo rápido en segundo plano al cargar la página -- no bloquea esta
    // respuesta, solo dispara un escaneo si hay pk3 nuevos sin indexar.
    quickCensusAndScan().catch(() => { });
});

// Fuerza un escaneo completo de todo baseq3 (lo que antes hacía el scanner
// SIEMPRE al arrancar). Usar esto solo si sospechás que el CONTENIDO de un pk3
// cambió sin cambiar su nombre de archivo -- el censo rápido no detecta eso,
// solo detecta pk3 nuevos/eliminados por nombre.
app.post('/api/rescan', async (req, res) => {
    const result = await fullRescan();
    res.json(result);
});

// Estado de los containers que maneja este launcher
app.get('/api/status', async (req, res) => {
    const result: any = {};
    for (const modeKey of Object.keys(PROFILES)) {
        const name = `q3launcher-${modeKey}`;
        try {
            const c = docker.getContainer(name);
            const info = await c.inspect();
            result[modeKey] = { running: info.State.Running, port: PROFILES[modeKey].port, startedAt: info.State.StartedAt };
        } catch (e) {
            result[modeKey] = { running: false, port: PROFILES[modeKey].port };
        }
    }
    res.json(result);
});

// Lista de servers activos con datos en vivo (mapa, jugadores, hostname) para la UI.
// Busca longname/levelshot del mapa que esté corriendo AHORA (vía mapsCache, la
// misma DB que llena el escaneo de fondo), en vez de depender solo de lo que se
// lanzó al principio -- así funciona también si el server rotó de mapa solo.
function getMapMeta(mapBsp: string | undefined, launched: any) {
    const cached = mapBsp ? findMapByBsp(mapBsp) : null;
    // "launched" es el mapa con el que se LANZÓ el server originalmente -- solo
    // sirve de fallback si el mapa en vivo sigue siendo ESE MISMO (si alguien
    // cambió de mapa por consola, mostrar los datos del mapa viejo sería
    // directamente incorrecto, mejor mostrar el bsp pelado que mentir).
    const stillSameMap = launched && launched.bsp === mapBsp;
    return {
        longname: cached?.longname || (stillSameMap ? launched?.longname : null) || mapBsp || '?',
        levelshot: cached?.levelshot || (stillSameMap ? launched?.levelshot : null) || null
    };
}

// Nota de IDs: los servers permanentes se exponen con id "p_<modo>" (ej. "p_ctf")
// para no chocar con los launcher_<modo> efímeros que pueden tener el mismo
// nombre de modo (ej. "ctf" de uno y "p_ctf" del otro conviven en la misma lista).
async function buildLauncherServerEntry(modeKey: string): Promise<any | null> {
    const profile = PROFILES[modeKey];
    const name = `q3launcher-${modeKey}`;
    let running = false, startedAt: string | undefined;
    try {
        const c = docker.getContainer(name);
        const info = await c.inspect();
        running = info.State.Running;
        startedAt = info.State.StartedAt;
    } catch (e) { /* no existe */ }
    if (!running) return null;

    const live = await queryGameServer(profile.port);
    const launched = currentMatches[modeKey];
    const mapBsp = live?.map || launched?.bsp;
    const meta = getMapMeta(mapBsp, launched);
    return {
        id: modeKey, mode: modeKey, permanent: false, port: profile.port, startedAt,
        hostname: live?.hostname || launched?.longname || modeKey.toUpperCase(),
        map: mapBsp || '?', longname: meta.longname, levelshot: meta.levelshot,
        players: live?.players || []
    };
}

async function buildPermanentServerEntry(modeKey: string): Promise<any | null> {
    const profile = PERMANENT_SERVERS[modeKey];
    const live = await queryGameServer(profile.port);
    if (!live) return null; // el server esta caido/no responde -- no lo listamos como si estuviera online

    const mapBsp = live.map;
    const meta = getMapMeta(mapBsp, null);
    return {
        id: `p_${modeKey}`, mode: modeKey, permanent: true, port: profile.port,
        hostname: live.hostname || profile.label,
        map: mapBsp || '?', longname: meta.longname, levelshot: meta.levelshot,
        players: live.players || []
    };
}

app.get('/api/servers', async (req, res) => {
    const servers: any[] = [];
    for (const modeKey of Object.keys(PROFILES)) {
        const entry = await buildLauncherServerEntry(modeKey);
        if (entry) servers.push(entry);
    }
    for (const modeKey of Object.keys(PERMANENT_SERVERS)) {
        const entry = await buildPermanentServerEntry(modeKey);
        if (entry) servers.push(entry);
    }
    res.json(servers);
});

// Detalle de un server puntual (para el modal al hacer click en la lista).
// :id es "ctf" (launcher efímero) o "p_ctf" (permanente) -- ver nota arriba.
app.get('/api/servers/:id', async (req, res) => {
    const id = req.params.id;
    const isPermanent = id.startsWith('p_');
    const modeKey = isPermanent ? id.slice(2) : id;

    const entry = isPermanent
        ? await buildPermanentServerEntry(modeKey)
        : await buildLauncherServerEntry(modeKey);

    if (!entry) return res.status(404).json({ error: 'Ese server no está activo' });
    res.json(entry);
});

// --- ROTACIÓN MANUAL (vstr chain) DE LOS SERVERS PERMANENTES ---
// Lee cfg-maps/nextmap_<modo>.cfg (generado aparte, ver memoria del proyecto
// "q3-launcher-architecture" -- sección "Feature planeada: nextmap unificado")
// y devuelve el mapa actual + los que siguen en la ronda, con nombre/miniatura
// sacados de la misma DB de mapas que ya usa este launcher.
// Mismo formato que escribe el Map Config Generator (:5050, app.py generar_nextmap): desde el
// "volver" cada vN arranca con "vstr aca ; " antes del map -- aceptar las dos formas.
const NEXTMAP_VSTR_RE = /^set\s+v(\d+)\s+"(?:vstr\s+aca\s*;\s*)?map\s+(\S+)\s*;/i;

function parseNextmapChain(modeKey: string): string[] {
    if (!Q3_PATH) return [];
    const filePath = path.join(Q3_PATH, 'cpma', 'cfg-maps', `nextmap_${modeKey}.cfg`);
    if (!existsSync(filePath)) return [];
    const content = readFileSync(filePath, 'utf8');
    const entries: { idx: number; map: string }[] = [];
    for (const line of content.split('\n')) {
        const m = line.match(NEXTMAP_VSTR_RE);
        if (m) entries.push({ idx: parseInt(m[1], 10), map: m[2] });
    }
    entries.sort((a, b) => a.idx - b.idx);
    return entries.map(e => e.map);
}

function mapWithMeta(bsp: string) {
    const cached = findMapByBsp(bsp);
    return { bsp, longname: cached?.longname || bsp, levelshot: cached?.levelshot || null, type: cached?.type || null };
}

// Endpoint público de solo lectura -- pensado para que lo consuma también
// gaming.thrallguards.com.ar más adelante (CORS abierto a propósito), no
// solo este launcher. No requiere ni expone nada administrable.
app.get('/api/nextmap/:mode', async (req, res) => {
    res.header('Access-Control-Allow-Origin', '*');
    const modeKey = req.params.mode;
    const profile = PERMANENT_SERVERS[modeKey];
    if (!profile) return res.status(404).json({ error: 'Modo desconocido' });

    const chain = parseNextmapChain(modeKey);
    if (chain.length === 0) return res.status(404).json({ error: 'No hay rotación configurada para este modo' });

    const live = await queryGameServer(profile.port);
    const currentBsp = live?.map || null;
    let currentIdx = currentBsp ? chain.findIndex(m => m.toLowerCase() === currentBsp.toLowerCase()) : -1;
    if (currentIdx === -1) currentIdx = 0; // mapa actual no está en la lista (ej. mapa de arranque fijo) -- mostramos la ronda desde el principio igual

    const upcoming: any[] = [];
    for (let i = 1; i <= chain.length - 1 && upcoming.length < 10; i++) {
        upcoming.push(mapWithMeta(chain[(currentIdx + i) % chain.length]));
    }

    res.json({
        mode: modeKey,
        online: !!live,
        current: currentBsp ? mapWithMeta(currentBsp) : null,
        upcoming,
        total: chain.length
    });
});

// Acción de ADMIN: salta a un mapa puntual de la ronda de un server permanente,
// vía rcon directo (no callvote -- esto es una acción deliberada de un click de
// admin, no algo automatizado en ráfaga, así que un "map X" instantáneo es
// seguro -- ver la lección de esta madrugada sobre no mashear cambios de mapa).
app.post('/api/permanent-servers/:mode/set-map', express.json(), async (req, res) => {
    const modeKey = req.params.mode;
    const profile = PERMANENT_SERVERS[modeKey];
    if (!profile) return res.status(404).json({ error: 'Modo desconocido' });
    const map = sanitize(req.body?.map, '');
    if (!map) return res.status(400).json({ error: 'Falta "map" en el body' });

    await sendRcon(profile.port, rconClave(), `map ${map}`);
    res.json({ ok: true, mode: modeKey, map });
});

// --- ESCANEO REACTIVO (no barre todo todo el tiempo) ---
// Antes esto SIEMPRE hacía un barrido completo de los 2000+ pk3 al arrancar,
// tardando ~1 minuto cada vez aunque no hubiera un solo archivo nuevo. Ahora:
// - quickCensusAndScan(): compara nombres de pk3 en disco vs. ya indexados
//   (rápido, solo readdir + una consulta SQL) y escanea SOLO los que faltan.
//   Se dispara al arrancar, al cargar /api/maps, y al buscar un mapa no
//   indexado -- así reacciona rápido a pk3 nuevos sin recorrer todo siempre.
// - fullRescan(): el barrido completo de antes, para cuando hace falta a mano
//   (POST /api/rescan) -- por si el CONTENIDO de un pk3 cambió sin renombrarse,
//   algo que el censo por nombre no puede detectar.
function listPk3Files(): { file: string; fullPath: string; loc: string }[] {
    let foldersToScan: { path: string, loc: string }[] = [];
    if (BASEQ3_PATH && existsSync(BASEQ3_PATH)) foldersToScan.push({ path: BASEQ3_PATH, loc: 'baseq3' });

    const ftpPathEnv = LOCAL_MAPS_FTP?.split(' ')[0];
    if (ftpPathEnv && existsSync(ftpPathEnv)) foldersToScan.push({ path: ftpPathEnv, loc: 'ftp' });

    let pk3Files: { file: string, fullPath: string, loc: string }[] = [];
    for (const folder of foldersToScan) {
        const files = readdirSync(folder.path).filter(f => f.toLowerCase().endsWith('.pk3'));
        for (const f of files) {
            pk3Files.push({ file: f, fullPath: path.join(folder.path, f), loc: folder.loc });
        }
    }
    return pk3Files;
}

// Escanea UN pk3 y agrega a la DB los mapas que le falten. Devuelve cuántos agregó.
function scanOnePk3(pk3Obj: { file: string; fullPath: string; loc: string }): number {
    let added = 0;
    try {
        const zip = new AdmZip(pk3Obj.fullPath);
        const arenaEntries = zip.getEntries().filter(e => e.entryName.toLowerCase().endsWith('.arena'));
        for (const entry of arenaEntries) {
            const content = entry.getData().toString('utf8');
            const blocks = content.split('{');
            for (const block of blocks) {
                const bspMatch = block.match(/map\s+"([^"]+)"/i) || block.match(/map\s+([^\s\n\r]+)/i);
                const longMatch = block.match(/longname\s+"([^"]+)"/i);
                const typeMatch = block.match(/type\s+"([^"]+)"/i) || block.match(/type\s+([^\s\n\r]+)/i);

                if (bspMatch) {
                    const bsp = bspMatch[1] || bspMatch[0].split(/\s+/)[1].replace(/"/g, '');
                    const technicalName = bsp.trim().toLowerCase();

                    if (!mapExists(technicalName, pk3Obj.file)) {
                        const shotEntry = findLevelshotEntry(zip, technicalName);
                        let levelshotFile: string | null = null;
                        if (shotEntry) {
                            try { levelshotFile = extractLevelshot(zip, shotEntry, technicalName); } catch (e) { }
                        }
                        upsertMap({
                            bsp: technicalName,
                            pk3: pk3Obj.file,
                            loc: pk3Obj.loc,
                            longname: longMatch ? longMatch[1] : technicalName,
                            type: typeMatch ? typeMatch[1].toLowerCase() : 'unknown',
                            levelshot: levelshotFile ? `/previews/${levelshotFile}` : null
                        });
                        added++;
                    }
                }
            }
        }
        // Plan B: los .bsp que ningún .arena declaró se indexan igual (nombre
        // largo = nombre técnico, tipo desconocido).
        for (const technicalName of bspNamesInZip(zip)) {
            if (mapExists(technicalName, pk3Obj.file)) continue;
            const shotEntry = findLevelshotEntry(zip, technicalName);
            let levelshotFile: string | null = null;
            if (shotEntry) {
                try { levelshotFile = extractLevelshot(zip, shotEntry, technicalName); } catch (e) { }
            }
            upsertMap({ bsp: technicalName, pk3: pk3Obj.file, loc: pk3Obj.loc, longname: technicalName,
                        type: 'unknown', levelshot: levelshotFile ? `/previews/${levelshotFile}` : null });
            added++;
        }
    } catch (e: any) {
        // Antes era 100% silencioso -- lo logueamos para poder detectar pk3s
        // corruptos (ej: "zpak000_assets.pk3" con zip inválido) sin tener que
        // adivinar por qué faltan mapas.
        console.error(`[Scanner] No se pudo leer ${pk3Obj.file}:`, e?.message || e);
    }
    // Lo marcamos como escaneado tenga o no mapas (o incluso si tiró error) --
    // así el censo no lo vuelve a agarrar en cada arranque. Si el usuario quiere
    // forzar un reintento (ej. arregló un pk3 corrupto) usa POST /api/rescan.
    stmtMarkScanned.run(pk3Obj.file.toLowerCase());
    return added;
}

// Escanea una lista de pk3 en lotes de a 100 (cede el event loop entre lotes,
// no archivo por archivo) para no trabar el server mientras corre.
function scanFiles(files: { file: string; fullPath: string; loc: string }[], label: string): Promise<number> {
    return new Promise((resolve) => {
        if (files.length === 0) { resolve(0); return; }
        console.log(`[Scanner] ${label}: escaneando ${files.length} pk3...`);
        const BATCH_SIZE = 100;
        let added = 0;
        const step = (startIndex: number) => {
            if (startIndex >= files.length) {
                console.log(`[Scanner] ${label}: listo, ${added} mapas nuevos.`);
                resolve(added);
                return;
            }
            const endIndex = Math.min(startIndex + BATCH_SIZE, files.length);
            for (let i = startIndex; i < endIndex; i++) added += scanOnePk3(files[i]);
            setTimeout(() => step(endIndex), 0);
        };
        step(0);
    });
}

let censusInProgress = false;
let lastCensusAt = 0;
const CENSUS_MIN_INTERVAL_MS = 15000; // no chequear más seguido que esto

/** Nombres de archivo de un zip leyendo SOLO el directorio central (no carga el pk3 entero en memoria). */
function zipEntryNames(ruta: string): string[] {
    const fd = openSync(ruta, 'r');
    try {
        const tam = fstatSync(fd).size;
        const cola = Math.min(tam, 65557);
        const buf = Buffer.alloc(cola);
        readSync(fd, buf, 0, cola, tam - cola);
        let eocd = -1;
        for (let i = cola - 22; i >= 0; i--) if (buf.readUInt32LE(i) === 0x06054b50) { eocd = i; break; }
        if (eocd < 0) return [];
        const cdTam = buf.readUInt32LE(eocd + 12), cdPos = buf.readUInt32LE(eocd + 16);
        if (cdTam > 64 * 1024 * 1024 || cdPos + cdTam > tam) return [];
        const cd = Buffer.alloc(cdTam);
        readSync(fd, cd, 0, cdTam, cdPos);
        const nombres: string[] = [];
        for (let p = 0; p + 46 <= cd.length && cd.readUInt32LE(p) === 0x02014b50;) {
            const ln = cd.readUInt16LE(p + 28), le = cd.readUInt16LE(p + 30), lc = cd.readUInt16LE(p + 32);
            nombres.push(cd.toString('latin1', p + 46, p + 46 + ln));
            p += 46 + ln + le + lc;
        }
        return nombres;
    } finally { closeSync(fd); }
}

const nombreBase = (n: string) => path.basename(n).replace(/\.[^.]+$/, '').toLowerCase();

// Completa las miniaturas de los mapas que quedaron sin levelshot. Busca, en orden:
//  1) en su propio pk3 (jpg/png/tga)            2) suelta en baseq3/levelshots/
//  3) en CUALQUIER otro pk3 que traiga levelshots/<bsp>.* (packs de miniaturas, otra versión del mapa)
//  4) si su pk3 tiene un solo mapa y una sola miniatura (aunque se llame distinto), esa.
// Lee solo el índice de cada zip para armar el mapa de miniaturas. Se corre al arrancar y con
// POST /api/levelshots/backfill.
async function backfillLevelshots(): Promise<{ revisados: number; completados: number; porFuente: Record<string, number> }> {
    const filas = db.prepare(`SELECT bsp, pk3 FROM maps WHERE levelshot IS NULL OR levelshot = ''`).all() as { bsp: string; pk3: string }[];
    const porFuente: Record<string, number> = { propio: 0, suelta: 0, otroPk3: 0, unica: 0 };
    if (!filas.length) return { revisados: 0, completados: 0, porFuente };
    const pk3s = listPk3Files();
    const rutas = new Map(pk3s.map(p => [p.file.toLowerCase(), p.fullPath]));
    const upd = db.prepare(`UPDATE maps SET levelshot = ? WHERE bsp = ? AND pk3 = ?`);
    const esShot = (n: string) => /^levelshots\/[^/]+\.(jpe?g|png|tga)$/i.test(n);
    const preferencia = (n: string) => EXT_LEVELSHOT.indexOf(path.extname(n).toLowerCase());

    // índice global: bsp -> [pk3, entrada] (de todos los pk3) + cuántos .bsp y miniaturas tiene cada pk3
    const global = new Map<string, { ruta: string; entrada: string }>();
    const contenido = new Map<string, { bsps: string[]; shots: string[] }>();
    let n = 0;
    for (const p of pk3s) {
        try {
            const nombres = zipEntryNames(p.fullPath);
            const shots = nombres.filter(esShot);
            const bsps = nombres.filter(x => /^maps\/[^/]+\.bsp$/i.test(x));
            contenido.set(p.file.toLowerCase(), { bsps, shots });
            for (const sh of shots) {
                const k = nombreBase(sh), previo = global.get(k);
                if (!previo || preferencia(sh) < preferencia(previo.entrada)) global.set(k, { ruta: p.fullPath, entrada: sh });
            }
        } catch { /* pk3 dañado: se ignora */ }
        if (++n % 100 === 0) await new Promise(r => setImmediate(r));
    }
    // sueltas en baseq3/levelshots
    const sueltas = new Map<string, string>();
    const dirSueltas = BASEQ3_PATH ? path.join(BASEQ3_PATH, 'levelshots') : '';
    if (dirSueltas && existsSync(dirSueltas)) {
        for (const f of readdirSync(dirSueltas)) {
            if (/\.(jpe?g|png|tga)$/i.test(f)) {
                const k = nombreBase(f), previo = sueltas.get(k);
                if (!previo || preferencia(f) < preferencia(previo)) sueltas.set(k, f);
            }
        }
    }

    const guardarDesdeZip = (ruta: string, entrada: string, bsp: string): string | null => {
        const zip = new AdmZip(ruta);
        const e = zip.getEntry(entrada) || zip.getEntries().find(x => x.entryName.toLowerCase() === entrada.toLowerCase());
        return e ? extractLevelshot(zip, e, bsp) : null;
    };
    const guardarSuelta = (archivo: string, bsp: string): string => {
        const origen = path.join(dirSueltas, archivo);
        if (path.extname(archivo).toLowerCase() === '.tga') {
            const fin = `${bsp}.png`;
            writeFileSync(path.join(PREVIEWS_PATH, fin), tgaToPng(readFileSync(origen)));
            return fin;
        }
        const fin = `${bsp}${path.extname(archivo).toLowerCase()}`;
        copyFileSync(origen, path.join(PREVIEWS_PATH, fin));
        return fin;
    };

    let completados = 0;
    n = 0;
    for (const { bsp, pk3 } of filas) {
        let archivo: string | null = null, fuente = '';
        try {
            const propio = contenido.get(pk3);
            const ruta = rutas.get(pk3);
            const enPropio = propio?.shots.filter(x => nombreBase(x) === bsp).sort((a, b) => preferencia(a) - preferencia(b))[0];
            if (ruta && enPropio) { archivo = guardarDesdeZip(ruta, enPropio, bsp); fuente = 'propio'; }
            else if (sueltas.has(bsp)) { archivo = guardarSuelta(sueltas.get(bsp)!, bsp); fuente = 'suelta'; }
            else if (global.has(bsp)) { const g = global.get(bsp)!; archivo = guardarDesdeZip(g.ruta, g.entrada, bsp); fuente = 'otroPk3'; }
            else if (ruta && propio && propio.bsps.length === 1 && propio.shots.length === 1) {
                archivo = guardarDesdeZip(ruta, propio.shots[0], bsp); fuente = 'unica';
            }
            if (archivo) { upd.run(`/previews/${archivo}`, bsp, pk3); completados++; porFuente[fuente]++; }
        } catch (e: any) { console.error(`[Miniaturas] ${pk3}/${bsp}: ${e?.message || e}`); }
        if (++n % 20 === 0) await new Promise(r => setImmediate(r));
    }
    console.log(`[Miniaturas] revisados ${filas.length} mapas sin miniatura, completados ${completados} (${JSON.stringify(porFuente)})`);
    return { revisados: filas.length, completados, porFuente };
}

app.post('/api/levelshots/backfill', async (_req, res) => {
    try { res.json(await backfillLevelshots()); }
    catch (e: any) { res.status(500).json({ error: e?.message || String(e) }); }
});

async function quickCensusAndScan(): Promise<{ scanned: number; added: number }> {
    if (censusInProgress) return { scanned: 0, added: 0 };
    const now = Date.now();
    if (now - lastCensusAt < CENSUS_MIN_INTERVAL_MS) return { scanned: 0, added: 0 };
    lastCensusAt = now;
    censusInProgress = true;
    try {
        const onDisk = listPk3Files();
        const indexed = new Set((stmtDistinctPk3.all() as any[]).map((r: any) => r.pk3));
        const nuevos = onDisk.filter(f => !indexed.has(f.file.toLowerCase()));
        if (nuevos.length === 0) return { scanned: 0, added: 0 };
        const added = await scanFiles(nuevos, `Censo (${nuevos.length} pk3 nuevos)`);
        return { scanned: nuevos.length, added };
    } finally {
        censusInProgress = false;
    }
}

async function fullRescan(): Promise<{ scanned: number; added: number }> {
    const files = listPk3Files();
    const added = await scanFiles(files, `Barrido completo (${files.length} pk3)`);
    return { scanned: files.length, added };
}

// 3. RECIÉN AL FINAL, el listen
const PORT = parseInt(process.env.LAUNCHER_PORT || '80', 10);
httpServer.listen(PORT, () => {
    console.log(`🌐 Panel Meg & Yim: http://localhost:${PORT}`);
    // Al arrancar con la DB recién migrada (vacía) esto termina siendo un
    // barrido completo por única vez; en reinicios normales solo escanea los
    // pk3 nuevos que hayan aparecido desde la última vez.
    quickCensusAndScan()
        .catch(e => console.error('[Scanner] Error en censo inicial:', e))
        .finally(() => backfillLevelshots().catch(e => console.error('[Miniaturas] Error:', e)));
});
