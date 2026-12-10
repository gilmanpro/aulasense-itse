"""Tests PUROS del worker de alertas WhatsApp (F28-5; SPEC §17.2/§17.3/§17.7).

Nada de red y nada de Node: el cliente del puente se inyecta como un doble de
prueba (``PuenteFalso``), de modo que estos tests corren igual en los dos
runtimes (WSL py3.13 y Windows py3.15) sin puente levantado.

Cobertura exigida por el criterio de término de la fase:

* **un test por cada una de las 8 condiciones fail-closed** de §17.2 (que no se
  dispare la alerta): ``decision_estado``, ``decision_peligro`` NULL, umbral,
  ``IMAGEN_DEGRADADA``, ``decision_modelo='local'``, suelo ``activado_ts_ms``,
  lookback y opt-in apagado;
* cooldown 300 s por dispositivo, tope por hora, reintentos hasta
  ``AULASENSE_WA_MAX_INTENTOS``;
* ``UNIQUE(imagen_id)`` (dedupe permanente), suelo que **no se mueve** y foto
  ausente/purgada -> texto solo con ``motivo='sin_foto'``;
* **cero número de destino** en la BD y en los logs (solo ``destino_mask``).

Datos 100 % sintéticos (sin fotos ni decisiones reales).
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]  # aulasense/
_SERVER = ROOT / "server"
if str(_SERVER) not in sys.path:
    sys.path.insert(0, str(_SERVER))

from ingesta import esquema  # noqa: E402  (DDL canonico: lo aplica la ingesta)
from whatsapp import alertas, puente_cliente  # noqa: E402

DEV_A = "0123456789abcdef"
DEV_B = "fedcba9876543210"
TS_BASE = 1_765_000_000_000
SUELO = TS_BASE + 60_000
AHORA = SUELO + 300_000            # 5 min despues del suelo
JPEG_MINIMO = b"\xff\xd8\xff\xe0" + b"\x00" * 64 + b"\xff\xd9"
NUMERO_COMPLETO = "+34600123456"   # SINTETICO de pruebas: nunca debe persistirse


# ------------------------------------------------------------------------------
# Fixtures
# ------------------------------------------------------------------------------
@pytest.fixture
def con(tmp_path):
    """BD temporal con el esquema COMPLETO (base + F26/F27/F28 via migracion)."""
    ruta = tmp_path / "aulasense.db"
    conexion = sqlite3.connect(str(ruta))
    try:
        conexion.executescript(esquema.ESQUEMA_SQL)
        esquema.migrar_esquema_f26(conexion)
        conexion.commit()
    finally:
        conexion.close()
    conexion = sqlite3.connect(str(ruta))
    conexion.row_factory = sqlite3.Row
    yield conexion
    conexion.close()


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    """Configuracion por entorno (opt-in 'y', reintento sin espera, bandera tmp)."""
    monkeypatch.setenv("AULASENSE_WA_ACTIVADO", "y")
    monkeypatch.setenv("AULASENSE_WA_REINTENTO_S", "0")
    monkeypatch.setenv("AULASENSE_WA_STOP_FILE", str(tmp_path / "wa_stop.flag"))
    monkeypatch.setenv("AULASENSE_WA_UMBRAL_PELIGRO", "0.60")
    monkeypatch.setenv("AULASENSE_WA_COOLDOWN_S", "300")
    monkeypatch.setenv("AULASENSE_WA_MAX_HORA", "6")
    monkeypatch.setenv("AULASENSE_WA_MAX_INTENTOS", "3")
    monkeypatch.setenv("AULASENSE_WA_LOOKBACK_MIN", "60")
    return alertas.construir_config(
        db=tmp_path / "aulasense.db", datos=tmp_path, env=tmp_path / "sin_env"
    )


@pytest.fixture(autouse=True)
def reiniciar_estado_worker():
    """Estado de proceso limpio entre tests (parada y backoff en memoria)."""
    alertas.reiniciar_parada()
    alertas.reiniciar_reintentos()
    yield
    alertas.reiniciar_parada()
    alertas.reiniciar_reintentos()


class PuenteFalso:
    """Doble del puente Node: registra los envios y NUNCA toca la red."""

    def __init__(
        self,
        *,
        fallo: bool = False,
        motivo: str | None = None,
        mask: str | None = "***4567",
        estado: str = "conectado",
    ) -> None:
        self.fallo = fallo
        self.motivo = motivo
        self.mask = mask
        self.estado = estado
        self.envios: list[dict] = []
        self.saludes = 0

    # --- contrato que consume alertas.procesar_pendientes -----------------
    def salud(self):
        self.saludes += 1
        return puente_cliente.ResultadoPuente(
            ok=True,
            datos={"ok": True, "estado": self.estado, "destino_mask": self.mask},
        )

    def enviar(self, **kwargs):
        self.envios.append(kwargs)
        if self.fallo:
            return puente_cliente.ResultadoPuente(
                ok=False, motivo=self.motivo or "puente_no_responde"
            )
        return puente_cliente.ResultadoPuente(
            ok=True,
            datos={"ok": True, "mensaje_id": f"msg-{len(self.envios)}", "enviado_ms": AHORA},
        )

    def config(self):
        return puente_cliente.ResultadoPuente(ok=True, datos={"ok": True})

    @staticmethod
    def enmascarar(valor):
        return puente_cliente.enmascarar(valor)


def _insertar_imagen(
    con: sqlite3.Connection,
    tmp_path: Path,
    *,
    device_id: str = DEV_A,
    decision_estado: str = "hecho",
    peligro: object = 0.90,
    etiqueta: object = "PRESENTACION_AL_FRENTE",
    modelo: object = "cloudflare/clef-flash",
    decision_ts_ms: int = AHORA,
    ts_ms: int | None = None,
    actividad: str | None = "alta",
    purgada: int = 0,
    con_foto: bool = True,
    hash_char: str = "a",
) -> int:
    """Inserta una fila de ``imagenes`` con decision (como la deja el worker Clef)."""
    instante = int(ts_ms if ts_ms is not None else AHORA - 5_000)
    relativa = f"imagenes/{device_id}/{hash_char}.jpg"
    if con_foto:
        archivo = tmp_path / relativa
        archivo.parent.mkdir(parents=True, exist_ok=True)
        archivo.write_bytes(JPEG_MINIMO)
    cursor = con.execute(
        "INSERT INTO imagenes (device_id, ts_ms, ruta, hash_sha256, tamano_bytes, "
        "origen, decision_estado, decision_peligro, decision_etiqueta, "
        "decision_modelo, decision_ts_ms, decision_actividad, imagen_purgada) "
        "VALUES (?, ?, ?, ?, ?, 'real', ?, ?, ?, ?, ?, ?, ?)",
        (
            device_id,
            instante,
            relativa,
            hash_char * 64,
            len(JPEG_MINIMO),
            decision_estado,
            peligro,
            etiqueta,
            modelo,
            decision_ts_ms,
            actividad,
            int(purgada),
        ),
    )
    con.commit()
    return int(cursor.lastrowid)


def _alertas(con: sqlite3.Connection) -> list[dict]:
    con.row_factory = sqlite3.Row
    return [dict(f) for f in con.execute("SELECT * FROM alertas_whatsapp").fetchall()]


def _pasada(cfg, con, *, ahora: int = AHORA, puente=None):
    """Corre una pasada completa con el suelo ya sellado en ``SUELO``."""
    alertas.asegurar_suelo(con, SUELO)
    con.commit()
    return alertas.ejecutar_pasada(
        cfg, ahora=ahora, cliente_puente=puente if puente is not None else PuenteFalso()
    )


def _sin_alertas(con: sqlite3.Connection) -> None:
    assert _alertas(con) == []


# ------------------------------------------------------------------------------
# 1..8 — Fail-closed: una condicion por test (SPEC §17.2)
# ------------------------------------------------------------------------------
def test_condicion_1_decision_estado_no_hecho(con, tmp_path, cfg):
    """``decision_estado='error'`` (o pendiente/procesando) NUNCA alerta."""
    for indice, estado in enumerate(("error", "pendiente", "procesando", "omitido")):
        _insertar_imagen(
            con, tmp_path, decision_estado=estado, hash_char=chr(ord("a") + indice)
        )
    puente = PuenteFalso()
    resumen = _pasada(cfg, con, puente=puente)

    _sin_alertas(con)
    assert puente.envios == []
    assert resumen.candidatas == 0


def test_condicion_2_decision_peligro_null(con, tmp_path, cfg):
    """``decision_peligro IS NULL`` = la API no respondio la pregunta: no se alerta."""
    _insertar_imagen(con, tmp_path, peligro=None)
    puente = PuenteFalso()

    resumen = _pasada(cfg, con, puente=puente)

    _sin_alertas(con)
    assert puente.envios == []
    assert resumen.candidatas == 0


def test_condicion_3_peligro_bajo_umbral(con, tmp_path, cfg):
    """Por debajo del umbral (0.60) no se molesta al docente; el limite SI pasa."""
    _insertar_imagen(con, tmp_path, peligro=0.59, hash_char="a")
    _insertar_imagen(con, tmp_path, peligro=0.60, hash_char="b")  # limite exacto
    puente = PuenteFalso()

    _pasada(cfg, con, puente=puente)

    filas = _alertas(con)
    assert len(filas) == 1
    assert filas[0]["peligro"] == pytest.approx(0.60)
    assert len(puente.envios) == 1


def test_condicion_4_imagen_degradada(con, tmp_path, cfg):
    """``decision_etiqueta='IMAGEN_DEGRADADA'`` y etiqueta NULL: no se alerta."""
    _insertar_imagen(con, tmp_path, etiqueta="IMAGEN_DEGRADADA", hash_char="a")
    _insertar_imagen(con, tmp_path, etiqueta=None, hash_char="b")
    puente = PuenteFalso()

    _pasada(cfg, con, puente=puente)

    _sin_alertas(con)
    assert puente.envios == []


def test_condicion_5_decision_modelo_local(con, tmp_path, cfg):
    """``decision_modelo='local'`` no es un juicio del modelo: no se alerta.

    La decision local es la que el worker Clef escribe para un JPEG que no
    decodifica (0 llamadas al modelo): nunca puede disparar una alerta externa.
    """
    local = _insertar_imagen(con, tmp_path, modelo="local", hash_char="a")
    modelo = _insertar_imagen(
        con, tmp_path, modelo="cloudflare/clef-flash", hash_char="b"
    )
    puente = PuenteFalso()

    _pasada(cfg, con, puente=puente)

    filas = _alertas(con)
    assert [int(f["imagen_id"]) for f in filas] == [modelo]
    assert local not in [int(f["imagen_id"]) for f in filas]
    assert len(puente.envios) == 1


def test_condicion_6_suelo_activado_ts_ms(con, tmp_path, cfg):
    """Suelo duro: toda decision anterior a ``activado_ts_ms`` queda fuera."""
    _insertar_imagen(
        con, tmp_path, decision_ts_ms=SUELO - 1, ts_ms=SUELO - 5_000, hash_char="a"
    )  # 1 ms antes del suelo
    _insertar_imagen(con, tmp_path, decision_ts_ms=SUELO - 3 * 86_400_000, hash_char="b")
    _insertar_imagen(con, tmp_path, decision_ts_ms=SUELO, hash_char="c")  # justo el suelo
    puente = PuenteFalso()

    alertas.asegurar_suelo(con, SUELO)
    con.commit()
    resumen = alertas.ejecutar_pasada(cfg, ahora=AHORA, cliente_puente=puente)

    filas = _alertas(con)
    assert len(filas) == 1
    assert int(filas[0]["imagen_ts_ms"]) == SUELO
    assert resumen.candidatas == 1


def test_suelo_no_se_mueve_entre_pasadas(con, tmp_path, cfg):
    """``activado_ts_ms`` se sella UNA vez y jamas se reescribe (cero retroactivas)."""
    sellado = alertas.asegurar_suelo(con, SUELO)
    con.commit()
    assert sellado == SUELO

    for instante in (AHORA, AHORA + 3_600_000, AHORA + 86_400_000):
        assert alertas.asegurar_suelo(con, instante) == SUELO
    con.commit()

    fila = con.execute(
        "SELECT activado_ts_ms FROM alertas_whatsapp_estado WHERE id = 1"
    ).fetchone()
    assert int(fila[0]) == SUELO


def test_condicion_7_lookback(con, tmp_path, cfg):
    """``decision_ts_ms < ahora - lookback`` (60 min) no se alerta."""
    ahora = SUELO + 90 * 60_000  # 90 min despues del suelo
    _insertar_imagen(
        con, tmp_path, decision_ts_ms=SUELO + 1_000, ts_ms=SUELO, hash_char="a"
    )  # dentro del suelo pero muy vieja
    _insertar_imagen(
        con,
        tmp_path,
        decision_ts_ms=ahora - 1_000,
        ts_ms=ahora - 5_000,
        hash_char="b",
    )  # fresca
    puente = PuenteFalso()

    alertas.asegurar_suelo(con, SUELO)
    con.commit()
    resumen = alertas.ejecutar_pasada(cfg, ahora=ahora, cliente_puente=puente)

    filas = _alertas(con)
    assert len(filas) == 1
    assert int(filas[0]["imagen_ts_ms"]) == ahora - 1_000
    assert resumen.candidatas == 1


def test_condicion_8_opt_in_apagado_no_hace_nada(tmp_path, con, monkeypatch):
    """Sin ``AULASENSE_WA_ACTIVADO=y``: no abre la BD, no lee, no inserta, no envia."""
    _insertar_imagen(con, tmp_path, peligro=0.99)
    con.commit()

    monkeypatch.setenv("AULASENSE_WA_ACTIVADO", "n")
    monkeypatch.setenv("AULASENSE_WA_STOP_FILE", str(tmp_path / "wa_stop.flag"))
    cfg_apagado = alertas.construir_config(
        db=tmp_path / "aulasense.db", datos=tmp_path, env=tmp_path / "sin_env"
    )
    puente = PuenteFalso()

    resumen = alertas.ejecutar_pasada(cfg_apagado, ahora=AHORA, cliente_puente=puente)

    assert resumen.idle is True
    assert resumen.activado is False
    _sin_alertas(con)
    assert puente.envios == []
    assert puente.saludes == 0

    # Y con una BD INEXISTENTE ni siquiera se crea/abre (opt-in estricto).
    cfg_otra = replace(cfg_apagado, db_path=tmp_path / "no_existe.db")
    assert alertas.ejecutar_pasada(cfg_otra, cliente_puente=PuenteFalso()).idle is True
    assert not cfg_otra.db_path.exists()


def test_opt_in_vacio_o_basura_no_activa(con, tmp_path, monkeypatch):
    """'' y valores raros distintos de 'y' tambien dejan el worker apagado."""
    monkeypatch.setenv("AULASENSE_WA_STOP_FILE", str(tmp_path / "wa_stop.flag"))
    for valor in ("", "yes", "true", "1", "si"):
        monkeypatch.setenv("AULASENSE_WA_ACTIVADO", valor)
        assert alertas.activado() is False
    monkeypatch.setenv("AULASENSE_WA_ACTIVADO", "y")
    assert alertas.activado() is True


# ------------------------------------------------------------------------------
# Camino feliz, cooldown, tope/hora y reintentos (§17.7)
# ------------------------------------------------------------------------------
def test_envia_alerta_con_foto_y_estado(con, tmp_path, cfg):
    """Camino feliz: fila candidata -> enviada con foto, mensaje y mascara."""
    imagen_id = _insertar_imagen(con, tmp_path, peligro=0.82)
    puente = PuenteFalso()

    resumen = alertas.ejecutar_pasada(cfg, ahora=AHORA, cliente_puente=puente)

    filas = _alertas(con)
    assert len(filas) == 1
    fila = filas[0]
    assert fila["estado"] == "enviada"
    assert fila["imagen_id"] == imagen_id
    assert int(fila["intentos"]) == 1
    assert int(fila["enviado_ms"]) == AHORA
    assert fila["mensaje_id"] == "msg-1"
    assert fila["motivo"] is None
    assert fila["destino_mask"] == "***4567"
    assert resumen.enviadas == 1

    envio = puente.envios[0]
    assert envio["imagen_b64"] is not None
    assert envio["imagen_id"] == imagen_id
    assert "posible peligro" in envio["texto"]
    assert "P(peligro): 0.82 (umbral 0.60)" in envio["texto"]
    assert "(imagen " in envio["texto"]
    assert len(envio["texto"]) <= alertas.LARGO_MAX_MENSAJE


def test_cooldown_300s_por_dispositivo(con, tmp_path, cfg):
    """2ª decision del mismo dispositivo dentro de 300 s -> 'cooldown'; luego envia."""
    _insertar_imagen(
        con, tmp_path, decision_ts_ms=AHORA - 1_000, ts_ms=AHORA - 6_000, hash_char="a"
    )
    _insertar_imagen(
        con, tmp_path, decision_ts_ms=AHORA, ts_ms=AHORA - 5_000, hash_char="b"
    )
    puente = PuenteFalso()

    primera = _pasada(cfg, con, puente=puente)

    estados = {f["estado"] for f in _alertas(con)}
    assert primera.enviadas == 1
    assert primera.cooldowns == 1
    assert "cooldown" in estados
    assert len(puente.envios) == 1
    bloqueada = [f for f in _alertas(con) if f["estado"] == "cooldown"][0]
    assert bloqueada["motivo"] == alertas.MOTIVO_COOLDOWN
    assert int(bloqueada["intentos"]) == 0

    # Pasada siguiente 301 s despues: el cooldown ya expiro -> se envia.
    segunda = alertas.ejecutar_pasada(
        cfg, ahora=AHORA + 301_000, cliente_puente=puente
    )
    assert segunda.enviadas == 1
    assert len(puente.envios) == 2
    assert all(f["estado"] == "enviada" for f in _alertas(con))


def test_cooldown_es_por_dispositivo(con, tmp_path, cfg):
    """El cooldown de un dispositivo NO frena a otro (§17.7)."""
    _insertar_imagen(con, tmp_path, device_id=DEV_A, hash_char="a")
    _insertar_imagen(con, tmp_path, device_id=DEV_B, hash_char="b")
    puente = PuenteFalso()

    resumen = _pasada(cfg, con, puente=puente)

    assert resumen.enviadas == 2
    assert {f["estado"] for f in _alertas(con)} == {"enviada"}
    assert {f["device_id"] for f in _alertas(con)} == {DEV_A, DEV_B}


def test_tope_por_hora(con, tmp_path, cfg):
    """``AULASENSE_WA_MAX_HORA=1``: la segunda alerta NO se envia (queda pendiente)."""
    cfg_tope = replace(cfg, max_hora=1)
    _insertar_imagen(
        con, tmp_path, device_id=DEV_A, decision_ts_ms=AHORA - 1_000, hash_char="a"
    )
    _insertar_imagen(
        con, tmp_path, device_id=DEV_B, decision_ts_ms=AHORA, hash_char="b"
    )
    puente = PuenteFalso()

    resumen = _pasada(cfg_tope, con, puente=puente)

    assert resumen.tope == "hora"
    assert resumen.enviadas == 1
    assert len(puente.envios) == 1
    estados = sorted(f["estado"] for f in _alertas(con))
    assert estados == ["enviada", "pendiente"]


def test_reintentos_hasta_max_intentos(con, tmp_path, cfg):
    """Fallo del puente: 'error' con ``intentos`` acotado por MAX_INTENTOS."""
    cfg_reintentos = replace(cfg, max_intentos=2, reintento_s=0)
    _insertar_imagen(con, tmp_path)
    puente = PuenteFalso(fallo=True, motivo="puente_no_responde")

    primera = _pasada(cfg_reintentos, con, puente=puente)
    assert primera.errores == 1
    fila = _alertas(con)[0]
    assert fila["estado"] == "error"
    assert int(fila["intentos"]) == 1
    assert fila["motivo"] == "puente_no_responde"

    segunda = alertas.ejecutar_pasada(
        cfg_reintentos, ahora=AHORA + 1_000, cliente_puente=puente
    )
    assert segunda.errores == 1
    fila = _alertas(con)[0]
    assert int(fila["intentos"]) == 2
    assert fila["motivo"] == alertas.MOTIVO_INTENTOS  # agotado

    # Tercera pasada: NO se reintenta (intentos == max) y no hay envio nuevo.
    tercera = alertas.ejecutar_pasada(
        cfg_reintentos, ahora=AHORA + 2_000, cliente_puente=puente
    )
    assert tercera.errores == 0
    assert len(puente.envios) == 2
    assert int(_alertas(con)[0]["intentos"]) == 2


def test_backoff_lineal_entre_reintentos(con, tmp_path, cfg):
    """Con ``AULASENSE_WA_REINTENTO_S=30`` la pasada inmediata NO reintenta."""
    cfg_backoff = replace(cfg, max_intentos=3, reintento_s=30)
    _insertar_imagen(con, tmp_path)
    puente = PuenteFalso(fallo=True)

    _pasada(cfg_backoff, con, puente=puente)
    segunda = alertas.ejecutar_pasada(
        cfg_backoff, ahora=AHORA + 1_000, cliente_puente=puente
    )

    assert segunda.esperando == 1
    assert len(puente.envios) == 1
    assert int(_alertas(con)[0]["intentos"]) == 1

    # 31 s despues el backoff (30 s x 1 intento) ya permite el segundo intento.
    segunda_ok = alertas.ejecutar_pasada(
        cfg_backoff, ahora=AHORA + 31_000, cliente_puente=puente
    )
    assert segunda_ok.errores == 1
    assert len(puente.envios) == 2
    assert int(_alertas(con)[0]["intentos"]) == 2

    # Lineal x intentos: con 2 intentos hechos la espera es 60 s, no 30 s.
    bloqueada = alertas.ejecutar_pasada(
        cfg_backoff, ahora=AHORA + 31_000 + 59_000, cliente_puente=puente
    )
    assert bloqueada.esperando == 1
    assert len(puente.envios) == 2

    tercera = alertas.ejecutar_pasada(
        cfg_backoff, ahora=AHORA + 31_000 + 61_000, cliente_puente=puente
    )
    assert tercera.errores == 1
    assert len(puente.envios) == 3


def test_destino_invalido_marca_omitida(con, tmp_path, cfg):
    """422 ``destino_invalido``/``sin_destino``: se descarta con motivo (omitida)."""
    _insertar_imagen(con, tmp_path)
    puente = PuenteFalso(fallo=True, motivo=puente_cliente.MOTIVO_SIN_DESTINO)

    resumen = _pasada(cfg, con, puente=puente)

    fila = _alertas(con)[0]
    assert fila["estado"] == "omitida"
    assert fila["motivo"] == puente_cliente.MOTIVO_SIN_DESTINO
    assert int(fila["intentos"]) == 1
    assert resumen.omitidas == 1


def test_puente_caido_no_propaga_excepcion(con, tmp_path, cfg):
    """Si ``salud()`` falla, el worker sigue y registra el fallo por alerta."""
    _insertar_imagen(con, tmp_path)

    class PuenteCaido(PuenteFalso):
        def salud(self):
            self.saludes += 1
            return puente_cliente.ResultadoPuente(
                ok=False, motivo=puente_cliente.MOTIVO_PUENTE_CAIDO
            )

    puente = PuenteCaido(fallo=True, motivo=puente_cliente.MOTIVO_PUENTE_CAIDO)
    resumen = _pasada(cfg, con, puente=puente)

    assert resumen.errores == 1
    assert _alertas(con)[0]["estado"] == "error"


# ------------------------------------------------------------------------------
# Dedupe permanente, foto ausente y parada
# ------------------------------------------------------------------------------
def test_unique_imagen_id_impide_duplicados(con, tmp_path, cfg):
    """``UNIQUE(imagen_id)``: una imagen se evalua UNA sola vez, aunque se repita."""
    imagen_id = _insertar_imagen(con, tmp_path)
    puente = PuenteFalso()

    _pasada(cfg, con, puente=puente)
    assert len(_alertas(con)) == 1

    # Segunda pasada: ni reinsercion ni reenvio (estado 'enviada' ya dedupea)...
    segunda = alertas.ejecutar_pasada(
        cfg, ahora=AHORA + 60_000, cliente_puente=puente
    )
    assert segunda.candidatas == 0
    assert len(puente.envios) == 1

    # ...y el INSERT OR IGNORE directo (dos instancias) tampoco crea fila.
    nuevas = alertas.registrar_candidatas(con, cfg, ahora=AHORA + 60_000)
    assert nuevas == 0
    assert len([f for f in _alertas(con) if f["imagen_id"] == imagen_id]) == 1

    # Dos INSERT explicitos para la misma imagen: el segundo es rechazado.
    with pytest.raises(sqlite3.IntegrityError):
        con.execute(
            "INSERT INTO alertas_whatsapp (ts_ms, device_id, imagen_id) "
            "VALUES (?, ?, ?)",
            (AHORA, DEV_A, imagen_id),
        )
        con.commit()
    con.rollback()


def test_foto_purgada_alerta_en_texto_solo(con, tmp_path, cfg):
    """Foto purgada: la alerta NO se pierde, va en texto con ``motivo='sin_foto'``."""
    _insertar_imagen(con, tmp_path, purgada=1)
    puente = PuenteFalso()

    resumen = _pasada(cfg, con, puente=puente)

    fila = _alertas(con)[0]
    assert fila["estado"] == "enviada"
    assert fila["motivo"] == alertas.MOTIVO_SIN_FOTO
    assert puente.envios[0]["imagen_b64"] is None
    assert "Foto: NO disponible (sin_foto)" in puente.envios[0]["texto"]
    assert resumen.sin_foto == 1
    assert resumen.enviadas == 1


def test_foto_ausente_en_disco_alerta_en_texto_solo(con, tmp_path, cfg):
    """Fichero inexistente (no purgado): tambien texto solo, no se pierde la alerta."""
    imagen_id = _insertar_imagen(con, tmp_path, con_foto=False)
    puente = PuenteFalso()

    _pasada(cfg, con, puente=puente)

    fila = _alertas(con)[0]
    assert fila["imagen_id"] == imagen_id
    assert fila["estado"] == "enviada"
    assert fila["motivo"] == alertas.MOTIVO_SIN_FOTO
    assert puente.envios[0]["imagen_b64"] is None


def test_bandera_de_parada_corta_la_pasada(con, tmp_path, cfg):
    """``--stop`` (fichero centinela) detiene la pasada sin enviar nada."""
    _insertar_imagen(con, tmp_path)
    cfg_bandera = replace(cfg, bandera_stop=tmp_path / "wa_stop.flag")
    cfg_bandera.bandera_stop.write_text("stop\n", encoding="utf-8")
    puente = PuenteFalso()

    resumen = alertas.ejecutar_pasada(cfg_bandera, ahora=AHORA, cliente_puente=puente)

    assert resumen.parada == "bandera"
    assert puente.envios == []
    assert not cfg_bandera.bandera_stop.exists()  # la bandera se consume


# ------------------------------------------------------------------------------
# Secretos: ni numero completo ni token (D-F28-5)
# ------------------------------------------------------------------------------
def test_destino_mask_sin_numero_completo(con, tmp_path, cfg, capsys):
    """Aunque el puente devuelva el numero COMPLETO, solo se persiste ``***3456``."""
    _insertar_imagen(con, tmp_path)
    puente = PuenteFalso(mask=NUMERO_COMPLETO)  # puente "filtrador" a proposito

    alertas.ejecutar_pasada(cfg, ahora=AHORA, cliente_puente=puente)
    capturado = capsys.readouterr()

    fila = _alertas(con)[0]
    assert fila["destino_mask"] == "***3456"
    volcado = json.dumps(_alertas(con), ensure_ascii=False, default=str)
    assert NUMERO_COMPLETO not in volcado
    assert "600123456" not in volcado
    assert NUMERO_COMPLETO not in capturado.err
    assert NUMERO_COMPLETO not in capturado.out
    # El mensaje tampoco lleva el numero (solo device_id y la escena).
    assert NUMERO_COMPLETO not in puente.envios[0]["texto"]
    assert "600123456" not in puente.envios[0]["texto"]


def test_enmascarar_solo_deja_cuatro_digitos():
    """``enmascarar`` es la unica via de la mascara y es idempotente."""
    assert puente_cliente.enmascarar(NUMERO_COMPLETO) == "***3456"
    assert puente_cliente.enmascarar("+34 600 123 456") == "***3456"
    assert puente_cliente.enmascarar("***3456") == "***3456"
    assert puente_cliente.enmascarar("") is None
    assert puente_cliente.enmascarar(None) is None


def test_worker_no_lee_env_destino(con, tmp_path, cfg, monkeypatch):
    """El numero lo resuelve el puente: tenerlo en el entorno no cambia NADA.

    El worker no lo lee, no lo envia (el cuerpo de ``POST /enviar`` no lleva
    ``destino``) y no lo persiste (solo ``destino_mask``).
    """
    monkeypatch.setenv("AULASENSE_WA_DESTINO", NUMERO_COMPLETO)
    _insertar_imagen(con, tmp_path)
    puente = PuenteFalso(mask="***4567")

    alertas.ejecutar_pasada(cfg, ahora=AHORA, cliente_puente=puente)

    assert not hasattr(alertas, "VAR_DESTINO")
    envio = puente.envios[0]
    assert "destino" not in envio  # el cuerpo lo resuelve el puente
    assert NUMERO_COMPLETO not in envio["texto"]
    assert "600123456" not in envio["texto"]
    assert _alertas(con)[0]["destino_mask"] == "***4567"


# ------------------------------------------------------------------------------
# Esquema, import sin Node y CLI
# ------------------------------------------------------------------------------
def test_verificar_esquema_sin_f28(tmp_path):
    """DB sin migrar F28 -> ``ErrorEsquema`` (el CLI devuelve 3)."""
    ruta = tmp_path / "vieja.db"
    conexion = sqlite3.connect(str(ruta))
    conexion.execute(
        "CREATE TABLE imagenes (id INTEGER PRIMARY KEY, device_id TEXT, ts_ms INTEGER, "
        "ruta TEXT, hash_sha256 TEXT, tamano_bytes INTEGER)"
    )
    conexion.commit()
    try:
        with pytest.raises(alertas.ErrorEsquema):
            alertas.verificar_esquema(conexion)
    finally:
        conexion.close()


def test_import_sin_node(tmp_path):
    """``python -c 'from whatsapp import alertas'`` funciona sin Node instalado."""
    resultado = subprocess.run(
        [sys.executable, "-c", "from whatsapp import alertas; print(alertas.UMBRAL_DEFECTO)"],
        cwd=str(_SERVER),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert resultado.returncode == 0, resultado.stderr
    assert "0.6" in resultado.stdout


def _cargar_cli():
    """Carga ``tools/wa_alertas.py`` por ruta (tools/ no es paquete)."""
    ruta = ROOT / "tools" / "wa_alertas.py"
    spec = importlib.util.spec_from_file_location("wa_alertas_aula", ruta)
    assert spec is not None and spec.loader is not None
    modulo = importlib.util.module_from_spec(spec)
    sys.modules["wa_alertas_aula"] = modulo
    spec.loader.exec_module(modulo)
    return modulo


def test_cli_codigos_de_salida(con, tmp_path, cfg, monkeypatch, capsys):
    """CLI: 2 sin accion, 0 con --stop/idle, 3 con DB sin migrar F28."""
    cli = _cargar_cli()
    bandera = tmp_path / "wa_stop_cli.flag"
    monkeypatch.setenv("AULASENSE_WA_STOP_FILE", str(bandera))

    assert cli.main([]) == 2

    assert cli.main(["--stop"]) == 0
    assert bandera.exists()
    bandera.unlink()

    # Idle honesto (ACTIVADO distinto de 'y'): exit 0 sin tocar la BD.
    monkeypatch.setenv("AULASENSE_WA_ACTIVADO", "n")
    assert (
        cli.main(
            [
                "--once",
                "--db",
                str(tmp_path / "aulasense.db"),
                "--datos",
                str(tmp_path),
            ]
        )
        == 0
    )
    salida = capsys.readouterr()
    assert '"idle": true' in salida.out

    # DB sin migrar F28 -> 3.
    monkeypatch.setenv("AULASENSE_WA_ACTIVADO", "y")
    vieja = sqlite3.connect(str(tmp_path / "vieja.db"))
    vieja.execute(
        "CREATE TABLE imagenes (id INTEGER PRIMARY KEY, device_id TEXT, ts_ms INTEGER, "
        "ruta TEXT, hash_sha256 TEXT, tamano_bytes INTEGER)"
    )
    vieja.commit()
    vieja.close()
    assert (
        cli.main(["--once", "--db", str(tmp_path / "vieja.db"), "--datos", str(tmp_path)])
        == 3
    )


def test_resumen_pasada_serializable(con, tmp_path, cfg):
    """``ResumenPasadaAlertas.a_dict()`` no lleva secretos y es JSON valido."""
    _insertar_imagen(con, tmp_path)
    resumen = _pasada(cfg, con, puente=PuenteFalso())
    datos = json.loads(json.dumps(resumen.a_dict(), ensure_ascii=False))
    assert datos["enviadas"] == 1
    assert datos["destino_mask"] == "***4567"
    assert NUMERO_COMPLETO not in json.dumps(datos)