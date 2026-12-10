"""Cliente HTTP del puente Node/Baileys (SPEC §17.4) — fase F28-5.

Contrato que consume
--------------------
``POST /enviar`` -> ``200 {ok, mensaje_id, enviado_ms}``; errores tipados
``401`` (token), ``409 {error:"no_conectado"}``, ``413``, ``422
{error:"destino_invalido"|"sin_destino"}``, ``502 {error:"whatsapp"}``. Bearer
``AULASENSE_WA_TOKEN`` en TODAS las rutas (comparado con ``timingSafeEqual`` al
otro lado).

Reglas de este modulo
---------------------
* **Nunca propaga excepciones al worker**: todo fallo (red, timeout, JSON
  corrupto, non-2xx) se traduce a ``ResultadoPuente(ok=False, motivo=...)``.
  El worker decide que hacer con el motivo; un ``raise` aqui tumbaria la pasada
  y perderia alertas de peligro.
* **Timeout obligatorio** en todas las llamadas (5 s GET / 15 s POST): es el
  primer cliente HTTP saliente de esta capa y un puente colgado no puede
  bloquear al worker (patron §17.5 para el dashboard).
* **Secretos**: el token sale de ``cliente.valor_env("AULASENSE_WA_TOKEN")``
  (seam F26-b: entorno -> ``.env`` UNICO raiz) y JAMAS se imprime; el numero de
  destino no se pide con ``GET /config`` (devuelve el numero completo) sino con
  ``GET /salud`` (``destino_mask``), y aun asi se re-enmascara aqui.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import requests

_SERVER = Path(__file__).resolve().parents[1]
if str(_SERVER) not in sys.path:
    sys.path.insert(0, str(_SERVER))

from vision import cliente  # noqa: E402  (loader de entorno comun del proyecto)

# --- Endpoint del puente (bind 127.0.0.1 SIEMPRE, §17.4) -----------------------
URL_DEFECTO = "http://127.0.0.1:8105"
VAR_URL = "AULASENSE_WA_URL"
VAR_TOKEN = "AULASENSE_WA_TOKEN"

# Timeouts explicitos (§17.5: el puente no puede colgar al consumidor).
TIMEOUT_GET_S = 5.0
TIMEOUT_POST_S = 15.0

MIMETYPE_JPEG = "image/jpeg"

# Motivos tipados que el worker usa para decidir estado (nunca strings libres).
MOTIVO_PUENTE_CAIDO = "puente_no_responde"
MOTIVO_AUTH = "auth"
MOTIVO_NO_CONECTADO = "no_conectado"
MOTIVO_SIN_DESTINO = "sin_destino"
MOTIVO_DESTINO_INVALIDO = "destino_invalido"
MOTIVO_DEMASIADO_GRANDE = "demasiado_grande"
MOTIVO_WHATSAPP = "whatsapp"


@dataclass
class ResultadoPuente:
    """Resultado tipado de una llamada al puente (jamas lanza excepciones)."""

    ok: bool = False
    datos: dict[str, Any] = field(default_factory=dict)
    http_status: int | None = None
    motivo: str | None = None       # motivo tipado para el estado de la alerta
    error: str | None = None        # texto del puente (sin secretos)
    detalle: str | None = None      # diagnostico local (p. ej. tipo de excepcion)


def base_url() -> str:
    """URL del puente (``AULASENSE_WA_URL``; default loopback :8105)."""
    crudo = (cliente.valor_env(VAR_URL, "") or "").strip()
    return (crudo or URL_DEFECTO).rstrip("/")


def token_presente() -> bool:
    """True si hay token configurado (SIN exponer el valor)."""
    return bool((cliente.valor_env(VAR_TOKEN, "") or "").strip())


def descripcion_token() -> str:
    """Resumen seguro del token: presencia + longitud. NUNCA el valor."""
    valor = (cliente.valor_env(VAR_TOKEN, "") or "").strip()
    origen = "env" if (os.environ.get(VAR_TOKEN) or "").strip() else ".env"
    if not valor:
        return "token=ausente"
    return f"token=presente origen={origen} longitud={len(valor)}"


def enmascarar(valor: Any) -> str | None:
    """Mascara SEGURA de un destino: SOLO los 4 ultimos digitos (``***4567``).

    Defensa en profundidad (D-F28-5): aunque el puente devolviese el numero
    completo por error, el worker jamas puede persistirlo — solo pasa por aqui.
    """
    digitos = "".join(c for c in str(valor or "") if c.isdigit())
    if not digitos:
        return None
    return "***" + digitos[-4:]


def _cabeceras() -> dict[str, str]:
    """Cabeceras de la peticion; el token NUNCA se loguea (``Bearer`` opaco)."""
    cabeceras = {"Accept": "application/json"}
    token = (cliente.valor_env(VAR_TOKEN, "") or "").strip()
    if token:
        cabeceras["Authorization"] = f"Bearer {token}"
    return cabeceras


def _motivo(status: int, error_puente: str) -> str:
    """Traduccion HTTP -> motivo tipado del contrato §17.4."""
    if status == 401:
        return MOTIVO_AUTH
    if status == 409:
        return error_puente or MOTIVO_NO_CONECTADO
    if status == 413:
        return MOTIVO_DEMASIADO_GRANDE
    if status == 422:
        return error_puente or MOTIVO_DESTINO_INVALIDO
    if status == 502:
        return MOTIVO_WHATSAPP
    if status >= 500:
        return f"http_{status}"
    return f"http_{status}"


def _traducir(respuesta: requests.Response) -> ResultadoPuente:
    """Respuesta HTTP -> ``ResultadoPuente`` (2xx con ``ok:false`` = fallo)."""
    try:
        datos = respuesta.json() if respuesta.content else {}
    except ValueError:
        datos = {}
    if not isinstance(datos, dict):
        datos = {"datos": datos}

    error_puente = str(datos.get("error") or "").strip()
    if 200 <= respuesta.status_code < 300:
        if datos.get("ok") is False:
            return ResultadoPuente(
                ok=False,
                datos=datos,
                http_status=respuesta.status_code,
                motivo=error_puente or "puente_fallo",
                error=error_puente or None,
            )
        return ResultadoPuente(ok=True, datos=datos, http_status=respuesta.status_code)
    return ResultadoPuente(
        ok=False,
        datos=datos,
        http_status=respuesta.status_code,
        motivo=_motivo(respuesta.status_code, error_puente),
        error=error_puente or None,
    )


def _peticion(
    metodo: str,
    ruta: str,
    *,
    cuerpo: dict[str, Any] | None = None,
    timeout: float = TIMEOUT_GET_S,
) -> ResultadoPuente:
    """Una peticion al puente, con TODOS los fallos traducidos (nunca ``raise``)."""
    url = f"{base_url()}{ruta}"
    try:
        respuesta = requests.request(
            metodo, url, json=cuerpo, headers=_cabeceras(), timeout=timeout
        )
    except requests.Timeout as exc:
        return ResultadoPuente(
            ok=False, motivo=MOTIVO_PUENTE_CAIDO, detalle=f"timeout: {type(exc).__name__}"
        )
    except requests.RequestException as exc:
        return ResultadoPuente(
            ok=False, motivo=MOTIVO_PUENTE_CAIDO, detalle=f"red: {type(exc).__name__}"
        )
    except Exception as exc:  # pragma: no cover - defensa: jamas tumba al worker
        return ResultadoPuente(
            ok=False, motivo=MOTIVO_PUENTE_CAIDO, detalle=f"inesperado: {type(exc).__name__}"
        )
    return _traducir(respuesta)


# ------------------------------------------------------------------------------
# Rutas del contrato §17.4 (las que usa el worker; el resto son del dashboard)
# ------------------------------------------------------------------------------
def salud() -> ResultadoPuente:
    """``GET /salud`` — estado del puente + ``destino_mask`` (nunca el numero)."""
    return _peticion("GET", "/salud", timeout=TIMEOUT_GET_S)


def config() -> ResultadoPuente:
    """``GET /config`` — OJO: devuelve el destino COMPLETO; uso administrativo."""
    return _peticion("GET", "/config", timeout=TIMEOUT_GET_S)


def put_destino(destino: str) -> ResultadoPuente:
    """``PUT /config`` — fija el destino (E.164 validado por el puente)."""
    return _peticion(
        "PUT", "/config", cuerpo={"destino": destino}, timeout=TIMEOUT_POST_S
    )


def borrar_destino() -> ResultadoPuente:
    """``DELETE /config/destino`` — vuelve a la semilla del ``.env``."""
    return _peticion("DELETE", "/config/destino", timeout=TIMEOUT_POST_S)


def enviar(
    *,
    alerta_id: int,
    imagen_id: int,
    device_id: str,
    texto: str,
    caption: str | None = None,
    imagen_b64: str | None = None,
    mimetype: str = MIMETYPE_JPEG,
) -> ResultadoPuente:
    """``POST /enviar`` — foto (si hay) + caption, o texto solo si no hay foto.

    La imagen viaja en base64 dentro del JSON (una QVGA JPEG <=64 KB ~= 85 KB en
    base64, por debajo del limite de 256 KB del puente). Sin ``imagen_b64`` el
    puente envia solo texto (§17.4).
    """
    cuerpo: dict[str, Any] = {
        "alerta_id": int(alerta_id),
        "imagen_id": int(imagen_id),
        "device_id": str(device_id),
        "caption": (caption if caption is not None else texto),
        "texto": texto,
    }
    if imagen_b64:
        cuerpo["imagen_b64"] = imagen_b64
        cuerpo["mimetype"] = mimetype
    return _peticion("POST", "/enviar", cuerpo=cuerpo, timeout=TIMEOUT_POST_S)


def enviar_prueba(texto: str | None = None) -> ResultadoPuente:
    """``POST /enviar-prueba`` — alerta de prueba (texto solo)."""
    cuerpo: dict[str, Any] = {}
    if texto:
        cuerpo["texto"] = texto
    return _peticion("POST", "/enviar-prueba", cuerpo=cuerpo, timeout=TIMEOUT_POST_S)


def pruebas() -> ResultadoPuente:
    """``GET /pruebas`` — ultimas 20 pruebas de envio."""
    return _peticion("GET", "/pruebas", timeout=TIMEOUT_GET_S)
