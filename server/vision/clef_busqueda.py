"""Expansión semántica de la búsqueda de la galería con clef-flash (F27).

Nueva función de Clef en el proyecto (pedido del dueño, 2026-11-30): la búsqueda
§9.3 es LIKE literal sobre ``descripcion``/``etiquetas``; esta capa amplía la
frase del usuario a términos relacionados del dominio aula ANTES del LIKE, para
que ``q=pizarron`` también encuentre descripciones que dicen "pizarra" o
"persona al frente del salón".

Diseño (reglas AGENTS 13/16):
* **Una sola llamada** por consulta nueva: la API alpha de Clef acepta N
  preguntas ``noul`` por petición, así que el vocabulario del dominio viaja
  entero en un payload (modelo barato ``cloudflare/clef-flash``, texto→texto).
* **Opt-in**: ``AULASENSE_BUSCAR_EXPANDIR=1``. Sin key, con tope agotado o ante
  cualquier error, la búsqueda funciona EXACTAMENTE igual que antes (regla 13:
  el dashboard completo funciona sin IA).
* **Rate limits + auditoría**: la llamada cuenta en ``clef_uso`` con los mismos
  topes persistentes del decision worker (``tope_actual``/``registrar_uso``).
* **Cache en memoria** (TTL 10 min, máx 128 entradas): repetir una consulta no
  vuelve a gastar Credits.
* Fail-open total: cualquier fallo → sin términos → búsqueda literal.
"""
from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass
from typing import Any

import requests

from . import clef

TTL_CACHE_MS = 10 * 60_000
MAX_CACHE = 128
UMBRAL_NOUL = 0.5
MAX_TERMINOS = 6
MAX_Q_CHARS = 120

# Vocabulario del dominio aula (español, minúsculas): candidatos a expansión.
# Se filtran los que ya son substring de la consulta: no expandir "pizarron"
# con "pizarron".
VOCABULARIO_AULA: tuple[str, ...] = (
    "pizarra",
    "proyector",
    "pantalla",
    "profesor",
    "estudiante",
    "persona caminando",
    "persona sentada",
    "grupo de personas",
    "sillas",
    "mesas",
    "escritorio",
    "mochila",
    "puerta",
    "ventana",
    "pasillo",
    "aula vacia",
    "clase",
    "presentacion",
    "proyeccion",
    "computadora",
    "libros",
    "cuadernos",
    "movimiento",
    "de pie",
    "borrosa",
    "oscura",
    "encuadre parcial",
    "zona de paso",
)

_CLAVE_CACHE = threading.Lock()
_CACHE: dict[str, tuple[int, tuple[str, ...]]] = {}


@dataclass(frozen=True)
class ResultadoExpansion:
    """Términos expandidos + auditoría de la llamada (sin secretos)."""

    terminos: tuple[str, ...]
    origen: str  # "clef" | "sin_key" | "tope" | "error" | "cache" | "vacio"
    tokens: int | None = None
    coste_usd: float | None = None


def expansion_activa() -> bool:
    """``AULASENSE_BUSCAR_EXPANDIR=1`` (opt-in; default OFF = búsqueda literal)."""
    return os.environ.get("AULASENSE_BUSCAR_EXPANDIR", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _cache_get(clave: str, ahora: int) -> tuple[str, ...] | None:
    with _CLAVE_CACHE:
        entrada = _CACHE.get(clave)
        if entrada and ahora - entrada[0] < TTL_CACHE_MS:
            return entrada[1]
    return None


def _cache_put(clave: str, ahora: int, terminos: tuple[str, ...]) -> None:
    with _CLAVE_CACHE:
        if len(_CACHE) >= MAX_CACHE:
            for k in sorted(_CACHE, key=lambda k: _CACHE[k][0])[: len(_CACHE) // 2]:
                _CACHE.pop(k, None)
        _CACHE[clave] = (ahora, terminos)


def _limpiar(q: str) -> str:
    """Normaliza la consulta: recortada, minúscula, sin caracteres de control."""
    return re.sub(r"\s+", " ", (q or "").strip().lower())[:MAX_Q_CHARS]


def construir_payload(q: str, modelo: str) -> dict[str, Any]:
    """Payload de decisions API: 1 llamada, N preguntas noul (una por término)."""
    preguntas: dict[str, Any] = {}
    for i, termino in enumerate(VOCABULARIO_AULA):
        if termino in _limpiar(q):
            continue
        preguntas[f"rel_{i}"] = {
            "type": "noul",
            "instructions": (
                f"Para la búsqueda de fotos de aula «{q}», ¿el término «{termino}» "
                "describiría el MISMO tipo de escena o una muy relacionada? "
                "Responde 1.0 solo si ayuda claramente a encontrar fotos parecidas."
            ),
        }
    return {
        "model": modelo,
        "state": {"consulta": q},
        "questions": preguntas,
    }


def parsear_terminos(
    cuerpo: dict[str, Any], modelo: str
) -> tuple[tuple[str, ...], int | None, float | None]:
    """Answers noul → términos con score >= UMBRAL_NOUL (orden del vocabulario)."""
    answers = cuerpo.get("answers")
    if not isinstance(answers, dict):
        return (), None, None
    elegidos: list[str] = []
    for i, termino in enumerate(VOCABULARIO_AULA):
        respuesta = answers.get(f"rel_{i}")
        if not isinstance(respuesta, dict) or respuesta.get("type") == "refusal":
            continue
        valor = clef._float(respuesta.get("noul"))
        if valor is not None and valor >= UMBRAL_NOUL:
            elegidos.append(termino)
    tokens, coste = clef._usage(cuerpo)
    return tuple(elegidos[:MAX_TERMINOS]), tokens, coste


def expandir_consulta(q: str) -> ResultadoExpansion:
    """Terminología expandida para ``q`` o vacía si toca buscar literal."""
    consulta = _limpiar(q)
    if len(consulta) < 3:
        return ResultadoExpansion((), "vacio")
    ahora = clef.ahora_ms()
    cacheado = _cache_get(consulta, ahora)
    if cacheado is not None:
        return ResultadoExpansion(cacheado, "cache")

    cfg = clef.construir_config()
    clave = clef.clave_api()
    if clave.tipo == "vacia":
        return ResultadoExpansion((), "sin_key")

    con = clef.abrir_db(cfg)
    try:
        tope = clef.tope_actual(con, cfg)
        if tope is not None:
            return ResultadoExpansion((), "tope")
        payload = construir_payload(consulta, cfg.modelo_flash)
        cuerpo = _llamar(cfg, clave.valor, payload)
        terminos, tokens, coste = parsear_terminos(cuerpo or {}, cfg.modelo_flash)
        clef.registrar_uso(
            con,
            device_id=None,
            imagen_id=None,
            modelo=cfg.modelo_flash,
            tokens=tokens,
            coste_usd=coste,
            exito=1 if terminos else 0,
            detalle="busqueda",
        )
        if not terminos:
            return ResultadoExpansion((), "error")
        _cache_put(consulta, ahora, terminos)
        return ResultadoExpansion(terminos, "clef", tokens=tokens, coste_usd=coste)
    finally:
        con.close()


def _llamar(cfg: clef.ConfigClef, api_key: str, payload: dict[str, Any]) -> dict[str, Any]:
    """POST decisions API, 1 reintento para 429/5xx/red, fail-open (dict vacío)."""
    cabeceras = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    for intento in range(2):
        try:
            respuesta = requests.post(
                clef.URL_DECISIONES,
                headers=cabeceras,
                json=payload,
                timeout=cfg.timeout_s,
            )
        except requests.RequestException:
            return {}
        estado = int(getattr(respuesta, "status_code", 0) or 0)
        if estado == 200:
            try:
                cuerpo = respuesta.json()
                return cuerpo if isinstance(cuerpo, dict) else {}
            except ValueError:
                return {}
        if estado in (429, 500, 502, 503, 504) and intento == 0:
            time.sleep(2.0)
            continue
        return {}
    return {}
