#!/usr/bin/env python3
"""Descarga masiva SAT y conciliación por período, para Ubuntu y Python 3.12."""
import argparse
import fcntl
import getpass
import hashlib
import json
import logging
import os
import re
import stat
import sys
import tempfile
import time
from datetime import date, datetime, time as hora, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from paquetes import conciliar, decodificar, leer, leer_zip

ZONA = ZoneInfo("America/Mexico_City")
FLUJOS = [(lado, tipo) for lado in ("emitidos", "recibidos") for tipo in ("xml", "meta")]
ID = re.compile(r"[A-Za-z0-9_-]{1,150}\Z")


def guardar(ruta, data):
    ruta.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=ruta.parent, delete=False) as archivo:
        temporal = Path(archivo.name)
        try:
            archivo.write(data)
            archivo.flush()
            os.fsync(archivo.fileno())
            os.replace(temporal, ruta)
            descriptor = os.open(ruta.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        finally:
            temporal.unlink(missing_ok=True)


def escribir(ruta, objeto):
    guardar(ruta, (json.dumps(objeto, indent=2, ensure_ascii=False) + "\n").encode())


def identificador(valor):
    if not isinstance(valor, str) or not ID.fullmatch(valor):
        raise ValueError("Identificador SAT inválido")
    return valor


def codigo(valor):
    cadena = str(valor)
    return cadena if re.fullmatch(r"[0-9]{3,5}", cadena) else None


def leer_secreto(variable, privado=True):
    ruta = Path(os.environ[variable])
    info = ruta.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Se requiere un archivo regular")
    if privado and (info.st_mode & 0o077 or info.st_uid != os.getuid()):
        raise ValueError("El secreto requiere propietario actual y permisos 0600 o 0400")
    return ruta.read_bytes()


class Servicio:
    def __init__(self, interactivo):
        from satcfdi.models import Signer
        from satcfdi.pacs.sat import SAT, EstadoComprobante, TipoDescargaMasivaTerceros
        self.estados = EstadoComprobante
        self.tipos = TipoDescargaMasivaTerceros
        cert = leer_secreto("SAT_CERT_FILE", privado=False)
        llave = leer_secreto("SAT_KEY_FILE")
        if interactivo and not sys.stdin.isatty():
            raise ValueError("--preguntar requiere una terminal interactiva")
        clave = (getpass.getpass("Contraseña de e.firma: ") if interactivo
                 else leer_secreto("SAT_PASSWORD_FILE").decode().removesuffix("\n").removesuffix("\r"))
        self.sat = SAT(signer=Signer.load(certificate=cert, key=llave, password=clave))
        self.cuenta = hashlib.sha256(self.sat.signer.rfc.upper().encode()).hexdigest()

    def solicitar(self, solicitud):
        lado, tipo = solicitud["lado"], solicitud["tipo"]
        metodo = (self.sat.recover_comprobante_emitted_request if lado == "emitidos"
                  else self.sat.recover_comprobante_received_request)
        campo_rfc = "rfc_emisor" if lado == "emitidos" else "rfc_receptor"
        return metodo(
            fecha_inicial=datetime.combine(date.fromisoformat(solicitud["inicio"]), hora.min),
            fecha_final=datetime.combine(date.fromisoformat(solicitud["fin"]), hora(23, 59, 59)),
            tipo_solicitud=self.tipos.CFDI if tipo == "xml" else self.tipos.METADATA,
            estado_comprobante=self.estados.VIGENTE if tipo == "xml" else self.estados.TODOS,
            **{campo_rfc: self.sat.signer.rfc},
        )

    def estado(self, folio):
        return self.sat.recover_comprobante_status(id_solicitud=folio)

    def descarga(self, paquete):
        return self.sat.recover_comprobante_download(id_paquete=paquete)


def error_transitorio(exc):
    from requests.exceptions import ConnectionError, SSLError, Timeout
    respuesta = getattr(exc, "response", None)
    return (isinstance(exc, (ConnectionError, Timeout)) and not isinstance(exc, SSLError)
            or getattr(respuesta, "status_code", None) in {500, 502, 503, 504})


def lectura_sat(funcion, argumento):
    for demora in (5, 15, None):
        try:
            return funcion(argumento)
        except Exception as exc:
            if demora is None or not error_transitorio(exc):
                raise
            time.sleep(demora)


def clave_flujo(inicio, fin, lado, tipo):
    return f"{inicio}_{fin}/{lado}/{tipo}"


class Control:
    def __init__(self, raiz):
        self.raiz = raiz
        self.archivo = raiz / "estado.json"
        self.estado = (json.loads(self.archivo.read_text()) if self.archivo.exists()
                       else {"version": 1, "cuenta": None, "flujos": {}})
        if self.estado["version"] != 1:
            raise ValueError("Versión desconocida del estado")
        self.flujos = self.estado["flujos"]

    def guardar(self):
        escribir(self.archivo, self.estado)

    def vincular(self, cuenta):
        if self.estado["cuenta"] not in (None, cuenta):
            raise ValueError("La e.firma corresponde a otra cuenta")
        self.estado["cuenta"] = cuenta
        self.guardar()

    def solicitar(self, servicio, inicio, fin):
        for lado, tipo in FLUJOS:
            clave = clave_flujo(inicio, fin, lado, tipo)
            self.flujos.setdefault(clave, dict(inicio=str(inicio), fin=str(fin), lado=lado,
                                             tipo=tipo, fase="nuevo", intentos=0, historial=[]))
        self.guardar()
        for clave, item in self.flujos.items():
            if item["fase"] != "nuevo" or (item["inicio"], item["fin"]) != (str(inicio), str(fin)):
                continue
            item.update(fase="incierto", intentos=item["intentos"] + 1)
            self.guardar()
            try:
                respuesta = servicio.solicitar(item)
                item["codigo"] = codigo(respuesta.get("CodEstatus"))
                if item["codigo"] == "5000":
                    item.update(id=identificador(respuesta.get("IdSolicitud")), fase="pendiente")
                elif item["codigo"] in {"5002", "5003"}:
                    item["fase"] = "incidencia"
            except Exception:
                # El SAT pudo aceptar el envío antes de perderse la respuesta.
                print(f"{clave} requiere revisar el envío", file=sys.stderr)
            self.guardar()

    def recuperar(self, clave, folio, reenviar):
        item = self.flujos[clave]
        reparar = item["fase"] == "listo" and not reenviar and folio == item.get("id")
        pendiente_404 = item["fase"] == "pendiente" and str(item.get("codigo") or "") == "404"
        if item["fase"] not in {"incierto", "incidencia"} and not reparar and not pendiente_404:
            raise ValueError("El flujo no requiere recuperación manual")
        if not reenviar:
            folio = identificador(folio)
        anterior = {k: item.pop(k) for k in ("fase", "id", "codigo", "estado_sat",
                                             "codigo_solicitud", "esperados", "paquetes", "registros")
                    if k in item}
        item["historial"].append(anterior)
        if reenviar:
            item["fase"] = "nuevo"
        else:
            item.update(id=folio, fase="pendiente")
        self.guardar()

    def seguimiento(self, servicio):
        errores = False
        for clave, item in self.flujos.items():
            if item["fase"] not in {"pendiente", "descarga"}:
                continue
            try:
                if item["fase"] == "pendiente":
                    self.consultar(servicio, item)
                if item["fase"] == "descarga":
                    self.descargar(servicio, clave, item)
            except Exception as exc:
                # El tipo de excepción basta para diagnóstico inicial. Evitar volcar SOAP.
                print(f"{clave} pendiente de revisión ({type(exc).__name__})", file=sys.stderr)
                errores = True
        self.guardar()
        return errores

    def consultar(self, servicio, item):
        respuesta = lectura_sat(servicio.estado, item["id"])
        item["codigo"] = codigo(respuesta.get("CodEstatus"))
        item["codigo_solicitud"] = codigo(respuesta.get("CodigoEstadoSolicitud"))
        estado = int(respuesta["EstadoSolicitud"])
        item["estado_sat"] = estado
        if item["codigo"] != "5000":
            self.guardar()
            return
        if estado in {1, 2}:
            self.guardar()
            return
        esperados = int(respuesta["NumeroCFDIs"])
        paquetes = list(dict.fromkeys(identificador(x) for x in (respuesta.get("IdsPaquetes") or [])))
        if esperados == 0 and not paquetes and (
                (estado == 3 and item["codigo_solicitud"] in {None, "5000", "5004"})
                or (estado == 5 and item["codigo_solicitud"] == "5004")):
            item.update(fase="listo", esperados=0, paquetes=[])
        elif estado == 3 and paquetes and esperados > 0 and item["codigo_solicitud"] in {None, "5000"}:
            item.update(fase="descarga", esperados=esperados, paquetes=paquetes)
        else:
            item["fase"] = "incidencia"
        self.guardar()

    def rutas(self, clave, item):
        carpeta = self.raiz / "paquetes" / clave / item["id"]
        return [carpeta / f"{x}.zip" for x in item["paquetes"]]

    def descargar(self, servicio, clave, item):
        total = 0
        for paquete, ruta in zip(item["paquetes"], self.rutas(clave, item)):
            nuevo = not ruta.exists()
            if nuevo:
                respuesta, payload = lectura_sat(servicio.descarga, paquete)
                item["codigo"] = codigo(respuesta.get("CodEstatus"))
                self.guardar()
                if item["codigo"] != "5000":
                    if item["codigo"] in {"5003", "5004", "5007", "5008"}:
                        item["fase"] = "incidencia"
                    return
                data = decodificar(payload)
            else:
                data = leer_zip(ruta)
            total += sum(clase != "tercero" for clase, _ in leer(data, item["tipo"]))
            if nuevo:
                guardar(ruta, data)
        item.update(fase="listo" if total == item["esperados"] else "incidencia",
                    registros=total)
        self.guardar()

    def reporte(self, ruta, inicio=None, fin=None):
        destino = ruta.resolve()
        if (destino in {self.archivo.resolve(), (self.raiz / ".lock").resolve()}
                or destino.is_relative_to((self.raiz / "paquetes").resolve())):
            raise ValueError("La ruta del reporte interfiere con archivos de operación")
        salida = {"generado": datetime.now(ZONA).isoformat(), "periodos": {}}
        for clave, item in self.flujos.items():
            if inicio and (item["inicio"], item["fin"]) != (str(inicio), str(fin)):
                continue
            periodo, lado, tipo = clave.split("/")
            seccion = salida["periodos"].setdefault(periodo, {}).setdefault(lado, {})
            seccion[tipo] = {k: item[k] for k in ("fase", "codigo", "estado_sat",
                                                  "codigo_solicitud", "esperados", "registros")
                             if k in item}
            seccion[tipo]["paquetes"] = len(item.get("paquetes", []))
            if tipo == "xml":
                fase = seccion[tipo].get("fase")
                codigo_xml = seccion[tipo].get("codigo")
                if fase == "incierto" and codigo_xml == "404":
                    seccion[tipo]["estatus_visible"] = "XML_INCIERTO_404"
                elif fase == "incierto":
                    seccion[tipo]["estatus_visible"] = "XML_INCIERTO"
                elif fase in {"nuevo", "pendiente", "descarga"}:
                    seccion[tipo]["estatus_visible"] = "SIN_XML_SAT"
                elif fase == "incidencia":
                    seccion[tipo]["estatus_visible"] = "XML_DESCARGA_INCOMPLETA"
                elif fase == "listo":
                    seccion[tipo]["estatus_visible"] = "XML_LISTO"
                if fase != "listo":
                    seccion[tipo]["xml_no_conciliado"] = True
        pendientes_xml = []
        for periodo, lados in salida["periodos"].items():
            for lado, seccion in lados.items():
                xml = seccion.get("xml", {})
                xml_pendiente = xml.get("xml_no_conciliado") is True
                seccion["resultado"] = "pendiente"
                if xml_pendiente:
                    seccion["resultado"] = "xml_no_listo"
                    pendientes_xml.append({"periodo": periodo, "lado": lado,
                                            "estatus": xml.get("estatus_visible", "SIN_XML_SAT")})
                if not all(seccion.get(tipo, {}).get("fase") == "listo" for tipo in ("xml", "meta")):
                    if not xml_pendiente and any(seccion.get(tipo, {}).get("fase") in {"incierto", "incidencia"}
                                                 for tipo in ("xml", "meta")):
                        seccion["resultado"] = "revisar"
                    continue
                try:
                    xml, meta = (self.rutas(f"{periodo}/{lado}/{t}", self.flujos[f"{periodo}/{lado}/{t}"])
                                 for t in ("xml", "meta"))
                    resumen = conciliar(map(leer_zip, xml), map(leer_zip, meta))
                    esperados = [seccion[t]["esperados"] for t in ("xml", "meta")]
                    if [resumen["xml_registros"], resumen["metadatos_registros"]] != esperados:
                        raise ValueError("Cambió el total de registros descargados")
                    seccion["conciliacion"] = {k: len(v) if isinstance(v, list) else v
                                                for k, v in resumen.items() if k != "cancelaciones_detalle"}
                    seccion["resultado"] = "revisar" if hay_diferencias(resumen) else "conciliado"
                except Exception as exc:
                    seccion.update(resultado="revisar", error_local=type(exc).__name__)

        indicador = self.raiz / "reporte-diario-pendiente.json"
        periodos_salida = list(salida["periodos"])
        if pendientes_xml:
            fecha_reporte = periodos_salida[0].split("_", 1)[0] if periodos_salida else None
            escribir(indicador, {
                "fecha_reporte": fecha_reporte,
                "pendiente": True,
                "detectado_en": datetime.now(ZONA).isoformat(),
                "flujos": pendientes_xml,
            })
        elif periodos_salida:
            if indicador.exists():
                try:
                    estado_indicador = json.loads(indicador.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    estado_indicador = {}
                fecha_indicador = str(estado_indicador.get("fecha_reporte") or "")
                fechas_salida = {str(x.split("_", 1)[0]) for x in periodos_salida}
                if fecha_indicador and fecha_indicador in fechas_salida:
                    indicador.unlink(missing_ok=True)

        escribir(ruta, salida)
        resultados = [s["resultado"] for p in salida["periodos"].values() for s in p.values()]
        return 0 if resultados and all(r == "conciliado" for r in resultados) else 2


def hay_diferencias(resumen):
    return any(isinstance(v, list) and v for v in resumen.values())


def rango(args, parser):
    if args.ayer:
        ayer = datetime.now(ZONA).date() - timedelta(days=1)
        return ayer, ayer
    if args.desde is None and args.hasta is None and args.comando == "reporte":
        return None, None
    if args.desde is None or args.hasta is None or args.desde > args.hasta:
        parser.error("Indica --ayer o un rango válido con --desde y --hasta")
    return args.desde, args.hasta


def main():
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--datos", type=Path, default=Path("datos"))
    parser.add_argument("--preguntar", action="store_true", help="Pide contraseña sin eco")
    sub = parser.add_subparsers(dest="comando", required=True)
    for nombre in ("plan", "solicitar", "reporte"):
        cmd = sub.add_parser(nombre)
        cmd.add_argument("--desde", type=date.fromisoformat)
        cmd.add_argument("--hasta", type=date.fromisoformat)
        cmd.add_argument("--ayer", action="store_true")
        if nombre == "reporte":
            cmd.add_argument("--salida", type=Path, required=True)
    sub.add_parser("seguir")
    sub.add_parser("estado")
    local = sub.add_parser("conciliar")
    for tipo in ("xml", "meta"):
        local.add_argument(f"--{tipo}", nargs="+", type=Path, required=True)
    recuperar = sub.add_parser("recuperar")
    recuperar.add_argument("flujo", help="Clave que muestra el comando estado")
    accion = recuperar.add_mutually_exclusive_group(required=True)
    accion.add_argument("--id")
    accion.add_argument("--autorizar-reenvio", action="store_true")
    args = parser.parse_args()
    if args.comando in {"plan", "solicitar", "reporte"}:
        if args.ayer and (args.desde is not None or args.hasta is not None):
            parser.error("--ayer es incompatible con fechas explícitas")
        inicio, fin = rango(args, parser)
    try:
        if args.comando == "plan":
            for lado, tipo in FLUJOS:
                print(clave_flujo(inicio, fin, lado, tipo), "CFDI VIGENTE" if tipo == "xml" else "METADATA TODOS")
            return 0
        if args.comando == "conciliar":
            resumen = conciliar(map(leer_zip, args.xml), map(leer_zip, args.meta))
            print(json.dumps(resumen, indent=2, ensure_ascii=False))
            return 2 if hay_diferencias(resumen) else 0
        args.datos.mkdir(parents=True, exist_ok=True)
        info = args.datos.stat()
        if info.st_mode & 0o077 or info.st_uid != os.getuid():
            raise ValueError("El directorio de datos requiere propietario actual y permisos 0700")
        with (args.datos / ".lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("Otra ejecución usa este directorio de datos", file=sys.stderr)
                return 75
            control = Control(args.datos)
            if args.comando == "estado":
                print(json.dumps(control.estado, ensure_ascii=False, indent=2))
            elif args.comando == "reporte":
                return control.reporte(args.salida, inicio, fin)
            elif args.comando == "recuperar":
                control.recuperar(args.flujo, args.id, args.autorizar_reenvio)
            else:
                servicio = Servicio(args.preguntar)
                control.vincular(servicio.cuenta)
                if args.comando == "solicitar":
                    control.solicitar(servicio, inicio, fin)
                else:
                    if control.seguimiento(servicio):
                        return 2
                if any(i["fase"] in {"incierto", "incidencia"} for i in control.flujos.values()):
                    return 2
    except Exception as exc:
        print(f"Operación fallida ({type(exc).__name__}). Revisa configuración, estado o archivos.",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
