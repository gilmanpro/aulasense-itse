# Diccionario técnico de AulaSense

Glosario de los conceptos que aparecen en el proyecto AulaSense (detección de movimiento por Wi-Fi CSI en ESP32-S3): conexión, hardware, IA en el borde y panel web.

## Índice temático

- **Conexión Wi-Fi**: Anclaje · AP AULASENSE-CFG · Conexión Wi-Fi del nodo · Improv Serial · Ping al gateway · NVS
- **OTA remoto**: Manifiesto OTA · OTA · Outbound-only · Particiones duales ota_0/ota_1 · Rollback de bootloader · SHA-256 · VPS · Túnel wsl-port
- **Dentro del ESP32**: CSI · ESP-IDF + FreeRTOS · ESPectre 3.2.0 · Heap interno vs PSRAM · MLP 8-24-12-1 · MQTT / Eclipse Mosquitto
- **Dashboard y modelos**: Clef / clef-flash · Dashboard (FastAPI) · Decisión de aula · Gemma 4 (Google) · OpenRouter · Paso 0 y guardarraíles de coste · Regresión logística + árbol de decisión · SQLite WAL · WebSocket /ws · WhatsApp / Baileys · WSL2 / debian-aulasense

## Entradas (orden alfabético)

### Anclaje

Tethering o hotspot del móvil: red de respaldo para la demo. El nodo se asocia a cualquier AP de 2.4 GHz, y el hotspot del celular cumple igual que el router del aula. Solo 2.4 GHz: el ESP32-S3 no ve 5 GHz. Las credenciales se cambian por el portal, sin recompilar.

### AP AULASENSE-CFG

Punto de acceso de configuración que levanta la placa cuando fallan 3 ciclos de conexión o no hay credenciales. SSID fijo, canal 1, WPA2 con pass canónica, portal `http://192.168.4.1/cfg` (GET /cfg, GET /cfg/estado, POST /cfg/wifi). Una placa a la vez.

### Clef / clef-flash

Modelo de decisión de Cloudflare vía OpenRouter. **Decide** el aula sin generar texto libre: `choice` sobre 6 categorías, `noul_cubre`, `noul_calidad` y `score_actividad`. Una sola llamada por imagen que lleva **el texto de la descripción de Gemma y la imagen QVGA adjunta**; sin escalada a un segundo modelo.

### Conexión Wi-Fi del nodo (flujo STA)

1) lee SSID/clave de NVS al arrancar; 2) se une en modo STA puro; 3) si fallan 3 ciclos levanta el AP de configuración; 4) al guardar credenciales: NVS, AP OFF, WIFI_MODE_STA puro y reconecta. Nunca APSTA: el S3 tiene una sola radio y el AP va en canal 1.

### CSI (Channel State Information)

Amplitud y fase de cada subportadora Wi-Fi, ~100 muestras/s (HT20, 2.4 GHz). El cuerpo humano altera esa huella del canal: materia prima del detector. No es cámara ni radar y no identifica personas.

### Dashboard (FastAPI)

Panel en :8100 (VM-local) publicado por túnel. FastAPI + uvicorn, WebSocket /ws (push cada 400 ms, latencia real 14-361 ms), Chart.js para series, Tailwind CDN para la UI. Login obligatorio con Argon2id/scrypt, cookie HttpOnly+SameSite, sesión 12 h absoluta + 2 h idle y lockout progresivo 5/10/20 fallos. Endpoint /api/salud con semáforos del sistema.

### Decisión de aula (taxonomía de 6)

SIN_PERSONAS_VISIBLES, PERSONAS_SENTADAS, CIRCULACION, PRESENTACION_AL_FRENTE, AGLOMERACION_OTRA, IMAGEN_DEGRADADA. Cobertura menor que 0.50 muestra el badge REVISION_HUMANA; un JPEG ilegible se marca localmente sin gastar llamada.

### ESP-IDF v5.5.6 + FreeRTOS

SDK y RTOS del firmware. Tareas separadas: detector CSI (prioridad alta, cada 250 ms), transporte MQTT, captura de cámara (baja prioridad) y OTA. Backend MQTT del vendor (esp-mqtt) con outbox ampliado de 8192 a 32768 bytes.

### ESPectre 3.2.0 (GPLv3)

Firmware de sensing Wi-Fi open source sobre el que se construye el derivado parche_aulasense. El parche añade cámara, portal, OTA y feedback; el detector es del vendor.

### Gemma 4 (Google)

Modelo multimodal de Google que **describe** la foto de evidencia: 1-2 frases en español + etiquetas que alimentan el buscador de la galería. Se invoca vía **OpenRouter** con el identificador exacto `google/gemma-4-26b-a4b-it` (entrada de imagen, texto y vídeo) usando la `OPENROUTER_API_KEY` del `.env` único (gitignored, nunca impresa). Es la capa que describe; no decide.

### Heap interno vs PSRAM

Los umbrales de captura miran heap interno (MALLOC_CAP_INTERNAL): si el libre baja de ~95 KB o el mayor bloque de ~24 KB, la foto se desactiva; el gate OTA usa 96/48 KB. Sin latch: se reevalúa en cada onset. free_memory_kb (~8,2 MB) es PSRAM y no sirve como métrica de gate.

### Improv Serial

Protocolo estándar de aprovisionamiento por USB, preservado como ruta nativa; mantener BOOT 3 s borra el Wi-Fi y lo reactiva.

### Manifiesto OTA (manifest.json)

JSON compacto {version, url, sha256, size} servido en el estático :8101 a través del túnel :10064. Se genera por código leyendo el binario real; jamás se transcribe a mano.

### MLP 8-24-12-1 (529 parámetros)

La red neuronal del detector, perfil High Accuracy, sin calibración. Entrada: ventana de features CSI; salida: idle/motion cada 250 ms. Es la IA en el borde.

### MQTT / Eclipse Mosquitto

Protocolo pub/sub y broker en el VPS (broker.gilman.pro:14769, TCP plano). Imagen en QoS 0 con retain=false; comando OTA en QoS 1. Topics bajo aulasense/v1/devices/<id>/...

### NVS

Almacén clave-valor en flash; el namespace aulasense_wifi guarda SSID y clave, y solo se escribe si cambian (protege el desgaste de la flash).

### OpenRouter

Gateway multi-modelo que da acceso a la Decisions API de Clef con una sola clave (OPENROUTER_API_KEY del .env único del proyecto).

### OTA (Over-The-Air)

Cambio de firmware remoto sin cable. Comando por MQTT (aulasense_ota, acciones check y apply), descarga HTTP del binario, SHA-256 verificado antes de marcar arranque, escritura en la partición inactiva, reboot, self-check de 90 s y rollback automático si falla.

### Outbound-only (zero-asunción-LAN)

La placa inicia todas las conexiones y el servidor nunca la alcanza: sin SSH, sin HTTP entrante, sin polling. Por eso la OTA viaja como comando MQTT.

### Particiones duales ota_0/ota_1

Dos ranuras de app de 0x1E0000 bytes cada una; la build nueva se escribe en la inactiva y la que funciona nunca se toca.

### Paso 0 y guardarraíles de coste

Antes de cualquier lote, 1 llamada de prueba con usage medido; siempre rate limits (120/día, 20/h), dedupe por SHA-256 del JPEG, backoff exponencial ante 429 e interrumpibilidad. Visión y decisión comparten la misma clave de OpenRouter: los contadores son independientes en BD (`vision_uso` y `clef_uso`), pero la cuota del proveedor es compartida, así que la suma puede superar el tope real; se vigila en `/api/salud`.

### Ping al gateway y modos de tráfico

El CSI necesita tráfico; por defecto ping al router, con modos alternativos ping|dns|dns_tcp|wifi_raw|external si el aula bloquea ICMP.

### Regresión logística + árbol de decisión

El modelo de ANÁLISIS, no el detector. analysis/modelo_ocupacion.py predice si habrá movimiento en los próximos 10 minutos con features hora/día/actividad móvil/temperatura de die/Open-Meteo; split temporal 80/20, solo datos reales, métricas con tamaño muestral. Además, el indicador de ocupación dinámica: ventana de 10 minutos ocupada si contiene al menos una evaluación motion.

### Rollback de bootloader

Si tras el reboot la build nueva no pasa el self-check (IP + MQTT + CSI estables), el bootloader revierte a la ranura buena; requiere CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE y confirmación explícita con mark_app_valid_cancel_rollback.

### SHA-256 (mbedtls)

Hash criptográfico del binario OTA verificado en el chip antes de set_boot. El transporte puede ser HTTP plano porque la integridad la da el hash, no el canal.

### SQLite WAL

BD canónica ~/aulasense-datos/aulasense.db en ext4. Un solo escritor (la ingesta), busy_timeout, migraciones idempotentes, búsqueda LIKE parametrizada (FTS5 solo si hay más de 5000 imágenes) y lectura forense en mode=ro.

### Túnel wsl-port (reverse SSH)

Conexión SSH iniciada desde WSL hacia el VPS: pub-aulasense-8100 (panel a :10062) y pub-aulasense-ota (bins a :10064). Tramo distro-a-VPS cifrado; VPS al cliente, HTTP plano.

### VPS 167.114.169.134

Servidor público que hospeda SOLO Mosquitto y los túneles: ni datos ni lógica de negocio.

### WebSocket /ws

Canal de push del panel; valida la cookie en el handshake y transmite las filas nuevas que escribe la ingesta.

### WhatsApp / Baileys

Puente Node (Baileys 7.1.0, protocolo no oficial de WhatsApp Web) en 127.0.0.1:8105, con Bearer timingSafeEqual, sesión en auth.db con permisos 600, QR servido solo por API autenticada, destino E.164 y topes (cooldown 300 s, 6/h). Es opt-in: sin las variables WHATSAPP el sistema funciona igual.

### WSL2 / distro debian-aulasense

Runtime primario del servidor (Debian 13, systemd, venv Python 3.13, sin Docker). El bind 0.0.0.0 es VM-local por NAT; se expone con portproxy o túnel.
