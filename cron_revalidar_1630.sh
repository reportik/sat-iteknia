#!/usr/bin/env bash
set -euo pipefail

cd /var/www/sat-iteknia
umask 077

FECHA=$(TZ=America/Mexico_City date -d '4 days ago' +%Y-%m-%d)
PENDIENTE="datos/auditoria-4d-pendiente.json"

if [[ -f "$PENDIENTE" ]] && TZ=America/Mexico_City .venv/bin/python -c \
  'import json, sys; d=json.load(open(sys.argv[1], encoding="utf-8")); sys.exit(0 if d.get("fecha_auditada") == sys.argv[2] else 1)' \
  "$PENDIENTE" "$FECHA"; then
  set -a
  source /etc/sat-iteknia-credenciales/smtp.env
  set +a
  timeout -k 15s 25m .venv/bin/python auditar_4dias.py --fecha "$FECHA" --revalidar
else
  echo "TARDE 16:30: sin pendiente para $FECHA; revalidación omitida."
fi
