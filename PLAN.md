# telegram-dl-bot — plan

Estado actual (v2.1.0): Telethon + cryptg, descargas paralelas (3 por defecto, máx. 5) con
segmentos (hasta 8), un único mensaje de estado con barras, prioridad/pausa/reanudar/cancelar/
renombrar/carpeta por botones, `/settings` con navegador de carpetas, persistencia en `data/`,
historial, comprobación de espacio, reintentos, aviso a Jellyfin (probado) y Plex (token puesto,
refresco sin verificar aún).

## Reglas de trabajo

- Cada cambio terminado: commit, push y tag `vX.Y.Z`.
- Desplegar (`docker compose up -d --build` en el repo) **solo si está ocioso**: sin `*.part` en
  la carpeta de descargas, `data/queue.json` vacío y sin «Downloading» en `docker logs`. Una vez
  corté una descarga de 1,3 GB al redesplegar; no repetir.
- `.env` (secretos) no va a git.
- yt2mp3 es otro proyecto con su propio agente: no tocarlo; coordinar por send_to_agents.
- Responder al usuario en castellano.

## Pendiente de verificar

1. **Refresco de Plex**: en la próxima descarga, ver en logs que llama a
   `/library/sections/{key}/refresh?path=...` de la biblioteca «Downloads»
   (`/downloads/Incoming/files`) y que el archivo aparece en Plex.
2. **Velocidad real** con cryptg + segmentos (antes ~0,5 MB/s). Medir con un archivo grande y,
   según el resultado, ajustar `--segments` / `--parallel` por defecto.
3. Probar en real: pausa/reanudación tras reinicio del contenedor, renombrar en curso, mover de
   carpeta en curso, sin espacio.

## Limpieza

- Quitar el servicio viejo `/var/lib/telegram-dl-bot.service` (necesita sudo; pedírselo al
  usuario) y `telegram-dl-bot.service` del repo si ya no se usa.
- Tests: el arnés con cliente falso está en `/tmp/tgtest/` (se perderá). Moverlo a `tests/` del
  repo y que se pueda correr con un comando (`docker run ... -I tests/t.py`).
- `bot.py` va por ~650 líneas: partirlo en módulos (scheduler/descarga, UI/botones, libraries,
  settings) antes de crecer más.

## Ideas propuestas (sin aprobar; preguntar antes)

- **Gestor global de descargas vía Telegram**: núcleo (cola, prioridades, estado, destinos,
  aviso a Jellyfin/Plex) + «fuentes» como plugins:
  - archivos de Telegram (lo actual);
  - enlaces/magnets → Transmission/qBittorrent, mostrando su progreso en el mismo mensaje;
  - enlaces de YouTube/yt-dlp: **no** de momento («para eso está yt2mp3»). Si se hace, reutilizar
    `media.py`/`tagging.py` de yt2mp3 y una cola propia de uno en uno (YouTube bloquea si vas en
    paralelo).
  - Radarr/Sonarr: pedir peli/serie por chat.
- **yt2mp3 se queda como bot aparte** (la vigilancia de playlists es su estrella; nadie más lo usa
  aún pero el usuario le ve potencial para compartirlo). Mejoras que sugerir a su agente:
  - avisar a Jellyfin/Plex al guardar en carpeta local;
  - plantilla de nombre por defecto para vídeo (`{canal} - {titulo_yt}`);
  - el límite de 50 MB al chat se quitaría con Telethon (2 GB), pero es un cambio grande;
  - cancelar el trabajo en curso, no solo vaciar la cola.
- Clasificación automática: detectar peli/serie (`S01E02`, año) y proponer carpeta destino
  (Films/Series) con un botón, en vez de dejar todo en `_Telegram`.
- Renombrado «limpio» para Plex/Jellyfin: `Título (Año).ext`, `Serie - S01E02.ext`.
- Descomprimir `.zip/.rar/.7z` al terminar (con botón) y juntar archivos partidos (`.001`…).
- Álbumes/varios archivos de un mismo mensaje agrupados en una carpeta.
- Límite de velocidad configurable y horario (bajar de noche).
- Aviso al terminar todo con resumen (n archivos, tamaño, tiempo, velocidad media).
- Comprobar que el archivo no está ya en disco/historial antes de bajarlo (por nombre+tamaño).
- `/history` con búsqueda y botón para volver a bajar o borrar.
- Healthcheck en docker-compose y aviso por chat si el bot se reinicia con trabajo pendiente.
- Multiusuario con carpeta por usuario (ahora solo hay un usuario permitido).
