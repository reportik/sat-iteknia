#!/usr/bin/env python3
import argparse
import os
import re
import sys
import zipfile
from pathlib import Path

BASE_PAQUETES = Path("/var/www/sat-iteknia/datos/paquetes")
PUNTO_MONTAJE = Path("/mnt/nas-contabilidad")
DESTINO_ITEKNIA = PUNTO_MONTAJE / "DESCARGAS" / "ITEKNIA"

MAPA_LADOS = {
    "emitidos": "EMITIDOS",
    "recibidos": "RECIBIDOS",
}

def main() -> int:
    parser = argparse.ArgumentParser(description="Extrae XML del SAT hacia el NAS por Año/Mes/Día.")
    parser.add_argument("--fecha", help="Fecha específica YYYY-MM-DD (si se omite, sincroniza todos los días)")
    args = parser.parse_args()

    if not os.path.ismount(PUNTO_MONTAJE):
        print(f"ERROR: El NAS no está montado en {PUNTO_MONTAJE}. Abortando extracción.", file=sys.stderr)
        return 1

    if not DESTINO_ITEKNIA.is_dir():
        print(f"ERROR: No existe la ruta destino {DESTINO_ITEKNIA}.", file=sys.stderr)
        return 1

    if not BASE_PAQUETES.is_dir():
        print("No existe el directorio local de paquetes aún.")
        return 0

    patron_periodo = re.compile(r"^(\d{4})-(\d{2})-(\d{2})_\d{4}-\d{2}-\d{2}$")
    filtro_prefijo = f"{args.fecha}_" if args.fecha else None

    copiados = 0
    omitidos = 0

    for dir_periodo in sorted(BASE_PAQUETES.iterdir()):
        if not dir_periodo.is_dir():
            continue
        if filtro_prefijo and not dir_periodo.name.startswith(filtro_prefijo):
            continue

        match = patron_periodo.match(dir_periodo.name)
        if not match:
            continue
        anio, mes, dia = match.group(1), match.group(2), match.group(3)

        for lado_local, carpeta_nas in MAPA_LADOS.items():
            dir_xml_zips = dir_periodo / lado_local / "xml"
            if not dir_xml_zips.is_dir():
                continue

            carpeta_salida = DESTINO_ITEKNIA / carpeta_nas / anio / mes / dia

            for archivo_zip in sorted(dir_xml_zips.rglob("*.zip")):
                with zipfile.ZipFile(archivo_zip, "r") as zf:
                    for miembro in zf.infolist():
                        if miembro.is_dir() or not miembro.filename.lower().endswith(".xml"):
                            continue

                        nombre_xml = Path(miembro.filename).name
                        if not nombre_xml:
                            continue

                        carpeta_salida.mkdir(parents=True, exist_ok=True)
                        ruta_final = carpeta_salida / nombre_xml

                        if ruta_final.exists() and ruta_final.stat().st_size > 0:
                            omitidos += 1
                            continue

                        ruta_final.write_bytes(zf.read(miembro.filename))
                        copiados += 1

    print(f"Extracción NAS completada: {copiados} XML nuevos copiados, {omitidos} ya existían.")
    return 0

if __name__ == "__main__":
    sys.exit(main())
