"""Tests F27-g: decisión ÚNICA de clef por imagen (orden del dueño 2026-12-01).

Pipeline: foto → UNA llamada clef (con imagen, preguntas completas de decisión)
→ si dice IMAGEN_DEGRADADA (o la API no decodifica la foto), decisión guardada y
gemma NUNCA se llama → si dice otra etiqueta, la decisión YA está guardada y
gemma describe la evidencia. NUNCA una segunda llamada clef por imagen.

La API SIEMPRE se mockea (ningún test toca la red). Datos sintéticos (permiso
del dueño).
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]  # aulasense/
_SERVER = ROOT / "server"
if str(_SERVER) not in sys.path:
    sys.path.insert(0, str(_SERVER))

from ingesta import esquema  # noqa: E402
from vision import clef, cliente  # noqa: E402

CLAVE_OR = "sk-or-PRUEBA-f27g-no-real"
DEVID = "0123456789abcdef"
JPEG_MINIMO = b"\xff\xd8\xff\xe0" + b"\x00" * 40 + b"\xff\xd9"


def _crear_db(tmp_path: Path) -> Path:
    """DB temporal con el esquema F25+F26+F27+F28+clef_uso (replica test_clef_f26)."""
    db = tmp_path / "aulasense.db"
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
        for _nombre, ddl in esquema.COLUMNAS_F27_IMAGENES:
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


def _imagen(db: Path, tmp_path: Path) -> int:
    """Imagen 'procesando' con JPEG válido en disco (como la deja el worker)."""
    ruta = tmp_path / "imagenes" / DEVID / "unica.jpg"
    ruta.parent.mkdir(parents=True, exist_ok=True)
    ruta.write_bytes(JPEG_MINIMO)
    con = sqlite3.connect(db)
    try:
        cursor = con.execute(
            "INSERT INTO imagenes (device_id, ts_ms, ruta, hash_sha256, tamano_bytes, "
            "origen, vision_estado, decision_estado) VALUES (?, 1, ?, ?, ?, 'real', "
            "'procesando', 'pendiente')",
            (DEVID, str(ruta.relative_to(tmp_path)), "h-unica", len(JPEG_MINIMO)),
        )
        con.commit()
        return int(cursor.lastrowid)
    finally:
        con.close()


def _respuestas_clef(choice="PERSONAS_SENTADAS", confidence=0.91, cubre=0.95,
                     score=1.6, refusal=False) -> dict:
    """Body de la decisions API (mismo shape que test_clef_f26.respuestas_clef)."""
    if refusal:
        answers = {"decision": {"type": "refusal"}}
    else:
        answers = {
            "decision": {"type": "choice", "choice": choice, "confidence": confidence},
            "noul_cubre": {"type": "noul", "noul": cubre},
            "noul_calidad": {"type": "noul", "noul": 0.9},
            "score_actividad": {"type": "score", "score": score},
        }
    return {
        "answers": answers,
        "usage": {"input_tokens": 400, "output_tokens": 120, "cost": 3e-5},
    }


@pytest.fixture(autouse=True)
def _entorno(tmp_path, monkeypatch):
    """Key OpenRouter en env + decisión única activa + aislamiento .env."""
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", CLAVE_OR)
    monkeypatch.delenv("AULASENSE_ENV_RAIZ", raising=False)
    monkeypatch.delenv("AULASENSE_CLAVES_ENV", raising=False)
    monkeypatch.delenv("AULASENSE_CLEF_UNICA", raising=False)
    yield


def test_decision_unica_degradada_guarda_y_salta_gemma(tmp_path, monkeypatch):
    """Clef dice IMAGEN_DEGRADADA → decisión guardada, vision 'omitido', sin gemma."""
    db = _crear_db(tmp_path)
    imagen_id = _imagen(db, tmp_path)
    monkeypatch.setenv("AULASENSE_DB", str(db))
    monkeypatch.setenv("AULASENSE_DATOS_DIR", str(tmp_path))

    cuerpo = _respuestas_clef(choice="IMAGEN_DEGRADADA", confidence=0.88)

    def _post(url, headers=None, **kwargs):
        return type("R", (), {
            "status_code": 200, "text": json.dumps(cuerpo), "headers": {},
            "json": lambda self: cuerpo,
        })()

    monkeypatch.setattr(clef.requests, "post", _post)

    cfg = cliente.construir_config(db=str(db), datos=str(tmp_path))
    con = sqlite3.connect(str(db))
    con.row_factory = sqlite3.Row
    try:
        omitir = cliente._decision_clef_unica(cfg, con, JPEG_MINIMO, imagen_id=imagen_id)
        con.commit()
        fila = con.execute(
            "SELECT vision_estado, decision_estado, decision_etiqueta, decision_modelo, "
            "vision_motivo FROM imagenes WHERE id = ?", (imagen_id,)
        ).fetchone()
    finally:
        con.close()

    assert omitir is True
    assert fila["vision_estado"] == "omitido"
    assert fila["decision_estado"] == "hecho"
    assert fila["decision_etiqueta"] == "IMAGEN_DEGRADADA"
    assert fila["decision_modelo"] == "cloudflare/clef-flash"
    assert "degradada" in fila["vision_motivo"]


def test_decision_unica_otra_etiqueta_guarda_y_sigue_a_gemma(tmp_path, monkeypatch):
    """Clef decide CIRCULACION → decisión 'hecho' YA guardada y gemma describe."""
    db = _crear_db(tmp_path)
    imagen_id = _imagen(db, tmp_path)
    monkeypatch.setenv("AULASENSE_DB", str(db))
    monkeypatch.setenv("AULASENSE_DATOS_DIR", str(tmp_path))

    cuerpo = _respuestas_clef(choice="CIRCULACION", confidence=0.83)

    def _post(url, headers=None, **kwargs):
        return type("R", (), {
            "status_code": 200, "text": json.dumps(cuerpo), "headers": {},
            "json": lambda self: cuerpo,
        })()

    monkeypatch.setattr(clef.requests, "post", _post)

    cfg = cliente.construir_config(db=str(db), datos=str(tmp_path))
    con = sqlite3.connect(str(db))
    con.row_factory = sqlite3.Row
    try:
        omitir = cliente._decision_clef_unica(cfg, con, JPEG_MINIMO, imagen_id=imagen_id)
        con.commit()
        fila = con.execute(
            "SELECT vision_estado, decision_estado, decision_etiqueta, "
            "decision_modelo FROM imagenes WHERE id = ?", (imagen_id,)
        ).fetchone()
    finally:
        con.close()

    assert omitir is False  # gemma SÍ describe
    assert fila["vision_estado"] == "procesando"  # sigue su curso normal
    assert fila["decision_estado"] == "hecho"  # decisión YA guardada
    assert fila["decision_etiqueta"] == "CIRCULACION"
    assert fila["decision_modelo"] == "cloudflare/clef-flash"


def test_decision_unica_api_no_decodifica_local(tmp_path, monkeypatch):
    """400 'could not decode image' → IMAGEN_DEGRADADA local, 0 credits, sin gemma."""
    db = _crear_db(tmp_path)
    imagen_id = _imagen(db, tmp_path)
    monkeypatch.setenv("AULASENSE_DB", str(db))
    monkeypatch.setenv("AULASENSE_DATOS_DIR", str(tmp_path))

    def _post(url, headers=None, **kwargs):
        return type("R", (), {
            "status_code": 400,
            "text": '{"error":{"message":"could not decode image: broken data stream"}}',
            "headers": {}, "json": lambda self: {},
        })()

    monkeypatch.setattr(clef.requests, "post", _post)

    cfg = cliente.construir_config(db=str(db), datos=str(tmp_path))
    con = sqlite3.connect(str(db))
    con.row_factory = sqlite3.Row
    try:
        omitir = cliente._decision_clef_unica(cfg, con, JPEG_MINIMO, imagen_id=imagen_id)
        con.commit()
        fila = con.execute(
            "SELECT vision_estado, decision_estado, decision_etiqueta, decision_modelo, "
            "decision_tokens FROM imagenes WHERE id = ?", (imagen_id,)
        ).fetchone()
    finally:
        con.close()

    assert omitir is True
    assert fila["vision_estado"] == "omitido"
    assert fila["decision_etiqueta"] == "IMAGEN_DEGRADADA"
    assert fila["decision_modelo"] == "local"
    assert fila["decision_tokens"] == 0


def test_decision_unica_fallo_api_queda_pendiente(tmp_path, monkeypatch):
    """503 agotado → fail-open: decisión 'pendiente' (worker Clef la recogerá)."""
    db = _crear_db(tmp_path)
    imagen_id = _imagen(db, tmp_path)
    monkeypatch.setenv("AULASENSE_DB", str(db))
    monkeypatch.setenv("AULASENSE_DATOS_DIR", str(tmp_path))

    def _post(url, headers=None, **kwargs):
        return type("R", (), {"status_code": 503, "text": "caido", "headers": {}})()

    monkeypatch.setattr(clef.requests, "post", _post)
    monkeypatch.setattr(clef, "_dormir", lambda s: None)

    cfg = cliente.construir_config(db=str(db), datos=str(tmp_path))
    con = sqlite3.connect(str(db))
    con.row_factory = sqlite3.Row
    try:
        omitir = cliente._decision_clef_unica(cfg, con, JPEG_MINIMO, imagen_id=imagen_id)
        fila = con.execute(
            "SELECT vision_estado, decision_estado FROM imagenes WHERE id = ?",
            (imagen_id,),
        ).fetchone()
    finally:
        con.close()

    assert omitir is False  # gemma describe (fail-open)
    assert fila["decision_estado"] == "pendiente"  # el worker Clef la recogerá


def test_decision_unica_flag_off_y_sin_key_fall_open(tmp_path, monkeypatch):
    """Flag en 0 o sin key → False (la imagen sigue a gemma, camino clásico)."""
    db = _crear_db(tmp_path)
    imagen_id = _imagen(db, tmp_path)
    monkeypatch.setenv("AULASENSE_DB", str(db))
    monkeypatch.setenv("AULASENSE_DATOS_DIR", str(tmp_path))

    cfg = cliente.construir_config(db=str(db), datos=str(tmp_path))
    con = sqlite3.connect(str(db))
    try:
        monkeypatch.setenv("AULASENSE_CLEF_UNICA", "0")
        assert cliente._decision_clef_unica(cfg, con, JPEG_MINIMO, imagen_id=imagen_id) is False
        monkeypatch.setenv("AULASENSE_CLEF_UNICA", "1")
        monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
        assert cliente._decision_clef_unica(cfg, con, JPEG_MINIMO, imagen_id=imagen_id) is False
    finally:
        con.close()
