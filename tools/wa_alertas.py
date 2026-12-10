"""CLI del worker de alertas WhatsApp (SPEC §17.2/§17.7 — fase F28-5).

Wrapper fino de ``server/whatsapp/alertas.py``: toda la logica (predicado
fail-closed, suelo duro, cooldown, tope/hora, reintentos, parada, escritura con
``BEGIN IMMEDIATE``) vive en la libreria.

Uso (SIEMPRE dentro de WSL ``debian-aulasense``: la orden F28 prohibe tooling en
Windows) — el interpreter es el del venv de la distro::

    ~/venvs/aulasense/bin/python tools/wa_alertas.py --once --limite 20
    ~/venvs/aulasense/bin/python tools/wa_alertas.py --loop --intervalo 30
    ~/venvs/aulasense/bin/python tools/wa_alertas.py --stop

Codigos de salida (mismos que ``tools/clef_decide.py``)
-------------------------------------------------------
0 OK / idle / tope (parada honesta) | 2 uso o configuracion | 3 DB inexistente
o sin migrar F28.

Secretos
--------
**Nunca** se imprime el token (``AULASENSE_WA_TOKEN``) ni el numero de destino: el
destino lo resuelve el puente (override > ``.env``) y aqui solo se muestra
``destino_mask`` (4 ultimos digitos, D-F28-5). El worker tampoco lee
``AULASENSE_WA_DESTINO``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]  # aulasense/
_SERVER = ROOT / "server"
if str(_SERVER) not in sys.path:
    sys.path.insert(0, str(_SERVER))

from whatsapp import alertas, puente_cliente  # noqa: E402  (tras ajustar sys.path)

EXIT_OK = 0
EXIT_CONFIG = 2
EXIT_ESQUEMA = 3


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="wa_alertas.py",
        description=(
            "Worker de alertas WhatsApp ante peligro (SPEC 17.2/17.7): consume "
            "decisiones YA confirmadas (decision_estado='hecho' y "
            "decision_peligro >= umbral) y pide el envio al puente Node/Baileys. "
            "Con AULASENSE_WA_ACTIVADO!=y no lee, no inserta y no envia nada."
        ),
        epilog=(
            "Ejemplos:\n"
            "  python tools/wa_alertas.py --once --limite 20\n"
            "  python tools/wa_alertas.py --loop --intervalo 30\n"
            "  python tools/wa_alertas.py --stop\n"
            "El numero de destino y el token NUNCA se imprimen: el destino lo "
            "resuelve el puente y aqui solo se muestra destino_mask."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--once", action="store_true", help="una pasada sobre la cola de alertas")
    ap.add_argument(
        "--loop", action="store_true", help="pasadas encadenadas (hasta --stop)"
    )
    ap.add_argument(
        "--stop", action="store_true", help="escribe la bandera de parada y sale"
    )
    ap.add_argument(
        "--limite",
        type=int,
        default=None,
        help=f"maximo de alertas por pasada (default {alertas.LIMITE_DEFECTO})",
    )
    ap.add_argument(
        "--db",
        default=None,
        help="SQLite (default AULASENSE_DB o server/datos/aulasense.db)",
    )
    ap.add_argument(
        "--datos",
        default=None,
        help="directorio base de imagenes (AULASENSE_DATOS_DIR)",
    )
    ap.add_argument("--env", default=None, help="ruta del .env de la raiz")
    ap.add_argument("--claves-env", default=None, help="ruta de claves/.env (retro)")
    ap.add_argument(
        "--intervalo",
        type=float,
        default=None,
        help=f"segundos entre pasadas del --loop (default {alertas.INTERVALO_LOOP_S:.0f})",
    )
    return ap


def _config(args: argparse.Namespace) -> alertas.ConfigAlertas:
    return alertas.construir_config(
        db=args.db,
        datos=args.datos,
        env=args.env,
        claves=args.claves_env,
        limite=args.limite,
    )


def main(argv: list[str] | None = None) -> int:
    """Punto de entrada del CLI (devuelve el exit code)."""
    parser = _parser()
    args = parser.parse_args(argv)

    acciones = sum(1 for activo in (args.once, args.loop) if activo)
    if args.stop and acciones:
        alertas.log("ERROR", "--stop no se combina con otras acciones")
        return EXIT_CONFIG
    if acciones > 1:
        alertas.log("ERROR", "--once y --loop son excluyentes")
        return EXIT_CONFIG

    try:
        cfg = _config(args)
    except alertas.ErrorConfiguracion as exc:
        alertas.log("ERROR", str(exc))
        return EXIT_CONFIG

    # --- --stop: escribe la bandera y sale (no requiere DB ni puente) --------
    if args.stop:
        ruta = alertas.escribir_bandera(cfg)
        print(f"[whatsapp] bandera de parada escrita en {ruta}")
        return EXIT_OK

    if not (args.once or args.loop):
        parser.print_help(sys.stderr)
        alertas.log("ERROR", "indica una accion: --once, --loop o --stop")
        return EXIT_CONFIG

    # Diagnostico SIN secreto: presencia/longitud del token del puente.
    alertas.log("INFO", puente_cliente.descripcion_token())
    if not alertas.activado():
        alertas.log(
            "INFO",
            f"{alertas.VAR_ACTIVADO}!='y': worker APAGADO (idle honesto, cero I/O a BD)",
        )

    try:
        alertas.reiniciar_reintentos()
        if args.loop:
            intervalo = (
                float(args.intervalo)
                if args.intervalo is not None and args.intervalo > 0
                else alertas.INTERVALO_LOOP_S
            )
            return alertas.ejecutar_bucle(cfg, intervalo_s=intervalo)
        alertas.instalar_manejadores()
        resumen = alertas.ejecutar_pasada(cfg)
        print(json.dumps(resumen.a_dict(), ensure_ascii=False))
        return EXIT_OK
    except alertas.ErrorEsquema as exc:
        alertas.log("ERROR", str(exc))
        return EXIT_ESQUEMA
    except alertas.ErrorConfiguracion as exc:
        alertas.log("ERROR", str(exc))
        return EXIT_CONFIG
    except OSError as exc:  # bandera/DB no escribible
        alertas.log("ERROR", f"fallo de E/S: {exc}")
        return EXIT_CONFIG


if __name__ == "__main__":
    sys.exit(main())