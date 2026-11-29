"""Quién pregunta y de qué cursos se le puede responder (token firmado por el campus, 28/11/2026).

El widget pide el token al campus (`/local/cee/tutor/token.php`, con la sesión de Moodle) y lo manda en la cabecera
`X-Token-Campus`. El plugin `local_cee` lo firma con CAMPUS_CLAVE (HMAC-SHA256) y lleva solo:

- `u`: un id opaco (no el nombre ni el correo, Ley 29733);
- `c`: los ids de los cursos del campus en los que tiene matrícula activa, o "*" (administración y gestión);
- `exp`: vencimiento (una hora).

La búsqueda filtra con la variable de sesión de PostgreSQL `tutor.cursos`, que lee la vista `fragmentos_vigentes`
(ver app/campus.py): así todas las búsquedas (normal, seguimientos, listas, catálogo) respetan los cursos sin
cambiar cada consulta. El material que no viene del campus (reglamento, corpus manual) lo ve todo el mundo.
"""

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass

import psycopg

TODOS = "*"


class TokenInvalido(Exception):
    pass


@dataclass(frozen=True)
class Identidad:
    usuario: str | None
    cursos: tuple[int, ...] | None  # None = todos los cursos


ANONIMO = Identidad(usuario=None, cursos=())


def _b64(texto: str) -> bytes:
    return base64.urlsafe_b64decode(texto + "=" * (-len(texto) % 4))


def verificar(token: str, clave: str, ahora: float | None = None) -> Identidad:
    try:
        cuerpo, firma = token.split(".")
        esperada = hmac.new(clave.encode(), f"tutor-token.{cuerpo}".encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(esperada, _b64(firma)):
            raise TokenInvalido("firma incorrecta")
        datos = json.loads(_b64(cuerpo))
    except (ValueError, json.JSONDecodeError) as error:
        raise TokenInvalido("token mal formado") from error
    if datos.get("v") != 1 or not isinstance(datos.get("exp"), int):
        raise TokenInvalido("versión del token desconocida")
    if datos["exp"] < (ahora if ahora is not None else time.time()):
        raise TokenInvalido("token vencido")
    cursos = datos.get("c")
    if cursos == TODOS:
        return Identidad(usuario=datos.get("u"), cursos=None)
    if not isinstance(cursos, list) or not all(isinstance(c, int) for c in cursos):
        raise TokenInvalido("lista de cursos inválida")
    return Identidad(usuario=datos.get("u"), cursos=tuple(cursos))


def aplicar(conexion: psycopg.Connection, identidad: Identidad) -> None:
    """Deja la búsqueda de esta conexión limitada a los cursos de quien pregunta.

    "0" (ningún curso del campus tiene id 0) = solo el material general. `hnsw.iterative_scan`: el índice vectorial
    sigue buscando si el filtro descarta los primeros candidatos (si no, un alumno de un solo curso podía quedarse
    sin fragmentos cuando los más cercanos eran de otros cursos)."""
    valor = TODOS if identidad.cursos is None else ",".join(map(str, (0, *identidad.cursos)))
    conexion.execute("SELECT set_config('tutor.cursos', %s, false)", (valor,))
    conexion.execute("SELECT set_config('hnsw.iterative_scan', 'strict_order', false)")
