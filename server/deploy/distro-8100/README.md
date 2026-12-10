# Units del stack de la distro WSL dedicada `debian-aulasense` (:8100)

Copia VERBATIM (2026-11-15, `cmp`/sha256 verificado) de `/etc/systemd/system/` de la distro
`debian-aulasense`: ingesta MQTT (escritor unico SQLite + receptor HTTP :8001 opt-in), dashboard
FastAPI (:8100 interno, publicado al VPS por el tunel SSH `http://167.114.169.134:10062`) y worker
de vision IA (instalado pero DISABLED; la descripcion corre en pasada mediada). NO son las units
del stack :8000 (`../aulasense-*.service`, WSL `Debian`/Windows nativo): `aulasense-ingesta` es
byte-identica a aquella (mismo endurecimiento, sin puerto propio); `aulasense-vision` difiere SOLO en
el `ExecStart` (raiz `--loop --intervalo 30`, aqui `--loop`) y `aulasense-dashboard` difiere en
`AULASENSE_PORT=8100` + `AULASENSE_ORIGINS_EXTRA` con `:8100` y `:10062`. (Verificado por diff, 2026-12-10.)
Instalar (root DENTRO de `debian-aulasense`): `cp aulasense-*.service /etc/systemd/system/ &&
systemctl daemon-reload && systemctl enable --now aulasense-ingesta.service aulasense-dashboard.service`.
F26-b: esta coleccion incluye tambien `aulasense-ota.service` (estatico :8101 loopback para el
manifiesto/bins OTA, detras del tunel `pub-aulasense-ota`) — ver `../README_wsl.md` §OTA.
Codigo en `/home/aulasense/aulasense`, datos en `/home/aulasense/aulasense-datos`; esta ingesta es
escritora unica de la DB: NUNCA debe correr a la vez que la del stack :8000 (AGENTS.md regla 3).