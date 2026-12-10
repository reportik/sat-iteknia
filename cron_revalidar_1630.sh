#!/usr/bin/env bash
set -euo pipefail

cd /var/www/sat-iteknia
umask 077

FECHA=$(TZ=America/Mexico_City date -d '4 days ago' +%Y-%m-%d)

set -a
source /etc/sat-iteknia-credenciales/smtp.env
set +a

timeout -k 15s 25m .venv/bin/python auditar_4dias.py \
  --fecha "$FECHA" \
  --datos-temp datos/auditoria_4d_temp \
  --revalidar
