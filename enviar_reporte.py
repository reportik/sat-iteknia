#!/usr/bin/env python3
"""Genera Excel de conciliación SAT y lo envía por correo a Marisol."""
import argparse
import html
import json
import os
import smtplib
import ssl
import sys
from email.message import EmailMessage
from datetime import date, timedelta
from pathlib import Path
from openpyxl import Workbook

from paquetes import conciliar, leer_zip


def construir_excel(reporte: dict, estado: dict, datos_dir: Path, salida_xlsx: Path, periodo_filtro: str | None):
    wb = Workbook()
    ws_resumen = wb.active
    ws_resumen.title = "Resumen"
    ws_resumen.append([
        "Periodo", "Flujo", "Resultado", "XML Vigentes",
        "Metadata Vigentes", "Cancelados SAT", "Vigentes sin XML", "XML sin Metadata"
    ])

    ws_inc = wb.create_sheet("Incidencias_UUID")
    ws_inc.append(["Periodo", "Flujo", "Tipo Incidencia", "UUID"])

    ws_canc = wb.create_sheet("Cancelados")
    ws_canc.append(["Periodo", "Flujo", "UUID", "Fecha Cancelación SAT"])

    periodos = reporte.get("periodos", {})
    claves = [periodo_filtro] if (periodo_filtro and periodo_filtro in periodos) else sorted(periodos.keys())

    filas_html = []
    for periodo in claves:
        lados = periodos.get(periodo, {})
        for lado in ("emitidos", "recibidos"):
            sec = lados.get(lado)
            if not sec:
                continue
            resultado = sec.get("resultado", "pendiente")
            conc = sec.get("conciliacion", {})
            xml_sec = sec.get("xml", {})
            estatus_xml = xml_sec.get("estatus_visible")
            xml_no_conciliado = xml_sec.get("xml_no_conciliado") is True

            if xml_no_conciliado:
                resultado_visible = estatus_xml or (
                    "XML_INCIERTO_404" if xml_sec.get("codigo") == "404" else "SIN_XML_SAT"
                )
                zeros_visible = "NO DISPONIBLE / NO CONCILIADO"
                xml_vigentes = zeros_visible
                meta_vigentes = zeros_visible
                cancelados = zeros_visible
                vigentes_sin_xml = zeros_visible
                xml_sin_metadata = zeros_visible
            else:
                resultado_visible = resultado.upper()
                xml_vigentes = conc.get("xml_vigentes", conc.get("xml_uuid", 0))
                meta_vigentes = conc.get("vigentes", 0)
                cancelados = conc.get("cancelados", 0)
                vigentes_sin_xml = conc.get("vigentes_sin_xml", 0)
                xml_sin_metadata = conc.get("xml_sin_metadata_vigente", 0)

            ws_resumen.append([
                periodo,
                lado.capitalize(),
                resultado_visible,
                xml_vigentes,
                meta_vigentes,
                cancelados,
                vigentes_sin_xml,
                xml_sin_metadata,
            ])

            filas_html.append(
                f"<tr><td>{periodo}</td><td>{lado.capitalize()}</td><td><b>{resultado_visible}</b></td>"
                f"<td>{xml_vigentes}</td><td>{meta_vigentes}</td>"
                f"<td>{cancelados}</td><td>{vigentes_sin_xml}</td></tr>"
            )

            # Extraer UUIDs individuales si ambos paquetes están listos
            if sec.get("xml", {}).get("fase") == "listo" and sec.get("meta", {}).get("fase") == "listo":
                flujo_xml = estado["flujos"][f"{periodo}/{lado}/xml"]
                flujo_meta = estado["flujos"][f"{periodo}/{lado}/meta"]
                zips_xml = [datos_dir / "paquetes" / periodo / lado / "xml" / flujo_xml["id"] / f"{p}.zip" for p in flujo_xml["paquetes"]]
                zips_meta = [datos_dir / "paquetes" / periodo / lado / "meta" / flujo_meta["id"] / f"{p}.zip" for p in flujo_meta["paquetes"]]

                detalle = conciliar(map(leer_zip, zips_xml), map(leer_zip, zips_meta))
                for u in detalle["vigentes_sin_xml"]:
                    ws_inc.append([periodo, lado.capitalize(), "Vigente en Metadata sin XML", u])
                for u in detalle["xml_sin_metadata_vigente"]:
                    ws_inc.append([periodo, lado.capitalize(), "XML sin Metadata vigente", u])
                for u in detalle["conflictos_metadata"]:
                    ws_inc.append([periodo, lado.capitalize(), "Conflicto en registros Metadata", u])
                for u, f_canc in detalle["cancelaciones_detalle"].items():
                    ws_canc.append([periodo, lado.capitalize(), u, f_canc or "Sin fecha"])

    salida_xlsx.parent.mkdir(parents=True, exist_ok=True)
    wb.save(salida_xlsx)
    return claves, "\n".join(filas_html)


def enviar_correo(asunto: str, html: str, adjunto: Path):
    host = os.environ["SMTP_HOST"]
    port = int(os.environ.get("SMTP_PORT", "587"))
    user = os.environ["SMTP_USER"]
    password = os.environ["SMTP_PASS"]
    destinatarios = [c.strip() for c in os.environ["SMTP_TO"].split(",") if c.strip()]

    msg = EmailMessage()
    msg["Subject"] = asunto
    msg["From"] = user
    msg["To"] = ", ".join(destinatarios)
    msg.set_content("Adjunto el reporte diario de conciliación CFDI del SAT.")
    msg.add_alternative(html, subtype="html")

    msg.add_attachment(
        adjunto.read_bytes(),
        maintype="application",
        subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename=adjunto.name,
    )

    contexto = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=contexto, timeout=30) as server:
            server.login(user, password)
            server.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=30) as server:
            server.starttls(context=contexto)
            server.login(user, password)
            server.send_message(msg)


def construir_seccion_variacion(ruta_json: Path) -> tuple[str, str]:
    """Devuelve (bloque_html, etiqueta) si existe una variación registrada."""
    if not ruta_json.exists():
        return "", ""

    try:
        auditoria = json.loads(ruta_json.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        return (
            f'<p style="color:#a00"><b>No fue posible leer la auditoría:</b> {html.escape(str(exc))}</p>',
            "PENDIENTE SAT (REVALIDACIÓN)",
        )

    resultado = str(auditoria.get("resultado", ""))
    if resultado.startswith("PENDIENTE"):
        fecha = html.escape(str(auditoria.get("fecha_auditada", "")))
        bloque = f"""
          <hr>
          <h3>Auditoría 4 días — Pendiente de descarga SAT</h3>
          <p><b>Fecha auditada:</b> {fecha}</p>
          <p>El SAT no confirmó paquetes listos en esta consulta. No se borró ni modificó
          ninguna información de la NAS; el sistema continúa revalidando.</p>
        """
        return bloque, "PENDIENTE SAT (REVALIDACIÓN)"

    if not auditoria.get("hay_variacion"):
        return "", "SIN VARIACION"

    filas = []
    bloques = []
    for lado, info in auditoria.get("flujos", {}).items():
        nuevos = info.get("nuevos_en_sat", [])
        ausentes = info.get("ausentes_en_sat", [])
        if not nuevos and not ausentes:
            continue

        filas.append(
            "<tr>"
            f"<td>{html.escape(lado.capitalize())}</td>"
            f"<td>{info.get('total_sat', 0)}</td>"
            f"<td>{info.get('total_nas', 0)}</td>"
            f"<td>{len(nuevos)}</td>"
            f"<td>{len(ausentes)}</td>"
            f"<td>{info.get('copiados_a_nas', 0)}</td>"
            "</tr>"
        )

        detalles = [f"<h4>{html.escape(lado.capitalize())}</h4><ul>"]
        for uuid in nuevos:
            detalles.append(f"<li><b>Nuevo en SAT (subir al sistema):</b> {html.escape(uuid)}</li>")
        for uuid in ausentes:
            detalles.append(f"<li><b>En NAS pero no en descarga de SAT (verificar):</b> {html.escape(uuid)}</li>")
        detalles.append("</ul>")
        bloques.append("".join(detalles))

    fecha = html.escape(str(auditoria.get("fecha_auditada", "")))
    bloque = f"""
      <hr>
      <h3>Auditoría de Variaciones (4 días) — CON VARIACION</h3>
      <p><b>Fecha auditada:</b> {fecha}</p>
      <table border="1" cellpadding="6" cellspacing="0" style="border-collapse: collapse; font-size: 13px;">
        <thead style="background-color:#f0f0f0;"><tr>
          <th>Flujo</th><th>XML en SAT</th><th>XML en NAS</th>
          <th>Nuevos</th><th>En NAS no descargados</th><th>Copiados</th>
        </tr></thead>
        <tbody>{''.join(filas)}</tbody>
      </table>
      {''.join(bloques)}
    """
    return bloque, "CON VARIACION"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--datos", type=Path, default=Path("datos"))
    parser.add_argument("--reporte", type=Path, default=Path("datos/reporte-marisol.json"))
    parser.add_argument("--fecha", help="Fecha YYYY-MM-DD específica a reportar")
    parser.add_argument("--auditoria", action="store_true", help="Incluir resultados de auditoría")
    args = parser.parse_args()

    if not args.reporte.exists():
        print("No existe reporte-marisol.json", file=sys.stderr)
        return 1

    reporte = json.loads(args.reporte.read_text(encoding="utf-8"))
    estado = json.loads((args.datos / "estado.json").read_text(encoding="utf-8"))

    periodo_filtro = f"{args.fecha}_{args.fecha}" if args.fecha else None
    etiqueta = args.fecha or "acumulado"
    salida_xlsx = args.datos / f"reporte-sat-{etiqueta}.xlsx"

    if args.fecha:
        fecha_actual = date.fromisoformat(args.fecha)
        fecha_anterior = (fecha_actual - timedelta(days=1)).isoformat()
        anterior_xlsx = args.datos / f"reporte-sat-{fecha_anterior}.xlsx"

        datos_resueltos = args.datos.resolve()
        anterior_resuelto = anterior_xlsx.resolve()
        anterior_resuelto.relative_to(datos_resueltos)
        anterior_resuelto.unlink(missing_ok=True)

    claves, tabla_html = construir_excel(reporte, estado, args.datos, salida_xlsx, periodo_filtro)
    titulo_periodo = claves[-1] if claves else "Sin períodos"

    bloque_variacion = ""
    etiqueta_variacion = ""
    if args.auditoria:
        ruta_auditoria = args.datos / "ultima-comparacion-4d.json"
        bloque_variacion, etiqueta_variacion = construir_seccion_variacion(ruta_auditoria)

    html = f"""
    <html><body style="font-family: Arial, sans-serif; color: #222;">
      <h3>Reporte Diario de Descarga y Conciliación SAT — Grupo Iteknia</h3>
      <p><b>Período procesado:</b> {titulo_periodo}<br>
      <b>Generado:</b> {reporte.get('generado', '')}</p>
      <table border="1" cellpadding="6" cellspacing="0" style="border-collapse: collapse; font-size: 13px;">
        <thead style="background-color: #f0f0f0;">
          <tr><th>Período</th><th>Flujo</th><th>Estatus</th><th>XML</th><th>Meta Vigentes</th><th>Cancelados</th><th>Faltantes</th></tr>
        </thead>
        <tbody>{tabla_html}</tbody>
      </table>
      <p style="font-size: 12px; color: #555;">Se adjunta el detalle por UUID en Excel.</p>
      <p style="background:#fff4cc; border-left:4px solid #f0ad4e; padding:10px;">
        <b>NOTA:</b> se realizará una revalidación de la variación a las <b>16:30</b> y se notificará posteriormente.
        Si en ese reintento no existen cambios y seguimos igual en el tema de la variación, se enviará igualmente un correo de confirmación.
      </p>
      {bloque_variacion}
    </body></html>
    """

    sufijo = f" — {etiqueta_variacion}" if etiqueta_variacion in (
        "CON VARIACION",
        "PENDIENTE SAT (REVALIDACIÓN)",
    ) else ""
    enviar_correo(f"[SAT Iteknia] Conciliación CFDI ({titulo_periodo}){sufijo}", html, salida_xlsx)
    print(f"Reporte enviado correctamente: {salida_xlsx}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
