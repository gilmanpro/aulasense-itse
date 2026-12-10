"""Paquete del puente de alertas WhatsApp de AulaSense (F28, SPEC §17).

Contenido:

* ``puente_cliente`` — cliente HTTP del puente Node/Baileys (§17.4). Solo Python
  (``requests``, ya declarado en ambos requirements): importar este paquete
  NUNCA arrastra Node ni ejecuta nada del puente.
* ``alertas`` — worker consumidor de las decisiones de peligro (§17.2/§17.7):
  el UNICO writer de ``alertas_whatsapp`` y ``alertas_whatsapp_estado``
  (D-F28-6).

Reglas duras que respeta todo el paquete:

* **Opt-in estricto**: con ``AULASENSE_WA_ACTIVADO != 'y'`` el worker no lee,
  no inserta y no envia NADA (§17.2 condicion 8).
* **Fail-closed**: un dato ausente (p. ej. ``decision_peligro`` NULL) NUNCA se
  interpreta como "hay peligro"; la unica excepcion es a favor de la seguridad
  (foto purgada -> se alerta en texto solo, motivo ``sin_foto``).
* **Secretos**: ni el token (``AULASENSE_WA_TOKEN``) ni el numero de destino se
  imprimen, se guardan ni se loguean jamas; solo ``destino_mask`` con los 4
  ultimos digitos (D-F28-5).
"""

from __future__ import annotations

__all__ = ["alertas", "puente_cliente"]
