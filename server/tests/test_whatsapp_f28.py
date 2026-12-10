"""Tests de los endpoints `/api/whatsapp/*` y del panel WhatsApp (SPEC §17.5/§17.9).

F28-6. El navegador NUNCA habla con el puente Node: todo pasa por el proxy
autenticado del dashboard. Por eso aquí se prueba:

- 200 con sesión / 401 sin sesión en los **10** endpoints (el 401 lo pone el
  middleware global `guardia_sesion`, que NO se relaja);
- puente caído (mock que lanza) ⇒ **200 con estado `sin-dato`**, jamás 500;
- `422` con E.164 inválido y `403` con Origin no permitido;
- `GET /api/whatsapp/alertas` lee la tabla de forma DEFENSIVA (tabla ausente ⇒
  `filas: []` + `esquema_f28: false`);
- el check `whatsapp` de `/api/salud` con sus 5 estados, sin número ni token;
- panel `data-tab="whatsapp"` presente UNA vez y **cero `innerHTML`** en app.js.

El puente se mockea (`monkeypatch.setattr(dash, "_puente_peticion", ...)`) para
que la suite corra siempre, sin Node; el E2E real contra `127.0.0.1:8105` hace
SKIP limpio si el puerto no responde (F28-8).
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

DEVID = "0123456789abcdef"
DESTINO = "+34600123456"  # número de EJEMPLO (jamás uno real)
MASCARA = "***3456"
TOKEN_FALSO = "token-de-prueba-no-real"

# Los 10 endpoints del contrato §17.5 (método exacto) + cuerpo mínimo válido.
ENDPOINTS: tuple[tuple[str, str, dict[str, Any] | None], ...] = (
    ("GET", "/api/whatsapp/estado", None),
    ("POST", "/api/whatsapp/vincular", {"password": "__PASSWORD__"}),
    ("GET", "/api/whatsapp/qr", None),
    ("POST", "/api/whatsapp/desvincular", {"password": "__PASSWORD__"}),
    ("GET", "/api/whatsapp/destino", None),
    ("PUT", "/api/whatsapp/destino", {"destino": DESTINO}),
    ("DELETE", "/api/whatsapp/destino", None),
    ("POST", "/api/whatsapp/prueba", {}),
    ("GET", "/api/whatsapp/alertas", None),
    ("GET", "/api/whatsapp/pruebas", None),
)


# ------------------------------------------------------------------------------
# Fixtures (patrón de test_salud_f26.py: DB temporal + login REAL)
# ------------------------------------------------------------------------------
@pytest.fixture()
def wa(tmp_path, monkeypatch, credenciales_tmp, iniciar_sesion):
    """``(cliente_logueado, password)`` sobre una DB temporal del dashboard."""
    datos = tmp_path / "datos"
    datos.mkdir()
    monkeypatch.setenv("AULASENSE_DB", str(tmp_path / "aulasense_wa.db"))
    monkeypatch.setenv("AULASENSE_DATOS_DIR", str(datos))
    monkeypatch.delenv("AULASENSE_ORIGINS_EXTRA", raising=False)
    for clave in (
        "AULASENSE_WA_ACTIVADO",
        "AULASENSE_WA_DESTINO",
        "AULASENSE_WA_TOKEN",
        "AULASENSE_WA_URL",
        "AULASENSE_WA_UMBRAL_PELIGRO",
        "AULASENSE_WA_COOLDOWN_S",
        "AULASENSE_WA_MAX_HORA",
    ):
        monkeypatch.delenv(clave, raising=False)

    from fastapi.testclient import TestClient

    from dashboard.app import app

    with TestClient(app) as cliente:
        iniciar_sesion(cliente, credenciales_tmp["password"])
        assert cliente.get("/api/resumen").status_code == 200
        yield cliente, credenciales_tmp["password"]


@pytest.fixture()
def wa_sin_sesion(tmp_path, monkeypatch, credenciales_tmp):
    """TestClient SIN login: el 401 lo debe poner el middleware de sesión."""
    datos = tmp_path / "datos"
    datos.mkdir()
    monkeypatch.setenv("AULASENSE_DB", str(tmp_path / "aulasense_wa_pdte.db"))
    monkeypatch.setenv("AULASENSE_DATOS_DIR", str(datos))

    from fastapi.testclient import TestClient

    from dashboard.app import app

    with TestClient(app) as cliente:
        yield cliente


# ------------------------------------------------------------------------------
# Dobles del puente (nunca red real: la suite corre sin Node)
# ------------------------------------------------------------------------------
def respuesta(status: int = 200, datos: dict | None = None, error: str | None = None) -> dict:
    """Forma EXACTA de ``_puente_peticion`` (ok/status/datos/error)."""
    return {
        "ok": 200 <= status < 300,
        "status": status,
        "datos": datos or {},
        "error": error,
    }


def puente_sano(extra: dict[tuple[str, str], dict] | None = None) -> dict[tuple[str, str], dict]:
    """Respuestas del puente sano por (método, ruta) del contrato §17.4.

    ``extra`` sustituye o añade rutas concretas (p. ej. un 409 del puente).
    """
    base: dict[tuple[str, str], dict] = {
        ("GET", "/salud"): respuesta(datos={
            "ok": True, "node": "24.23.0", "baileys": "7.1.0", "estado": "conectado",
            "qr_disponible": False, "vinculado": True, "destino_mask": MASCARA,
            "uptime_s": 120, "ultimo_envio_ms": 1_760_000_000_000,
            "errores_recientes": [],
        }),
        ("POST", "/vincular"): respuesta(datos={"ok": True, "ventana_s": 120}),
        ("GET", "/qr"): respuesta(datos={
            "qr_data_url": "data:image/png;base64,AAAA", "generado_ms": 1, "expira_en_s": 60,
        }),
        ("POST", "/desvincular"): respuesta(datos={"ok": True}),
        ("GET", "/config"): respuesta(datos={"destino": DESTINO, "origen": "env"}),
        ("PUT", "/config"): respuesta(datos={"ok": True, "destino": DESTINO, "origen": "override"}),
        ("DELETE", "/config/destino"): respuesta(datos={"ok": True, "destino": DESTINO, "origen": "env"}),
        ("POST", "/enviar-prueba"): respuesta(datos={
            "ok": True, "mensaje_id": "ABC123", "enviado_ms": 1_760_000_000_000,
        }),
        ("GET", "/pruebas"): respuesta(datos={
            "items": [{"ts_ms": 1_760_000_000_000, "ok": True, "mensaje_id": "ABC123", "error": None}],
        }),
    }
    if extra:
        base.update(extra)
    return base


def instalar_puente(monkeypatch, respuestas: dict[tuple[str, str], dict]) -> list[tuple]:
    """Sustituye ``_puente_peticion`` y devuelve la traza de llamadas."""
    from dashboard import app as dash

    llamadas: list[tuple] = []

    def _fake(metodo: str, ruta: str, cuerpo=None, timeout: float = 5.0) -> dict:
        llamadas.append((metodo, ruta, cuerpo, timeout))
        return respuestas.get((metodo, ruta), respuesta(404, {"error": "no_mockeado"}))

    monkeypatch.setattr(dash, "_puente_peticion", _fake)
    return llamadas


def puente_caido(monkeypatch) -> None:
    """Mock que LANZA: el proxy debe degradar a ``sin-dato`` (nunca propagar)."""
    from dashboard import app as dash

    def _boom(*_args, **_kwargs):
        raise OSError("puente caído (simulado)")

    monkeypatch.setattr(dash, "_puente_peticion", _boom)


def _con() -> sqlite3.Connection:
    con = sqlite3.connect(os.environ["AULASENSE_DB"])
    con.row_factory = sqlite3.Row
    return con


def _ejecutar(sql: str, params: tuple = ()) -> None:
    con = _con()
    try:
        con.execute(sql, params)
        con.commit()
    finally:
        con.close()


def _crear_tablas_f28() -> None:
    """DDL mínimo de §17.3 (en producción lo aplica ``ingesta/esquema.py``)."""
    _ejecutar(
        "CREATE TABLE IF NOT EXISTS alertas_whatsapp ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT, ts_ms INTEGER NOT NULL,"
        " device_id TEXT NOT NULL, imagen_id INTEGER NOT NULL, imagen_ts_ms INTEGER,"
        " estado TEXT NOT NULL DEFAULT 'pendiente', intentos INTEGER NOT NULL DEFAULT 0,"
        " enviado_ms INTEGER, peligro REAL, umbral REAL, etiqueta TEXT, mensaje_id TEXT,"
        " motivo TEXT, destino_mask TEXT, detalle TEXT)"
    )
    columnas = {f[1] for f in _con().execute("PRAGMA table_info(imagenes)")}
    if "decision_peligro" not in columnas:
        _ejecutar("ALTER TABLE imagenes ADD COLUMN decision_peligro REAL")


def _peticion(cliente, metodo: str, ruta: str, cuerpo: dict | None, password: str):
    datos = None
    if cuerpo is not None:
        datos = dict(cuerpo)
        if datos.get("password") == "__PASSWORD__":
            datos["password"] = password
    kwargs: dict[str, Any] = {}
    if datos is not None:
        kwargs["json"] = datos
    return cliente.request(metodo, ruta, **kwargs)


# ------------------------------------------------------------------------------
# Criterio de término: 200 con sesión / 401 sin sesión en los 10 endpoints
# ------------------------------------------------------------------------------
@pytest.mark.parametrize("metodo,ruta,cuerpo", ENDPOINTS)
def test_endpoint_sin_sesion_da_401(wa_sin_sesion, metodo, ruta, cuerpo):
    respuesta_http = wa_sin_sesion.request(metodo, ruta, json=cuerpo if cuerpo else None)
    assert respuesta_http.status_code == 401, respuesta_http.text
    assert respuesta_http.json()["detail"] == "sesión requerida"


@pytest.mark.parametrize("metodo,ruta,cuerpo", ENDPOINTS)
def test_endpoint_con_sesion_da_200(wa, monkeypatch, metodo, ruta, cuerpo):
    cliente, password = wa
    instalar_puente(monkeypatch, puente_sano())
    respuesta_http = _peticion(cliente, metodo, ruta, cuerpo, password)
    assert respuesta_http.status_code == 200, respuesta_http.text


# ------------------------------------------------------------------------------
# Puente caído ⇒ 200 con estado sin-dato (nunca 500, nunca excepción al navegador)
# ------------------------------------------------------------------------------
def test_puente_caido_degrada_a_sin_dato(wa, monkeypatch):
    cliente, password = wa
    puente_caido(monkeypatch)

    estado = cliente.get("/api/whatsapp/estado")
    assert estado.status_code == 200
    assert estado.json()["puente"]["estado"] == "sin-dato"
    assert estado.json()["puente"]["motivo"] == "puente no responde"
    assert estado.json()["alertas_recientes"] == []

    destino = cliente.get("/api/whatsapp/destino")
    assert destino.status_code == 200
    assert destino.json()["estado"] == "sin-dato"
    assert destino.json()["destino"] is None

    qr = cliente.get("/api/whatsapp/qr")
    assert qr.status_code == 200
    assert qr.json()["qr_data_url"] is None
    assert qr.json()["estado"] == "sin-dato"

    pruebas = cliente.get("/api/whatsapp/pruebas")
    assert pruebas.status_code == 200
    assert pruebas.json()["items"] == []
    assert pruebas.json()["estado"] == "sin-dato"

    vincular = cliente.post("/api/whatsapp/vincular", json={"password": password})
    assert vincular.status_code == 200
    assert vincular.json()["ok"] is False
    assert vincular.json()["estado"] == "sin-dato"

    desvincular = cliente.post("/api/whatsapp/desvincular", json={"password": password})
    assert desvincular.status_code == 200
    assert desvincular.json()["estado"] == "sin-dato"

    prueba = cliente.post("/api/whatsapp/prueba", json={})
    assert prueba.status_code == 200
    assert prueba.json()["estado"] == "sin-dato"

    guardar = cliente.put("/api/whatsapp/destino", json={"destino": DESTINO})
    assert guardar.status_code == 200
    assert guardar.json()["estado"] == "sin-dato"

    borrar = cliente.delete("/api/whatsapp/destino")
    assert borrar.status_code == 200
    assert borrar.json()["estado"] == "sin-dato"

    # /api/salud sigue en 200 y el check degrada, sin romper el semáforo.
    salud = cliente.get("/api/salud")
    assert salud.status_code == 200


# ------------------------------------------------------------------------------
# Validación E.164 en Python (422) y normalización antes de hablar con el puente
# ------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "valor",
    ["", "123", "abc", "+0123456789", "123456", "+3460012345678901", "34.600.123.456"],
)
def test_destino_e164_invalido_422(wa, monkeypatch, valor):
    cliente, _password = wa
    instalar_puente(monkeypatch, puente_sano())
    respuesta_http = cliente.put("/api/whatsapp/destino", json={"destino": valor})
    assert respuesta_http.status_code == 422, respuesta_http.text
    assert respuesta_http.json()["detail"] == "E.164 inválido"


@pytest.mark.parametrize(
    "entrada,esperado",
    [
        ("+34 600-123-456", DESTINO),
        ("34600123456", DESTINO),
        ("(34) 600 123 456", "+34600123456"),
    ],
)
def test_destino_e164_valido_se_normaliza_y_enmascara(wa, monkeypatch, entrada, esperado):
    cliente, _password = wa
    llamadas = instalar_puente(monkeypatch, puente_sano())
    respuesta_http = cliente.put("/api/whatsapp/destino", json={"destino": entrada})
    assert respuesta_http.status_code == 200, respuesta_http.text
    cuerpo = respuesta_http.json()
    assert cuerpo["destino_mask"] == MASCARA
    assert cuerpo["destino"] == MASCARA  # el número completo NO vuelve al navegador
    enviado = next(c for c in llamadas if c[0] == "PUT" and c[1] == "/config")
    assert enviado[2] == {"destino": esperado}  # normalizado a +<dígitos>


def test_destino_get_nunca_devuelve_el_numero_completo(wa, monkeypatch):
    cliente, _ = wa
    instalar_puente(monkeypatch, puente_sano())
    cuerpo = cliente.get("/api/whatsapp/destino").json()
    assert cuerpo["destino"] == MASCARA
    assert cuerpo["destino_mask"] == MASCARA
    assert DESTINO not in json.dumps(cuerpo)
    assert "600123456" not in json.dumps(cuerpo)


# ------------------------------------------------------------------------------
# Origin guard en los POST/PUT/DELETE con efecto externo (403)
# ------------------------------------------------------------------------------
@pytest.mark.parametrize("metodo,ruta,cuerpo", ENDPOINTS)
def test_origin_no_permitido_da_403_en_los_de_efecto_externo(
    wa, monkeypatch, metodo, ruta, cuerpo
):
    if metodo == "GET":
        pytest.skip("los GET no llevan Origin guard (solo sesión, SPEC §17.5)")
    cliente, password = wa
    instalar_puente(monkeypatch, puente_sano())
    datos = None
    if cuerpo is not None:
        datos = dict(cuerpo)
        if datos.get("password") == "__PASSWORD__":
            datos["password"] = password
    respuesta_http = cliente.request(
        metodo, ruta, json=datos, headers={"Origin": "https://evil.example"}
    )
    assert respuesta_http.status_code == 403, respuesta_http.text
    assert respuesta_http.json()["detail"] == "Origin no permitido"


def test_origin_permitido_pasa(wa, monkeypatch):
    cliente, password = wa
    instalar_puente(monkeypatch, puente_sano())
    respuesta_http = cliente.post(
        "/api/whatsapp/vincular",
        json={"password": password},
        headers={"Origin": "http://127.0.0.1:8000"},
    )
    assert respuesta_http.status_code == 200
    assert respuesta_http.json()["ventana_s"] == 120


# ------------------------------------------------------------------------------
# Re-autenticación (D-F28-7): password incorrecta ⇒ 403 sin efecto en el puente
# ------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "ruta", ["/api/whatsapp/vincular", "/api/whatsapp/desvincular"]
)
def test_password_incorrecta_403(wa, monkeypatch, ruta):
    cliente, _ = wa
    llamadas = instalar_puente(monkeypatch, puente_sano())
    respuesta_http = cliente.post(ruta, json={"password": "password-que-no-es"})
    assert respuesta_http.status_code == 403
    assert respuesta_http.json()["detail"] == "password incorrecta"
    assert llamadas == []  # no se llegó a llamar al puente


def test_password_correcta_no_crea_sesion_nueva(wa, monkeypatch):
    cliente, password = wa
    instalar_puente(monkeypatch, puente_sano())
    antes = cliente.cookies.get("aulasense_sesion")
    assert cliente.post("/api/whatsapp/vincular", json={"password": password}).status_code == 200
    assert cliente.cookies.get("aulasense_sesion") == antes


# ------------------------------------------------------------------------------
# QR: 409 sin ventana, no-store con ventana, solo data-URL PNG
# ------------------------------------------------------------------------------
def test_qr_sin_ventana_409(wa, monkeypatch):
    cliente, _ = wa
    instalar_puente(
        monkeypatch, puente_sano({("GET", "/qr"): respuesta(409, {"error": "sin_ventana"})})
    )
    respuesta_http = cliente.get("/api/whatsapp/qr")
    assert respuesta_http.status_code == 409
    assert respuesta_http.json()["detail"] == "sin ventana de vinculación"


def test_qr_ya_vinculado_409(wa, monkeypatch):
    cliente, _ = wa
    instalar_puente(
        monkeypatch, puente_sano({("GET", "/qr"): respuesta(409, {"error": "ya_vinculado"})})
    )
    respuesta_http = cliente.get("/api/whatsapp/qr")
    assert respuesta_http.status_code == 409
    assert respuesta_http.json()["detail"] == "ya vinculado"


def test_qr_con_ventana_no_store_y_data_url(wa, monkeypatch):
    cliente, _ = wa
    instalar_puente(monkeypatch, puente_sano())
    respuesta_http = cliente.get("/api/whatsapp/qr")
    assert respuesta_http.status_code == 200
    assert respuesta_http.headers["cache-control"] == "no-store"
    assert respuesta_http.json()["qr_data_url"].startswith("data:image/png;base64,")


def test_qr_raro_del_puente_no_se_reenvia(wa, monkeypatch):
    """El QR es una credencial: solo se reenvía un data-URL PNG (defensa en profundidad)."""
    cliente, _ = wa
    instalar_puente(
        monkeypatch,
        puente_sano({("GET", "/qr"): respuesta(datos={"qr_data_url": "javascript:alert(1)"})}),
    )
    cuerpo = cliente.get("/api/whatsapp/qr").json()
    assert cuerpo["qr_data_url"] is None
    assert cuerpo["estado"] == "sin-dato"


# ------------------------------------------------------------------------------
# Estados del puente que se propagan con su código (409/422), sin 500
# ------------------------------------------------------------------------------
def test_prueba_sin_conexion_409(wa, monkeypatch):
    cliente, _ = wa
    instalar_puente(
        monkeypatch,
        puente_sano({("POST", "/enviar-prueba"): respuesta(409, {"error": "no_conectado"})}),
    )
    respuesta_http = cliente.post("/api/whatsapp/prueba", json={})
    assert respuesta_http.status_code == 409
    assert "no está conectado" in respuesta_http.json()["detail"]


def test_prueba_sin_destino_422(wa, monkeypatch):
    cliente, _ = wa
    instalar_puente(
        monkeypatch,
        puente_sano({("POST", "/enviar-prueba"): respuesta(422, {"error": "sin_destino"})}),
    )
    respuesta_http = cliente.post("/api/whatsapp/prueba", json={})
    assert respuesta_http.status_code == 422
    assert "número destino" in respuesta_http.json()["detail"]


# ------------------------------------------------------------------------------
# GET /api/whatsapp/alertas: lectura defensiva (tabla ausente ⇒ sin-dato)
# ------------------------------------------------------------------------------
def test_alertas_tabla_ausente_degrada(wa):
    cliente, _ = wa
    respuesta_http = cliente.get("/api/whatsapp/alertas")
    assert respuesta_http.status_code == 200
    cuerpo = respuesta_http.json()
    assert cuerpo["filas"] == []
    assert cuerpo["esquema_f28"] is False


def test_alertas_lee_filas_sin_columnas_sensibles(wa):
    cliente, _ = wa
    _crear_tablas_f28()
    _ejecutar(
        "INSERT INTO alertas_whatsapp (ts_ms, device_id, imagen_id, estado, intentos,"
        " enviado_ms, peligro, umbral, etiqueta, motivo, destino_mask, detalle)"
        " VALUES (?, ?, 42, 'enviada', 1, ?, 0.82, 0.6, 'PERSONA_CAIDA', NULL, ?, ?)",
        (1_760_000_000_000, DEVID, 1_760_000_000_100, MASCARA, "detalle interno"),
    )
    cuerpo = cliente.get("/api/whatsapp/alertas?limite=10").json()
    assert cuerpo["esquema_f28"] is True
    assert len(cuerpo["filas"]) == 1
    fila = cuerpo["filas"][0]
    assert fila["estado"] == "enviada"
    assert fila["peligro"] == pytest.approx(0.82)
    assert fila["imagen_id"] == 42
    # Columnas NO públicas: ni la máscara ni el detalle salen al navegador.
    assert "destino_mask" not in fila
    assert "detalle" not in fila


# ------------------------------------------------------------------------------
# Check `whatsapp` en /api/salud (5 estados, sin número ni token)
# ------------------------------------------------------------------------------
def _check_whatsapp(cliente) -> tuple[dict, dict]:
    respuesta_http = cliente.get("/api/salud")
    assert respuesta_http.status_code == 200
    cuerpo = respuesta_http.json()
    check = next(c for c in cuerpo["checks"] if c["id"] == "whatsapp")
    return check, cuerpo


def test_salud_whatsapp_apagado_es_info(wa):
    cliente, _ = wa
    check, cuerpo = _check_whatsapp(cliente)
    assert check["estado"] == "info"
    assert cuerpo["whatsapp"]["activado"] is False
    assert cuerpo["whatsapp"]["destino_mask"] is None


def test_salud_whatsapp_activado_sin_esquema_es_sin_dato(wa, monkeypatch):
    cliente, _ = wa
    monkeypatch.setenv("AULASENSE_WA_ACTIVADO", "y")
    instalar_puente(monkeypatch, puente_sano())
    check, cuerpo = _check_whatsapp(cliente)
    assert check["estado"] == "sin-dato"
    assert "esquema F28" in (check["detalle"] or "")
    assert cuerpo["whatsapp"]["activado"] is True


def test_salud_whatsapp_puente_caido_es_sin_dato(wa, monkeypatch):
    cliente, _ = wa
    _crear_tablas_f28()
    monkeypatch.setenv("AULASENSE_WA_ACTIVADO", "y")
    puente_caido(monkeypatch)
    check, cuerpo = _check_whatsapp(cliente)
    assert check["estado"] == "sin-dato"
    assert cuerpo["whatsapp"]["estado"] == "sin-dato"


@pytest.mark.parametrize(
    "estado_puente,destino,esperado",
    [
        ("conectado", MASCARA, "verde"),
        ("conectando", MASCARA, "warn"),
        ("error", MASCARA, "warn"),
        ("desvinculado", MASCARA, "critico"),
        ("conectado", None, "warn"),
    ],
)
def test_salud_whatsapp_estados(wa, monkeypatch, estado_puente, destino, esperado):
    cliente, _ = wa
    _crear_tablas_f28()
    monkeypatch.setenv("AULASENSE_WA_ACTIVADO", "y")
    instalar_puente(
        monkeypatch,
        puente_sano({
            ("GET", "/salud"): respuesta(datos={
                "ok": True, "estado": estado_puente, "vinculado": estado_puente == "conectado",
                "destino_mask": destino, "uptime_s": 10,
            }),
        }),
    )
    check, cuerpo = _check_whatsapp(cliente)
    assert check["estado"] == esperado, check
    assert cuerpo["whatsapp"]["cooldown_s"] == 300
    assert cuerpo["whatsapp"]["umbral"] == pytest.approx(0.60)


def test_salud_whatsapp_sin_numero_ni_token(wa, monkeypatch):
    cliente, _ = wa
    _crear_tablas_f28()
    monkeypatch.setenv("AULASENSE_WA_ACTIVADO", "y")
    monkeypatch.setenv("AULASENSE_WA_DESTINO", DESTINO)
    monkeypatch.setenv("AULASENSE_WA_TOKEN", TOKEN_FALSO)
    instalar_puente(monkeypatch, puente_sano())
    check, cuerpo = _check_whatsapp(cliente)
    assert check["estado"] == "verde"
    assert cuerpo["whatsapp"]["destino_mask"] == MASCARA
    serializado = json.dumps(cuerpo)
    assert DESTINO not in serializado
    assert "600123456" not in serializado
    assert TOKEN_FALSO not in serializado


# ------------------------------------------------------------------------------
# Panel: pestaña, lista de activarPestana y CERO innerHTML
# ------------------------------------------------------------------------------
def test_panel_whatsapp_tab_unico_y_en_activar_pestana(wa):
    cliente, _ = wa
    html = cliente.get("/").text
    assert html.count('data-tab="whatsapp"') == 1
    assert 'id="tab-whatsapp"' in html
    assert "posible peligro" in html  # framing honesto (§17.6/§17.11)
    assert 'id="tabla-wa-alertas"' in html
    assert 'id="wa-prueba"' in html
    js = cliente.get("/static/app.js").text
    assert '"monitoreo", "reportes", "validacion", "galeria", "whatsapp"' in js
    assert 'if (nombre === "whatsapp") cargarWhatsapp();' in js
    assert "function cargarWhatsapp" in js


def test_app_js_sin_innerhtml(wa):
    """Regla XSS: app.js pinta SOLO con textContent/el() (el assert previo sigue vivo)."""
    cliente, _ = wa
    js = cliente.get("/static/app.js").text
    assert ".innerHTML" not in js
    assert "innerHTML =" not in js
    for numero, linea in enumerate(js.splitlines(), start=1):
        posicion = linea.find("innerHTML")
        if posicion < 0:
            continue
        antes = linea[:posicion]
        en_comentario = ("//" in antes) or antes.strip().startswith(("*", "/*"))
        assert en_comentario, (
            f"app.js:{numero}: innerHTML fuera de un comentario: {linea.strip()!r}"
        )


def test_grep_data_tab_whatsapp_en_el_fichero(wa):
    """Criterio literal del plan: `grep -c 'data-tab="whatsapp"'` = 1."""
    html = (SERVER_DIR / "dashboard" / "static" / "index.html").read_text(encoding="utf-8")
    assert html.count('data-tab="whatsapp"') == 1


# ------------------------------------------------------------------------------
# E2E real contra el puente: SKIP limpio si 127.0.0.1:8105 no responde
# ------------------------------------------------------------------------------
def _puerto_abierto(host: str = "127.0.0.1", puerto: int = 8105, timeout: float = 0.3) -> bool:
    try:
        with socket.create_connection((host, puerto), timeout=timeout):
            return True
    except OSError:
        return False


@pytest.mark.skipif(
    not _puerto_abierto(),
    reason="puente WhatsApp 127.0.0.1:8105 no responde (E2E real en F28-8)",
)
def test_puente_real_responde_sin_filtrar_secretos(wa):
    cliente, _ = wa
    respuesta_http = cliente.get("/api/whatsapp/estado")
    assert respuesta_http.status_code == 200
    puente = respuesta_http.json()["puente"]
    assert puente["estado"] in ("conectado", "conectando", "desvinculado", "error")
    token = (os.environ.get("AULASENSE_WA_TOKEN") or "").strip()
    if token:
        assert token not in json.dumps(respuesta_http.json())
    assert cliente.get("/api/whatsapp/pruebas").status_code == 200