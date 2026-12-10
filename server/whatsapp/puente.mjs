#!/usr/bin/env node
/**
 * puente.mjs — Puente de alertas de WhatsApp (Baileys) de AulaSense · F28-3
 * -----------------------------------------------------------------------
 * Servidor HTTP NATIVO (node:http, cero dependencias extra) que expone el
 * contrato REST de SPEC.md §17.4 y envía las alertas de peligro por WhatsApp
 * con el protocolo no oficial de Baileys 7.1.0 (ESM, Node >= 22).
 *
 * Reglas duras que este fichero respeta (SPEC §17.4/§17.8 y plan F28-3):
 *  · Bind SIEMPRE en loopback (127.0.0.1:8105). Cualquier AULASENSE_WA_HOST
 *    que no sea loopback se RECHAZA al arrancar. Toda conexión cuyo remoto no
 *    sea loopback recibe 403 (defensa en profundidad).
 *  · Autenticación Bearer en TODAS las rutas, comparada con
 *    crypto.timingSafeEqual sobre hashes SHA-256 (longitud constante).
 *    El valor del secreto NUNCA se imprime, ni va a argv, ni al log.
 *  · Cuerpo máximo 256 KB (413 si se supera).
 *  · El log NUNCA contiene el secreto ni el número de destino (solo máscara
 *    de los 4 últimos dígitos). Salida por fd 1/2 con writeSync (síncrona:
 *    garantiza que el log llega aunque luego haya process.exit(78)).
 *  · Sesión persistida con useSqliteAuthState (auth.db, 600 por UMask=0077 de
 *    la unit) en AULASENSE_WA_AUTH_DIR (default ~/aulasense-datos/whatsapp-auth).
 *  · Cierres 401/403/440/411 (sesión revocada / prohibida / reemplazada /
 *    mismatch): se borra el store local y se sale con código 78 (la unit
 *    aulasense-whatsapp.service tiene RestartPreventExitStatus=78: sin bucle).
 *  · Socket ÚNICO con autoConnect:false + sock.connect(): la política de
 *    reconexión de Baileys (defaultReconnectPolicy) solo gobierna en este modo
 *    (CORRECCIÓN al research: con autoConnect=true el socket SE DESTRUYE al
 *    caer y un connect() posterior lanza «The socket was destroyed»).
 *    Los cierres transitorios (408/428/500/503) los repara la propia política
 *    con backoff: NO se crea ningún socket nuevo en esos casos.
 *
 * Notas de implementación frente al contrato (documentadas en README.md):
 *  · AULASENSE_WA_CONFIG_JSON es la RUTA del fichero JSON del «override» del
 *    destino ({"destino":"+34..."}), creado con modo 600.
 *  · GET /qr con la ventana abierta pero con el QR aún sin generar devuelve
 *    409 {error:"qr_pendiente"} (extensión mínima; el contrato solo prevé
 *    sin_ventana / ya_vinculado).
 *  · POST /desvincular responde 200 y deja el proceso VIVO en estado
 *    «desvinculado» (para poder re-vincular con POST /vincular). El código 78
 *    es para los cierres NO solicitados (revocación desde el móvil).
 *  · GET /pruebas acepta ?limite= opcional (1..20; default 20).
 */

import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';
import os from 'node:os';
import crypto from 'node:crypto';
import { createRequire } from 'node:module';
import QRCode from 'qrcode';
import P from 'pino';
import makeWASocket, {
  Browsers,
  DisconnectReason,
  makeCacheableSignalKeyStore,
  fetchLatestBaileysVersion,
  useSqliteAuthState,
} from '@whiskeysockets/baileys';

const require = createRequire(import.meta.url);

// ---------------------------------------------------------------------------
// 1. Configuración desde el entorno (nunca desde argv)
// ---------------------------------------------------------------------------

const PUERTO = 8105; // fijo por contrato (SPEC §17.4)

/** El host de bind SIEMPRE loopback: cualquier otro valor se rechaza. */
const HOST = (process.env.AULASENSE_WA_HOST || '127.0.0.1').trim();
const LOOPBACKS = new Set(['127.0.0.1', 'localhost', '::1', '[::1]']);

/** Secreto compartido con el cliente (dashboard proxy / worker de alertas). */
const SECRETO = process.env.AULASENSE_WA_TOKEN || '';

/** Directorio de la sesión de Baileys (fuera del repo; dir 700, ficheros 600). */
const AUTH_DIR = process.env.AULASENSE_WA_AUTH_DIR ||
  path.join(os.homedir(), 'aulasense-datos', 'whatsapp-auth');
const RUTA_AUTH_DB = path.join(AUTH_DIR, 'auth.db');

/** Fichero JSON del «override» del destino ({"destino":"+34..."}), modo 600. */
const RUTA_CONFIG_JSON = process.env.AULASENSE_WA_CONFIG_JSON ||
  path.join(AUTH_DIR, 'config.json');

const LIMITE_CUERPO = 256 * 1024; // 256 KB (SPEC §17.4)
const VENTANA_VINCULACION_S = 120; // ventana de QR (SPEC §17.5)
const ESPERA_QR_MS = 10_000; // espera del 1er QR al abrir la ventana
const MAX_ERRORES = 5; // errores_recientes de /salud
const MAX_PRUEBAS = 20; // historial de GET /pruebas

// ---------------------------------------------------------------------------
// 2. Log seguro (sin secreto, sin número de destino) y redacción
// ---------------------------------------------------------------------------

const RE_DIGITOS_LARGOS = /\+?\d{7,15}/g;

/**
 * Redacta cualquier texto antes de escribirlo al log: elimina el secreto y
 * enmascara secuencias largas de dígitos dejando solo los 4 últimos.
 */
function redactar(texto) {
  let s = String(texto ?? '');
  if (SECRETO && s.includes(SECRETO)) {
    s = s.split(SECRETO).join('[REDACTADO]');
  }
  s = s.replace(RE_DIGITOS_LARGOS, (m) => '***' + m.replace(/\D/g, '').slice(-4));
  return s;
}

/** Máscara del destino para log y /salud: SOLO los 4 últimos dígitos. */
function mascaraDestino(destino) {
  if (!destino) return null;
  const d = String(destino).replace(/\D/g, '');
  if (d.length < 4) return '****';
  return '***' + d.slice(-4);
}

/**
 * Escribe una línea de log de forma SÍNCRONA (fs.writeSync): si el proceso
 * termina con exit(78) justo después, la línea ya está en el pipe de journald.
 * Los niveles warn/error van por fd 2 (prioridad «err» en el journal).
 */
function log(nivel, mensaje, extra) {
  const cola = extra ? ' ' + JSON.stringify(extra) : '';
  const linea = `${new Date().toISOString()} ${String(nivel).toUpperCase()} ${redactar(mensaje + cola)}\n`;
  const fd = (nivel === 'error' || nivel === 'warn') ? 2 : 1;
  try { fs.writeSync(fd, linea); } catch { /* fd cerrado: nada que hacer */ }
}

/** Registra un error en el anillo de /salud y en el log (redactado). */
function registrarError(detalle) {
  const texto = redactar(String(detalle ?? 'error desconocido'));
  erroresRecientes.push({ ts_ms: Date.now(), detalle: texto });
  while (erroresRecientes.length > MAX_ERRORES) erroresRecientes.shift();
  log('error', texto);
}

// ---------------------------------------------------------------------------
// 3. Validación E.164 (idéntica a SPEC §17.5)
// ---------------------------------------------------------------------------

const RE_E164 = /^[1-9]\d{6,14}$/;

/**
 * Normaliza un número a E.164: acepta '+' opcional, quita espacios, guiones y
 * paréntesis; debe quedar [1-9] y 6-14 dígitos más (7-15 en total).
 * Devuelve {numero:'+34...', digitos:'34...'} o null si es inválido.
 */
function normalizarE164(entrada) {
  if (typeof entrada !== 'string') return null;
  const limpio = entrada.trim().replace(/[\s\-().]/g, '').replace(/^\+/, '');
  if (!RE_E164.test(limpio)) return null;
  return { numero: '+' + limpio, digitos: limpio };
}

// ---------------------------------------------------------------------------
// 4. Estado global
// ---------------------------------------------------------------------------

/** Estados públicos de /salud (SPEC §17.4). */
const ESTADOS = { CONECTADO: 'conectado', CONECTANDO: 'conectando', DESVINCULADO: 'desvinculado', ERROR: 'error' };

let store = null; // { state, saveCreds, close } de useSqliteAuthState
let sock = null; // socket Baileys ACTUAL (nunca hay dos vivos)
let estado = ESTADOS.DESVINCULADO;
let arranqueMs = Date.now();
let ultimoEnvioMs = null;
const erroresRecientes = [];
const pruebas = []; // últimos envíos de prueba {ts_ms, ok, mensaje_id, error}

// QR y ventana de vinculación
let qrDataUrl = null; // data:image/png;base64,...
let qrGeneradoMs = 0;
let qrContador = 0; // QRs emitidos en la ventana actual (TTL 60 s / 20 s)
let ventanaHastaMs = 0;
let temporizadorVentana = null;
let desvinculandoManual = false; // /desvincular en curso: NO salir con 78

const loggerBaileys = P({ level: 'silent' }); // nada de Baileys al log/journal

// ---------------------------------------------------------------------------
// 5. Sesión (useSqliteAuthState) y socket Baileys
// ---------------------------------------------------------------------------

function asegurarDirAuth() {
  fs.mkdirSync(AUTH_DIR, { recursive: true, mode: 0o700 });
  try { fs.chmodSync(AUTH_DIR, 0o700); } catch { /* best-effort */ }
}

async function abrirStore() {
  if (store) return;
  asegurarDirAuth();
  store = await useSqliteAuthState({ dbPath: RUTA_AUTH_DB });
}

function cerrarStore() {
  if (!store) return;
  try { store.close(); } catch { /* ya cerrado */ }
  store = null;
}

/** true si hay sesión vinculada (creds.me presente). */
function esVinculado() {
  const creds = store?.state?.creds;
  return !!(creds?.me?.id) || creds?.registered === true;
}

/** Borra el store local (auth.db + WAL/SHM). Único camino: desvinculación. */
function borrarStoreLocal() {
  cerrarStore();
  for (const sufijo of ['', '-wal', '-shm']) {
    try { fs.rmSync(RUTA_AUTH_DB + sufijo, { force: true }); } catch { /* best-effort */ }
  }
}

/** Destruye el socket actual sin destruir el store (cambio de socket). */
function retirarSocket() {
  const s = sock;
  sock = null;
  if (!s) return;
  try { s.end?.(); } catch { /* ya cerrado */ }
  try { s.destroy?.(); } catch { /* ya destruido */ }
}

/** Versión de Baileys instalada (para /salud). */
function versionBaileys() {
  try {
    const p = require.resolve('@whiskeysockets/baileys/package.json');
    return JSON.parse(fs.readFileSync(p, 'utf8')).version;
  } catch {
    try {
      const propio = JSON.parse(fs.readFileSync(new URL('./package.json', import.meta.url), 'utf8'));
      return String(propio?.dependencies?.['@whiskeysockets/baileys'] ?? 'desconocida');
    } catch {
      return 'desconocida';
    }
  }
}

/**
 * Manejador de connection.update. Solo atiende eventos del socket ACTUAL.
 * Cierra fatales (401/403/440/411) → borra store + exit(78).
 * El resto lo repara la política de reconexión de Baileys (autoConnect:false).
 */
async function manejarUpdate(s, u) {
  if (s !== sock) return; // socket retirado: sus eventos ya no cuentan

  const { connection, lastDisconnect, qr } = u;

  if (qr) {
    // El QR ES una credencial (SPEC §17.8.4): solo sale por la API autenticada.
    try {
      qrDataUrl = await QRCode.toDataURL(qr, { errorCorrectionLevel: 'M', margin: 2, width: 512 });
      qrGeneradoMs = Date.now();
      qrContador += 1;
      log('info', 'QR de vinculación generado (nº ' + qrContador + ' de esta ventana)');
    } catch (e) {
      registrarError('no se pudo renderizar el QR: ' + (e?.message ?? e));
    }
    return;
  }

  if (connection === 'open') {
    estado = ESTADOS.CONECTADO;
    qrDataUrl = null; // ya vinculado: el QR deja de tener sentido
    log('info', 'conexión de WhatsApp abierta (sesión vinculada)');
    return;
  }

  if (connection !== 'close') return;

  const err = lastDisconnect?.error;
  const codigo = err?.output?.statusCode ?? err?.statusCode;
  const iniciadoPor = lastDisconnect?.initiatedBy;

  if (codigo === DisconnectReason.loggedOut || codigo === DisconnectReason.forbidden ||
      codigo === DisconnectReason.connectionReplaced || codigo === DisconnectReason.multideviceMismatch) {
    // Sesión revocada/prohibida/reemplazada/mismatch: no hay vuelta atrás.
    if (desvinculandoManual) return; // lo está provocando POST /desvincular
    estado = ESTADOS.DESVINCULADO;
    log('error', 'sesión terminada por WhatsApp (código ' + codigo + '); se borra el store local y se sale con 78');
    borrarStoreLocal();
    salir(78);
    return;
  }

  if (codigo === DisconnectReason.restartRequired) {
    // 515 (tras vincular): defaultReconnectPolicy reconecta con delay 0.
    estado = ESTADOS.CONECTANDO;
    log('info', 'reinicio de sesión requerido (515); reconectando');
    return;
  }

  // Cierre transitorio (408/428/500/503): la política reintenta con backoff
  // si hay sesión (isLoggedIn). NO se crea ningún socket nuevo.
  const haySesion = esVinculado();
  const reintentara = haySesion && iniciadoPor !== 'local';
  if (reintentara) {
    estado = ESTADOS.CONECTANDO;
    log('warn', 'conexión de WhatsApp cerrada (código ' + (codigo ?? '?') + '); reconexión automática programada');
  } else {
    estado = haySesion ? ESTADOS.ERROR : ESTADOS.DESVINCULADO;
    log('warn', 'conexión de WhatsApp cerrada (código ' + (codigo ?? '?') + ') sin reconexión automática');
    registrarError('conexión de WhatsApp cerrada (código ' + (codigo ?? '?') + ')');
  }
}

/**
 * Crea el socket ÚNICO con autoConnect:false y lo conecta.
 * autoConnect:false es OBLIGATORIO: con el default el socket se destruye al
 * caer («The socket was destroyed» en cualquier reconnect posterior).
 */
async function crearSocket() {
  retirarSocket();
  await abrirStore();

  let version;
  try {
    ({ version } = await fetchLatestBaileysVersion());
  } catch {
    version = undefined; // sin red en el arranque: usa la versión interna
  }

  const s = makeWASocket({
    ...(version ? { version } : {}),
    auth: {
      creds: store.state.creds,
      keys: makeCacheableSignalKeyStore(store.state.keys, loggerBaileys),
    },
    browser: Browsers.ubuntu('AulaSense'),
    logger: loggerBaileys,
    printQRInTerminal: false, // el QR NO va al journal: es una credencial
    autoConnect: false, // CORRECCIÓN F28-3 (ver cabecera): la reconexión solo gobierna así
  });

  sock = s;
  s.ev.on('creds.update', store.saveCreds);
  s.ev.on('connection.update', (u) => { void manejarUpdate(s, u); });

  estado = ESTADOS.CONECTANDO;
  // connect() resuelve al abrir y rechaza si se cierra sin reconexión: el
  // rechazo ya lo refleja connection.update; aquí solo evitamos el unhandled.
  s.connect().catch((e) => {
    if (s === sock) registrarError('connect: ' + (e?.message ?? e));
  });
  return s;
}

function salir(codigo) {
  log('info', 'fin del proceso con código ' + codigo);
  try { process.exit(codigo); } catch { /* unreachable */ }
}

// ---------------------------------------------------------------------------
// 6. Destino: override (fichero) > entorno > vacío  (SPEC §17.4)
// ---------------------------------------------------------------------------

/** Lee el destino vigente con su origen. Nunca lo escribe en el log. */
function resolverDestino() {
  try {
    if (fs.existsSync(RUTA_CONFIG_JSON)) {
      const crudo = fs.readFileSync(RUTA_CONFIG_JSON, 'utf8');
      const datos = JSON.parse(crudo);
      const n = normalizarE164(datos?.destino);
      if (n) return { destino: n.numero, digitos: n.digitos, origen: 'override' };
      log('warn', 'el destino del fichero de configuración no es E.164 válido; se ignora');
    }
  } catch (e) {
    registrarError('fichero de configuración ilegible: ' + (e?.message ?? e));
  }
  const n2 = normalizarE164(process.env.AULASENSE_WA_DESTINO ?? '');
  if (n2) return { destino: n2.numero, digitos: n2.digitos, origen: 'env' };
  if (process.env.AULASENSE_WA_DESTINO) {
    log('warn', 'la variable de entorno del destino no es E.164 válida; se ignora');
  }
  return { destino: null, digitos: null, origen: 'vacio' };
}

/** Persiste el override del destino (fichero 600). */
function guardarOverride(numero) {
  const datos = JSON.stringify({ destino: numero }, null, 2) + '\n';
  fs.writeFileSync(RUTA_CONFIG_JSON, datos, { mode: 0o600 });
  try { fs.chmodSync(RUTA_CONFIG_JSON, 0o600); } catch { /* best-effort */ }
}

/** Borra el override: vuelve a la semilla del entorno. */
function borrarOverride() {
  try { fs.rmSync(RUTA_CONFIG_JSON, { force: true }); } catch { /* best-effort */ }
}

// ---------------------------------------------------------------------------
// 7. Ventana de vinculación
// ---------------------------------------------------------------------------

function ventanaAbierta() {
  return ventanaHastaMs > Date.now();
}

function cerrarVentana() {
  if (temporizadorVentana) { clearTimeout(temporizadorVentana); temporizadorVentana = null; }
  ventanaHastaMs = 0;
  qrDataUrl = null;
  if (!esVinculado()) {
    // Ventana caducada sin escanear: se retira el socket (nada que persistir).
    retirarSocket();
    estado = ESTADOS.DESVINCULADO;
    log('info', 'ventana de vinculación caducada sin escanear el QR');
  }
}

function abrirVentana() {
  if (temporizadorVentana) clearTimeout(temporizadorVentana);
  ventanaHastaMs = Date.now() + VENTANA_VINCULACION_S * 1000;
  temporizadorVentana = setTimeout(() => { cerrarVentana(); }, VENTANA_VINCULACION_S * 1000);
  if (temporizadorVentana.unref) temporizadorVentana.unref();
}

// ---------------------------------------------------------------------------
// 8. Envío
// ---------------------------------------------------------------------------

/** Historial de envíos de prueba (máx. 20; SPEC §17.4 GET /pruebas). */
function registrarPrueba(ts_ms, ok, mensaje_id, error) {
  pruebas.push({ ts_ms, ok, mensaje_id: mensaje_id ?? null, error: error ?? null });
  while (pruebas.length > MAX_PRUEBAS) pruebas.shift();
}

/**
 * Resuelve el jid del destino con onWhatsApp (valida que el número existe) y
 * devuelve el jid que devuelve Baileys. Lanza con codigo 422/502 embebido.
 */
async function resolverJid(digitos) {
  let hits;
  try {
    hits = await sock.onWhatsApp(digitos);
  } catch (e) {
    const fallo = new Error('whatsapp: ' + (e?.message ?? e));
    fallo.codigo = 502;
    fallo.error = 'whatsapp';
    throw fallo;
  }
  const hit = Array.isArray(hits) ? hits[0] : undefined;
  if (!hit?.exists) {
    const fallo = new Error('el destino no existe en WhatsApp');
    fallo.codigo = 422;
    fallo.error = 'destino_invalido';
    throw fallo;
  }
  return hit.jid;
}

/**
 * Envía un mensaje (imagen+caption o solo texto) y devuelve
 * {mensaje_id, enviado_ms}. Lanza con codigo 422/502 embebido.
 */
async function enviarMensaje({ digitos, imagenBuf, mimetype, caption, texto }) {
  const jid = await resolverJid(digitos);
  let enviado;
  try {
    if (imagenBuf && imagenBuf.length > 0) {
      enviado = await sock.sendMessage(jid, {
        image: imagenBuf,
        caption: caption ?? texto ?? '',
        mimetype: mimetype || 'image/jpeg',
      });
    } else {
      enviado = await sock.sendMessage(jid, { text: texto ?? caption ?? '' });
    }
  } catch (e) {
    const fallo = new Error('whatsapp: ' + (e?.message ?? e));
    fallo.codigo = 502;
    fallo.error = 'whatsapp';
    throw fallo;
  }
  ultimoEnvioMs = Date.now();
  return { mensaje_id: enviado?.key?.id ?? null, enviado_ms: ultimoEnvioMs };
}

// ---------------------------------------------------------------------------
// 9. Servidor HTTP (node:http nativo) con auth Bearer timing-safe
// ---------------------------------------------------------------------------

const SECRETO_HASH = SECRETO ? crypto.createHash('sha256').update(SECRETO).digest() : null;

/** Compara la credencial Bearer de forma timing-safe (vía SHA-256). */
function authOk(req) {
  if (!SECRETO_HASH) return false;
  const cabecera = String(req.headers.authorization ?? '');
  const m = /^Bearer[ ]+(.+)$/i.exec(cabecera.trim());
  if (!m) return false;
  const candidata = crypto.createHash('sha256').update(m[1].trim()).digest();
  return crypto.timingSafeEqual(candidata, SECRETO_HASH);
}

/** true si la dirección remota es loopback (defensa en profundidad). */
function esLoopbackDir(ip) {
  if (!ip) return false;
  const limpio = ip.replace(/^::ffff:/i, '');
  return LOOPBACKS.has(limpio) || /^127\.\d{1,3}\.\d{1,3}\.\d{1,3}$/.test(limpio);
}

function json(res, codigo, cuerpo, cabecerasExtra) {
  if (res.headersSent) return; // nunca dos respuestas para la misma petición
  const datos = JSON.stringify(cuerpo);
  res.writeHead(codigo, {
    'Content-Type': 'application/json; charset=utf-8',
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
    ...(cabecerasExtra ?? {}),
  });
  res.end(datos);
}

/** Lee el cuerpo con límite de tamaño; 413 si se supera. */
function leerCuerpo(req, limite = LIMITE_CUERPO) {
  return new Promise((resolve, reject) => {
    const trozos = [];
    let tam = 0;
    let cerrado = false;
    req.on('data', (c) => {
      if (cerrado) return;
      tam += c.length;
      if (tam > limite) {
        // Se deja de acumular y se responde 413 con Connection: close: Node
        // cierra el socket tras enviar la respuesta (sin destruir antes).
        cerrado = true;
        const fallo = new Error('cuerpo demasiado grande');
        fallo.codigo = 413;
        reject(fallo);
        return;
      }
      trozos.push(c);
    });
    req.on('end', () => { if (!cerrado) resolve(Buffer.concat(trozos)); });
    req.on('error', (e) => { if (!cerrado) reject(e); });
  });
}

/** Parsea el cuerpo como JSON; {} si está vacío. 400 si es inválido. */
function parsearJson(buffer) {
  const texto = buffer.toString('utf8').trim();
  if (!texto) return {};
  try {
    const datos = JSON.parse(texto);
    if (datos === null || typeof datos !== 'object' || Array.isArray(datos)) {
      const fallo = new Error('el cuerpo debe ser un objeto JSON');
      fallo.codigo = 400;
      fallo.error = 'json_invalido';
      throw fallo;
    }
    return datos;
  } catch (e) {
    if (e.codigo) throw e;
    const fallo = new Error('JSON inválido');
    fallo.codigo = 400;
    fallo.error = 'json_invalido';
    throw fallo;
  }
}

/** Decodifica imagen_b64 (data URL tolerada) validando formato y magic. */
function decodificarImagen(b64, mimetype) {
  let s = String(b64);
  const coma = s.indexOf(',');
  if (s.startsWith('data:') && coma > 0) s = s.slice(coma + 1);
  s = s.replace(/\s/g, '');
  if (!/^[A-Za-z0-9+/]*={0,2}$/.test(s) || s.length === 0) {
    const fallo = new Error('imagen_b64 no es base64 válido');
    fallo.codigo = 422;
    fallo.error = 'imagen_invalida';
    throw fallo;
  }
  const buf = Buffer.from(s, 'base64');
  if (buf.length === 0) {
    const fallo = new Error('imagen_b64 decodifica a 0 bytes');
    fallo.codigo = 422;
    fallo.error = 'imagen_invalida';
    throw fallo;
  }
  const mt = String(mimetype || 'image/jpeg').toLowerCase();
  const esJpeg = buf[0] === 0xff && buf[1] === 0xd8;
  const esPng = buf[0] === 0x89 && buf[1] === 0x50 && buf[2] === 0x4e && buf[3] === 0x47;
  if ((mt.includes('jpeg') || mt.includes('jpg')) && !esJpeg) {
    const fallo = new Error('la imagen no tiene magic JPEG');
    fallo.codigo = 422;
    fallo.error = 'imagen_invalida';
    throw fallo;
  }
  if (mt.includes('png') && !esPng) {
    const fallo = new Error('la imagen no tiene magic PNG');
    fallo.codigo = 422;
    fallo.error = 'imagen_invalida';
    throw fallo;
  }
  return buf;
}

// --- Handlers de los 10 endpoints (SPEC §17.4) -----------------------------

function hSalud(res) {
  json(res, 200, {
    ok: true,
    node: process.version,
    baileys: versionBaileys(),
    estado,
    qr_disponible: !!qrDataUrl && ventanaAbierta(),
    vinculado: esVinculado(),
    destino_mask: mascaraDestino(resolverDestino().destino),
    uptime_s: Math.round((Date.now() - arranqueMs) / 1000),
    ultimo_envio_ms: ultimoEnvioMs,
    errores_recientes: erroresRecientes.slice(),
  });
}

function hQr(res) {
  if (esVinculado()) return json(res, 409, { error: 'ya_vinculado' });
  if (!ventanaAbierta()) return json(res, 409, { error: 'sin_ventana' });
  if (!qrDataUrl) return json(res, 409, { error: 'qr_pendiente' });
  // TTL: primer QR ~60 s, siguientes ~20 s (SPEC §17.4).
  const ttl = qrContador <= 1 ? 60 : 20;
  const expira_en_s = Math.max(0, Math.round(ttl - (Date.now() - qrGeneradoMs) / 1000));
  json(res, 200, { qr_data_url: qrDataUrl, generado_ms: qrGeneradoMs, expira_en_s });
}

async function hVincular(res) {
  if (esVinculado()) return json(res, 409, { error: 'ya_vinculado' });
  try {
    qrDataUrl = null;
    qrContador = 0;
    await crearSocket(); // socket NUEVO: los refs del QR previo se agotaron
    abrirVentana();
  } catch (e) {
    registrarError('no se pudo abrir la ventana de vinculación: ' + (e?.message ?? e));
    return json(res, 502, { error: 'whatsapp' });
  }
  // Espera breve al primer QR para que GET /qr ya tenga data-URL.
  const t0 = Date.now();
  while (!qrDataUrl && Date.now() - t0 < ESPERA_QR_MS) {
    await new Promise((r) => setTimeout(r, 200));
  }
  if (qrDataUrl) return json(res, 200, { ok: true, ventana_s: VENTANA_VINCULACION_S });
  return json(res, 200, { ok: true, ventana_s: VENTANA_VINCULACION_S, qr_pendiente: true });
}

async function hDesvincular(res) {
  if (!sock && !esVinculado()) return json(res, 409, { error: 'no_vinculado' });
  desvinculandoManual = true;
  try {
    if (sock) await sock.logout(); // revoca la sesión en WhatsApp
  } catch (e) {
    registrarError('logout: ' + (e?.message ?? e));
  }
  if (temporizadorVentana) { clearTimeout(temporizadorVentana); temporizadorVentana = null; }
  ventanaHastaMs = 0;
  qrDataUrl = null;
  retirarSocket();
  borrarStoreLocal(); // el store local se BORRA (SPEC §17.4)
  estado = ESTADOS.DESVINCULADO;
  desvinculandoManual = false;
  log('info', 'sesión desvinculada a petición; store local borrado (el proceso sigue vivo para re-vincular)');
  json(res, 200, { ok: true });
}

function hConfigGet(res) {
  const { destino, origen } = resolverDestino();
  json(res, 200, { destino, origen });
}

async function hConfigPut(req, res) {
  const cuerpo = parsearJson(await leerCuerpo(req));
  const n = normalizarE164(cuerpo.destino);
  if (!n) return json(res, 422, { error: 'e164_invalido' });
  guardarOverride(n.numero);
  log('info', 'destino actualizado por override (' + mascaraDestino(n.numero) + ')');
  json(res, 200, { ok: true, destino: n.numero, origen: 'override' });
}

function hConfigDelete(res) {
  borrarOverride();
  const { destino, origen } = resolverDestino();
  log('info', 'override del destino borrado; origen resultante: ' + origen);
  json(res, 200, { ok: true, destino, origen });
}

async function hEnviar(req, res) {
  const cuerpo = parsearJson(await leerCuerpo(req));
  if (!sock || estado !== ESTADOS.CONECTADO) return json(res, 409, { error: 'no_conectado' });

  const { destino, digitos } = resolverDestino();
  if (!destino) return json(res, 422, { error: 'sin_destino' });

  // Campos obligatorios del contrato (SPEC §17.4).
  for (const campo of ['alerta_id', 'imagen_id', 'device_id']) {
    if (cuerpo[campo] === undefined || cuerpo[campo] === null || cuerpo[campo] === '') {
      return json(res, 422, { error: 'cuerpo_invalido' });
    }
  }
  const caption = typeof cuerpo.caption === 'string' ? cuerpo.caption : null;
  const texto = typeof cuerpo.texto === 'string' ? cuerpo.texto : null;
  if (!caption && !texto) return json(res, 422, { error: 'cuerpo_invalido' });

  let imagenBuf = null;
  if (cuerpo.imagen_b64) {
    try {
      imagenBuf = decodificarImagen(cuerpo.imagen_b64, cuerpo.mimetype);
    } catch (e) {
      return json(res, e.codigo ?? 422, { error: e.error ?? 'imagen_invalida' });
    }
  }

  try {
    const r = await enviarMensaje({
      digitos,
      imagenBuf,
      mimetype: typeof cuerpo.mimetype === 'string' ? cuerpo.mimetype : 'image/jpeg',
      caption,
      texto,
    });
    log('info', 'alerta enviada', {
      alerta_id: cuerpo.alerta_id,
      imagen_id: cuerpo.imagen_id,
      device_id: cuerpo.device_id,
      destino_mask: mascaraDestino(destino),
      mensaje_id: r.mensaje_id,
    });
    json(res, 200, { ok: true, mensaje_id: r.mensaje_id, enviado_ms: r.enviado_ms });
  } catch (e) {
    registrarError('envío fallido: ' + (e?.message ?? e));
    json(res, e.codigo ?? 502, { error: e.error ?? 'whatsapp' });
  }
}

async function hEnviarPrueba(req, res) {
  const cuerpo = parsearJson(await leerCuerpo(req));
  if (!sock || estado !== ESTADOS.CONECTADO) return json(res, 409, { error: 'no_conectado' });

  const { destino, digitos } = resolverDestino();
  if (!destino) return json(res, 422, { error: 'sin_destino' });

  const texto = typeof cuerpo.texto === 'string' && cuerpo.texto.trim()
    ? cuerpo.texto
    : 'AulaSense - alerta de prueba (F28). Si la recibes, el puente funciona.';

  try {
    const r = await enviarMensaje({ digitos, imagenBuf: null, texto });
    registrarPrueba(Date.now(), true, r.mensaje_id, null);
    log('info', 'envío de prueba ok', { destino_mask: mascaraDestino(destino), mensaje_id: r.mensaje_id });
    json(res, 200, { ok: true, mensaje_id: r.mensaje_id, enviado_ms: r.enviado_ms });
  } catch (e) {
    registrarPrueba(Date.now(), false, null, redactar(e?.message ?? String(e)));
    registrarError('envío de prueba fallido: ' + (e?.message ?? e));
    json(res, e.codigo ?? 502, { error: e.error ?? 'whatsapp' });
  }
}

function hPruebas(res, url) {
  const bruto = Number.parseInt(url.searchParams.get('limite') ?? '', 10);
  const limite = Number.isFinite(bruto) ? Math.min(Math.max(bruto, 1), MAX_PRUEBAS) : MAX_PRUEBAS;
  const items = pruebas.slice(-limite).reverse(); // más recientes primero
  json(res, 200, { items });
}

// --- Router ---------------------------------------------------------------

const RUTAS = new Map([
  ['GET /salud', (req, res) => hSalud(res)],
  ['GET /qr', (req, res) => hQr(res)],
  ['POST /vincular', (req, res) => hVincular(res)],
  ['POST /desvincular', (req, res) => hDesvincular(res)],
  ['GET /config', (req, res) => hConfigGet(res)],
  ['PUT /config', (req, res) => hConfigPut(req, res)],
  ['DELETE /config/destino', (req, res) => hConfigDelete(res)],
  ['POST /enviar', (req, res) => hEnviar(req, res)],
  ['POST /enviar-prueba', (req, res) => hEnviarPrueba(req, res)],
  ['GET /pruebas', (req, res) => hPruebas(res, new URL(req.url, 'http://127.0.0.1'))],
]);

const servidor = http.createServer(async (req, res) => {
  // 1) Defensa en profundidad: solo conexiones loopback (SPEC §17.8.1).
  if (!esLoopbackDir(req.socket.remoteAddress)) {
    json(res, 403, { error: 'solo_loopback' });
    return;
  }

  // 2) Autenticación Bearer en TODAS las rutas, timing-safe (SPEC §17.8.2).
  if (!authOk(req)) {
    json(res, 401, { error: 'no_autorizado' });
    return;
  }

  const url = new URL(req.url, 'http://127.0.0.1');
  const clave = req.method + ' ' + url.pathname;
  const handler = RUTAS.get(clave);
  if (!handler) {
    // ¿Existe la ruta con otro método? → 405; si no → 404.
    const existeOtroMetodo = [...RUTAS.keys()].some((k) => k.endsWith(' ' + url.pathname));
    if (existeOtroMetodo) {
      json(res, 405, { error: 'metodo_no_permitido' }, { Allow: 'GET, POST, PUT, DELETE' });
    } else {
      json(res, 404, { error: 'no_encontrada' });
    }
    return;
  }

  try {
    await handler(req, res);
  } catch (e) {
    if (e?.codigo === 413) {
      json(res, 413, { error: 'cuerpo_demasiado_grande' }, { Connection: 'close' });
      return;
    }
    if (e?.codigo === 400 || e?.codigo === 422) {
      json(res, e.codigo, { error: e.error ?? 'cuerpo_invalido' });
      return;
    }
    registrarError('error interno en ' + clave + ': ' + (e?.message ?? e));
    if (!res.headersSent) json(res, 500, { error: 'interno' });
  }
});

// ---------------------------------------------------------------------------
// 10. Arranque, señales y cierre ordenado
// ---------------------------------------------------------------------------

async function main() {
  // Host de bind: SIEMPRE loopback. Cualquier otro valor se rechaza (SPEC §17.4).
  if (!LOOPBACKS.has(HOST)) {
    log('error', 'AULASENSE_WA_HOST no es loopback (' + HOST + '): el puente se niega a arrancar');
    process.exit(2);
  }
  // Sin secreto no hay servicio (fail-closed). El valor nunca se imprime.
  if (!SECRETO) {
    log('error', 'falta la credencial del puente en el entorno (variable AULASENSE_WA_*): el puente se niega a arrancar');
    process.exit(2);
  }

  asegurarDirAuth();
  await abrirStore();
  if (esVinculado()) {
    log('info', 'sesión existente encontrada; conectando sin QR');
    await crearSocket();
  } else {
    estado = ESTADOS.DESVINCULADO;
    log('info', 'sin sesión vinculada; use POST /vincular para abrir la ventana de QR');
  }

  await new Promise((resolve, reject) => {
    servidor.once('error', reject);
    servidor.listen(PUERTO, HOST, () => { servidor.removeListener('error', reject); resolve(); });
  });

  const dir = servidor.address();
  log('info', 'puente F28-3 escuchando en ' + dir.address + ':' + dir.port +
    ' (estado: ' + estado + ', destino: ' + (mascaraDestino(resolverDestino().destino) ?? 'sin destino') + ')');
}

function cierreOrdenado(senal) {
  log('info', 'señal ' + senal + ' recibida; cierre ordenado');
  if (temporizadorVentana) clearTimeout(temporizadorVentana);
  retirarSocket();
  cerrarStore();
  try { servidor.close(); } catch { /* ya cerrado */ }
  salir(0);
}

process.on('SIGTERM', () => cierreOrdenado('SIGTERM'));
process.on('SIGINT', () => cierreOrdenado('SIGINT'));
process.on('unhandledRejection', (e) => { registrarError('promesa no manejada: ' + (e?.message ?? e)); });
process.on('uncaughtException', (e) => { registrarError('excepción no capturada: ' + (e?.message ?? e)); });

main().catch((e) => {
  registrarError('arranque fallido: ' + (e?.message ?? e));
  process.exit(1);
});
