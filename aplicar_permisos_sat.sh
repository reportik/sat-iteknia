#crear archivo y asignarle es este archivo: chmod 0750 /var/www/sat-iteknia/aplicar_permisos_sat.sh
#!/usr/bin/env bash
set -euo pipefail

USUARIO="${1:-soporte-3}"
GRUPO="${2:-soporte-3}"
DIR_APP="/var/www/sat-iteknia"
DIR_CRED="/etc/sat-iteknia-credenciales"

if ! id "$USUARIO" >/dev/null 2>&1; then
  echo "Error: el usuario '$USUARIO' no existe." >&2
  exit 1
fi

echo "Aplicando permisos en $DIR_APP (dueño: $USUARIO:$GRUPO)..."
chown "$USUARIO:$GRUPO" "$DIR_APP"
chmod 0750 "$DIR_APP"

# Scripts y módulos Python en la raíz del proyecto
for f in "$DIR_APP"/*.py; do
  [ -e "$f" ] || continue
  chown "$USUARIO:$GRUPO" "$f"
  chmod 0750 "$f"
done

# Archivos de configuración o texto en raíz (excluyendo .venv y datos)
for f in "$DIR_APP"/*.sh; do
  [ -e "$f" ] || continue
  chown "$USUARIO:$GRUPO" "$f"
  chmod 0750 "$f"
done

for f in "$DIR_APP"/*.env "$DIR_APP"/*.example; do
  [ -e "$f" ] || continue
  chown "$USUARIO:$GRUPO" "$f"
  chmod 0640 "$f"
done

# Directorio de datos y subdirectorios (sat_cli.py requiere 0700 en --datos)
if [ -d "$DIR_APP/datos" ]; then
  chown -R "$USUARIO:$GRUPO" "$DIR_APP/datos"
  find "$DIR_APP/datos" -type d -exec chmod 0700 {} +
  find "$DIR_APP/datos" -type f -exec chmod 0600 {} +
fi

echo "Aplicando permisos estrictos en $DIR_CRED..."
if [ -d "$DIR_CRED" ]; then
  chown "$USUARIO:$GRUPO" "$DIR_CRED"
  chmod 0700 "$DIR_CRED"
  for f in "$DIR_CRED"/*; do
    [ -e "$f" ] || continue
    chown "$USUARIO:$GRUPO" "$f"
    chmod 0600 "$f"
  done
fi

echo "Permisos aplicados correctamente."