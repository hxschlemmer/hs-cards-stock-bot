#!/usr/bin/env bash
# Corre el bot en tu laptop cada 90 segundos (más rápido que GitHub
# Actions, que mínimo revisa cada 5 minutos y a veces se retrasa).
#
# Uso:
#   1. Crea un archivo .env en esta carpeta con tus datos (NO se sube
#      a GitHub, está en .gitignore):
#        TELEGRAM_BOT_TOKEN=tu_token_de_botfather
#        TELEGRAM_CHAT_ID=tu_id
#        ML_CLIENT_ID=...        (opcional, para Mercado Libre)
#        ML_CLIENT_SECRET=...    (opcional)
#   2. ./run_local.sh            (Ctrl+C para parar)
#      INTERVAL=60 ./run_local.sh   para revisar cada 60 segundos
#
# La laptop debe estar prendida y sin dormirse. No bajes de 60 segundos:
# revisar más seguido no ayuda y aumenta el riesgo de bloqueos.
set -u
cd "$(dirname "$0")"
INTERVAL="${INTERVAL:-90}"
echo "HS Cards bot local: revisando cada ${INTERVAL}s. Ctrl+C para parar."
while true; do
  python3 check_stock.py || echo "La corrida falló; se reintenta en ${INTERVAL}s."
  sleep "$INTERVAL"
done
