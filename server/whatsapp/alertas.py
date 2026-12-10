"""Worker de alertas WhatsApp ante peligro (SPEC §17.2, §17.3, §17.7 — F28-5).

Que hace
--------
Consume las decisiones de aula **YA confirmadas** por el worker Clef
(``imagenes.decision_*``, incluida la probabilidad ``decision_peligro`` de F28-4)
y pide al puente Node/Baileys (``server/whatsapp/puente.mjs``) el envio de una
alerta al movil del docente. **No decide nada por si mismo**: si la decision no
es valida (fail-closed, §17.2) no se alerta.

Fail-closed (§17.2) — las 8 condiciones, todas en el predicado SQL
------------------------------------------------------------------
1. ``decision_estado <> 'hecho'`` (error/pendiente/procesando/omitido)
2. ``decision_peligro IS NULL`` (la API no devolvio la pregunta o fallo)
3. ``decision_peligro < umbral`` (``AULASENSE_WA_UMBRAL_PELIGRO``, default 0.60)
4. ``decision_etiqueta = 'IMAGEN_DEGRADADA'``
5. ``decision_modelo = 'local'`` (decision local, no es juicio del modelo)
6. ``decision_ts_ms < activado_ts_ms`` (suelo duro: cero alertas retroactivas)
7. ``decision_ts_ms < ahora - lookback`` (``AULASENSE_WA_LOOKBACK_MIN``)
8. ``AULASENSE_WA_ACTIVADO <> 'y'`` -> el worker **no lee, no inserta, no envia
   NADA** (ni siquiera abre la BD)

**Excepcion deliberada a favor de la seguridad:** si la decision es valida pero la
foto no esta (``imagen_purgada=1`` o fichero ausente), SI se alerta en **texto
solo** con ``motivo='sin_foto'``: perder una alerta de peligro por una foto
purgada seria peor que enviarla sin foto.

Persistencia (§17.3) — writer UNICO (D-F28-6)
---------------------------------------------
Solo este worker escribe en ``alertas_whatsapp`` y ``alertas_whatsapp_estado``,
con ``BEGIN IMMEDIATE`` + ``busy_timeout`` (patron ``esquema._transaccion_migracion``).
``UNIQUE(imagen_id)`` = dedupe **permanente**: una imagen se evalua UNA vez, aunque
el worker se reinicie o haya dos instancias (R-F28-10/11). Nunca se toca
``eventos``/``telemetria`` ni se escriben columnas de ``imagenes`` (solo lectura).

Controles (§17.7)
-----------------
cooldown por dispositivo (``AULASENSE_WA_COOLDOWN_S``=300, fuente
``MAX(enviado_ms)`` con ``estado='enviada'``) · tope por hora
(``AULASENSE_WA_MAX_HORA``=6) · intentos por alerta
(``AULASENSE_WA_MAX_INTENTOS``=3) · espera entre reintentos lineal
(``AULASENSE_WA_REINTENTO_S``=30 x intentos) · lookback
(``AULASENSE_WA_LOOKBACK_MIN``=60) · parada por fichero centinela
(``AULASENSE_WA_STOP_FILE``, default ``.tmp/wa_stop.flag``) + SIGINT/SIGTERM.

Cero superficies de secreto
---------------------------
El worker **no lee** ``AULASENSE_WA_DESTINO``: el destino lo resuelve el puente
(override > ``.env``). Si necesita mostrar algo pide ``GET /salud`` y guarda solo
``destino_mask`` (4 ultimos digitos, D-F28-5), re-enmascarado por
``puente_cliente.enmascarar`` aunque el puente devolviese el numero completo.

Codigos de salida del CLI (``tools/wa_alertas.py``): 0 OK/idle/tope · 2
uso/config · 3 DB inexistente o sin migrar F28.
"""

from __future__ import annotations

import base64
import signal
import sqlite3
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

# El paquete se usa como modulo de primer nivel (patron server/tests conftest).
_SERVER = Path(__file__).resolve().parents[1]
if str(_SERVER) not in sys.path:
    sys.path.insert(0, str(_SERVER))

from vision import cliente  # noqa: E402  (seams reutilizados: NO se modifica)
from whatsapp import puente_cliente  # noqa: E402  (cliente HTTP del puente)

ROOT = Path(__file__).resolve().parents[2]  # aulasense/
BANDERA_STOP_DEFECTO = ROOT / ".tmp" / "wa_stop.flag"

# --- Defaults de §17.2 / §17.7 (todos configurables por .env) ------------------
UMBRAL_DEFECTO = 0.60
COOLDOWN_S_DEFECTO = 300
MAX_HORA_DEFECTO = 6
MAX_INTENTOS_DEFECTO = 3
REINTENTO_S_DEFECTO = 30
LOOKBACK_MIN_DEFECTO = 60
LIMITE_DEFECTO = 20
INTERVALO_LOOP_S = 30.0

VAR_ACTIVADO = "AULASENSE_WA_ACTIVADO"
VAR_UMBRAL = "AULASENSE_WA_UMBRAL_PELIGRO"
VAR_COOLDOWN = "AULASENSE_WA_COOLDOWN_S"
VAR_MAX_HORA = "AULASENSE_WA_MAX_HORA"
VAR_MAX_INTENTOS = "AULASENSE_WA_MAX_INTENTOS"
VAR_REINTENTO = "AULASENSE_WA_REINTENTO_S"
VAR_LOOKBACK = "AULASENSE_WA_LOOKBACK_MIN"
VAR_STOP_FILE = "AULASENSE_WA_STOP_FILE"

VENTANA_HORA_MS = 60 * 60 * 1000
MS_POR_MINUTO = 60_000
LARGO_MAX_MENSAJE = 500          # §17.6: caption <= 500 caracteres
MAX_FOTO_BYTES = 64 * 1024       # §17.4: JPEG QVGA <= 64 KB

# Estados de la tabla (CHECK del DDL §17.3).
ESTADO_PENDIENTE = "pendiente"
ESTADO_ENVIADA = "enviada"
ESTADO_ERROR = "error"
ESTADO_OMITIDA = "omitida"
ESTADO_COOLDOWN = "cooldown"

# Motivos propios del worker (ademas de los del puente).
MOTIVO_SIN_FOTO = "sin_foto"
MOTIVO_COOLDOWN = "cooldown_dev"
MOTIVO_INTENTOS = "intentos_agotados"

COLUMNAS_ALERTAS: tuple[str, ...] = (
    "id",
    "ts_ms",
    "device_id",
    "imagen_id",
    "imagen_ts_ms",
    "estado",
    "intentos",
    "enviado_ms",
    "peligro",
    "umbral",
    "etiqueta",
    "mensaje_id",
    "motivo",
    "destino_mask",
    "detalle",
)
COLUMNAS_ESTADO: tuple[str, ...] = (
    "id",
    "ts_ms",
    "activado_ts_ms",
    "ultima_pasada_ms",
    "alertas_enviadas",
    "detalle",
)
MENSAJE_SIN_MIGRAR_F28 = "DB sin migrar F28 (corre la ingesta: DDL canonico en esquema.py)"

# Errores de configuracion/esquema: se reutilizan las clases de cliente.py para
# que el CLI mantenga los mismos codigos de salida (2 config / 3 esquema).
ErrorConfiguracion = cliente.ErrorConfiguracion
ErrorEsquema = cliente.ErrorEsquema

# Predicado SQL EXACTO de SPEC §17.2 (copiado literalmente). NO relajar ninguna
# condicion: cada una es fail-closed y tiene su test en test_alertas_f28.py.
SQL_CANDIDATAS = """
SELECT i.id, i.device_id, i.ts_ms, i.ruta, i.hash_sha256, i.imagen_purgada,
       i.decision_etiqueta, i.decision_peligro, i.decision_actividad,
       i.decision_ts_ms, i.decision_modelo, i.decision_confianza
FROM imagenes i
WHERE i.decision_estado = 'hecho'
  AND i.decision_peligro IS NOT NULL
  AND i.decision_peligro >= :umbral
  AND i.decision_etiqueta IS NOT NULL
  AND i.decision_etiqueta <> 'IMAGEN_DEGRADADA'
  AND COALESCE(i.decision_modelo, '') <> 'local'
  AND i.decision_ts_ms >= :suelo_ms          -- alertas_whatsapp_estado.activado_ts_ms
  AND i.decision_ts_ms >= :lookback_ms       -- ahora_ms - AULASENSE_WA_LOOKBACK_MIN*60000
  AND NOT EXISTS (SELECT 1 FROM alertas_whatsapp a WHERE a.imagen_id = i.id)
ORDER BY i.decision_ts_ms ASC, i.id ASC
LIMIT :limite;
"""


# ------------------------------------------------------------------------------
# Configuracion
# ------------------------------------------------------------------------------
@dataclass(frozen=True)
class ConfigAlertas:
    """Configuracion resuelta (flags > entorno > ``.env`` > defaults)."""

    db_path: Path
    datos_dir: Path
    env_path: Path
    claves_path: Path
    umbral: float = UMBRAL_DEFECTO
    cooldown_s: int = COOLDOWN_S_DEFECTO
    max_hora: int = MAX_HORA_DEFECTO
    max_intentos: int = MAX_INTENTOS_DEFECTO
    reintento_s: int = REINTENTO_S_DEFECTO
    lookback_min: int = LOOKBACK_MIN_DEFECTO
    limite: int = LIMITE_DEFECTO
    bandera_stop: Path = BANDERA_STOP_DEFECTO


@dataclass
class ResumenPasadaAlertas:
    """Contadores de una pasada (auditoria honesta, sin secretos)."""

    candidatas: int = 0
    enviadas: int = 0
    errores: int = 0
    omitidas: int = 0
    cooldowns: int = 0
    esperando: int = 0
    sin_foto: int = 0
    tope: str | None = None
    parada: str | None = None
    idle: bool = False
    activado: bool = True
    destino_mask: str | None = None

    def a_dict(self) -> dict[str, Any]:
        """Resumen serializable (CLI/evidencia); nunca contiene secretos."""
        return {
            "activado": self.activado,
            "idle": self.idle,
            "candidatas": self.candidatas,
            "enviadas": self.enviadas,
            "errores": self.errores,
            "omitidas": self.omitidas,
            "cooldowns": self.cooldowns,
            "esperando": self.esperando,
            "sin_foto": self.sin_foto,
            "tope": self.tope,
            "parada": self.parada,
            "destino_mask": self.destino_mask,
        }


# ------------------------------------------------------------------------------
# Utilidades (mismos seams que clef.py)
# ------------------------------------------------------------------------------
def log(nivel: str, mensaje: str) -> None:
    """Log con marca de tiempo a stderr (capturable por los tests)."""
    print(
        f"[whatsapp {datetime.now():%Y-%m-%d %H:%M:%S}] {nivel}: {mensaje}",
        file=sys.stderr,
        flush=True,
    )


def ahora_ms() -> int:
    """Epoca del PC en milisegundos (misma base que ``imagenes.ts_ms``)."""
    return int(time.time() * 1000)


def _dormir(segundos: float) -> None:
    """Espera (seam de los tests: monkeypatch de ``alertas._dormir``)."""
    time.sleep(max(0.0, float(segundos)))


def _entero(nombre: str, defecto: int, minimo: int = 0) -> int:
    """Entero de configuracion con WARN si es invalido (nunca crashea)."""
    crudo = (cliente.valor_env(nombre, "") or "").strip()
    if not crudo:
        return defecto
    try:
        return max(minimo, int(crudo))
    except ValueError:
        log("WARN", f"{nombre}={crudo!r} no es entero; se usa {defecto}")
        return defecto


def _flotante(nombre: str, defecto: float, minimo: float, maximo: float) -> float:
    """Flotante de configuracion acotado (umbral 0..1)."""
    crudo = (cliente.valor_env(nombre, "") or "").strip()
    if not crudo:
        return defecto
    try:
        return max(minimo, min(maximo, float(crudo)))
    except ValueError:
        log("WARN", f"{nombre}={crudo!r} no es flotante; se usa {defecto}")
        return defecto


def activado() -> bool:
    """Opt-in ESTRICTO (§17.2 condicion 8): solo ``'y'`` activa.

    Cualquier otro valor (``n`` por defecto, vacio, basura) deja la funcion
    apagada: el worker no lee, no inserta y no envia NADA.
    """
    return (cliente.valor_env(VAR_ACTIVADO, "n") or "").strip().lower() == "y"


def construir_config(
    *,
    db: str | Path | None = None,
    datos: str | Path | None = None,
    env: str | Path | None = None,
    claves: str | Path | None = None,
    limite: int | None = None,
) -> ConfigAlertas:
    """Resuelve la configuracion: flags > entorno > ``.env`` > defaults.

    Reusa las convenciones del proyecto (``AULASENSE_DB`` / ``AULASENSE_DATOS_DIR``)
    y el loader ``cliente.valor_env`` (seam F26-b: ``.env`` UNICO raiz).
    """
    cfg_base = cliente.construir_config(
        db=db, datos=datos, env=env, claves=claves, limite=limite
    )
    bandera = Path(
        (cliente.valor_env(VAR_STOP_FILE, "") or "").strip()
        or str(BANDERA_STOP_DEFECTO)
    ).expanduser()

    return ConfigAlertas(
        db_path=cfg_base.db_path,
        datos_dir=cfg_base.datos_dir,
        env_path=cfg_base.env_path,
        claves_path=cfg_base.claves_path,
        umbral=_flotante(VAR_UMBRAL, UMBRAL_DEFECTO, 0.0, 1.0),
        cooldown_s=_entero(VAR_COOLDOWN, COOLDOWN_S_DEFECTO),
        max_hora=_entero(VAR_MAX_HORA, MAX_HORA_DEFECTO),
        max_intentos=max(1, _entero(VAR_MAX_INTENTOS, MAX_INTENTOS_DEFECTO, 1)),
        reintento_s=_entero(VAR_REINTENTO, REINTENTO_S_DEFECTO),
        lookback_min=_entero(VAR_LOOKBACK, LOOKBACK_MIN_DEFECTO, 1),
        limite=max(1, int(limite if limite is not None else LIMITE_DEFECTO)),
        bandera_stop=bandera,
    )


# ------------------------------------------------------------------------------
# Parada: bandera .tmp/wa_stop.flag + señales (patron clef.py:931-949)
# ------------------------------------------------------------------------------
_PARAR = False


def reiniciar_parada() -> None:
    """Limpia la bandera en memoria (tests / arranque del CLI)."""
    global _PARAR
    _PARAR = False


def _manejar_senal(_signum: int, _frame: Any) -> None:
    global _PARAR
    _PARAR = True


def instalar_manejadores() -> None:
    """Instala SIGINT/SIGTERM (falla silenciosamente fuera del hilo principal)."""
    for nombre in ("SIGINT", "SIGTERM"):
        senal = getattr(signal, nombre, None)
        if senal is None:
            continue
        try:
            signal.signal(senal, _manejar_senal)
        except (ValueError, OSError):  # pragma: no cover - hilo no principal
            pass


def escribir_bandera(cfg: ConfigAlertas) -> Path:
    """Escribe la bandera de parada (``--stop``)."""
    cfg.bandera_stop.parent.mkdir(parents=True, exist_ok=True)
    cfg.bandera_stop.write_text("stop\n", encoding="utf-8")
    return cfg.bandera_stop


def consumir_bandera(cfg: ConfigAlertas) -> None:
    """Borra la bandera ya consumida (idempotente)."""
    try:
        if cfg.bandera_stop.exists():
            cfg.bandera_stop.unlink()
    except OSError:  # pragma: no cover - permisos
        log("WARN", f"no se pudo borrar la bandera {cfg.bandera_stop}")


def debe_parar(cfg: ConfigAlertas) -> bool:
    """True si se pidio parada por señal o por bandera."""
    return _PARAR or cfg.bandera_stop.exists()


# ------------------------------------------------------------------------------
# SQLite: apertura, transaccion explicita y verificacion de esquema
# ------------------------------------------------------------------------------
@contextmanager
def _transaccion(con: sqlite3.Connection) -> Iterator[None]:
    """``BEGIN IMMEDIATE`` … ``COMMIT`` (o ``SAVEPOINT`` si ya hay transaccion).

    Mismo patron que ``esquema._transaccion_migracion``: el lock de escritura se
    toma al entrar, de modo que dos instancias del worker no pueden insertar la
    misma alerta ni reclamar la misma fila.
    """
    propia = not con.in_transaction
    if propia:
        con.execute("BEGIN IMMEDIATE")
    else:
        con.execute("SAVEPOINT alertas_wa")
    try:
        yield
    except BaseException:
        try:
            if propia:
                con.rollback()
            else:
                con.execute("ROLLBACK TO alertas_wa")
                con.execute("RELEASE alertas_wa")
        except sqlite3.Error:  # pragma: no cover - conexion ya rota
            pass
        raise
    else:
        if propia:
            con.commit()
        else:
            con.execute("RELEASE alertas_wa")


def verificar_esquema(con: sqlite3.Connection) -> None:
    """Exige ``imagenes.decision_peligro`` + las dos tablas F28 (§17.3)."""
    columnas = cliente.columnas_tabla(con, "imagenes")
    if columnas is None:
        raise ErrorEsquema(f"tabla 'imagenes' inexistente -> {MENSAJE_SIN_MIGRAR_F28}")
    if "decision_peligro" not in columnas:
        raise ErrorEsquema(
            "falta la columna 'imagenes.decision_peligro' -> " + MENSAJE_SIN_MIGRAR_F28
        )
    for tabla, esperadas in (
        ("alertas_whatsapp", COLUMNAS_ALERTAS),
        ("alertas_whatsapp_estado", COLUMNAS_ESTADO),
    ):
        reales = cliente.columnas_tabla(con, tabla)
        if reales is None:
            raise ErrorEsquema(f"tabla '{tabla}' inexistente -> {MENSAJE_SIN_MIGRAR_F28}")
        faltan = [c for c in esperadas if c not in reales]
        if faltan:
            raise ErrorEsquema(
                f"faltan columnas en '{tabla}' ({', '.join(faltan)}) -> "
                + MENSAJE_SIN_MIGRAR_F28
            )


def abrir_db(cfg: ConfigAlertas) -> sqlite3.Connection:
    """Abre la DB (WAL + ``busy_timeout``) y valida el esquema F28 (sin DDL propio)."""
    if not cfg.db_path.exists():
        raise ErrorEsquema(f"DB inexistente: {cfg.db_path} -> {MENSAJE_SIN_MIGRAR_F28}")
    con = sqlite3.connect(str(cfg.db_path), timeout=10.0)
    con.execute("PRAGMA busy_timeout=10000")
    try:
        con.execute("PRAGMA journal_mode=WAL")
    except sqlite3.Error:  # pragma: no cover - DB en solo-lectura
        log("WARN", "no se pudo activar WAL; se continua")
    con.row_factory = sqlite3.Row
    try:
        verificar_esquema(con)
    except ErrorEsquema:
        con.close()
        raise
    return con


# ------------------------------------------------------------------------------
# Suelo duro: activado_ts_ms (cero alertas retroactivas, D-F28-9)
# ------------------------------------------------------------------------------
def asegurar_suelo(con: sqlite3.Connection, ahora: int | None = None) -> int:
    """Sella ``activado_ts_ms`` la PRIMERA vez y no lo mueve NUNCA mas.

    Devuelve el suelo vigente (ms). Es la condicion 6 del predicado: ninguna
    decision anterior al opt-in se alerta (las filas historicas ya decididas
    quedan fuera para siempre).
    """
    sello = int(ahora if ahora is not None else ahora_ms())
    with _transaccion(con):
        fila = con.execute(
            "SELECT activado_ts_ms FROM alertas_whatsapp_estado WHERE id = 1"
        ).fetchone()
        if fila is None:
            con.execute(
                "INSERT INTO alertas_whatsapp_estado "
                "(id, ts_ms, activado_ts_ms, ultima_pasada_ms, alertas_enviadas, detalle) "
                "VALUES (1, ?, ?, NULL, 0, ?)",
                (sello, sello, "suelo sellado al activar (opt-in)"),
            )
            return sello
        actual = fila[0]
        if actual is None:
            con.execute(
                "UPDATE alertas_whatsapp_estado SET activado_ts_ms = ?, ts_ms = ? "
                "WHERE id = 1",
                (sello, sello),
            )
            return sello
        return int(actual)


# ------------------------------------------------------------------------------
# Seleccion y registro de candidatas (predicado literal de §17.2)
# ------------------------------------------------------------------------------
def seleccionar_candidatas(
    con: sqlite3.Connection,
    cfg: ConfigAlertas,
    *,
    ahora: int | None = None,
    suelo_ms: int | None = None,
) -> list[dict[str, Any]]:
    """Filas de ``imagenes`` que cumplen TODO el predicado de SPEC §17.2."""
    instante = int(ahora if ahora is not None else ahora_ms())
    suelo = int(suelo_ms if suelo_ms is not None else asegurar_suelo(con, instante))
    lookback_ms = instante - cfg.lookback_min * MS_POR_MINUTO
    filas = con.execute(
        SQL_CANDIDATAS,
        {
            "umbral": float(cfg.umbral),
            "suelo_ms": suelo,
            "lookback_ms": lookback_ms,
            "limite": int(cfg.limite),
        },
    ).fetchall()
    return [dict(fila) for fila in filas]


def registrar_candidatas(
    con: sqlite3.Connection,
    cfg: ConfigAlertas,
    *,
    ahora: int | None = None,
    suelo_ms: int | None = None,
) -> int:
    """``INSERT OR IGNORE`` de las candidatas (``UNIQUE(imagen_id)`` = dedupe).

    Devuelve cuantas alertas NUEVAS se crearon. Idempotente: si la fila ya
    existe para esa imagen (pasada anterior, reinicio o segunda instancia), no
    se crea nada (§17.3, R-F28-10/11).
    """
    instante = int(ahora if ahora is not None else ahora_ms())
    candidatas = seleccionar_candidatas(con, cfg, ahora=instante, suelo_ms=suelo_ms)
    nuevas = 0
    with _transaccion(con):
        for fila in candidatas:
            cursor = con.execute(
                "INSERT OR IGNORE INTO alertas_whatsapp "
                "(ts_ms, device_id, imagen_id, imagen_ts_ms, estado, intentos, "
                " peligro, umbral, etiqueta, detalle) "
                "VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?)",
                (
                    instante,
                    str(fila["device_id"]),
                    int(fila["id"]),
                    int(fila["decision_ts_ms"]),
                    ESTADO_PENDIENTE,
                    float(fila["decision_peligro"]),
                    float(cfg.umbral),
                    str(fila["decision_etiqueta"]),
                    "candidata",
                ),
            )
            nuevas += max(0, int(cursor.rowcount or 0))
    return nuevas


# ------------------------------------------------------------------------------
# Cooldown, tope por hora y reintentos
# ------------------------------------------------------------------------------
def ultimo_envio_ms(con: sqlite3.Connection, device_id: str) -> int | None:
    """``MAX(enviado_ms)`` del dispositivo (fuente del cooldown, D-F28-8)."""
    fila = con.execute(
        "SELECT MAX(enviado_ms) FROM alertas_whatsapp "
        "WHERE device_id = ? AND estado = ?",
        (str(device_id), ESTADO_ENVIADA),
    ).fetchone()
    valor = fila[0] if fila else None
    return int(valor) if valor is not None else None


def cooldown_restante_ms(
    con: sqlite3.Connection, cfg: ConfigAlertas, device_id: str, ahora: int
) -> int:
    """Milisegundos que faltan para poder alertar de nuevo (0 = libre)."""
    ultimo = ultimo_envio_ms(con, device_id)
    if ultimo is None:
        return 0
    transcurrido = int(ahora) - ultimo
    return max(0, int(cfg.cooldown_s) * 1000 - transcurrido)


def enviadas_ultima_hora(con: sqlite3.Connection, ahora: int) -> int:
    """``COUNT(*)`` de enviadas con ``ts_ms >= ahora-1h`` (§17.7 literal)."""
    fila = con.execute(
        "SELECT COUNT(*) FROM alertas_whatsapp WHERE ts_ms >= ? AND estado = ?",
        (int(ahora) - VENTANA_HORA_MS, ESTADO_ENVIADA),
    ).fetchone()
    return int(fila[0] or 0)


def tope_hora_alcanzado(
    con: sqlite3.Connection, cfg: ConfigAlertas, ahora: int
) -> bool:
    """True si ya se enviaron ``AULASENSE_WA_MAX_HORA`` alertas en la ultima hora."""
    return enviadas_ultima_hora(con, ahora) >= int(cfg.max_hora)


# Marca en memoria del ultimo intento por alerta: base del backoff lineal
# (``AULASENSE_WA_REINTENTO_S`` x intentos). Se pierde al reiniciar el proceso,
# lo que como mucho permite UN reintento "extra" (acotado por max_intentos).
_ULTIMO_INTENTO: dict[int, int] = {}


def reiniciar_reintentos() -> None:
    """Limpia la marca de reintentos en memoria (tests / arranque del CLI)."""
    _ULTIMO_INTENTO.clear()


def espera_reintento_restante_ms(
    cfg: ConfigAlertas, alerta_id: int, ahora: int, intentos: int = 1
) -> int:
    """Backoff LINEAL restante antes de reintentar esa alerta (0 = se puede).

    Lineal x intentos (§17.7): 30 s, 60 s, 90 s... con
    ``AULASENSE_WA_REINTENTO_S=30``. La espera NO bloquea la pasada: la alerta se
    deja para la siguiente pasada, de modo que una alerta de otro dispositivo no
    espera detras de un reintento.
    """
    ultimo = _ULTIMO_INTENTO.get(int(alerta_id))
    if ultimo is None or cfg.reintento_s <= 0:
        return 0
    requerida = int(cfg.reintento_s) * max(1, int(intentos)) * 1000
    return max(0, requerida - (int(ahora) - int(ultimo)))


# ------------------------------------------------------------------------------
# Mensaje (§17.6) y foto
# ------------------------------------------------------------------------------
def _hora_local(ts_ms: int) -> str:
    """``HH:MM`` local del instante de la imagen."""
    try:
        return datetime.fromtimestamp(int(ts_ms) / 1000.0).strftime("%H:%M")
    except (OverflowError, OSError, ValueError):  # pragma: no cover - ts corrupto
        return "--:--"


def construir_mensaje(
    *,
    device_id: str,
    imagen_id: int,
    imagen_ts_ms: int,
    peligro: float,
    umbral: float,
    etiqueta: str | None,
    actividad: str | None,
    hay_foto: bool,
) -> str:
    """Texto del caption (§17.6): <=500 caracteres, framing "posible peligro".

    Sin datos personales identificables: solo ``device_id`` (id del nodo),
    probabilidad, etiqueta de escena y actividad. Nunca el numero de destino.
    """
    linea_foto = (
        f"Foto: evidencia adjunta (imagen {int(imagen_id)})"
        if hay_foto
        else f"Foto: NO disponible ({MOTIVO_SIN_FOTO})"
    )
    texto = "\n".join(
        (
            "⚠️ AulaSense — posible peligro en el aula",
            f"Dispositivo: {device_id}",
            f"Hora: {_hora_local(imagen_ts_ms)} (local) · {int(imagen_ts_ms)}",
            f"P(peligro): {float(peligro):.2f} (umbral {float(umbral):.2f})",
            f"Escena: {etiqueta or '-'} · Actividad: {actividad or '-'}",
            linea_foto,
            "Verifica en el dashboard antes de actuar. "
            "Enviado automáticamente por AulaSense (F28).",
        )
    )
    return texto[:LARGO_MAX_MENSAJE]


def preparar_foto(
    cfg: ConfigAlertas, fila: dict[str, Any]
) -> tuple[str | None, str | None]:
    """``(imagen_b64, detalle)``; ``(None, detalle)`` si la foto no es enviable.

    La alerta NO se pierde por la foto (§17.2, excepcion deliberada): si la fila
    esta purgada, el fichero no existe o no cabe, se envia en TEXTO SOLO con
    ``motivo='sin_foto'``.
    """
    if int(fila.get("imagen_purgada") or 0) == 1:
        return None, "foto purgada (sin_foto)"
    archivo = cliente.ruta_imagen(cfg.datos_dir, str(fila.get("ruta") or ""))
    if archivo is None or not archivo.is_file():
        return None, "fichero ausente (sin_foto)"
    try:
        crudo = archivo.read_bytes()
    except OSError as exc:
        return None, f"foto no legible: {type(exc).__name__} (sin_foto)"
    if not crudo:
        return None, "foto vacia (sin_foto)"
    if len(crudo) > MAX_FOTO_BYTES:
        return None, f"foto >{MAX_FOTO_BYTES} B (sin_foto)"
    return base64.b64encode(crudo).decode("ascii"), None


# ------------------------------------------------------------------------------
# Pendientes y escrituras de una alerta
# ------------------------------------------------------------------------------
def seleccionar_pendientes(
    con: sqlite3.Connection, cfg: ConfigAlertas, *, ahora: int
) -> list[dict[str, Any]]:
    """Alertas por procesar: ``pendiente``/``cooldown``/``error`` reintentables.

    El ``error`` solo vuelve si ``intentos < max_intentos``, y TODAS deben estar
    dentro del lookback (§17.7: el lookback acota los reintentos).
    """
    lookback_ms = int(ahora) - cfg.lookback_min * MS_POR_MINUTO
    filas = con.execute(
        "SELECT a.id AS alerta_id, a.device_id, a.imagen_id, a.estado, a.intentos, "
        "       a.peligro, a.umbral, a.imagen_ts_ms, "
        "       i.ruta, i.imagen_purgada, i.decision_etiqueta, i.decision_actividad, "
        "       i.ts_ms AS imagen_ts "
        "FROM alertas_whatsapp a JOIN imagenes i ON i.id = a.imagen_id "
        "WHERE a.estado IN (?, ?, ?) "
        "  AND a.intentos < ? "
        "  AND COALESCE(a.imagen_ts_ms, 0) >= ? "
        "ORDER BY a.imagen_ts_ms ASC, a.id ASC "
        "LIMIT ?",
        (
            ESTADO_PENDIENTE,
            ESTADO_COOLDOWN,
            ESTADO_ERROR,
            int(cfg.max_intentos),
            lookback_ms,
            int(cfg.limite),
        ),
    ).fetchall()
    return [dict(fila) for fila in filas]


def reclamar_alerta(
    con: sqlite3.Connection, cfg: ConfigAlertas, alerta_id: int
) -> int | None:
    """CLAIM atomico: ``intentos += 1`` si nadie mas la tomo. Devuelve intentos.

    La transicion es el reclamo (patron ``clef.reclamar_decision``): solo quien ve
    ``rowcount == 1`` envia; los demas (otra instancia/pasada) no hacen nada.

    Honestidad: si el proceso muere entre el claim y el envio, ese intento queda
    consumido (nunca se envia dos veces; como mucho se pierde un intento de los
    ``AULASENSE_WA_MAX_INTENTOS``). Se prefiere perder un reintento antes que
    duplicar una alerta externa.
    """
    with _transaccion(con):
        cursor = con.execute(
            "UPDATE alertas_whatsapp SET intentos = intentos + 1, detalle = ? "
            "WHERE id = ? AND estado IN (?, ?, ?) AND intentos < ?",
            (
                "enviando",
                int(alerta_id),
                ESTADO_PENDIENTE,
                ESTADO_COOLDOWN,
                ESTADO_ERROR,
                int(cfg.max_intentos),
            ),
        )
        if int(cursor.rowcount or 0) == 0:
            return None
        fila = con.execute(
            "SELECT intentos FROM alertas_whatsapp WHERE id = ?", (int(alerta_id),)
        ).fetchone()
    return int(fila[0]) if fila else None


def _marcar(
    con: sqlite3.Connection,
    alerta_id: int,
    *,
    estado: str,
    motivo: str | None = None,
    enviado_ms: int | None = None,
    mensaje_id: str | None = None,
    destino_mask: str | None = None,
    detalle: str | None = None,
) -> None:
    """Actualiza la fila de la alerta (los ``None`` conservan el valor previo)."""
    with _transaccion(con):
        con.execute(
            "UPDATE alertas_whatsapp SET estado = ?, "
            "motivo = COALESCE(?, motivo), "
            "enviado_ms = COALESCE(?, enviado_ms), "
            "mensaje_id = COALESCE(?, mensaje_id), "
            "destino_mask = COALESCE(?, destino_mask), "
            "detalle = COALESCE(?, detalle) "
            "WHERE id = ?",
            (
                str(estado),
                motivo,
                enviado_ms,
                mensaje_id,
                destino_mask,
                detalle,
                int(alerta_id),
            ),
        )


def _actualizar_estado_worker(
    con: sqlite3.Connection, ahora: int, resumen: ResumenPasadaAlertas
) -> None:
    """``ultima_pasada_ms`` + contador persistente de enviadas (fila unica id=1)."""
    with _transaccion(con):
        con.execute(
            "UPDATE alertas_whatsapp_estado SET ts_ms = ?, ultima_pasada_ms = ?, "
            "alertas_enviadas = alertas_enviadas + ?, detalle = ? WHERE id = 1",
            (
                int(ahora),
                int(ahora),
                int(resumen.enviadas),
                (
                    f"pasada: candidatas={resumen.candidatas} "
                    f"enviadas={resumen.enviadas} errores={resumen.errores} "
                    f"omitidas={resumen.omitidas} cooldown={resumen.cooldowns}"
                )[:200],
            ),
        )


# ------------------------------------------------------------------------------
# Procesamiento de una pasada
# ------------------------------------------------------------------------------
def _estado_de_fallo(resultado: Any) -> str:
    """Motivo del puente -> estado de la fila (§17.3/§17.4)."""
    if resultado.motivo in (
        puente_cliente.MOTIVO_SIN_DESTINO,
        puente_cliente.MOTIVO_DESTINO_INVALIDO,
    ):
        # Destino vacio o sin WhatsApp: descartar es lo honesto (reintentar no
        # arregla nada); queda en el historial con su motivo.
        return ESTADO_OMITIDA
    return ESTADO_ERROR


def procesar_pendientes(
    con: sqlite3.Connection,
    cfg: ConfigAlertas,
    *,
    ahora: int | None = None,
    cliente_puente: Any = None,
    resumen: ResumenPasadaAlertas | None = None,
) -> ResumenPasadaAlertas:
    """Envia las alertas pendientes respetando cooldown, tope y reintentos."""
    instante = int(ahora if ahora is not None else ahora_ms())
    cliente_puente = cliente_puente if cliente_puente is not None else puente_cliente
    resumen = resumen if resumen is not None else ResumenPasadaAlertas()

    pendientes = seleccionar_pendientes(con, cfg, ahora=instante)
    if not pendientes:
        log("INFO", "cola de alertas vacia: nada que enviar")
        return resumen

    # Estado del puente UNA vez por pasada: de aqui sale la mascara del destino
    # (jamas de GET /config, que devuelve el numero completo).
    salud = cliente_puente.salud()
    if salud.ok:
        resumen.destino_mask = cliente_puente.enmascarar(salud.datos.get("destino_mask"))
    else:
        log(
            "WARN",
            f"puente sin respuesta ({salud.motivo or 'desconocido'}); se intenta el "
            "envio igualmente y se registra el fallo por alerta",
        )

    for fila in pendientes:
        if debe_parar(cfg):
            resumen.parada = "bandera" if cfg.bandera_stop.exists() else "senal"
            consumir_bandera(cfg)
            log("INFO", "parada solicitada: se corta la pasada (estado en BD, reanudable)")
            break

        alerta_id = int(fila["alerta_id"])
        device_id = str(fila["device_id"])

        if tope_hora_alcanzado(con, cfg, instante):
            resumen.tope = "hora"
            log(
                "WARN",
                f"TOPE por hora alcanzado ({cfg.max_hora}/h): pasada detenida; "
                f"la alerta {alerta_id} queda para la siguiente",
            )
            break

        restante = cooldown_restante_ms(con, cfg, device_id, instante)
        if restante > 0:
            _marcar(
                con,
                alerta_id,
                estado=ESTADO_COOLDOWN,
                motivo=MOTIVO_COOLDOWN,
                detalle=f"cooldown dispositivo: faltan {restante // 1000}s",
            )
            resumen.cooldowns += 1
            log(
                "INFO",
                f"alerta {alerta_id}: cooldown del dispositivo "
                f"({restante // 1000}s); se reintenta en la siguiente pasada",
            )
            continue

        # intentos YA realizados: la espera es reintento_s x intentos (30, 60, 90...).
        espera = espera_reintento_restante_ms(
            cfg, alerta_id, instante, intentos=int(fila["intentos"])
        )
        if espera > 0:
            resumen.esperando += 1
            log(
                "INFO",
                f"alerta {alerta_id}: backoff del reintento ({espera // 1000}s); "
                "se deja para la siguiente pasada",
            )
            continue

        intentos = reclamar_alerta(con, cfg, alerta_id)
        if intentos is None:
            log("INFO", f"alerta {alerta_id}: reclamada por otra pasada; se omite")
            continue

        _ULTIMO_INTENTO[alerta_id] = instante

        foto_b64, detalle_foto = preparar_foto(cfg, fila)
        hay_foto = foto_b64 is not None
        if not hay_foto:
            resumen.sin_foto += 1

        imagen_ts = int(fila["imagen_ts"] or fila["imagen_ts_ms"] or 0)
        texto = construir_mensaje(
            device_id=device_id,
            imagen_id=int(fila["imagen_id"]),
            imagen_ts_ms=imagen_ts,
            peligro=float(fila["peligro"] or 0.0),
            umbral=float(
                fila["umbral"] if fila["umbral"] is not None else cfg.umbral
            ),
            etiqueta=fila["decision_etiqueta"],
            actividad=fila["decision_actividad"],
            hay_foto=hay_foto,
        )

        resultado = cliente_puente.enviar(
            alerta_id=alerta_id,
            imagen_id=int(fila["imagen_id"]),
            device_id=device_id,
            texto=texto,
            caption=texto,
            imagen_b64=foto_b64,
        )

        if resultado.ok:
            _marcar(
                con,
                alerta_id,
                estado=ESTADO_ENVIADA,
                motivo=(None if hay_foto else MOTIVO_SIN_FOTO),
                enviado_ms=instante,
                mensaje_id=str(resultado.datos.get("mensaje_id") or "") or None,
                destino_mask=resumen.destino_mask,
                detalle=(
                    f"enviada ({'con foto' if hay_foto else detalle_foto})"
                )[:200],
            )
            resumen.enviadas += 1
            log(
                "INFO",
                f"alerta {alerta_id}: ENVIADA (imagen {fila['imagen_id']}, "
                f"p={float(fila['peligro'] or 0.0):.2f}, "
                f"{'con foto' if hay_foto else 'sin foto'}, "
                f"destino {resumen.destino_mask or '?'})",
            )
            continue

        estado = _estado_de_fallo(resultado)
        motivo = resultado.motivo or "puente_fallo"
        if estado == ESTADO_ERROR and intentos >= int(cfg.max_intentos):
            motivo = MOTIVO_INTENTOS
        _marcar(
            con,
            alerta_id,
            estado=estado,
            motivo=motivo,
            detalle=(
                f"intento {intentos}/{cfg.max_intentos}: "
                f"{resultado.detalle or resultado.error or motivo}"
            )[:200],
        )
        if estado == ESTADO_OMITIDA:
            resumen.omitidas += 1
        else:
            resumen.errores += 1
        log(
            "WARN",
            f"alerta {alerta_id}: {estado} ({motivo}; intento {intentos}/"
            f"{cfg.max_intentos})",
        )

    return resumen


def ejecutar_pasada(
    cfg: ConfigAlertas,
    *,
    ahora: int | None = None,
    cliente_puente: Any = None,
) -> ResumenPasadaAlertas:
    """Una pasada completa: opt-in -> suelo -> candidatas -> envios -> estado.

    Con ``AULASENSE_WA_ACTIVADO != 'y'`` devuelve un resumen ``idle`` **sin abrir
    la BD**: no lee, no inserta y no envia nada (§17.2 condicion 8).
    """
    if not activado():
        log(
            "INFO",
            f"{VAR_ACTIVADO}!='y': worker de alertas APAGADO (no lee, no inserta, "
            "no envia nada)",
        )
        return ResumenPasadaAlertas(idle=True, activado=False)

    instante = int(ahora if ahora is not None else ahora_ms())
    con = abrir_db(cfg)
    try:
        if debe_parar(cfg):
            parada = "bandera" if cfg.bandera_stop.exists() else "senal"
            consumir_bandera(cfg)
            log("INFO", f"parada solicitada ({parada}); no se procesa nada")
            return ResumenPasadaAlertas(parada=parada)

        suelo = asegurar_suelo(con, instante)
        resumen = ResumenPasadaAlertas()
        resumen.candidatas = registrar_candidatas(
            con, cfg, ahora=instante, suelo_ms=suelo
        )
        if resumen.candidatas:
            log(
                "INFO",
                f"{resumen.candidatas} alerta(s) nueva(s) registrada(s) "
                f"(umbral {cfg.umbral:.2f}, suelo {suelo})",
            )
        procesar_pendientes(
            con, cfg, ahora=instante, cliente_puente=cliente_puente, resumen=resumen
        )
        _actualizar_estado_worker(con, instante, resumen)
        return resumen
    finally:
        con.close()


def _log_resumen(resumen: ResumenPasadaAlertas) -> None:
    log(
        "INFO",
        f"pasada de alertas terminada: candidatas={resumen.candidatas} "
        f"enviadas={resumen.enviadas} errores={resumen.errores} "
        f"omitidas={resumen.omitidas} cooldown={resumen.cooldowns} "
        f"esperando={resumen.esperando} sin_foto={resumen.sin_foto} "
        f"tope={resumen.tope or 'no'} parada={resumen.parada or 'no'}",
    )


def ejecutar_bucle(
    cfg: ConfigAlertas,
    *,
    intervalo_s: float = INTERVALO_LOOP_S,
    cliente_puente: Any = None,
) -> int:
    """Modo bucle (pasadas encadenadas hasta ``--stop``). Retorna exit code."""
    instalar_manejadores()
    while True:
        try:
            resumen = ejecutar_pasada(cfg, cliente_puente=cliente_puente)
        except ErrorEsquema as exc:
            log("ERROR", str(exc))
            return 3
        _log_resumen(resumen)
        if resumen.parada:
            log("INFO", "bucle detenido por parada solicitada")
            return 0
        # Espera interruptible en trozos (patron clef.ejecutar_bucle).
        restante = float(intervalo_s)
        while restante > 0:
            if debe_parar(cfg):
                consumir_bandera(cfg)
                log("INFO", "bucle detenido durante la espera")
                return 0
            trozo = min(0.5, restante)
            _dormir(trozo)
            restante -= trozo