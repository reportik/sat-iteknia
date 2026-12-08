#!/usr/bin/env bash
set -euo pipefail

cd /var/www/sat-iteknia
umask 077

AYER=$(TZ=America/Mexico_City date -d '2 days ago' +%Y-%m-%d)
HOY=$(TZ=America/Mexico_City date -d '1 day ago' +%Y-%m-%d)
PENDIENTE="datos/reporte-diario-pendiente.json"
EXISTIO=0

if [[ -f "$PENDIENTE" ]] && TZ=America/Mexico_City .venv/bin/python -c \
  'import json, sys; d=json.load(open(sys.argv[1], encoding="utf-8")); sys.exit(0 if d.get("fecha_reporte") == sys.argv[2] else 1)' \
  "$PENDIENTE" "$HOY"; then
  EXISTIO=1
fi

.venv/bin/python reintentar_inciertos.py
timeout -k 15s 40m .venv/bin/python sat_cli.py seguir
.venv/bin/python extraer_xml_nas.py --fecha "$AYER"
.venv/bin/python extraer_xml_nas.py --fecha "$HOY"
.venv/bin/python sat_cli.py reporte --desde "$HOY" --hasta "$HOY" --salida datos/reporte-marisol.json

if [[ "$EXISTIO" == "1" ]]; then
  set -a
  source /etc/sat-iteknia-credenciales/smtp.env
  set +a
  .venv/bin/python enviar_reporte.py --fecha "$HOY"
else
  echo "14:00: sin XML pendiente del reporte diario para $HOY; reenvío omitido."
fi
