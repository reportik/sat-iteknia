"""Lectura y conciliación local de paquetes de descarga masiva."""
import base64
import csv
import io
import stat
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import PurePosixPath
from uuid import UUID
from zipfile import ZipFile

MAX_ZIP = 128 * 1024**2
MAX_EXPANDIDO = 512 * 1024**2
MAX_ARCHIVO = 64 * 1024**2
TFD = "{http://www.sat.gob.mx/TimbreFiscalDigital}TimbreFiscalDigital"
CFDI = ("{http://www.sat.gob.mx/cfd/3}", "{http://www.sat.gob.mx/cfd/4}")
COLUMNAS = ("Uuid RfcEmisor NombreEmisor RfcReceptor NombreReceptor PacCertifico "
            "FechaEmision FechaCertificacionSat Monto EfectoComprobante Estatus "
            "FechaCancelacion").lower().split()
TERCERO = "uuid rfcacuentaterceros nombreacuentaterceros".split()


def abrir_paquete(data, tipo):
    """Produce miembros permitidos y verifica tamaños, nombres y CRC al leer."""
    if len(data) > MAX_ZIP:
        raise ValueError("ZIP demasiado grande")
    with ZipFile(io.BytesIO(data)) as archivo:
        miembros = archivo.infolist()
        if len(miembros) > 50_000 or sum(x.file_size for x in miembros) > MAX_EXPANDIDO:
            raise ValueError("ZIP excede límites de expansión")
        vistos = set()
        for info in miembros:
            ruta = PurePosixPath(info.filename)
            if (ruta.is_absolute() or ".." in ruta.parts or "\\" in info.filename
                    or ":" in info.filename or stat.S_ISLNK(info.external_attr >> 16)
                    or info.flag_bits & 1 or info.file_size > MAX_ARCHIVO):
                raise ValueError("Miembro ZIP no permitido")
            if info.is_dir():
                continue
            if str(ruta).casefold() in vistos:
                raise ValueError("Nombre duplicado en ZIP")
            vistos.add(str(ruta).casefold())
            if ruta.suffix.lower() != (".xml" if tipo == "xml" else ".txt"):
                raise ValueError("Extensión inesperada en paquete")
            yield ruta.name.lower(), archivo.read(info)
        if not vistos:
            raise ValueError("Paquete sin archivos")


def decodificar(payload):
    if not isinstance(payload, (str, bytes)) or len(payload) > MAX_ZIP * 2:
        raise ValueError("Base64 ausente o demasiado grande")
    return base64.b64decode(b"".join(
        (payload.encode("ascii") if isinstance(payload, str) else payload).split()
    ), validate=True)


def uuid_xml(data):
    # Los CFDI del flujo son UTF-8. Se rechazan declaraciones DTD y entidades.
    contenido = data.decode("utf-8-sig")
    if "<!DOCTYPE" in contenido or "<!ENTITY" in contenido:
        raise ValueError("XML con DTD o entidades")
    raiz = ET.fromstring(contenido)
    for espacio in CFDI:
        if raiz.tag == espacio + "Comprobante":
            timbres = raiz.findall(f"{espacio}Complemento/{TFD}")
            if len(timbres) == 1:
                return str(UUID(timbres[0].get("UUID", "")))
    raise ValueError("CFDI sin un único timbre válido")


def filas_txt(data, columnas):
    lector = csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""),
                        delimiter="~", quoting=csv.QUOTE_NONE)
    cabecera = [x.strip().lower() for x in next(lector, [])]
    if len(set(cabecera)) != len(cabecera) or not set(columnas) <= set(cabecera):
        raise ValueError("Encabezado SAT inesperado")
    for fila in lector:
        if not fila or all(not x.strip() for x in fila):
            continue
        if len(fila) != len(cabecera):
            raise ValueError("Número incorrecto de campos en TXT")
        registro = dict(zip(cabecera, (x.strip() for x in fila)))
        registro["uuid"] = str(UUID(registro["uuid"]))
        yield registro


def leer(data, tipo):
    for nombre, contenido in abrir_paquete(data, tipo):
        if tipo == "xml":
            yield "xml", uuid_xml(contenido)
        elif nombre.endswith("_tercero.txt"):
            for fila in filas_txt(contenido, TERCERO):
                yield "tercero", fila
        else:
            for fila in filas_txt(contenido, COLUMNAS):
                if fila["estatus"] not in {"0", "1"}:
                    raise ValueError("Estatus de metadatos desconocido")
                yield "meta", fila


def conciliar(xmls, metadatos):
    xml = Counter()
    meta = {}
    repeticiones = Counter()
    conflictos = set()
    terceros = Counter()
    for data in xmls:
        xml.update(folio for _, folio in leer(data, "xml"))
    for data in metadatos:
        for clase, fila in leer(data, "meta"):
            folio = fila["uuid"]
            if clase == "tercero":
                terceros[folio] += 1
                continue
            repeticiones[folio] += 1
            if folio in meta and meta[folio] != fila:
                conflictos.add(folio)
            meta.setdefault(folio, fila)
    vigentes = {u for u, f in meta.items() if f["estatus"] == "1"} - conflictos
    cancelados = {u for u, f in meta.items() if f["estatus"] == "0"} - conflictos
    return {
        "xml_registros": sum(xml.values()), "xml_uuid": len(xml),
        "metadatos_registros": sum(repeticiones.values()), "metadatos_uuid": len(meta),
        "vigentes": len(vigentes), "cancelados": len(cancelados),
        "coincidencias": len(xml.keys() & vigentes),
        "xml_sin_metadata_vigente": sorted(xml.keys() - vigentes),
        "vigentes_sin_xml": sorted(vigentes - xml.keys()),
        "duplicados_xml": sorted(u for u, n in xml.items() if n > 1),
        "duplicados_metadata": sorted(u for u, n in repeticiones.items() if n > 1),
        "conflictos_metadata": sorted(conflictos),
        "cancelaciones_detalle": {u: meta[u]["fechacancelacion"] for u in sorted(cancelados)},
        "cancelados_sin_fecha": sorted(u for u in cancelados if not meta[u]["fechacancelacion"]),
        "terceros_registros": sum(terceros.values()),
        "terceros_sin_metadata": sorted(terceros.keys() - meta.keys()),
    }


def leer_zip(ruta):
    with ruta.open("rb") as archivo:
        data = archivo.read(MAX_ZIP + 1)
    if len(data) > MAX_ZIP:
        raise ValueError("ZIP demasiado grande")
    return data
