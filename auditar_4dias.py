#!/usr/bin/env python3
"""Audita Hoy - 4 días en carpeta temporal vs NAS y envía correo diario CON/SIN VARIACION."""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import smtplib
import ssl
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timedelta
from email.message import EmailMessage
from html import escape as html_escape
from pathlib import Path
from zoneinfo import ZoneInfo

from paquetes import uuid_xml

ZONA = ZoneInfo("America/Mexico_City")
PUNTO_MONTAJE = Path("/mnt/nas-contabilidad")
DESTINO_ITEKNIA = PUNTO_MONTAJE / "DESCARGAS" / "ITEKNIA"
FECHA_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")
PENDIENTE_PATH = Path("datos/auditoria-4d-pendiente.json")


def extraer_fecha_bytes(contenido: bytes) -> tuple[str, str, str] | None:
    """Extrae (aaaa, mm, dd) desde Fecha o FechaTimbrado del XML en memoria."""
    try:
        raiz = ET.fromstring(contenido)
    except Exception:
        return None

    candidatos = [raiz.attrib.get("Fecha") or raiz.attrib.get("fecha") or ""]
    for elem in raiz.iter():
        if elem.tag.endswith("TimbreFiscalDigital"):
            candidatos.append(elem.attrib.get("FechaTimbrado") or "")
            break

    for valor in candidatos:
        m = FECHA_RE.match(valor.strip())
        if m:
            return m.group(1), m.group(2), m.group(3)
    return None


def obtener_uuids_de_zips(
    carpeta_paquetes: Path, periodo: str, lado: str
) -> dict[str, tuple[str, bytes]]:
    """Devuelve {UUID_UPPER: (nombre_original, bytes_xml)} de los ZIP descargados."""
    dir_xml_zips = carpeta_paquetes / periodo / lado / "xml"
    encontrados: dict[str, tuple[str, bytes]] = {}
    if not dir_xml_zips.is_dir():
        print(f"ADVERTENCIA: no existe {dir_xml_zips}", file=sys.stderr)
        return encontrados

    for ruta_zip in sorted(dir_xml_zips.rglob("*.zip")):
        try:
            with zipfile.ZipFile(ruta_zip, "r") as zf:
                for miembro in zf.infolist():
                    if miembro.is_dir() or not miembro.filename.lower().endswith(".xml"):
                        continue
                    contenido = zf.read(miembro.filename)
                    uid = uuid_xml(contenido).upper()
                    if not uid:
                        continue
                    encontrados[uid] = (miembro.filename, contenido)
        except zipfile.BadZipFile:
            print(f"ADVERTENCIA: ZIP ilegible {ruta_zip}", file=sys.stderr)
            continue
    return encontrados


def obtener_uuids_reutilizables(
    carpeta_paquetes: Path, periodo: str, lado: str
) -> dict[str, tuple[str, bytes]]:
    """Reúne XML válidos ya descargados en una carpeta de paquetes SAT."""
    dir_xml_zips = carpeta_paquetes / periodo / lado / "xml"
    encontrados: dict[str, tuple[str, bytes]] = {}
    if not dir_xml_zips.is_dir():
        return encontrados

    for ruta_zip in sorted(dir_xml_zips.rglob("*.zip")):
        try:
            with zipfile.ZipFile(ruta_zip, "r") as zf:
                for miembro in zf.infolist():
                    if miembro.is_dir() or not miembro.filename.lower().endswith(".xml"):
                        continue
                    contenido = zf.read(miembro.filename)
                    uid = uuid_xml(contenido).upper()
                    if uid:
                        encontrados[uid] = (miembro.filename, contenido)
        except (zipfile.BadZipFile, OSError):
            continue
    return encontrados


def obtener_uuids_en_nas(fecha_iso: str, lado_nas: str) -> tuple[set[str], Path]:
    """Obtiene los UUID ya presentes en la NAS para una fecha YYYY-MM-DD."""
    aaaa, mm, dd = fecha_iso.split("-")
    carpeta_dia = DESTINO_ITEKNIA / lado_nas / aaaa / mm / dd
    carpeta_mes = DESTINO_ITEKNIA / lado_nas / aaaa / mm
    uuids: set[str] = set()

    if carpeta_dia.is_dir():
        for xml in sorted(carpeta_dia.glob("*.xml")):
            try:
                uid = uuid_xml(xml.read_bytes()).upper()
                if uid:
                    uuids.add(uid)
            except Exception:
                continue

    if carpeta_mes.is_dir():
        for xml in sorted(carpeta_mes.glob("*.xml")):
            try:
                contenido = xml.read_bytes()
                if extraer_fecha_bytes(contenido) != (aaaa, mm, dd):
                    continue
                uid = uuid_xml(contenido).upper()
                if uid:
                    uuids.add(uid)
            except Exception:
                continue

    return uuids, carpeta_dia


def enviar_correo_variacion(asunto: str, html: str, texto_plano: str) -> bool:
    host = os.environ["SMTP_HOST"]
    port = int(os.environ.get("SMTP_PORT", "587"))
    user = os.environ["SMTP_USER"]
    password = os.environ["SMTP_PASS"]
    destinatarios = [c.strip() for c in os.environ["SMTP_TO"].split(",") if c.strip()]

    msg = EmailMessage()
    msg["Subject"] = asunto
    msg["From"] = user
    msg["To"] = ", ".join(destinatarios)
    msg.set_content(texto_plano)
    msg.add_alternative(html, subtype="html")

    contexto = ssl.create_default_context()
    try:
        if port == 465:
            with smtplib.SMTP_SSL(host, port, context=contexto, timeout=30) as server:
                server.login(user, password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=30) as server:
                server.starttls(context=contexto)
                server.login(user, password)
                server.send_message(msg)
    except smtplib.SMTPException as e:
        print(f"ERROR enviando correo: {e}", file=sys.stderr)
        return False
    return True


def _preparar_directorio_temp(ruta: Path) -> None:
    ruta.mkdir(parents=True, exist_ok=True)
    os.chmod(ruta, 0o700)


def registrar_pendiente(fecha_str: str, motivos: list[str], detalle_lados: dict[str, dict], r_seg_codigo: int | None) -> None:
    estado = {
        "fecha_auditada": fecha_str,
        "detectado_en": datetime.now(ZONA).isoformat(),
        "motivo": motivos,
        "seguir_codigo_2": r_seg_codigo == 2,
        "flujos": detalle_lados,
    }
    PENDIENTE_PATH.parent.mkdir(parents=True, exist_ok=True)
    PENDIENTE_PATH.write_text(
        json.dumps(estado, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    os.chmod(PENDIENTE_PATH, 0o600)
    print(
        f"PENDIENTE 16:30: {fecha_str}; motivo={','.join(motivos)}; "
        "se revalidará si existe descarga real.",
        file=sys.stderr,
    )


def limpiar_pendiente(fecha_str: str) -> None:
    if not PENDIENTE_PATH.exists():
        return
    try:
        estado = json.loads(PENDIENTE_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        PENDIENTE_PATH.unlink(missing_ok=True)
        print("PENDIENTE: se limpió un archivo inválido previo.", file=sys.stderr)
        return
    if estado.get("fecha_auditada") == fecha_str:
        PENDIENTE_PATH.unlink(missing_ok=True)
        print(f"PENDIENTE resuelto y limpio para {fecha_str}.")


def depurar_pendiente_fuera_ventana(hoy: object) -> None:
    """Elimina pendientes anteriores a Hoy-4 o posteriores al ciclo vigente."""
    if not PENDIENTE_PATH.exists():
        return
    try:
        estado = json.loads(PENDIENTE_PATH.read_text(encoding="utf-8"))
        pendiente = datetime.strptime(str(estado.get("fecha_auditada", "")), "%Y-%m-%d").date()
    except (json.JSONDecodeError, OSError, ValueError, TypeError):
        PENDIENTE_PATH.unlink(missing_ok=True)
        print("PENDIENTE: se limpió un registro inválido previo.", file=sys.stderr)
        return

    hoy_fecha = hoy if hasattr(hoy, "isoformat") else datetime.strptime(str(hoy), "%Y-%m-%d").date()
    limite = hoy_fecha - timedelta(days=4)
    if pendiente < limite or pendiente > hoy_fecha:
        PENDIENTE_PATH.unlink(missing_ok=True)
        print(
            f"PENDIENTE huérfano limpiado: {pendiente} quedó fuera de la ventana ({limite} a {hoy_fecha}).",
            file=sys.stderr,
        )


def calcular_variacion_real(uuids_sat: set[str], uuids_nas: set[str]) -> tuple[list[str], list[str]]:
    """Devuelve nuevos y ausentes solo cuando la descarga del SAT contiene XMLs."""
    if not uuids_sat:
        return [], []
    nuevos = sorted(uuids_sat - uuids_nas)
    ausentes = sorted(uuids_nas - uuids_sat)
    return nuevos, ausentes


def filtrar_flujos_fecha(datos_temp: Path, fecha_str: str) -> dict[str, dict]:
    """Devuelve únicamente los flujos XML y meta cuyo período sea fecha_str."""
    estado_path = datos_temp / "estado.json"
    if not estado_path.is_file():
        return {}
    try:
        estado = json.loads(estado_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}

    prefijo = f"{fecha_str}_{fecha_str}/"
    flujos: dict[str, dict] = {}
    for clave, item in (estado.get("flujos") or {}).items():
        propio_por_clave = isinstance(clave, str) and clave.startswith(prefijo)
        propio_por_rango = item.get("inicio") == fecha_str and item.get("fin") == fecha_str
        if propio_por_clave or propio_por_rango:
            flujos[str(clave)] = item
    return flujos


def analizar_flujos_fecha(
    flujos: dict[str, dict],
    estado_disponible: bool,
    correspondia_consultarlos: bool,
) -> list[str]:
    """Convierte el estado real de fecha_str en motivos fieles de pendiente."""
    if not flujos:
        if estado_disponible and correspondia_consultarlos:
            return ["flujos_no_existentes_fecha"]
        return []

    motivos: list[str] = []
    for clave, item in sorted(flujos.items()):
        fase = str(item.get("fase") or "desconocida")
        codigo = str(item.get("codigo") or item.get("codigo_solicitud") or "")
        if fase in {"pendiente", "descarga"}:
            motivos.append(f"{fase}:{clave}" + (f":codigo_{codigo}" if codigo else ""))
        elif fase in {"nuevo", "incierto", "incidencia"}:
            motivo = f"{fase}:{clave}"
            if codigo:
                motivo += f":codigo_{codigo}"
            motivos.append(motivo)
    return sorted(set(motivos))


def calcular_pendiente(
    r_seg_codigo: int | None,
    detalle_lados: dict[str, dict],
    hay_variacion: bool,
    revalidando: bool,
    flujos_fecha: dict[str, dict] | None = None,
    estado_disponible: bool = False,
    correspondia_consultarlos: bool = False,
) -> list[str]:
    """Determina pendiente usando el estado propio de fecha_str, no fechas ajenas."""
    if flujos_fecha is not None:
        return analizar_flujos_fecha(flujos_fecha, estado_disponible, correspondia_consultarlos)

    # Compatibilidad de llamadas directas/pruebas sin estado.json.
    motivos: list[str] = []
    if r_seg_codigo == 2:
        motivos.append("seguir_codigo_2")

    # Un flujo con 0 comprobantes no es error por sí mismo. Puede ser un día
    # legítimamente vacío mientras el otro flujo sí tiene XML descargados.
    return motivos


def explicar_motivos_pendiente(motivos: list[str]) -> str:
    traducciones = {
        "seguir_codigo_2": "el seguimiento global dejó la descarga incompleta",
        "flujos_no_existentes_fecha": "no existen todavía los flujos de esta fecha en estado.json",
        "descarga_incompleta": "la descarga todavía está incompleta",
    }
    explicaciones: list[str] = []
    for motivo in motivos:
        if motivo in traducciones:
            explicaciones.append(traducciones[motivo])
            continue
        fase, clave, *resto = motivo.split(":", 2)
        codigo = f" ({resto[0].replace('codigo_', 'código ')} )" if resto else ""
        nombre = clave.replace("/emitidos/xml", " EMITIDOS XML")
        nombre = nombre.replace("/emitidos/meta", " EMITIDOS METADATA")
        nombre = nombre.replace("/recibidos/xml", " RECIBIDOS XML")
        nombre = nombre.replace("/recibidos/meta", " RECIBIDOS METADATA")
        nombres_fase = {
            "pendiente": "flujo pendiente en el SAT",
            "descarga": "paquete propio en descarga",
            "nuevo": "flujo aún sin solicitar",
            "incierto": "no fue confirmada la solicitud propia",
            "incidencia": "hubo una incidencia en el flujo propio",
        }
        explicaciones.append(f"{nombres_fase.get(fase, 'estado propio desconocido')} — {nombre}{codigo}")
    return "; ".join(explicaciones)


def construir_resumen_simple(fecha_str: str, detalle_lados: dict[str, dict], motivos: list[str], revalidando: bool) -> tuple[str, str]:
    lineas = [f"Auditoría 4 días — {fecha_str}"]
    if revalidando:
        lineas.append("Revalidación 16:30")

    hay_variacion = False
    for lado_sat in ("emitidos", "recibidos"):
        info = detalle_lados[lado_sat]
        nombre = lado_sat.upper()
        nuevos = len(info["copiados_a_nas"])
        if nuevos > 0:
            hay_variacion = True
            lineas.append(f"{nombre}: CON VARIACION: {nuevos} NUEVOS")
        else:
            lineas.append(f"{nombre}: SIN VARIACION")
        lineas.append(f"NAS: {info['total_nas_final']}")
        lineas.append(f"TOTAL: {info['total_nas_final']}")

    if motivos:
        lineas.append("")
        lineas.append("PENDIENTE SAT:")
        lineas.append(f"{explicar_motivos_pendiente(motivos)}. El total todavía puede cambiar.")

    ausentes_emitidos = detalle_lados["emitidos"]["ausentes_en_sat"]
    ausentes_recibidos = detalle_lados["recibidos"]["ausentes_en_sat"]
    if ausentes_emitidos or ausentes_recibidos:
        lineas.append("")
        lineas.append("LOS SIGUIENTES XML YA NO APARECIERON EN SAT")
        lineas.append("EMITIDOS:")
        lineas.extend(f"- {uid}" for uid in ausentes_emitidos)
        if not ausentes_emitidos:
            lineas.append("- Ninguno")
        lineas.append("RECIBIDOS:")
        lineas.extend(f"- {uid}" for uid in ausentes_recibidos)
        if not ausentes_recibidos:
            lineas.append("- Ninguno")
        lineas.append("Nota: conviene verificar estos UUIDs antes de asumir cancelación.")

    texto = "\n".join(lineas)

    html_lineas = [f"<h3>Auditoría 4 días — {html_escape(fecha_str)}</h3>"]
    if revalidando:
        html_lineas.append("<p><b>Revalidación 16:30</b></p>")
    for lado_sat in ("emitidos", "recibidos"):
        info = detalle_lados[lado_sat]
        nombre = lado_sat.upper()
        nuevos = len(info["copiados_a_nas"])
        estado = f"CON VARIACION: {nuevos} NUEVOS" if nuevos > 0 else "SIN VARIACION"
        html_lineas.append(
            f"<p><b>{nombre}</b><br>NAS: {info['total_nas_final']}<br>"
            f"{estado}<br>TOTAL: {info['total_nas_final']}</p>"
        )
    if motivos:
        html_lineas.append(
            f"<p><b>PENDIENTE SAT</b><br>{html_escape(explicar_motivos_pendiente(motivos))}. "
            "El total todavía puede cambiar. Los XML que ya llegaron siguen incluidos arriba.</p>"
        )
    if ausentes_emitidos or ausentes_recibidos:
        html_lineas.append("<h4>LOS SIGUIENTES XML YA NO APARECIERON EN SAT</h4>")
        filas_ausentes: list[str] = []
        for lado, uuids in (("EMITIDOS", ausentes_emitidos), ("RECIBIDOS", ausentes_recibidos)):
            for uid in uuids:
                filas_ausentes.append(
                    f"<tr><td>{lado}</td><td><code>{html_escape(uid)}</code></td></tr>"
                )
        html_lineas.append(
            '<table border="1" cellpadding="6" cellspacing="0" '
            'style="border-collapse: collapse; font-size: 13px;">'
            "<thead><tr><th>FLUJO</th><th>UUID</th></tr></thead>"
            f"<tbody>{''.join(filas_ausentes)}</tbody></table>"
        )
        html_lineas.append("<p>Conviene verificar estos UUIDs antes de asumir cancelación.</p>")

    return "\n".join(html_lineas), texto


def _main_legacy2() -> int:
    os.umask(0o077)
    parser = argparse.ArgumentParser(
        description="Compara descarga temporal de Hoy-4 contra NAS y envía correo diario."
    )
    parser.add_argument("--fecha", help="Fecha YYYY-MM-DD a auditar (default: Hoy - 4 días)")
    parser.add_argument("--datos-temp", type=Path, default=Path("datos/auditoria_4d_temp"))
    parser.add_argument("--salida-json", type=Path, default=Path("datos/ultima-comparacion-4d.json"))
    parser.add_argument(
        "--sin-descarga",
        action="store_true",
        help="Usa lo ya descargado en --datos-temp sin llamar al SAT",
    )
    parser.add_argument(
        "--no-email",
        action="store_true",
        help="No envía correo (útil para pruebas)",
    )
    parser.add_argument(
        "--revalidar",
        action="store_true",
        help="Indica que esta ejecución es una revalidación de las 16:30",
    )
    args = parser.parse_args()

    if not args.no_email:
        faltantes = [
            k for k in ("SMTP_HOST", "SMTP_USER", "SMTP_PASS", "SMTP_TO") if k not in os.environ
        ]
        if faltantes:
            print(f"ERROR: faltan variables SMTP: {faltantes}", file=sys.stderr)
            return 1

    if not os.path.ismount(PUNTO_MONTAJE) or not DESTINO_ITEKNIA.is_dir():
        print("ERROR: NAS no montada o ruta destino inexistente.", file=sys.stderr)
        return 1

    fecha_obj = (
        datetime.strptime(args.fecha, "%Y-%m-%d").date()
        if args.fecha
        else (datetime.now(ZONA).date() - timedelta(days=4))
    )
    fecha_str = fecha_obj.isoformat()
    periodo = f"{fecha_str}_{fecha_str}"

    base_dir = Path(__file__).resolve().parent
    depurar_pendiente_fuera_ventana(datetime.now(ZONA).date())

    python_bin = base_dir / ".venv" / "bin" / "python"
    cli_bin = base_dir / "sat_cli.py"

    env_sat = os.environ.copy()
    env_sat.setdefault("SAT_CERT_FILE", "/etc/sat-iteknia-credenciales/efirma.cer")
    env_sat.setdefault("SAT_KEY_FILE", "/etc/sat-iteknia-credenciales/efirma.key")
    env_sat.setdefault("SAT_PASSWORD_FILE", "/etc/sat-iteknia-credenciales/clave.txt")

    if not args.sin_descarga:
        r_sol = subprocess.run(
            [
                str(python_bin),
                str(cli_bin),
                "--datos",
                str(args.datos_temp),
                "solicitar",
                "--desde",
                fecha_str,
                "--hasta",
                fecha_str,
            ],
            cwd=str(base_dir),
            env=env_sat,
            check=False,
        )
        if r_sol.returncode not in (0, 2):
            print(
                f"ERROR: falló 'solicitar' (código {r_sol.returncode}). No se envía correo.",
                file=sys.stderr,
            )
            return 2

        r_seg = subprocess.run(
            [str(python_bin), str(cli_bin), "--datos", str(args.datos_temp), "seguir"],
            cwd=str(base_dir),
            env=env_sat,
            check=False,
        )
        r_seg_codigo = r_seg.returncode
        if r_seg.returncode not in (0, 2):
            print(
                f"ERROR: falló 'seguir' (código {r_seg.returncode}). No se envía correo.",
                file=sys.stderr,
            )
            return 2

        xml_faltante = any(
            not obtener_uuids_reutilizables(args.datos_temp / "paquetes", periodo, lado)
            for lado in ("emitidos", "recibidos")
        )
        if r_seg.returncode == 2 or xml_faltante:
            espera = int(os.environ.get("AUDITAR_SEGUNDO_SEGUIR_ESPERA", "30"))
            espera = max(5, min(espera, 120))
            print(
                f"Revalidación corta: esperando {espera}s antes de un segundo 'seguir'.",
                file=sys.stderr,
            )
            time.sleep(espera)
            r_seg_2 = subprocess.run(
                [str(python_bin), str(cli_bin), "--datos", str(args.datos_temp), "seguir"],
                cwd=str(base_dir),
                env=env_sat,
                check=False,
            )
            r_seg_codigo = r_seg_2.returncode
            if r_seg_2.returncode not in (0, 2):
                print(
                    f"ERROR: falló el segundo 'seguir' (código {r_seg_2.returncode}).",
                    file=sys.stderr,
                )
                return 2
        if r_seg_codigo == 2:
            print(
                "ADVERTENCIA: el último 'seguir' dejó algún flujo pendiente/en cola; "
                "se usará la base disponible sin tocar datos ajenos.",
                file=sys.stderr,
            )

    mapa_lados = {"emitidos": "EMITIDOS", "recibidos": "RECIBIDOS"}
    filas_html: list[str] = []
    detalle_lados: dict[str, dict] = {}
    hay_variacion = False

    for lado_sat, lado_nas in mapa_lados.items():
        xmls_sat = obtener_uuids_reutilizables(args.datos_temp / "paquetes", periodo, lado_sat)
        uuids_nas, carpeta_dia = obtener_uuids_en_nas(fecha_str, lado_nas)
        uuids_sat = set(xmls_sat.keys())

        nuevos, ausentes_en_sat = calcular_variacion_real(uuids_sat, uuids_nas)

        copiados_nas = 0
        if nuevos:
            carpeta_dia.mkdir(parents=True, exist_ok=True)
            for uid in nuevos:
                nombre_original, contenido = xmls_sat[uid]
                nombre = Path(nombre_original).name
                if not nombre or nombre in (".", ".."):
                    nombre = f"{uid}.xml"
                destino_xml = carpeta_dia / nombre

                if destino_xml.exists() and destino_xml.stat().st_size > 0:
                    continue
                destino_xml.write_bytes(contenido)
                copiados_nas += 1

        if nuevos or ausentes_en_sat:
            hay_variacion = True

        detalle_lados[lado_sat] = {
            "total_sat": len(uuids_sat),
            "total_nas": len(uuids_nas),
            "nuevos_en_sat": nuevos,
            "ausentes_en_sat": ausentes_en_sat,
            "copiados_a_nas": copiados_nas,
        }

        filas_html.append(
            "<tr>"
            f"<td>{lado_sat.capitalize()}</td>"
            f"<td>{len(uuids_sat)}</td>"
            f"<td>{len(uuids_nas)}</td>"
            f"<td>{len(nuevos)}</td>"
            f"<td>{len(ausentes_en_sat)}</td>"
            f"<td>{copiados_nas}</td>"
            "</tr>"
        )

    estado_temp_path = args.datos_temp / "estado.json"
    estado_disponible = estado_temp_path.is_file()
    flujos_fecha = filtrar_flujos_fecha(args.datos_temp, fecha_str)
    correspondia_consultarlos = (not args.sin_descarga) or args.revalidar
    motivos = calcular_pendiente(
        r_seg_codigo,
        detalle_lados,
        any(d["copiados_a_nas"] for d in detalle_lados.values()),
        args.revalidar,
        flujos_fecha=flujos_fecha,
        estado_disponible=estado_disponible,
        correspondia_consultarlos=correspondia_consultarlos,
    )
    pendiente = bool(motivos)
    if pendiente:
        hay_variacion = False
        detalle_pendiente = json.loads(json.dumps(detalle_lados, ensure_ascii=False))
        filas_html = []
        for lado, info in detalle_pendiente.items():
            info["nuevos_en_sat"] = []
            info["ausentes_en_sat"] = []
            filas_html.append(
                "<tr>"
                f"<td>{lado.capitalize()}</td>"
                f"<td>{info['total_sat']}</td>"
                f"<td>{info['total_nas']}</td>"
                "<td>0</td><td>0</td>"
                f"<td>{info['copiados_a_nas']}</td>"
                "</tr>"
            )
        registrar_pendiente(fecha_str, [], detalle_pendiente, r_seg_codigo)
        detalle_lados = detalle_pendiente
    else:
        print(f"AUDITORÍA resuelta: {fecha_str} sin descarga pendiente.")
        limpiar_pendiente(fecha_str)

    etiqueta_variacion = "CON VARIACION" if hay_variacion else "SIN VARIACION"
    asunto = f"[SAT Iteknia] {etiqueta_variacion} — Comparación 4 días ({fecha_str})"

    bloques_uuids = ""
    for lado_sat, info in detalle_lados.items():
        if info["nuevos_en_sat"] or info["ausentes_en_sat"]:
            bloques_uuids += f"<h4>{lado_sat.capitalize()}</h4><ul>"
            for u in info["nuevos_en_sat"]:
                bloques_uuids += f"<li><b>Nuevo en SAT (subir al sistema):</b> {html_escape(u)}</li>"
            for u in info["ausentes_en_sat"]:
                bloques_uuids += (
                    f"<li><b>En NAS pero no en descarga de SAT (verificar):</b> {html_escape(u)}</li>"
                )
            bloques_uuids += "</ul>"

    generado_en = datetime.now(ZONA).isoformat()
    html = f"""
    <html><body style="font-family: Arial, sans-serif; color: #222;">
      <h3>Auditoría de Variaciones (4 días) — {etiqueta_variacion}</h3>
      <p><b>Fecha auditada:</b> {fecha_str}<br>
      <b>Generado:</b> {generado_en}</p>
      <table border="1" cellpadding="6" cellspacing="0" style="border-collapse: collapse; font-size: 13px;">
        <thead style="background-color: #f0f0f0;">
          <tr>
            <th>Flujo</th>
            <th>XML en SAT (Temp)</th>
            <th>XML en NAS</th>
            <th>Nuevos (Subir)</th>
            <th>En NAS (no en descarga)</th>
            <th>Copiados a NAS</th>
          </tr>
        </thead>
        <tbody>{''.join(filas_html)}</tbody>
      </table>
      {bloques_uuids or "<p>No se encontraron variaciones respecto a lo almacenado en la NAS.</p>"}
    </body></html>
    """
    texto_plano = f"Auditoría 4 días ({fecha_str}) - {etiqueta_variacion}. Generado: {generado_en}"

    args.salida_json.parent.mkdir(parents=True, exist_ok=True)
    args.salida_json.write_text(
        json.dumps(
            {
                "fecha_auditada": fecha_str,
                "generado": generado_en,
                "resultado": "PENDIENTE SAT (REVALIDACIÓN)" if pendiente else etiqueta_variacion,
                "hay_variacion": hay_variacion,
                "flujos": detalle_lados,
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    if not args.no_email:
        if pendiente:
            if args.revalidar:
                etiqueta_variacion = "PENDIENTE SAT (REVALIDACIÓN)"
                asunto = f"[SAT Iteknia] PENDIENTE DE DESCARGA SAT (REVALIDACIÓN) — {fecha_str}"
                html = f"""
                <html><body style="font-family: Arial, sans-serif; color: #222;">
                  <h3>Pendiente de descarga SAT — Revalidación 16:30</h3>
                  <p><b>Fecha auditada:</b> {fecha_str}<br><b>Generado:</b> {generado_en}</p>
                  <p>El SAT todavía no entregó paquetes listos en esta consulta.</p>
                </body></html>
                """
                texto_plano = (
                    f"PENDIENTE DE DESCARGA SAT (REVALIDACIÓN) para {fecha_str}. "
                    "El SAT todavía no entregó paquetes listos en esta consulta."
                )
                if not enviar_correo_variacion(asunto, html, texto_plano):
                    return 3
            print(
                f"AUDITORÍA pendiente: se registró la condición para {fecha_str}; "
                "la revalidación continuará.",
                file=sys.stderr,
            )
        elif hay_variacion:
            if not enviar_correo_variacion(asunto, html, texto_plano):
                return 3
            limpiar_pendiente(fecha_str)
            print(f"Auditoría 4 días completada y correo enviado ({etiqueta_variacion}) para {fecha_str}.")
        else:
            limpiar_pendiente(fecha_str)
            if args.revalidar:
                asunto = f"[SAT Iteknia] SIN VARIACION — Revalidación 16:30 ({fecha_str})"
                html = f"""
                <html><body style="font-family: Arial, sans-serif; color: #222;">
                  <h3>Revalidación de Variaciones (4 días) — SIN VARIACION</h3>
                  <p><b>Fecha auditada:</b> {fecha_str}<br><b>Generado:</b> {generado_en}</p>
                  <p>En el reintento de las 16:30 no existen cambios y seguimos igual sin variación.</p>
                </body></html>
                """
                texto_plano = f"Revalidación 16:30 SIN VARIACION para {fecha_str}. No existen cambios."
                if not enviar_correo_variacion(asunto, html, texto_plano):
                    return 3
            print(f"Auditoría resuelta sin variación para {fecha_str}; correo {'enviado' if args.revalidar else 'omitido'}.")
    else:
        print(f"Auditoría 4 días completada sin envío de correo ({etiqueta_variacion}) para {fecha_str}.")
        if not pendiente:
            limpiar_pendiente(fecha_str)
    return 0


def main() -> int:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="Compara Hoy-4 descargado temporalmente contra la NAS.")
    parser.add_argument("--fecha", help="Fecha YYYY-MM-DD (default: Hoy - 4 días)")
    parser.add_argument("--datos-temp", type=Path, default=Path("datos/auditoria_4d_temp"))
    parser.add_argument("--salida-json", type=Path, default=Path("datos/ultima-comparacion-4d.json"))
    parser.add_argument("--sin-descarga", action="store_true", help="No solicitar; evalúa lo ya descargado")
    parser.add_argument("--no-email", action="store_true", help="No enviar correo")
    parser.add_argument("--revalidar", action="store_true", help="Revalidar y enviar el resumen de las 16:30")
    args = parser.parse_args()

    if not args.no_email:
        faltantes = [k for k in ("SMTP_HOST", "SMTP_USER", "SMTP_PASS", "SMTP_TO") if k not in os.environ]
        if faltantes:
            print(f"ERROR: faltan variables SMTP: {faltantes}", file=sys.stderr)
            return 1

    if not os.path.ismount(PUNTO_MONTAJE) or not DESTINO_ITEKNIA.is_dir():
        print("ERROR: NAS no montada o ruta destino inexistente.", file=sys.stderr)
        return 1

    fecha_obj = datetime.strptime(args.fecha, "%Y-%m-%d").date() if args.fecha else datetime.now(ZONA).date() - timedelta(days=4)
    fecha_str = fecha_obj.isoformat()
    periodo = f"{fecha_str}_{fecha_str}"

    base_dir = Path(__file__).resolve().parent
    depurar_pendiente_fuera_ventana(datetime.now(ZONA).date())
    python_bin = base_dir / ".venv" / "bin" / "python"
    cli_bin = base_dir / "sat_cli.py"
    env_sat = os.environ.copy()
    env_sat.setdefault("SAT_CERT_FILE", "/etc/sat-iteknia-credenciales/efirma.cer")
    env_sat.setdefault("SAT_KEY_FILE", "/etc/sat-iteknia-credenciales/efirma.key")
    env_sat.setdefault("SAT_PASSWORD_FILE", "/etc/sat-iteknia-credenciales/clave.txt")

    r_seg_codigo: int | None = None
    if not args.sin_descarga:
        r_sol = subprocess.run([
            str(python_bin), str(cli_bin), "--datos", str(args.datos_temp), "solicitar",
            "--desde", fecha_str, "--hasta", fecha_str,
        ], cwd=str(base_dir), env=env_sat, check=False)
        if r_sol.returncode not in (0, 2):
            print(f"ERROR: falló 'solicitar' (código {r_sol.returncode}). No se copia nada a la NAS.", file=sys.stderr)
            return 2

    r_seg = subprocess.run([
        str(python_bin), str(cli_bin), "--datos", str(args.datos_temp), "seguir"
    ], cwd=str(base_dir), env=env_sat, check=False)
    r_seg_codigo = r_seg.returncode
    if r_seg.returncode not in (0, 2):
        print(f"ERROR: falló 'seguir' (código {r_seg.returncode}).", file=sys.stderr)
        return 2

    detalle_lados: dict[str, dict] = {}
    for lado_sat in ("emitidos", "recibidos"):
        xmls_sat = obtener_uuids_reutilizables(args.datos_temp / "paquetes", periodo, lado_sat)
        uuids_nas, carpeta_dia = obtener_uuids_en_nas(fecha_str, lado_sat.upper())
        nuevos, ausentes = calcular_variacion_real(set(xmls_sat), uuids_nas)

        copiados: list[str] = []
        if nuevos:
            carpeta_dia.mkdir(parents=True, exist_ok=True)
            os.chmod(carpeta_dia, 0o700)
            for uid in nuevos:
                nombre_original, contenido = xmls_sat[uid]
                if extraer_fecha_bytes(contenido) != tuple(fecha_str.split("-")):
                    print(f"ADVERTENCIA: XML descartado por fecha distinta: {uid}", file=sys.stderr)
                    continue
                if uuid_xml(contenido).upper() != uid:
                    print(f"ADVERTENCIA: UUID inconsistente, XML descartado: {uid}", file=sys.stderr)
                    continue

                nombre = Path(nombre_original).name
                if not nombre or nombre in (".", ".."):
                    nombre = f"{uid}.xml"
                destino = carpeta_dia / nombre
                if destino.exists() and destino.stat().st_size > 0:
                    continue

                temporal = carpeta_dia / f".{nombre}.tmp"
                temporal.write_bytes(contenido)
                os.chmod(temporal, 0o600)
                os.replace(temporal, destino)
                copiados.append(uid)

        uuids_nas_final, _ = obtener_uuids_en_nas(fecha_str, lado_sat.upper())
        detalle_lados[lado_sat] = {
            "total_sat": len(xmls_sat),
            "total_nas": len(uuids_nas),
            "total_nas_final": len(uuids_nas_final),
            "nuevos_en_sat": nuevos,
            "ausentes_en_sat": ausentes,
            "copiados_a_nas": copiados,
        }

    estado_temp_path = args.datos_temp / "estado.json"
    estado_disponible = estado_temp_path.is_file()
    flujos_fecha = filtrar_flujos_fecha(args.datos_temp, fecha_str)
    correspondia_consultarlos = (not args.sin_descarga) or args.revalidar
    motivos = calcular_pendiente(
        r_seg_codigo,
        detalle_lados,
        any(d["copiados_a_nas"] for d in detalle_lados.values()),
        args.revalidar,
        flujos_fecha=flujos_fecha,
        estado_disponible=estado_disponible,
        correspondia_consultarlos=correspondia_consultarlos,
    )
    pendiente = bool(motivos)

    if pendiente:
        registrar_pendiente(fecha_str, motivos, detalle_lados, r_seg_codigo)
    else:
        limpiar_pendiente(fecha_str)

    hay_variacion = any(d["copiados_a_nas"] for d in detalle_lados.values())
    etiqueta = "CON VARIACION" if hay_variacion else "SIN VARIACION"
    generado_en = datetime.now(ZONA).isoformat()
    html, texto = construir_resumen_simple(fecha_str, detalle_lados, motivos, args.revalidar)

    args.salida_json.parent.mkdir(parents=True, exist_ok=True)
    resultado = {
        "fecha_auditada": fecha_str,
        "generado": generado_en,
        "resultado": "PENDIENTE SAT (REVALIDACIÓN)" if pendiente else etiqueta,
        "hay_variacion": hay_variacion,
        "seguimiento_global_codigo": r_seg_codigo,
        "seguir_codigo_2_propio_fecha": any(m.startswith(("pendiente:", "descarga:", "incierto:", "incidencia:")) for m in motivos),
        "motivos": motivos,
        "flujos_fecha": {
            clave: {
                "fase": item.get("fase"),
                "codigo": item.get("codigo"),
                "codigo_solicitud": item.get("codigo_solicitud"),
                "lado": item.get("lado"),
                "tipo": item.get("tipo"),
            }
            for clave, item in sorted(flujos_fecha.items())
        },
        "flujos": detalle_lados,
    }
    args.salida_json.write_text(json.dumps(resultado, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.chmod(args.salida_json, 0o600)

    if not args.no_email:
        if args.revalidar:
            asunto_estado = "PENDIENTE SAT (REVALIDACIÓN)" if pendiente else etiqueta
            asunto = f"[SAT Iteknia] {asunto_estado} — Revalidación 16:30 ({fecha_str})"
            if not enviar_correo_variacion(asunto, html, texto):
                return 3
        elif hay_variacion:
            asunto = f"[SAT Iteknia] {etiqueta} — Comparación 4 días ({fecha_str})"
            if not enviar_correo_variacion(asunto, html, texto):
                return 3

    if pendiente:
        print(f"AUDITORÍA pendiente para {fecha_str}: {explicar_motivos_pendiente(motivos)}.", file=sys.stderr)
    else:
        print(f"Auditoría 4 días resuelta para {fecha_str}: {etiqueta}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())