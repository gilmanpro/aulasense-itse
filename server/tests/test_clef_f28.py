"""Tests F28-4: pregunta ‘noul_peligro’ en la MISMA llamada a clef-flash y
persistencia de ‘decision_peligro’ (SPEC §17.1; fail-closed SPEC §17.2).

Cubren el contrato del que F28-4 es responsable en ‘server/vision/clef.py’:
5 preguntas en ‘construir_questions()’, parseo tolerante de ‘noul_peligro’
(una ausencia NUNCA invalida la decision de aula: ‘ok’ intacto + ‘peligro=None’),
escritura de ‘decision_peligro’ en ‘_guardar_decision’ y exigencia de la columna
en ‘verificar_esquema’.

La API alpha de OpenRouter SIEMPRE se mockea (monkeypatch de ‘clef.requests.post’):
NINGUN test llama a la red ni gasta Credits. La verificacion real de que
clef-flash acepta la 5ª pregunta con un valor numerico (gate S-F28-2) la hace
el orquestador con UNA sola llamada (Paso 0), nunca esta suite.

El DDL se construye IMPORTANDO las constantes canonicas de
‘server/ingesta/esquema.py’ (COLUMNAS_F25/F26/F28, _DDL_CLEF_USO): el test
replica la migracion que aplicaria la ingesta, sin divergencia posible.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]  # aulasense/
_SERVER = ROOT / "server"
if str(_SERVER) not in sys.path:
    sys.path.insert(0, str(_SERVER))

from ingesta import esquema  # noqa: E402  (constantes canonicas del DDL F28)
from vision import clef  # noqa: E402

CLAVE_PRUEBA = "sk-or-PRUEBA-f28-4-no-real"
DEVID = "0123456789abcdef"

# Centinela: el cuerpo de respuesta se construye SIN la clave noul_peligro.
AUSENTE = object()

DDL_IMAGENES_BASE = """
CREATE TABLE imagenes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  device_id TEXT NOT NULL,
  ts_ms INTEGER NOT NULL,
  ruta TEXT NOT NULL,
  hash_sha256 TEXT NOT NULL,
  tamano_bytes INTEGER NOT NULL,
  ancho INTEGER, alto INTEGER,
  evento_id INTEGER,
  ia_persona INTEGER, ia_score REAL,
  imagen_purgada INTEGER NOT NULL DEFAULT 0,
  origen TEXT NOT NULL DEFAULT 'real',
  recibido_en TEXT NOT NULL DEFAULT '2026-11-17 00:00:00'
);
"""


def _crear_db(tmp_path: Path, *, con_peligro: bool = True) -> Path:
    """DB temporal con esquema F25 + F26 + (opcional) F28 + clef_uso.

    ‘con_peligro=False’ simula una BD sin migrar F28: ‘verificar_esquema’
    debe fallar honesto pidiendo ‘decision_peligro’.
    """
    db = tmp_path / "aulasense.db"
    con = sqlite3.connect(db)
    try:
        con.executescript(DDL_IMAGENES_BASE)
        for _nombre, ddl in esquema.COLUMNAS_F25_IMAGENES:
            con.execute(f"ALTER TABLE imagenes ADD COLUMN {ddl}")
        for _nombre, ddl in esquema.COLUMNAS_F26_IMAGENES:
            con.execute(f"ALTER TABLE imagenes ADD COLUMN {ddl}")
        if con_peligro:
            for _nombre, ddl in esquema.COLUMNAS_F28_IMAGENES:
                con.execute(f"ALTER TABLE imagenes ADD COLUMN {ddl}")
        con.executescript(esquema._DDL_CLEF_USO)
        con.commit()
    finally:
        con.close()
    return db


def _cfg(tmp_path: Path, db: Path, **overrides) -> clef.ConfigClef:
    base = dict(
        db_path=db,
        datos_dir=tmp_path,
        env_path=tmp_path / "env_inexistente",
        claves_path=tmp_path / "claves_inexistente",
        modelo_flash=clef.MODELO_FLASH_DEFECTO,
        modelo_clef=clef.MODELO_CLEF_DEFECTO,
        umbral_escaldado=0.6,
        max_dia=120,
        max_hora=20,
        limite=10,
        stale_min=30,
        timeout_s=5.0,
        bandera_stop=tmp_path / "clef_stop.flag",
    )
    base.update(overrides)
    return clef.ConfigClef(**base)


def _jpeg_ok() -> bytes:
    """JPEG minimo: con Pillow real de 320x240; sin Pillow, marcadores SOI/EOI."""
    try:
        import io

        from PIL import Image
    except ImportError:  # pragma: no cover
        return b"\xff\xd8\xff\xe0prueba\xff\xd9"
    buffer = io.BytesIO()
    Image.new("RGB", (320, 240), (120, 120, 120)).save(buffer, format="JPEG")
    return buffer.getvalue()


def _imagen(
    db: Path,
    datos: Path,
    *,
    hash_sha256: str = "hash-f28",
    contenido: bytes | None = None,
) -> int:
    """Inserta una fila elegible (vision 'hecho', decision 'pendiente') + JPEG."""
    ruta = f"imagenes/{DEVID}/{hash_sha256}.jpg"
    if contenido is None:
        contenido = _jpeg_ok()
    archivo = datos / ruta
    archivo.parent.mkdir(parents=True, exist_ok=True)
    archivo.write_bytes(contenido)
    con = sqlite3.connect(db)
    try:
        cursor = con.execute(
            "INSERT INTO imagenes (device_id, ts_ms, ruta, hash_sha256, tamano_bytes, "
            "ancho, alto, imagen_purgada, canal, descripcion, etiquetas, vision_estado, "
            "decision_estado) VALUES (?, ?, ?, ?, ?, 320, 240, 0, 'mqtt', ?, ?, 'hecho', "
            "'pendiente')",
            (
                DEVID, 1_700_000_000_000, ruta, hash_sha256, len(contenido),
                "Aula con personas circulando.", "aula, circulacion",
            ),
        )
        con.commit()
        return int(cursor.lastrowid)
    finally:
        con.close()


def _fila(db: Path, imagen_id: int) -> dict:
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    try:
        return dict(con.execute("SELECT * FROM imagenes WHERE id = ?", (imagen_id,)).fetchone())
    finally:
        con.close()


# ------------------------------------------------------------------------------
# Mock de la API alpha (misma forma que test_clef_f26, reducido a lo necesario)
# ------------------------------------------------------------------------------
class FakeResp:
    def __init__(self, status: int = 200, cuerpo: dict | None = None, text: str = ""):
        self.status_code = status
        self._cuerpo = cuerpo
        self.text = text
        self.headers = {}

    def json(self) -> dict:
        if self._cuerpo is None:
            raise ValueError("sin JSON")
        return self._cuerpo


class FakePost:
    """Una respuesta por llamada (se repite la ultima si se agotan)."""

    def __init__(self, *respuestas):
        self.respuestas = list(respuestas)
        self.llamadas: list[dict] = []

    def __call__(self, url, headers=None, json=None, timeout=None, **kwargs):
        self.llamadas.append({"payload": json})
        idx = min(len(self.llamadas) - 1, len(self.respuestas) - 1)
        return self.respuestas[idx]


def cuerpo_respuesta(*, peligro: object = 0.87) -> dict:
    """Cuerpo de la decisions API. ‘peligro=AUSENTE’ = sin clave noul_peligro."""
    answers = {
        "decision": {"type": "choice", "choice": "CIRCULACION", "confidence": 0.9},
        "noul_cubre": {"type": "noul", "noul": 0.9},
        "noul_calidad": {"type": "noul", "noul": 0.9},
        "score_actividad": {"type": "score", "score": 2.0},
    }
    if peligro is not AUSENTE:
        answers["noul_peligro"] = {"type": "noul", "noul": peligro}
    return {
        "answers": answers,
        "usage": {"input_tokens": 100, "output_tokens": 5, "cost": 1e-5},
    }


@pytest.fixture(autouse=True)
def entorno_clef_aislado(tmp_path, monkeypatch):
    """Sin red, sin esperas, sin bandera heredada y sin env real (patron f26)."""
    monkeypatch.setenv("AULASENSE_CLEF_STOP_FILE", str(tmp_path / "clef_stop.flag"))
    for nombre in (
        "OPENROUTER_API_KEY",
        "AULASENSE_CLEF_MAX_DIA",
        "AULASENSE_CLEF_MAX_HORA",
        "AULASENSE_CLEF_MODELO_FLASH",
        "AULASENSE_CLEF_MODELO",
        "AULASENSE_CLEF_UMBRAL_ESCALADO",
        "AULASENSE_CLEF_STALE_MIN",
    ):
        monkeypatch.delenv(nombre, raising=False)
    monkeypatch.setattr(clef, "_dormir", lambda _s: None)
    clef.reiniciar_parada()
    yield
    clef.reiniciar_parada()


# ------------------------------------------------------------------------------
# Parseo de noul_peligro (SPEC 17.1: 'ok' intacto en TODOS los casos)
# ------------------------------------------------------------------------------
def test_parseo_peligro_numerico_puebla_el_campo():
    cuerpo = cuerpo_respuesta(peligro=0.42)
    resultado = clef.parsear_respuesta(cuerpo, "cloudflare/clef-flash")
    assert resultado.ok is True
    assert resultado.peligro == pytest.approx(0.42)
    # el resto de la decision de aula no se resiente
    assert resultado.etiqueta == "CIRCULACION"
    assert resultado.cubre == pytest.approx(0.9)


def test_parseo_peligro_clave_ausente_ok_intacto():
    cuerpo = cuerpo_respuesta()
    del cuerpo["answers"]["noul_peligro"]  # la API no devolvio la pregunta
    resultado = clef.parsear_respuesta(cuerpo, "cloudflare/clef-flash")
    assert resultado.ok is True  # un dato ausente NO es un fallo de decision
    assert resultado.peligro is None
    assert resultado.etiqueta == "CIRCULACION"


def test_parseo_peligro_respuesta_no_dict_es_none():
    cuerpo = cuerpo_respuesta()
    cuerpo["answers"]["noul_peligro"] = "noul"  # no es un dict
    resultado = clef.parsear_respuesta(cuerpo, "cloudflare/clef-flash")
    assert resultado.ok is True
    assert resultado.peligro is None


@pytest.mark.parametrize(
    "valor",
    [
        {"type": "noul", "noul": "alta"},   # no numerico
        {"type": "noul", "noul": None},     # sin valor
        {"type": "noul", "noul": True},     # bool no es probabilidad
        {"type": "noul"},                   # sin la clave 'noul'
        {},                                 # dict vacio
    ],
)
def test_parseo_peligro_noul_invalido_es_none(valor):
    cuerpo = cuerpo_respuesta()
    cuerpo["answers"]["noul_peligro"] = valor
    resultado = clef.parsear_respuesta(cuerpo, "cloudflare/clef-flash")
    assert resultado.ok is True
    assert resultado.peligro is None


def test_parseo_refusal_deja_peligro_none():
    cuerpo = cuerpo_respuesta()
    cuerpo["answers"]["decision"] = {"type": "refusal"}
    resultado = clef.parsear_respuesta(cuerpo, "cloudflare/clef-flash")
    assert resultado.ok is True and resultado.refusal is True
    assert resultado.peligro is None  # el consumidor no alerta (fail-closed)


# ------------------------------------------------------------------------------
# Shape del request (SPEC 17.1): 5 claves, noul sin criteria, anti-inyeccion
# ------------------------------------------------------------------------------
def test_shape_cinco_claves_con_anti_inyeccion():
    preguntas = clef.construir_questions()
    assert set(preguntas) == {
        "decision", "noul_cubre", "noul_calidad", "noul_peligro", "score_actividad",
    }
    peligro = preguntas["noul_peligro"]
    assert peligro["type"] == "noul"
    assert "criteria" not in peligro  # misma forma que noul_calidad (SPEC 17.1)
    # la imagen es entrada no confiable Y esta pregunta dispara una accion
    # externa -> _ANTI_INYECCION obligatoria (SPEC 17.1)
    assert clef._ANTI_INYECCION in peligro["instructions"]
    assert clef._ANTI_INYECCION in preguntas["decision"]["instructions"]
    assert "PELIGRO" in peligro["instructions"]


# ------------------------------------------------------------------------------
# Persistencia: _guardar_decision escribe decision_peligro
# ------------------------------------------------------------------------------
def test_guardar_decision_escribe_decision_peligro(tmp_path):
    db = _crear_db(tmp_path)
    cfg = _cfg(tmp_path, db)
    imagen = _imagen(db, tmp_path)
    con = clef.abrir_db(cfg)
    try:
        clef._guardar_decision(
            con,
            imagen,
            etiqueta="CIRCULACION",
            confianza=0.9,
            modelo="cloudflare/clef-flash",
            ts_ms=clef.ahora_ms(),
            tokens=10,
            cubre=0.8,
            calidad=0.9,
            actividad="alta",
            peligro=0.42,
        )
    finally:
        con.close()
    fila = _fila(db, imagen)
    assert fila["decision_estado"] == "hecho"
    assert fila["decision_peligro"] == pytest.approx(0.42)


def test_pasada_persiste_decision_peligro(tmp_path, monkeypatch):
    db = _crear_db(tmp_path)
    cfg = _cfg(tmp_path, db)
    imagen = _imagen(db, tmp_path)
    post = FakePost(FakeResp(200, cuerpo_respuesta(peligro=0.87)))
    monkeypatch.setattr(clef.requests, "post", post)

    resumen = clef.ejecutar_pasada(cfg, CLAVE_PRUEBA)
    assert resumen.hechas == 1 and resumen.errores == 0
    fila = _fila(db, imagen)
    assert fila["decision_estado"] == "hecho"
    assert fila["decision_etiqueta"] == "CIRCULACION"
    assert fila["decision_peligro"] == pytest.approx(0.87)
    # el payload llevo las 5 preguntas en la misma llamada (coste $0 extra)
    assert set(post.llamadas[0]["payload"]["questions"]) == {
        "decision", "noul_cubre", "noul_calidad", "noul_peligro", "score_actividad",
    }


def test_pasada_sin_clave_peligro_queda_null_ok_intacto(tmp_path, monkeypatch):
    """Sin noul_peligro en la respuesta: decision VALIDA y decision_peligro NULL.

    El consumidor de alertas NO alerta ante NULL (SPEC 17.2, condicion 2): el
    NULL nunca se lee como 'sin peligro' ni como 'con peligro'.
    """
    db = _crear_db(tmp_path)
    cfg = _cfg(tmp_path, db)
    imagen = _imagen(db, tmp_path)
    post = FakePost(FakeResp(200, cuerpo_respuesta(peligro=AUSENTE)))
    monkeypatch.setattr(clef.requests, "post", post)

    resumen = clef.ejecutar_pasada(cfg, CLAVE_PRUEBA)
    assert resumen.hechas == 1 and resumen.errores == 0  # ok intacto
    fila = _fila(db, imagen)
    assert fila["decision_estado"] == "hecho"
    assert fila["decision_etiqueta"] == "CIRCULACION"
    assert fila["decision_peligro"] is None


def test_degradada_local_peligro_null(tmp_path, monkeypatch):
    """Juicio local (modelo='local'): sin probabilidad del modelo -> NULL.

    El consumidor lo excluye igualmente (SPEC 17.2, condiciones 4-5).
    """
    db = _crear_db(tmp_path)
    cfg = _cfg(tmp_path, db)
    imagen = _imagen(db, tmp_path, hash_sha256="rota-f28",
                     contenido=b"\x00\x01\x02sin magic jpeg")
    post = FakePost(FakeResp(200, cuerpo_respuesta()))
    monkeypatch.setattr(clef.requests, "post", post)

    resumen = clef.ejecutar_pasada(cfg, CLAVE_PRUEBA)
    assert post.llamadas == []  # 0 llamadas de API
    fila = _fila(db, imagen)
    assert fila["decision_etiqueta"] == "IMAGEN_DEGRADADA"
    assert fila["decision_modelo"] == "local"
    assert fila["decision_peligro"] is None


# ------------------------------------------------------------------------------
# verificar_esquema exige la columna F28
# ------------------------------------------------------------------------------
def test_verificar_esquema_exige_decision_peligro(tmp_path):
    db = _crear_db(tmp_path, con_peligro=False)  # BD sin migrar F28
    cfg = _cfg(tmp_path, db)
    with pytest.raises(clef.ErrorEsquema) as exc:
        clef.abrir_db(cfg)
    assert "decision_peligro" in str(exc.value)
