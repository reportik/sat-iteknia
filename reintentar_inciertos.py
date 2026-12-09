#!/usr/bin/env python3
"""Reenvío automático controlado de flujos incompletos o inciertos del SAT.

Soporta flujos `incierto/404`, `pendiente/404` e `incidencia/5002`. El reintento
mantiene filtros por fecha y lado, el límite por flujo y las comprobaciones de
seguridad de datos existentes.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path

MAX_REINTENTOS = 1


def validar_datos(ruta: Path) -> None:
    ruta.mkdir(parents=True, exist_ok=True)
    info = ruta.stat()
    if info.st_mode & 0o077 or info.st_uid != os.getuid():
        raise ValueError("El directorio de datos requiere propietario actual y permisos 0700")


def escribir_seguro(ruta: Path, contenido: dict) -> None:
    ruta.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=ruta.parent, delete=False) as archivo:
        temporal = Path(archivo.name)
        try:
            archivo.write((json.dumps(contenido, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
            archivo.flush()
            os.fsync(archivo.fileno())
            os.chmod(temporal, 0o600)
            os.replace(temporal, ruta)
        finally:
            temporal.unlink(missing_ok=True)


def leer_json(ruta: Path, defecto: dict) -> dict:
    if not ruta.exists():
        return defecto
    try:
        valor = json.loads(ruta.read_text(encoding="utf-8"))
        return valor if isinstance(valor, dict) else defecto
    except (json.JSONDecodeError, OSError) as exc:
        print(f"ADVERTENCIA: no se pudo leer {ruta}: {type(exc).__name__}: {exc}", file=sys.stderr)
        return defecto


def fecha_en_rango(inicio: str, fin: str, desde: date | None, hasta: date | None) -> bool:
    try:
        inicio_fecha = date.fromisoformat(inicio)
        fin_fecha = date.fromisoformat(fin)
    except (TypeError, ValueError):
        return False
    if desde and fin_fecha < desde:
        return False
    if hasta and inicio_fecha > hasta:
        return False
    return True


def flujo_elegible(item: dict, incluir_5002: bool) -> bool:
    """Devuelve si el estado SAT está dentro de las categorías reintentables."""
    fase = str(item.get("fase") or "")
    codigo = str(item.get("codigo") or "")
    if fase == "incierto" and codigo == "404":
        return True
    if fase == "pendiente" and codigo == "404":
        return True
    if incluir_5002 and fase == "incidencia" and codigo == "5002":
        return True
    return False


def main() -> int:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--datos", type=Path, default=Path("datos"))
    parser.add_argument("--desde", type=date.fromisoformat)
    parser.add_argument("--hasta", type=date.fromisoformat)
    parser.add_argument("--lados", nargs="+", choices=("emitidos", "recibidos"))
    parser.add_argument(
        "--incluir-5002",
        action="store_true",
        default=True,
        help="Incluye flujos en incidencia con código 5002 (habilitado por defecto)",
    )
    parser.add_argument(
        "--solo-404",
        action="store_true",
        help="Limita el reintento a flujos 404; deshabilita explícitamente incidencias 5002",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if args.desde and args.hasta and args.desde > args.hasta:
        parser.error("--desde no puede ser posterior a --hasta")

    base_dir = Path(__file__).resolve().parent
    datos = args.datos if args.datos.is_absolute() else (base_dir / args.datos)

    try:
        validar_datos(datos)
    except (OSError, ValueError) as exc:
        print(f"ERROR: datos no válidos: {exc}", file=sys.stderr)
        return 1

    estado_ruta = datos / "estado.json"
    contador_ruta = datos / "reintentos-inciertos-auto.json"
    elegibles: list[tuple[str, dict]] = []
    omitidos_tope: list[str] = []
    omitidos_filtro: list[str] = []
    omitidos_opcion: list[str] = []

    try:
        bloqueo = (datos / ".lock").open("a+")
    except OSError as exc:
        print(f"ERROR: no se pudo abrir datos/.lock: {exc}", file=sys.stderr)
        return 1

    with bloqueo:
        try:
            fcntl.flock(bloqueo.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("OMITIDO: otra ejecución usa datos/.lock", file=sys.stderr)
            return 75

        estado = leer_json(estado_ruta, {})
        contador = leer_json(contador_ruta, {"version": 1, "flujos": {}})
        flujos_contador = contador.setdefault("flujos", {})

        for clave, item in estado.get("flujos", {}).items():
            if not isinstance(item, dict):
                continue
            incluir_5002 = args.incluir_5002 and not args.solo_404
            if args.solo_404 and str(item.get("fase") or "") == "incidencia" and str(item.get("codigo") or "") == "5002":
                omitidos_opcion.append(clave)
                continue
            if not flujo_elegible(item, incluir_5002=incluir_5002):
                continue
            try:
                _, lado, _ = clave.split("/", 2)
            except ValueError:
                continue
            if args.lados and lado not in args.lados:
                omitidos_filtro.append(clave)
                continue
            if not fecha_en_rango(
                str(item.get("inicio") or ""),
                str(item.get("fin") or ""),
                args.desde,
                args.hasta,
            ):
                omitidos_filtro.append(clave)
                continue

            contador_actual = flujos_contador.get(clave, 0)
            cantidad = (
                contador_actual
                if isinstance(contador_actual, int) and not isinstance(contador_actual, bool)
                else 0
            )
            if cantidad >= MAX_REINTENTOS:
                omitidos_tope.append(clave)
                continue
            elegibles.append((clave, item))

        fcntl.flock(bloqueo.fileno(), fcntl.LOCK_UN)

        if args.dry_run:
            for clave, _ in elegibles:
                print(f"DRY-RUN elegible: {clave}")
            for clave in omitidos_tope:
                print(f"OMITIDO por tope alcanzado: {clave}", file=sys.stderr)
            for clave in omitidos_filtro:
                print(f"OMITIDO por filtros --lados/--desde/--hasta: {clave}", file=sys.stderr)
            for clave in omitidos_opcion:
                print(f"OMITIDO por --solo-404 (5002 excluido): {clave}", file=sys.stderr)
            if not elegibles:
                print("DRY-RUN: no hay flujos elegibles.")
            return 0

        python_bin = base_dir / ".venv" / "bin" / "python"
        cli_bin = base_dir / "sat_cli.py"
        rangos: set[tuple[str, str]] = set()
        env_sat = os.environ.copy()
        env_sat.setdefault("SAT_CERT_FILE", "/etc/sat-iteknia-credenciales/efirma.cer")
        env_sat.setdefault("SAT_KEY_FILE", "/etc/sat-iteknia-credenciales/efirma.key")
        env_sat.setdefault("SAT_PASSWORD_FILE", "/etc/sat-iteknia-credenciales/clave.txt")

        for clave, item in elegibles:
            comando = [str(python_bin), str(cli_bin), "--datos", str(datos), "recuperar", clave, "--autorizar-reenvio"]
            try:
                resultado = subprocess.run(comando, cwd=str(base_dir), env=env_sat, check=False)
            except OSError as exc:
                print(f"ERROR recuperando {clave}: {type(exc).__name__}: {exc}", file=sys.stderr)
                continue
            if resultado.returncode != 0:
                print(f"ERROR recuperando {clave}: sat_cli.py terminó con código {resultado.returncode}", file=sys.stderr)
                continue

            flujos_contador[clave] = int(flujos_contador.get(clave, 0) or 0) + 1
            nueva_cantidad = flujos_contador[clave]
            contador["version"] = 1
            escribir_seguro(contador_ruta, contador)
            rangos.add((str(item["inicio"]), str(item["fin"])))
            print(
                f"REINTENTO AUTOMÁTICO {clave}: marcado como nuevo "
                f"({nueva_cantidad}/{MAX_REINTENTOS})"
            )

        for clave in omitidos_tope:
            print(f"OMITIDO por tope alcanzado: {clave}", file=sys.stderr)
        for clave in omitidos_filtro:
            print(f"OMITIDO por filtros --lados/--desde/--hasta: {clave}", file=sys.stderr)
        for clave in omitidos_opcion:
            print(f"OMITIDO por --solo-404 (5002 excluido): {clave}", file=sys.stderr)

        for inicio, fin in sorted(rangos):
            comando = [str(python_bin), str(cli_bin), "--datos", str(datos), "solicitar", "--desde", inicio, "--hasta", fin]
            try:
                resultado = subprocess.run(comando, cwd=str(base_dir), env=env_sat, check=False)
            except OSError as exc:
                print(f"ERROR solicitando {inicio}_{fin}: {type(exc).__name__}: {exc}", file=sys.stderr)
                continue
            if resultado.returncode not in (0, 2):
                print(f"ERROR solicitando {inicio}_{fin}: código {resultado.returncode}", file=sys.stderr)
            else:
                print(f"SOLICITUD ejecutada: {inicio} a {fin}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
