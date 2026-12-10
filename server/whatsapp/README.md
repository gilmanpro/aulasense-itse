# server/whatsapp — Puente de alertas de WhatsApp (Baileys) · F28-3

Puente Node **ESM** (Node ≥ 22, probado con v24.23.0) que envía las alertas de
«posible peligro» de AulaSense por WhatsApp mediante **Baileys 7.1.0**
(protocolo no oficial de WhatsApp Web). Implementa **al pie de la letra** el
contrato REST de `SPEC.md` §17.4 sobre un servidor `node:http` nativo
(cero dependencias extra) con bind **`127.0.0.1:8105`**.

> **TODO corre dentro de la distro WSL `debian-aulasense`** con
> `/home/aulasense/node/bin/node`. El `node`/`npm` de Windows que se ve por
> interop **NO se usa nunca** (regla dura de la fase F28; ver
> `server/deploy/README_wsl.md`).

## 1. Arranque

```bash
# Dentro de la distro (la unit aulasense-whatsapp.service hace esto por ti):
cd /home/aulasense/aulasense/server/whatsapp
/home/aulasense/node/bin/node puente.mjs
```

Las variables de entorno llegan por `EnvironmentFile=/home/aulasense/aulasense/.env`
de systemd. **El puente no parsea ningún `.env` por su cuenta y no acepta
secretos por argv.**

| Variable | Default | Qué es |
|---|---|---|
| `AULASENSE_WA_TOKEN` | *(obligatoria)* | Secreto compartido del Bearer. Generado por código (`secrets.token_hex(16)`) en F28-8, **nunca impreso**. Sin ella el puente **no arranca** (fail-closed, exit 2). |
| `AULASENSE_WA_AUTH_DIR` | `~/aulasense-datos/whatsapp-auth` | Directorio de la sesión de Baileys (dir 700; `auth.db` 600 gracias al `UMask=0077` de la unit). |
| `AULASENSE_WA_CONFIG_JSON` | `<AUTH_DIR>/config.json` | **Ruta** del fichero JSON del *override* del destino (`{"destino":"+34XXXXXXXXX"}`, modo 600). |
| `AULASENSE_WA_DESTINO` | *(vacío)* | Número destino de semilla (`.env`), formato E.164. |
| `AULASENSE_WA_HOST` | `127.0.0.1` | Host de bind. **Solo loopback**: cualquier otro valor se rechaza al arrancar (exit 2). |

Puerto **fijo 8105** por contrato. Toda conexión cuyo remoto no sea loopback
recibe `403` (defensa en profundidad: el conector del túnel público corre
dentro de la distro y llega como loopback — el control real es el proxy del
dashboard con sesión + Origin guard, SPEC §17.8.4).

## 2. Autenticación y límites

- `Authorization: Bearer <AULASENSE_WA_TOKEN>` en **todas** las rutas.
  Comparación con `crypto.timingSafeEqual` sobre **hashes SHA-256** de ambos
  valores (longitud constante; no filtra la longitud del secreto).
- Sin credencial válida → `401` **en las 10 rutas** (la auth se comprueba
  antes de rutear).
- Cuerpo máximo **256 KB** → `413` (con `Connection: close`).
- El log **nunca** contiene el secreto ni el número de destino: solo la máscara
  `***NNNN` (4 últimos dígitos). Los mensajes de error pasan por un redactor
  que elimina el secreto y enmascara cualquier secuencia de 7-15 dígitos.

## 3. Los 10 endpoints (SPEC §17.4)

| Método | Ruta | Cuerpo | Éxito | Errores |
|---|---|---|---|---|
| GET | `/salud` | — | `200 {ok, node, baileys, estado, qr_disponible, vinculado, destino_mask, uptime_s, ultimo_envio_ms, errores_recientes}` | `401` |
| GET | `/qr` | — | `200 {qr_data_url, generado_ms, expira_en_s}` (data-URL PNG) | `401`, `409 {error:"sin_ventana"}`, `409 {error:"ya_vinculado"}`, `409 {error:"qr_pendiente"}`* |
| POST | `/vincular` | `{}` | `200 {ok, ventana_s}` — abre ventana de 120 s y crea un **socket NUEVO** | `401`, `409 {error:"ya_vinculado"}`, `502` |
| POST | `/desvincular` | `{}` | `200 {ok}` — `sock.logout()` + **borra el store local** | `401`, `409 {error:"no_vinculado"}` |
| GET | `/config` | — | `200 {destino, origen:"override"\|"env"\|"vacio"}` | `401` |
| PUT | `/config` | `{destino:"+34600123456"}` | `200 {ok, destino, origen:"override"}` | `401`, `422 {error:"e164_invalido"}` |
| DELETE | `/config/destino` | — | `200 {ok, destino, origen:"env"\|"vacio"}` — vuelve a la semilla del `.env` | `401` |
| POST | `/enviar` | `{alerta_id, imagen_id, device_id, imagen_b64?, mimetype?, caption, texto}` | `200 {ok, mensaje_id, enviado_ms}` | `401`, `409 {error:"no_conectado"}`, `422 {error:"destino_invalido"}`, `422 {error:"sin_destino"}`, `422 {error:"cuerpo_invalido"}`*, `422 {error:"imagen_invalida"}`*, `413`, `502 {error:"whatsapp"}` |
| POST | `/enviar-prueba` | `{texto?}` | `200 {ok, mensaje_id, enviado_ms}` (texto solo) | `401`, `409`, `422`, `502` |
| GET | `/pruebas` | — | `200 {items:[{ts_ms, ok, mensaje_id, error}]}` (últimas 20, recientes primero) | `401` |

\* Extensiones mínimas no previstas literalmente por §17.4 (ver §6).
Además: rutas desconocidas → `404`; método incorrecto sobre ruta conocida →
`405`; remoto no loopback → `403`; JSON malformado → `400 {error:"json_invalido"}`.

### Comportamiento por endpoint

- **`/salud`** — estado del puente sin tocar nada. `estado` ∈
  `conectado` / `conectando` / `desvinculado` / `error`.
  `destino_mask` son SOLO los 4 últimos dígitos (`***1234`); nunca el número.
- **`/qr`** — sirve el QR vigente como `data:image/png;base64,...` (librería
  `qrcode@1.5.4`). TTL estimado: primer QR ~60 s, siguientes ~20 s. El QR es
  una **credencial** (SPEC §17.8.4): solo sale por esta API autenticada, nunca
  por el log ni por terminal.
- **`/vincular`** — crea un **socket nuevo** (los refs del QR se agotan y
  Baileys no re-emite QR con el socket viejo) y espera hasta 10 s al primer
  QR para que `/qr` ya tenga data-URL. La ventana dura 120 s; si caduca sin
  escanear, se retira el socket y queda `sin_ventana`.
- **`/desvincular`** — revoca la sesión en WhatsApp (`logout()`), **borra el
  store local** (`auth.db` + WAL/SHM) y deja el proceso **vivo** en estado
  `desvinculado` para poder re-vincular. *(Desviación deliberada, ver §6.3.)*
- **`/config`** (PUT) — valida **E.164**: se acepta `+` opcional, se quitan
  espacios, guiones y paréntesis y debe quedar `^[1-9]\d{6,14}` (7-15 dígitos,
  el primero 1-9). Inválido → `422`. El override se persiste en
  `AULASENSE_WA_CONFIG_JSON` con modo 600. **Precedencia: override > entorno
  > vacío**; con vacío, `/enviar` responde `422 {error:"sin_destino"}`.
  `DELETE /config/destino` borra el override y vuelve a la semilla del `.env`.
- **`/enviar`** — normaliza el destino a dígitos sin `+`, lo valida con
  `sock.onWhatsApp(...)` y envía **al jid que devuelve Baileys**. Con
  `imagen_b64`: `{image: Buffer, caption, mimetype:'image/jpeg'}`; sin foto:
  **solo texto** (`{text: texto}`) — la alerta no se pierde por una foto
  ausente/purgada. Si `exists` es falso → `422 destino_invalido`.
- **`/enviar-prueba`** — texto solo, con destino resuelto igual que `/enviar`.
  Cada intento queda en el historial de `/pruebas` (en memoria; se pierde al
  reiniciar el proceso).

## 4. Sesión de Baileys y reconexión (corrección al research)

- Persistencia: `useSqliteAuthState({dbPath: <AUTH_DIR>/auth.db})` (oficial en
  7.1.0; `useMultiFileAuthState` está deprecado). Fallback documentado a
  multi-fichero si `better-sqlite3` no cargase (no hace falta: carga y
  persiste, verificado en `.tmp/f28_preflight.md`).
- **`makeWASocket({ autoConnect: false, ... })` + `sock.connect()`.**
  ⚠️ Corrección crítica al `.tmp/research_baileys.md`: con `autoConnect`
  (default), cualquier cierre llama a `end()` y **destruye** el socket — un
  `connect()` posterior lanza *«The socket was destroyed»*. La política
  `defaultReconnectPolicy` **solo gobierna con `autoConnect:false`**:
  - `401/403/440/411` (loggedOut/forbidden/connectionReplaced/
    multideviceMismatch) → **borra el store local y sale con código 78**
    (`RestartPreventExitStatus=78` en la unit: sin bucle de reinicio).
  - `515` (restartRequired, tras vincular) → reconexión inmediata (delay 0).
  - `408/428/500/503` → la propia política reintenta con backoff 1→30 s si
    hay sesión. **No se crea ningún socket nuevo** (un solo socket, sin fugas
    de listeners).
  - Con sesión sin vincular, la política no reintenta (fin de refs del QR):
    se abre otra ventana con `POST /vincular` (socket nuevo).
- `printQRInTerminal: false` explícito: el QR **no** va al journal.
- `sharp` (peer de Baileys) genera la miniatura JPEG. **Prohibido instalar
  con `--omit=peer`** (se perdería la vista previa; `npm install --omit=dev`
  o `npm ci --omit=dev` es la forma correcta).

## 5. Rotar el número destino

1. `PUT /config` con el nuevo número E.164 (desde el panel del dashboard,
   `/api/whatsapp/destino`, o con `curl` local + Bearer). El override se
   guarda en el fichero 600 y **manda sobre el `.env`**.
2. Para volver al `.env`: `DELETE /config/destino`.
3. Para cambiar la semilla del `.env`: editar
   `AULASENSE_WA_DESTINO` en `/home/aulasense/aulasense/.env` (sin imprimirlo)
   y reiniciar el servicio. El número **nunca** aparece en el log (solo
   `***NNNN`).

## 6. Notas de implementación y desviaciones acotadas

1. **`AULASENSE_WA_CONFIG_JSON` es la RUTA del fichero JSON del override**
   (`{"destino":"+34..."}`, modo 600). §17.4 nombra «fichero
   `AULASENSE_WA_CONFIG_JSON`, 600»; la variable de entorno aporta su ruta
   (default `<AUTH_DIR>/config.json`). Si el fichero es ilegible o su destino
   no valida E.164, se ignora con aviso honesto (fail-closed hacia
   `sin_destino`, nunca hacia un destino corrupto).
2. **`409 {error:"qr_pendiente"}`** en `GET /qr`: estado transitorio (≤10 s)
   con la ventana abierta pero el QR aún sin generar. §17.4 solo prevé
   `sin_ventana`/`ya_vinculado`; el `409` es el mismo código y el proxy del
   dashboard lo trata como «sin QR todavía».
3. **`POST /desvincular` no termina el proceso** (queda vivo en estado
   `desvinculado` para poder re-vincular de inmediato). El exit 78 queda
   reservado a los cierres **no solicitados** (sesión revocada desde el móvil),
   que es justo lo que `RestartPreventExitStatus=78` debe detener.
4. **`422 {error:"cuerpo_invalido"}` / `422 {error:"imagen_invalida"}` /
   `400 {error:"json_invalido"}`**: validaciones mínimas de cuerpo
   (campos obligatorios, base64 y magic JPEG/PNG) que §17.4 no enumera. Sin
   ellas, un cuerpo malformado acabaría en `500`, que sí rompería el contrato.
5. **`GET /pruebas?limite=`** acepta un límite opcional 1..20 (default 20)
   para que el proxy del dashboard pueda acotar. §17.4 fija «últimas 20».
6. **El historial de pruebas vive en memoria** (máx. 20): §17.4 permite
   «memoria/fichero». Se pierde al reiniciar el proceso; el historial real de
   alertas vive en la BD (`alertas_whatsapp`), no aquí.
7. **El texto del mensaje no se trunca**: el límite de 500 caracteres de
   §17.6 lo respeta quien construye el mensaje (worker `tools/wa_alertas.py`).

## 7. Limitaciones honestas (SPEC §17.11)

- **Protocolo no oficial.** Baileys automatiza WhatsApp Web, lo que
  **contraviene los ToS de WhatsApp** y hay baneos de números documentados.
  El riesgo **no se elimina**: solo se mitiga (número dedicado, UN destino,
  cooldown 300 s, tope 6/hora, máx. 3 intentos, opt-in
  `AULASENSE_WA_ACTIVADO`, apagable en caliente).
- **La foto de evidencia sale del perímetro local** hacia WhatsApp/Meta y el
  móvil del docente (excepción de privacidad D-F28-10, autorizada por el
  dueño con los controles de §17.8.5).
- **Sin garantía de entrega**: WhatsApp puede retrasar, bloquear o banear.
  Un mensaje que no llega NO es un error silencioso del sistema: queda en el
  historial de alertas con su motivo.
- **WSL2**: son posibles caídas de WebSocket; la reconexión con backoff y el
  check `whatsapp` de `/api/salud` las cubren, pero una caída larga puede
  retrasar una alerta.
