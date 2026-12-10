"""Tests F27: adaptador OpenRouter de vision + expansion semantica de busqueda.

Parte A — ``cliente.resolver_clave`` resuelve ``OPENROUTER_API_KEY`` (sk-or-)
como UNICA fuente de la key (enmienda Gemma 4, 2026-12-10): entorno del
proceso -> .env raiz (canonico F26) -> claves/.env (retro). La cadena de
vision es de UN elemento (el modelo configurado, sin modelos de reserva).

Parte B — ``clef_busqueda``: expansion de la consulta con clef-flash (1 llamada,
N preguntas noul sobre vocabulario del aula), topes persistentes en clef_uso,
cache TTL y fail-open. La API alpha SIEMPRE se mockea: NINGUN test toca la red
(patron test_clef_f26). Datos sinteticos de prueba (permiso del dueño).
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest
import requests

ROOT = Path(__file__).resolve().parents[2]  # aulasense/
_SERVER = ROOT / "server"
if str(_SERVER) not in sys.path:
    sys.path.insert(0, str(_SERVER))

from ingesta import esquema  # noqa: E402
from vision import clef, clef_busqueda, cliente  # noqa: E402

CLAVE_OR = "sk-or-PRUEBA-f27-no-real"
CLAVE_OR_RAIZ = "sk-or-PRUEBA-f27-raiz-no-real"


# ------------------------------------------------------------------------------
# Parte A — resolucion de la key (OpenRouter, fuente unica)
# ------------------------------------------------------------------------------
def test_clave_openrouter_desde_env(tmp_path, monkeypatch):
    """OPENROUTER_API_KEY del entorno -> tipo openrouter, base OpenRouter."""
    monkeypatch.setenv("OPENROUTER_API_KEY", CLAVE_OR)

    clave = cliente.resolver_clave(
        env_path=tmp_path / "raiz.env", claves_path=tmp_path / "claves" / ".env"
    )

    assert clave.tipo == "openrouter"
    assert clave.origen == "env:openrouter"
    assert clave.base_url == cliente.BASE_OPENROUTER
    assert CLAVE_OR not in clave.descripcion_segura


def test_clave_openrouter_desde_env_raiz(tmp_path, monkeypatch):
    """Sin key en el entorno: OPENROUTER del .env raiz (canonico F26)."""
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    raiz = tmp_path / "raiz.env"
    raiz.write_text(f"OPENROUTER_API_KEY={CLAVE_OR}\n", encoding="utf-8")

    clave = cliente.resolver_clave(env_path=raiz, claves_path=tmp_path / "claves" / ".env")

    assert clave.tipo == "openrouter"
    assert clave.origen == ".env:openrouter"
    assert clave.base_url == cliente.BASE_OPENROUTER


def test_openrouter_unica_fuente_env_gana_sobre_env_raiz(tmp_path, monkeypatch):
    """OpenRouter es la UNICA fuente de key (enmienda Gemma 4): con la clave
    presente en el entorno Y en el .env raiz gana el entorno (origen
    'env:openrouter'); el tipo es siempre 'openrouter', la base la de
    OpenRouter y el valor NUNCA se imprime."""
    monkeypatch.setenv("OPENROUTER_API_KEY", CLAVE_OR)
    raiz = tmp_path / "raiz.env"
    raiz.write_text(f"OPENROUTER_API_KEY={CLAVE_OR_RAIZ}\n", encoding="utf-8")

    clave = cliente.resolver_clave(env_path=raiz, claves_path=tmp_path / "claves" / ".env")

    assert clave.tipo == "openrouter"
    assert clave.origen == "env:openrouter"
    assert clave.base_url == cliente.BASE_OPENROUTER
    assert clave.valor == CLAVE_OR  # la del entorno manda sobre la del .env raiz
    assert CLAVE_OR not in clave.descripcion_segura


def test_cadena_de_un_solo_modelo_pide_solo_el_configurado(tmp_path, monkeypatch):
    """La cadena de vision es de UN elemento (D-A, enmienda Gemma 4): solo se
    pide el modelo configurado; agotados los reintentos la llamada falla
    honesta (ok=False) SIN cambiar de modelo."""
    db = _crear_db_clef(tmp_path)
    monkeypatch.setenv("AULASENSE_DB", str(db))
    monkeypatch.setenv("OPENROUTER_API_KEY", CLAVE_OR)
    cfg = cliente.construir_config(db=str(db), modelo="modelo-de-prueba-f27")
    clave = cliente.Clave(CLAVE_OR, "openrouter", "prueba")

    modelos_pedidos: list[str] = []

    class _Fake:
        status_code = 429  # agota cada intento sin exito

        headers = {}
        text = "{}"

        def json(self):  # pragma: no cover - no llega
            return {}

    def _captura(url, headers=None, json=None, timeout=None):
        modelos_pedidos.append(json["model"])
        return _Fake()

    monkeypatch.setattr(cliente.requests, "post", _captura)
    monkeypatch.setattr(cliente, "_dormir", lambda s: None)

    respuesta = cliente.llamar_vision(cfg, clave, "data:image/jpeg;base64,xx")

    assert respuesta.ok is False
    assert cfg.cadena == ("modelo-de-prueba-f27",)  # cadena de UN elemento
    assert modelos_pedidos  # hubo reintentos...
    assert set(modelos_pedidos) == {"modelo-de-prueba-f27"}  # ...del MISMO modelo


def test_hint_contenido_error_y_finish_reason():
    cuerpo_error = {"error": {"message": "moderation flagged the image"}}
    assert "moderation flagged" in cliente._hint_contenido(cuerpo_error)
    cuerpo_vacio = {"choices": [{"message": {"content": ""}, "finish_reason": "content_filter"}]}
    assert "content_filter" in cliente._hint_contenido(cuerpo_vacio)
    assert cliente._hint_contenido({}) == ""


# ------------------------------------------------------------------------------
# Parte B — clef_busqueda (payload, parseo, fail-open, topes)
# ------------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _cache_limpio():
    clef_busqueda._CACHE.clear()
    yield
    clef_busqueda._CACHE.clear()


def _cuerpo_clef(valores: dict[str, float], refusal: set[str] | None = None) -> dict:
    refusal = refusal or set()
    answers = {}
    for clave_rel, valor in valores.items():
        if clave_rel in refusal:
            answers[clave_rel] = {"type": "refusal"}
        else:
            answers[clave_rel] = {"type": "noul", "noul": valor}
    return {
        "answers": answers,
        "usage": {"input_tokens": 100, "output_tokens": 20, "cost": 1e-5},
    }


def test_construir_payload_omite_terminos_ya_en_la_consulta():
    payload = clef_busqueda.construir_payload("aula vacia con movimiento", "cloudflare/clef-flash")

    assert payload["model"] == "cloudflare/clef-flash"
    assert payload["state"] == {"consulta": "aula vacia con movimiento"}
    indices_pedidos = {int(k.split("_")[1]) for k in payload["questions"]}
    vocabulario = clef_busqueda.VOCABULARIO_AULA
    pedidos = {vocabulario[i] for i in indices_pedidos}
    assert "aula vacia" not in pedidos  # ya está en la consulta: no se re-pregunta
    assert "movimiento" not in pedidos
    assert all(q["type"] == "noul" for q in payload["questions"].values())


def test_parsear_terminos_umbral_refusal_y_cap():
    cuerpo = _cuerpo_clef(
        {
            "rel_0": 0.9,   # pizarra
            "rel_2": 0.1,   # pantalla: bajo el umbral
            "rel_4": 0.8,   # estudiante
        },
        refusal={"rel_3"},
    )
    terminos, tokens, coste = clef_busqueda.parsear_terminos(cuerpo, "cloudflare/clef-flash")

    vocabulario = clef_busqueda.VOCABULARIO_AULA
    assert terminos == (vocabulario[0], vocabulario[4])
    assert tokens == 120
    assert coste == pytest.approx(1e-5)


def test_expandir_consulta_ok_registra_uso(tmp_path, monkeypatch):
    db = _crear_db_clef(tmp_path)
    monkeypatch.setenv("AULASENSE_DB", str(db))
    monkeypatch.setattr(
        clef, "clave_api", lambda: cliente.Clave(CLAVE_OR, "openrouter", "prueba")
    )
    monkeypatch.setattr(
        clef_busqueda,
        "_llamar",
        lambda cfg, key, payload: _cuerpo_clef(
            {f"rel_{i}": 0.9 for i in (0, 3)}  # pizarra, estudiante
        ),
    )

    resultado = clef_busqueda.expandir_consulta("alguien escribe en el pizarron")

    assert resultado.origen == "clef"
    assert resultado.terminos == (
        clef_busqueda.VOCABULARIO_AULA[0],
        clef_busqueda.VOCABULARIO_AULA[3],
    )
    con = sqlite3.connect(db)
    try:
        filas = con.execute(
            "SELECT modelo, detalle, exito FROM clef_uso WHERE detalle='busqueda'"
        ).fetchall()
    finally:
        con.close()
    assert len(filas) == 1 and filas[0][1] == "busqueda" and filas[0][2] == 1


def test_expandir_consulta_cache_no_rellama(tmp_path, monkeypatch):
    db = _crear_db_clef(tmp_path)
    monkeypatch.setenv("AULASENSE_DB", str(db))
    monkeypatch.setattr(
        clef, "clave_api", lambda: cliente.Clave(CLAVE_OR, "openrouter", "prueba")
    )
    llamadas = []
    original = clef_busqueda._llamar

    def _contando(cfg, key, payload):
        llamadas.append(payload)
        return _cuerpo_clef({"rel_0": 0.9})

    monkeypatch.setattr(clef_busqueda, "_llamar", _contando)

    primera = clef_busqueda.expandir_consulta("proyector encendido")
    segunda = clef_busqueda.expandir_consulta("Proyector   encendido")

    assert len(llamadas) == 1
    assert primera.origen == "clef"
    assert segunda.origen == "cache"
    assert segunda.terminos == primera.terminos


def test_expandir_consulta_sin_key_es_literal(tmp_path, monkeypatch):
    monkeypatch.setenv("AULASENSE_DB", str(_crear_db_clef(tmp_path)))
    monkeypatch.setattr(clef, "clave_api", lambda: cliente.Clave("", "vacia", "ausente"))

    resultado = clef_busqueda.expandir_consulta("pizarron")

    assert resultado.origen == "sin_key"
    assert resultado.terminos == ()


def test_expandir_consulta_tope_no_llama_api(tmp_path, monkeypatch):
    monkeypatch.setenv("AULASENSE_DB", str(_crear_db_clef(tmp_path)))
    monkeypatch.setattr(
        clef, "clave_api", lambda: cliente.Clave(CLAVE_OR, "openrouter", "prueba")
    )
    monkeypatch.setattr(clef, "tope_actual", lambda con, cfg, ahora=None: "hora")

    resultado = clef_busqueda.expandir_consulta("pizarron")

    assert resultado.origen == "tope"
    assert resultado.terminos == ()


def test_llamar_fail_open_sin_red(tmp_path, monkeypatch):
    db = _crear_db_clef(tmp_path)
    monkeypatch.setenv("AULASENSE_DB", str(db))
    monkeypatch.setattr(
        clef, "clave_api", lambda: cliente.Clave(CLAVE_OR, "openrouter", "prueba")
    )
    cfg = clef.construir_config(db=str(db))

    def _red_rota(*a, **k):
        raise requests.exceptions.ConnectionError("sin red")

    monkeypatch.setattr(clef_busqueda.requests, "post", _red_rota)
    monkeypatch.setattr(clef_busqueda.time, "sleep", lambda s: None)

    assert clef_busqueda._llamar(cfg, CLAVE_OR, {}) == {}


# ------------------------------------------------------------------------------
# Parte C — endpoint /api/imagenes con expansion (flag opt-in, fail-open)
# ------------------------------------------------------------------------------
@pytest.fixture()
def galeria(tmp_path, monkeypatch, credenciales_tmp, iniciar_sesion):
    """Client logueado con DB y datos temporales (copia local del fixture de
    test_dashboard: las fixtures no cruzan modulos sin conftest)."""
    datos = tmp_path / "datos"
    datos.mkdir()
    monkeypatch.setenv("AULASENSE_DB", str(tmp_path / "aulasense_galeria.db"))
    monkeypatch.setenv("AULASENSE_DATOS_DIR", str(datos))
    monkeypatch.delenv("AULASENSE_ORIGINS_EXTRA", raising=False)

    from fastapi.testclient import TestClient

    from dashboard.app import app

    with TestClient(app) as cliente_dash:
        iniciar_sesion(cliente_dash, credenciales_tmp["password"])
        assert cliente_dash.get("/api/resumen").status_code == 200
        yield cliente_dash, datos


def test_busqueda_expandida_encuentra_por_termino_relacionado(galeria, monkeypatch):
    cliente_dash, datos = galeria
    import test_dashboard  # pytest agrega server/tests al path (sin __init__)

    test_dashboard._insertar_imagen(
        datos,
        descripcion="persona al frente junto a la pantalla del proyector",
        etiquetas="pantalla",
        vision_estado="hecho",
    )
    test_dashboard._insertar_imagen(
        datos,
        descripcion="aula con sillas vacias",
        etiquetas="sillas",
        vision_estado="hecho",
    )
    monkeypatch.setenv("AULASENSE_BUSCAR_EXPANDIR", "1")
    monkeypatch.setattr(
        clef_busqueda, "expandir_consulta", lambda q: clef_busqueda.ResultadoExpansion(
            ("pantalla",), "clef"
        )
    )

    respuesta = cliente_dash.get("/api/imagenes", params={"q": "proyector encendido"})

    assert respuesta.status_code == 200
    filas = respuesta.json()["filas"]
    assert len(filas) == 1  # la fila "pantalla del proyector" casa con ambos términos
    assert "pantalla" in filas[0]["descripcion"]


def test_busqueda_sin_flag_se_mantiene_literal(galeria, monkeypatch):
    cliente_dash, datos = galeria
    import test_dashboard  # pytest agrega server/tests al path (sin __init__)

    test_dashboard._insertar_imagen(
        datos,
        descripcion="persona al frente junto a la pantalla",
        vision_estado="hecho",
    )
    monkeypatch.delenv("AULASENSE_BUSCAR_EXPANDIR", raising=False)

    respuesta = cliente_dash.get("/api/imagenes", params={"q": "proyector"})

    assert respuesta.status_code == 200
    assert respuesta.json()["filas"] == []


def test_busqueda_expansion_rota_es_fail_open(galeria, monkeypatch):
    cliente_dash, datos = galeria
    import test_dashboard  # pytest agrega server/tests al path (sin __init__)

    test_dashboard._insertar_imagen(
        datos,
        descripcion="persona caminando cerca del pizarron",
        vision_estado="hecho",
    )
    monkeypatch.setenv("AULASENSE_BUSCAR_EXPANDIR", "1")

    def _explota(q):
        raise RuntimeError("API caida")

    monkeypatch.setattr(clef_busqueda, "expandir_consulta", _explota)

    respuesta = cliente_dash.get("/api/imagenes", params={"q": "pizarron"})

    assert respuesta.status_code == 200
    assert len(respuesta.json()["filas"]) == 1  # busqueda literal intacta


# ------------------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------------------
def _crear_db_clef(tmp_path: Path) -> Path:
    """DB temporal con esquema F25 + F26 + F28 + clef_uso (replica test_clef_f26)."""
    db = tmp_path / "aulasense_clef_busqueda.db"
    con = sqlite3.connect(db)
    try:
        con.execute(
            "CREATE TABLE imagenes (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "device_id TEXT NOT NULL, ts_ms INTEGER NOT NULL, ruta TEXT NOT NULL, "
            "hash_sha256 TEXT NOT NULL, tamano_bytes INTEGER NOT NULL, "
            "ancho INTEGER, alto INTEGER, evento_id INTEGER, ia_persona INTEGER, "
            "ia_score REAL, imagen_purgada INTEGER NOT NULL DEFAULT 0, "
            "origen TEXT NOT NULL DEFAULT 'real', recibido_en TEXT)"
        )
        for _nombre, ddl in esquema.COLUMNAS_F25_IMAGENES:
            con.execute(f"ALTER TABLE imagenes ADD COLUMN {ddl}")
        for _nombre, ddl in esquema.COLUMNAS_F26_IMAGENES:
            con.execute(f"ALTER TABLE imagenes ADD COLUMN {ddl}")
        for _nombre, ddl in esquema.COLUMNAS_F28_IMAGENES:  # F28: decision_peligro
            con.execute(f"ALTER TABLE imagenes ADD COLUMN {ddl}")
        con.execute(
            "CREATE TABLE vision_uso (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "ts_ms INTEGER NOT NULL, imagen_id INTEGER REFERENCES imagenes(id), "
            "modelo TEXT NOT NULL, tokens_in INTEGER, tokens_out INTEGER, "
            "modo TEXT NOT NULL CHECK(modo IN ('A','B')), "
            "resultado TEXT NOT NULL CHECK(resultado IN ('hecho','error','tope')))"
        )
        con.executescript(esquema._DDL_CLEF_USO)
        con.commit()
    finally:
        con.close()
    return db
