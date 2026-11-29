"""Materiales de los cursos leídos del campus Moodle del Grupo 3 (una sola fuente, sin cargar nada a mano).

El docente sube sus PDF al curso en el campus (actividades "Archivo" y "Carpeta"). El plugin `local_cee` del campus
publica la lista de lo que un alumno matriculado puede ver hoy y el tutor la compara con lo que tiene:

- material nuevo (también de un curso nuevo) → se descarga y se carga;
- PDF reemplazado (otro sha1) → versión nueva; la anterior y sus fragmentos se borran;
- curso o actividad renombrados → solo se cambian el título y el curso, sin volver a calcular vectores;
- material borrado, ocultado, con restricciones o de un curso oculto/borrado → el documento y sus fragmentos se borran;
- PDF sin texto (escaneado) → queda anotado con su error y no se reintenta hasta que cambie el archivo;
- campus caído o lista inválida → no se toca nada (nunca se borra por un error de red).

El campus es la ÚNICA fuente: en cada revisión correcta se borran los documentos cargados a mano (carpetas de
corpus/) y se desactivan las FAQs del CSV. El material general (reglamento, guías) se publica en la portada del
campus y llega con "general": true; lo ve todo el mundo, sin importar sus cursos.

El PDF se descarga a un archivo temporal que se borra al terminar: el tutor no guarda copias, solo el texto y los
vectores que necesita para buscar. Si la lista no cambió desde la última revisión, el campus responde 304 y no
se hace nada más (una petición pequeña cada CAMPUS_CADA_MINUTOS).

Uso manual (dentro del contenedor de la API):
    docker compose exec api python -m app.campus sincronizar
    docker compose exec api python -m app.campus estado
"""

import argparse
import hashlib
import logging
import re
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import httpx
import psycopg

from app.config import Configuracion, obtener_configuracion
from app.ingesta import ErrorDeIngesta, guardar_version, preparar_pdf
from app.rag.busqueda import invalidar_indice_lexico
from app.rag.embeddings import Embeddings, crear_embeddings

registro = logging.getLogger("tutor")

FORMATO = 1
RUTA_LISTA = "/local/cee/tutor/materiales.php"
RUTA_ARCHIVO = "/local/cee/tutor/archivo.php"

ESQUEMA = """
CREATE TABLE IF NOT EXISTS campus_materiales (
    clave          text PRIMARY KEY,
    documento_id   bigint REFERENCES documentos (id) ON DELETE SET NULL,
    curso_id       integer NOT NULL,
    curso_codigo   text NOT NULL,
    sha1           char(40) NOT NULL,
    estado         text NOT NULL CHECK (estado IN ('cargado', 'error')),
    mensaje        text,
    actualizado_en timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS campus_cursos (
    id      integer PRIMARY KEY,
    codigo  text NOT NULL,
    nombre  text NOT NULL,
    inicio  date,
    fin     date
);
CREATE TABLE IF NOT EXISTS campus_estado (
    id              boolean PRIMARY KEY DEFAULT true CHECK (id),
    version         text,
    revisado_en     timestamptz,
    sincronizado_en timestamptz
);
ALTER TABLE campus_materiales ADD COLUMN IF NOT EXISTS general boolean NOT NULL DEFAULT false;
CREATE INDEX IF NOT EXISTS campus_materiales_documento ON campus_materiales (documento_id);
-- Cada alumno busca solo en el material de sus cursos (app/identidad.py): la API pone en `tutor.cursos` los ids
-- de sus cursos ("0,5,7"), "0" si no tiene ninguno o "*" para todos. Sin la variable (ingesta, benchmark,
-- diagnóstico, pruebas) se ve todo. El material general (portada del campus) lo ve todo el mundo.
CREATE OR REPLACE VIEW fragmentos_vigentes AS
SELECT f.id, f.texto, f.pagina, f.orden, f.embedding,
       d.id AS documento_id, d.titulo, d.curso, d.tipo, v.version
FROM fragmentos f
JOIN versiones_documento v ON v.id = f.version_id AND v.estado = 'vigente'
JOIN documentos d ON d.id = v.documento_id
WHERE coalesce(current_setting('tutor.cursos', true), '') IN ('', '*')
   OR NOT EXISTS (SELECT 1 FROM campus_materiales m WHERE m.documento_id = d.id AND NOT m.general)
   OR EXISTS (SELECT 1 FROM campus_materiales m
               WHERE m.documento_id = d.id
                 AND m.curso_id = ANY (CASE WHEN current_setting('tutor.cursos', true) ~ '^[0-9]+(,[0-9]+)*$'
                                            THEN string_to_array(current_setting('tutor.cursos', true), ',')::integer[]
                                            ELSE '{}'::integer[] END));
"""

_TIPOS = [
    ("temario", re.compile(r"s[ií]labo|temario|programa del curso|plan de estudios", re.I)),
    ("reglamento", re.compile(r"reglamento|normas?\b|pol[ií]tica", re.I)),
    ("manual", re.compile(r"manual|gu[ií]a", re.I)),
    ("presentacion", re.compile(r"presentaci[oó]n|diapositivas?|slides?|\bppt\b", re.I)),
]


class ErrorDeCampus(Exception):
    """El campus no respondió bien: no se cambia nada."""


def tipo_de(documento: dict) -> str:
    """Tipo del tutor según el nombre de la actividad o del archivo (el campus no lo distingue)."""
    texto = f"{documento.get('actividad', '')} {documento.get('archivo', '')}"
    for tipo, patron in _TIPOS:
        if patron.search(texto):
            return tipo
    return "separata"


class ClienteCampus:
    """`url`: a dónde se conecta (p. ej. http://host.docker.internal:8080). `host`: el dominio del `wwwroot` de
    Moodle si es otro (p. ej. localhost:8080 o campuscee.uni.pe): Moodle redirige cualquier petición con otro host.
    Con https, el certificado se valida contra `host`."""

    def __init__(self, url: str, clave: str, timeout: float = 60.0, transporte: httpx.BaseTransport | None = None,
                 host: str = ""):
        cabeceras = {"X-Clave-Tutor": clave}
        self._extensiones = {}
        if host:
            cabeceras["Host"] = host
            if url.startswith("https://"):
                self._extensiones = {"sni_hostname": host.split(":")[0]}
        self._http = httpx.Client(base_url=url.rstrip("/"), headers=cabeceras, timeout=timeout,
                                  transport=transporte, follow_redirects=False)

    def lista(self, version_anterior: str | None) -> dict | None:
        """La lista de materiales, o None si no cambió desde `version_anterior`."""
        cabeceras = {"If-None-Match": f'"{version_anterior}"'} if version_anterior else {}
        try:
            r = self._http.get(RUTA_LISTA, headers=cabeceras, extensions=self._extensiones)
        except httpx.HTTPError as error:
            raise ErrorDeCampus(f"No se pudo leer la lista del campus: {error}") from error
        if r.status_code == 304:
            return None
        if r.status_code in (301, 302, 303, 307, 308):
            raise ErrorDeCampus(f"El campus redirige a {r.headers.get('location')}: revisa CAMPUS_HOST "
                                "(debe ser el dominio y puerto del wwwroot de Moodle).")
        if r.status_code != 200:
            raise ErrorDeCampus(f"El campus respondió {r.status_code} a la lista de materiales.")
        try:
            datos = r.json()
        except ValueError as error:
            raise ErrorDeCampus("La lista del campus no es JSON.") from error
        if (not isinstance(datos, dict) or datos.get("formato") != FORMATO or not datos.get("version")
                or not isinstance(datos.get("documentos"), list) or not isinstance(datos.get("cursos"), list)):
            raise ErrorDeCampus("La lista del campus no tiene el formato esperado (¿versiones distintas del plugin?).")
        return datos

    def descargar(self, documento: dict, destino: Path) -> None:
        """Baja el PDF y comprueba que su sha1 sea el de la lista."""
        sha1 = hashlib.sha1()
        try:
            with self._http.stream("GET", RUTA_ARCHIVO, params={"id": documento["archivo_id"]},
                                   extensions=self._extensiones) as r:
                if r.status_code != 200:
                    raise ErrorDeCampus(f"{documento['archivo']}: el campus respondió {r.status_code}.")
                with destino.open("wb") as archivo:
                    for parte in r.iter_bytes():
                        sha1.update(parte)
                        archivo.write(parte)
        except httpx.HTTPError as error:
            raise ErrorDeCampus(f"{documento['archivo']}: no se pudo descargar ({error}).") from error
        if sha1.hexdigest() != documento["sha1"]:
            raise ErrorDeCampus(f"{documento['archivo']}: cambió mientras se descargaba; se reintenta luego.")


@dataclass
class Resultado:
    mensajes: list[str]
    sin_cambios: bool = False
    fallas: int = 0


def asegurar_tablas(conexion: psycopg.Connection) -> None:
    with conexion.transaction():
        conexion.execute("SELECT pg_advisory_xact_lock(hashtext('campus:esquema'))")
        # Una base de antes de la columna "general": después de agregarla hay que releer la lista completa
        # (con la versión guardada, el campus respondería 304 y las filas quedarían sin la marca).
        faltaba_general = conexion.execute(
            """SELECT to_regclass('campus_materiales') IS NOT NULL AND NOT EXISTS (
                   SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'campus_materiales' AND column_name = 'general')""").fetchone()[0]
        conexion.execute(ESQUEMA)
        if faltaba_general:
            conexion.execute("UPDATE campus_estado SET version = NULL")


def _borrar_documento(conexion: psycopg.Connection, documento_id: int | None) -> None:
    """Borra el documento con sus versiones y fragmentos (el campus guarda el historial, no el tutor)."""
    if documento_id is not None:
        conexion.execute("DELETE FROM documentos WHERE id = %s", (documento_id,))


def _vigente(conexion: psycopg.Connection, documento_id: int | None) -> bool:
    return documento_id is not None and conexion.execute(
        "SELECT 1 FROM versiones_documento WHERE documento_id = %s AND estado = 'vigente'", (documento_id,)
    ).fetchone() is not None


def _anotar(conexion: psycopg.Connection, d: dict, documento_id: int | None, estado: str,
            mensaje: str | None) -> None:
    conexion.execute(
        """INSERT INTO campus_materiales (clave, documento_id, curso_id, curso_codigo, sha1, estado, mensaje, general)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (clave) DO UPDATE SET documento_id = EXCLUDED.documento_id, curso_id = EXCLUDED.curso_id,
               curso_codigo = EXCLUDED.curso_codigo, sha1 = EXCLUDED.sha1, estado = EXCLUDED.estado,
               mensaje = EXCLUDED.mensaje, general = EXCLUDED.general, actualizado_en = now()""",
        (d["clave"], documento_id, d["curso_id"], d["curso_codigo"], d["sha1"], estado, mensaje,
         bool(d.get("general"))),
    )


def _cargar(conexion: psycopg.Connection, emb: Embeddings, cliente: ClienteCampus, d: dict,
            documento_id: int | None) -> str:
    """Descarga y carga una versión nueva. El temporal se borra siempre."""
    inicio = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="campus-") as carpeta:
        ruta = Path(carpeta) / "material.pdf"
        cliente.descargar(d, ruta)
        try:
            hash_, paginas, fragmentos = preparar_pdf(ruta)
        except ErrorDeIngesta:
            raise ErrorDeIngesta(f"{d['archivo']}: no tiene texto que se pueda leer (¿es un PDF escaneado?).")
        except Exception as error:  # noqa: BLE001 - PDF dañado o cifrado: se anota y no se reintenta
            raise ErrorDeIngesta(f"{d['archivo']}: no se pudo leer el PDF ({error}).") from error
    with conexion.transaction():
        if documento_id is not None and not conexion.execute(
                "SELECT 1 FROM documentos WHERE id = %s FOR UPDATE", (documento_id,)).fetchone():
            documento_id = None  # alguien lo borró a mano: se crea de nuevo
        if documento_id is None:
            documento_id = conexion.execute(
                "INSERT INTO documentos (titulo, curso, tipo) VALUES (%s, %s, %s) RETURNING id",
                (d["titulo"], d["curso"], tipo_de(d)),
            ).fetchone()[0]
        else:
            conexion.execute("UPDATE documentos SET titulo = %s, curso = %s, tipo = %s WHERE id = %s",
                             (d["titulo"], d["curso"], tipo_de(d), documento_id))
        ya_vigente = conexion.execute(
            "SELECT 1 FROM versiones_documento WHERE documento_id = %s AND estado = 'vigente' AND hash_sha256 = %s",
            (documento_id, hash_),
        ).fetchone()
        mensaje = (f"{d['archivo']}: sin cambios en el contenido." if ya_vigente else
                   guardar_version(conexion, emb, documento_id, d["archivo"], hash_, paginas, fragmentos, inicio))
        # Solo queda la versión vigente: la anterior y sus fragmentos ocupan espacio y no se buscan.
        conexion.execute("DELETE FROM versiones_documento WHERE documento_id = %s AND estado = 'retirado'",
                         (documento_id,))
        _anotar(conexion, d, documento_id, "cargado", None)
    return f"{d['titulo']} – {mensaje}"


def sincronizar(conexion: psycopg.Connection, emb: Embeddings, cliente: ClienteCampus) -> Resultado:
    """Deja la base igual a la lista del campus. `conexion` en autocommit: cada material es su propia transacción."""
    if not conexion.execute("SELECT pg_try_advisory_lock(hashtext('campus:sincronizar'))").fetchone()[0]:
        return Resultado(["Ya hay una sincronización con el campus en curso."], sin_cambios=True)
    try:
        asegurar_tablas(conexion)
        fila = conexion.execute("SELECT version FROM campus_estado").fetchone()
        lista = cliente.lista(fila[0] if fila else None)
        if lista is None:
            conexion.execute("""INSERT INTO campus_estado (id, revisado_en) VALUES (true, now())
                                ON CONFLICT (id) DO UPDATE SET revisado_en = now()""")
            manuales = _quitar_manuales(conexion)
            return Resultado(manuales or ["El campus no tiene cambios."], sin_cambios=not manuales)
        resultado = _aplicar(conexion, emb, cliente, lista)
        resultado.mensajes += _quitar_manuales(conexion)
        return resultado
    finally:
        conexion.execute("SELECT pg_advisory_unlock(hashtext('campus:sincronizar'))")


def _quitar_manuales(conexion: psycopg.Connection) -> list[str]:
    """El campus es la única fuente: lo cargado a mano (carpetas de corpus/, PDF sueltos) y las FAQs del CSV salen.
    Solo se llama después de leer bien la lista del campus."""
    with conexion.transaction():
        documentos = conexion.execute(
            """DELETE FROM documentos d
                WHERE NOT EXISTS (SELECT 1 FROM campus_materiales m WHERE m.documento_id = d.id)
               RETURNING titulo""").fetchall()
        faqs = conexion.execute("UPDATE faqs SET activa = false WHERE activa").rowcount
    mensajes = [f"{t}: cargado a mano, no está en el campus; se quitó." for (t,) in documentos]
    if faqs:
        mensajes.append(f"{faqs} FAQs cargadas a mano desactivadas (el campus es la única fuente).")
    if documentos:
        invalidar_indice_lexico()
    return mensajes


def _aplicar(conexion: psycopg.Connection, emb: Embeddings, cliente: ClienteCampus, lista: dict) -> Resultado:
    mensajes: list[str] = []
    fallas = 0
    with conexion.transaction():
        conexion.execute("DELETE FROM campus_cursos")
        with conexion.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO campus_cursos (id, codigo, nombre, inicio, fin) VALUES (%s, %s, %s, %s, %s)",
                [(c["id"], c["codigo"], c["nombre"], c.get("inicio"), c.get("fin")) for c in lista["cursos"]],
            )

    anteriores = {clave: (documento_id, sha1, estado) for clave, documento_id, sha1, estado in conexion.execute(
        "SELECT clave, documento_id, sha1, estado FROM campus_materiales").fetchall()}
    en_lista = set()
    renombrados = False

    for d in lista["documentos"]:
        clave = d["clave"]
        if clave in en_lista:
            continue
        en_lista.add(clave)
        documento_id, sha1, estado = anteriores.get(clave, (None, None, None))
        if sha1 == d["sha1"] and estado == "error":
            continue  # el mismo PDF ilegible: no se vuelve a bajar hasta que el docente lo cambie
        if sha1 == d["sha1"] and _vigente(conexion, documento_id):
            with conexion.transaction():
                cambio = conexion.execute(
                    """UPDATE documentos SET titulo = %s, curso = %s, tipo = %s
                        WHERE id = %s AND (titulo, coalesce(curso, ''), tipo) IS DISTINCT FROM (%s, %s, %s)""",
                    (d["titulo"], d["curso"], tipo_de(d), documento_id, d["titulo"], d["curso"] or "", tipo_de(d)),
                ).rowcount
                _anotar(conexion, d, documento_id, "cargado", None)
            if cambio:
                renombrados = True
                mensajes.append(f"{d['titulo']}: título o curso actualizado.")
            continue
        try:
            mensajes.append(_cargar(conexion, emb, cliente, d, documento_id))
        except ErrorDeIngesta as error:
            with conexion.transaction():
                _borrar_documento(conexion, documento_id)  # la versión anterior ya no es la del campus
                _anotar(conexion, d, None, "error", str(error))
            mensajes.append(f"Error: {error}")
        except ErrorDeCampus as error:
            fallas += 1
            mensajes.append(f"Se reintenta luego: {error}")

    for clave in anteriores.keys() - en_lista:
        with conexion.transaction():
            _borrar_documento(conexion, anteriores[clave][0])
            conexion.execute("DELETE FROM campus_materiales WHERE clave = %s", (clave,))
        mensajes.append(f"{clave}: ya no está en el campus (borrado, oculto o restringido); se quitó.")

    # Con fallas, la versión no se guarda: la próxima revisión vuelve a pedir la lista completa.
    conexion.execute(
        """INSERT INTO campus_estado (id, version, revisado_en, sincronizado_en) VALUES (true, %s, now(), now())
           ON CONFLICT (id) DO UPDATE SET version = EXCLUDED.version, revisado_en = now(), sincronizado_en = now()""",
        (None if fallas else lista["version"],),
    )
    if renombrados:
        invalidar_indice_lexico()
    if not mensajes:
        mensajes.append("Lista del campus revisada: todo estaba al día.")
    return Resultado(mensajes, fallas=fallas)


def estado(conexion: psycopg.Connection) -> list[str]:
    asegurar_tablas(conexion)
    fila = conexion.execute("SELECT version, revisado_en, sincronizado_en FROM campus_estado").fetchone()
    cursos = conexion.execute(
        """SELECT c.codigo, c.nombre, count(m.clave) FILTER (WHERE m.estado = 'cargado'),
                  count(m.clave) FILTER (WHERE m.estado = 'error')
             FROM campus_cursos c LEFT JOIN campus_materiales m ON m.curso_id = c.id
            GROUP BY c.id, c.codigo, c.nombre ORDER BY c.nombre""").fetchall()
    errores = conexion.execute("SELECT mensaje FROM campus_materiales WHERE estado = 'error' ORDER BY clave").fetchall()
    lineas = [f"Última revisión: {fila[1] if fila else 'nunca'}; último cambio aplicado: {fila[2] if fila else 'nunca'}"]
    lineas += [f"- {nombre} ({codigo}): {cargados} cargados, {con_error} con error"
               for codigo, nombre, cargados, con_error in cursos]
    lineas += [f"  ! {m}" for (m,) in errores]
    return lineas


def cliente_de(config: Configuracion) -> ClienteCampus | None:
    if not config.campus_url or not config.campus_clave:
        return None
    return ClienteCampus(config.campus_url, config.campus_clave, host=config.campus_host)


def vigilar(config: Configuracion, detener: threading.Event) -> None:
    """Hilo de la API: revisa el campus cada CAMPUS_CADA_MINUTOS con el modelo de embeddings ya cargado
    (otro proceso cargaría otra copia del modelo en la RAM)."""
    cliente = cliente_de(config)
    if cliente is None:
        return
    while not detener.is_set():
        try:
            with psycopg.connect(config.database_url, autocommit=True) as conexion:
                emb = crear_embeddings(config.embeddings_proveedor, config.embeddings_modelo)
                resultado = sincronizar(conexion, emb, cliente)
            if not resultado.sin_cambios:
                for mensaje in resultado.mensajes:
                    registro.info("Campus: %s", mensaje)
        except ErrorDeCampus as error:
            registro.warning("Campus: %s", error)
        except Exception:  # noqa: BLE001 - el hilo no debe morir; se reintenta en la próxima vuelta
            registro.exception("Campus: falló la sincronización")
        detener.wait(max(1, config.campus_cada_minutos) * 60)


def main(argumentos: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.campus", description="Materiales leídos del campus Moodle.")
    sub = parser.add_subparsers(dest="accion", required=True)
    sub.add_parser("sincronizar", help="Compara con la lista del campus y aplica los cambios ahora")
    sub.add_parser("estado", help="Cursos y materiales leídos del campus")
    args = parser.parse_args(argumentos)
    config = obtener_configuracion()
    with psycopg.connect(config.database_url, autocommit=True) as conexion:
        if args.accion == "estado":
            print("\n".join(estado(conexion)))
            return 0
        cliente = cliente_de(config)
        if cliente is None:
            print("Error: faltan CAMPUS_URL y CAMPUS_CLAVE en el .env.", file=sys.stderr)
            return 1
        print("Preparando el modelo de embeddings (la primera vez se descarga)...", flush=True)
        emb = crear_embeddings(config.embeddings_proveedor, config.embeddings_modelo)
        try:
            resultado = sincronizar(conexion, emb, cliente)
        except ErrorDeCampus as error:
            print(f"Error: {error}", file=sys.stderr)
            return 1
    print("\n".join(resultado.mensajes))
    return 1 if resultado.fallas else 0


if __name__ == "__main__":
    sys.exit(main())
