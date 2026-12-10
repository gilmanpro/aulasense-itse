"""Tests F28 del bloque ADITIVO de esquema para las alertas de WhatsApp.

Cubren SPEC §17.3 (DDL canónico SOLO en ``esquema.py``): la columna
``imagenes.decision_peligro`` (NULLABLE a propósito) y las tablas
``alertas_whatsapp`` / ``alertas_whatsapp_estado`` que crea
``migrar_esquema_f26`` al final, con el mismo patrón idempotente de F26/F27.

Se verifica además lo que un fallo de esta fase rompería de verdad: la
migración sobre una BD YA POBLADA (las filas vivas no se pierden y quedan en
NULL), la doble pasada como no-op y que ``PRAGMA user_version`` NO cambia (el
sello 26 es exclusivo del respaldo del dashboard, ``app.py:363``).

Sin writer ni broker: aquí solo se ejerce el módulo ``esquema``.
"""

from __future__ import annotations

import sqlite3

import pytest

import esquema

DEV = "2e6f0c909e30673e"
TS = 1765000000000

# Columnas esperadas de cada tabla nueva (idioma de ``DECISION_COLS`` en
# ``test_esquema_f26.py``): si alguien toca el DDL, este test lo delata.
ALERTAS_COLS = (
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
ESTADO_COLS = (
    "id",
    "ts_ms",
    "activado_ts_ms",
    "ultima_pasada_ms",
    "alertas_enviadas",
    "detalle",
)
TABLAS_F28 = ("alertas_whatsapp", "alertas_whatsapp_estado")
INDICES_F28 = (
    "idx_alertas_imagen",
    "idx_alertas_ts",
    "idx_alertas_estado",
    "idx_alertas_dev_env",
)
ESTADOS_VALIDOS = ("pendiente", "enviada", "error", "omitida", "cooldown")


@pytest.fixture
def conn(tmp_path):
    """BD en FICHERO temporal con el DDL base (patrón de ``test_esquema_f26``)."""
    con = sqlite3.connect(str(tmp_path / "f28.db"))
    con.executescript(esquema.ESQUEMA_SQL)
    yield con
    con.close()


def _insertar_imagen(
    con: sqlite3.Connection,
    *,
    hash_char: str = "a",
    ts_ms: int = TS,
    device_id: str = DEV,
) -> int:
    """Inserta una fila de ``imagenes`` como las 228 vivas (sin decision_*)."""
    con.execute(
        "INSERT INTO imagenes (device_id, ts_ms, ruta, hash_sha256, tamano_bytes) "
        "VALUES (?, ?, ?, ?, ?)",
        (
            device_id,
            ts_ms,
            f"imagenes/{device_id}/{hash_char}.jpg",
            hash_char * 64,
            2048,
        ),
    )
    return int(con.execute("SELECT last_insert_rowid()").fetchone()[0])


def _insertar_alerta(
    con: sqlite3.Connection,
    imagen_id: int,
    *,
    estado: str | None = None,
    ts_ms: int = TS,
    device_id: str = DEV,
) -> None:
    if estado is None:
        con.execute(
            "INSERT INTO alertas_whatsapp (ts_ms, device_id, imagen_id) VALUES (?, ?, ?)",
            (ts_ms, device_id, imagen_id),
        )
        return
    con.execute(
        "INSERT INTO alertas_whatsapp (ts_ms, device_id, imagen_id, estado) "
        "VALUES (?, ?, ?, ?)",
        (ts_ms, device_id, imagen_id, estado),
    )


# --- 1. Declaración del bloque F28 (contrato literal de SPEC §17.3) ---------


def test_constantes_f28_literales():
    assert esquema.COLUMNAS_F28_IMAGENES == (
        ("decision_peligro", "decision_peligro REAL"),
    )
    ddl_alertas = esquema._DDL_F28_ALERTAS
    assert "CREATE TABLE IF NOT EXISTS alertas_whatsapp" in ddl_alertas
    for estado in ESTADOS_VALIDOS:
        assert f"'{estado}'" in ddl_alertas
    # UNIQUE(imagen_id) = dedupe permanente (R-F28-10/11).
    assert (
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_alertas_imagen "
        "ON alertas_whatsapp(imagen_id);" in ddl_alertas
    )
    for indice in ("idx_alertas_ts", "idx_alertas_estado", "idx_alertas_dev_env"):
        assert f"CREATE INDEX IF NOT EXISTS {indice}" in ddl_alertas
    assert "CREATE TABLE IF NOT EXISTS alertas_whatsapp_estado" in (
        esquema._DDL_F28_ALERTAS_ESTADO
    )
    assert "CHECK (id = 1)" in esquema._DDL_F28_ALERTAS_ESTADO


# --- 2. Migración: columna, tablas e índices --------------------------------


def test_migracion_anade_columna_tablas_e_indices(conn):
    resumen = esquema.migrar_esquema_f26(conn)

    columnas = esquema.columnas_tabla(conn, "imagenes")
    assert columnas is not None
    assert "decision_peligro" in columnas
    assert "decision_peligro" in resumen["columnas_nuevas"]

    for tabla in TABLAS_F28:
        assert esquema.columnas_tabla(conn, tabla) is not None
        assert tabla in resumen["tablas_nuevas"]

    assert set(ALERTAS_COLS) <= esquema.columnas_tabla(conn, "alertas_whatsapp")
    assert set(ESTADO_COLS) <= esquema.columnas_tabla(conn, "alertas_whatsapp_estado")

    indices = {
        fila[0]
        for fila in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index'"
        ).fetchall()
    }
    for indice in INDICES_F28:
        assert indice in indices

    # Dedupe permanente = índice UNIQUE sobre imagen_id.
    unicos = {
        fila[0]
        for fila in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND sql LIKE '%UNIQUE%'"
        ).fetchall()
    }
    assert "idx_alertas_imagen" in unicos

    # La FK declarada apunta a imagenes(id).
    fks = conn.execute("PRAGMA foreign_key_list(alertas_whatsapp)").fetchall()
    assert any(fila[2] == "imagenes" and fila[3] == "imagen_id" for fila in fks)


# --- 3. decision_peligro: NULLABLE y NULL en las filas preexistentes --------


def test_decision_peligro_nula_en_filas_preexistentes(conn):
    """El ALTER no puede exigir valor: las filas vivas quedan en NULL."""
    imagen_id = _insertar_imagen(conn)  # fila ANTES de migrar, como la BD viva
    esquema.migrar_esquema_f26(conn)
    _insertar_imagen(conn, hash_char="b", ts_ms=TS + 1)  # fila DESPUÉS de migrar

    filas = conn.execute("SELECT decision_peligro FROM imagenes ORDER BY id").fetchall()
    assert filas == [(None,), (None,)]

    # Escribible y legible cuando Clef responda la pregunta nueva.
    conn.execute(
        "UPDATE imagenes SET decision_peligro = ? WHERE id = ?", (0.87, imagen_id)
    )
    valor = conn.execute(
        "SELECT decision_peligro FROM imagenes WHERE id = ?", (imagen_id,)
    ).fetchone()[0]
    assert valor == pytest.approx(0.87)


# --- 4. Idempotencia: la doble pasada no hace nada -------------------------


def test_migracion_idempotente_doble_pasada(conn):
    primera = esquema.migrar_esquema_f26(conn)
    assert "decision_peligro" in primera["columnas_nuevas"]
    assert set(TABLAS_F28) <= set(primera["tablas_nuevas"])

    segunda = esquema.migrar_esquema_f26(conn)
    assert segunda["columnas_nuevas"] == []
    assert segunda["tablas_nuevas"] == []
    assert segunda["config_eventos_reconstruida"] is False


# --- 5. BD poblada: migrar no pierde nada ----------------------------------


def test_migracion_sobre_bd_poblada_conserva_filas(tmp_path):
    """Simula la BD viva: filas reales en imagenes antes de la migración F28."""
    con = sqlite3.connect(str(tmp_path / "poblada.db"))
    con.executescript(esquema.ESQUEMA_SQL)
    for i, hash_char in enumerate(("a", "b", "c")):
        con.execute(
            "INSERT INTO imagenes (device_id, ts_ms, ruta, hash_sha256, tamano_bytes, "
            "imagen_purgada) VALUES (?, ?, ?, ?, ?, ?)",
            (
                DEV,
                TS + i,
                f"imagenes/{DEV}/{hash_char}.jpg",
                hash_char * 64,
                1024 + i,
                1 if i == 2 else 0,
            ),
        )
    con.commit()
    antes = con.execute(
        "SELECT id, device_id, ts_ms, ruta, hash_sha256, tamano_bytes, imagen_purgada "
        "FROM imagenes ORDER BY id"
    ).fetchall()
    assert len(antes) == 3

    esquema.migrar_esquema_f25(con)
    resumen = esquema.migrar_esquema_f26(con)
    assert "decision_peligro" in resumen["columnas_nuevas"]

    despues = con.execute(
        "SELECT id, device_id, ts_ms, ruta, hash_sha256, tamano_bytes, imagen_purgada "
        "FROM imagenes ORDER BY id"
    ).fetchall()
    assert despues == antes  # ni una fila perdida ni un valor cambiado

    peligros = [
        fila[0]
        for fila in con.execute(
            "SELECT decision_peligro FROM imagenes ORDER BY id"
        ).fetchall()
    ]
    assert peligros == [None, None, None]

    # Y la tabla nueva admite ya una alerta contra una fila viva.
    _insertar_alerta(con, antes[0][0])
    assert con.execute("SELECT COUNT(*) FROM alertas_whatsapp").fetchone()[0] == 1
    con.close()


# --- 6. CHECK del enum de estado -------------------------------------------


def test_estado_rechaza_valor_fuera_del_enum(conn):
    esquema.migrar_esquema_f26(conn)
    imagen_id = _insertar_imagen(conn)
    with pytest.raises(sqlite3.IntegrityError):
        _insertar_alerta(conn, imagen_id, estado="explota")
    # Los 5 estados del contrato sí se aceptan.
    for i, estado in enumerate(ESTADOS_VALIDOS):
        imagen_id = _insertar_imagen(conn, hash_char=chr(ord("d") + i))
        _insertar_alerta(conn, imagen_id, estado=estado)
    assert conn.execute("SELECT COUNT(*) FROM alertas_whatsapp").fetchone()[0] == 5


# --- 7. UNIQUE(imagen_id): dedupe permanente ------------------------------


def test_unique_imagen_id_impide_duplicados(conn):
    esquema.migrar_esquema_f26(conn)
    imagen_id = _insertar_imagen(conn)
    _insertar_alerta(conn, imagen_id)
    with pytest.raises(sqlite3.IntegrityError):
        _insertar_alerta(conn, imagen_id, estado="enviada")
    assert conn.execute("SELECT COUNT(*) FROM alertas_whatsapp").fetchone()[0] == 1


# --- 8. DEFAULTs de la fila nueva -----------------------------------------


def test_defaults_de_alerta(conn):
    esquema.migrar_esquema_f26(conn)
    imagen_id = _insertar_imagen(conn)
    _insertar_alerta(conn, imagen_id)
    fila = conn.execute(
        "SELECT estado, intentos, enviado_ms, destino_mask FROM alertas_whatsapp"
    ).fetchone()
    assert fila == ("pendiente", 0, None, None)


# --- 9. alertas_whatsapp_estado: fila única id=1 ---------------------------


def test_estado_whatsapp_fila_unica(conn):
    esquema.migrar_esquema_f26(conn)
    conn.execute("INSERT INTO alertas_whatsapp_estado (id, ts_ms) VALUES (1, ?)", (TS,))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO alertas_whatsapp_estado (id, ts_ms) VALUES (2, ?)", (TS,)
        )
    fila = conn.execute(
        "SELECT activado_ts_ms, alertas_enviadas FROM alertas_whatsapp_estado"
    ).fetchone()
    assert fila == (None, 0)


# --- 10. PRAGMA user_version intacto --------------------------------------


def test_user_version_no_cambia(conn):
    antes = conn.execute("PRAGMA user_version").fetchone()[0]
    assert antes == 0  # la migración no sella nada; el 26 es del respaldo
    esquema.migrar_esquema_f26(conn)
    esquema.migrar_esquema_f26(conn)
    despues = conn.execute("PRAGMA user_version").fetchone()[0]
    assert despues == antes


# --- 11. BD parcial sin ``imagenes``: no lanza y crea las tablas -----------


def test_migracion_tolerante_bd_parcial_sin_imagenes(tmp_path):
    con = sqlite3.connect(str(tmp_path / "parcial.db"))
    resumen = esquema.migrar_esquema_f26(con)
    assert resumen["columnas_nuevas"] == []  # sin ``imagenes`` no hay ALTER
    for tabla in TABLAS_F28:
        assert esquema.columnas_tabla(con, tabla) is not None
        assert tabla in resumen["tablas_nuevas"]
    con.execute("INSERT INTO alertas_whatsapp_estado (id, ts_ms) VALUES (1, ?)", (TS,))
    con.close()