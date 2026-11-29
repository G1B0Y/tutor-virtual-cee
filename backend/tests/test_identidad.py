"""Token del campus con los cursos de quien pregunta (app/identidad.py). Mismo formato que local_cee/classes/tutor/token.php."""

import base64
import hashlib
import hmac
import json

import pytest
from fastapi.testclient import TestClient

from app import identidad
from app.config import Configuracion, obtener_configuracion
from app.identidad import TokenInvalido, verificar
from app.main import app, obtener_identidad

CLAVE = "clave-del-tutor"


def _b64(datos: bytes) -> str:
    return base64.urlsafe_b64encode(datos).rstrip(b"=").decode()


def token(datos: dict, clave: str = CLAVE) -> str:
    cuerpo = _b64(json.dumps(datos).encode())
    firma = hmac.new(clave.encode(), f"tutor-token.{cuerpo}".encode(), hashlib.sha256).digest()
    return f"{cuerpo}.{_b64(firma)}"


def test_token_valido_con_cursos():
    quien = verificar(token({"v": 1, "u": "abc", "c": [2, 5], "exp": 2000}), CLAVE, ahora=1000)
    assert quien == identidad.Identidad(usuario="abc", cursos=(2, 5))


def test_token_de_gestion_ve_todos_los_cursos():
    assert verificar(token({"v": 1, "u": "x", "c": "*", "exp": 2000}), CLAVE, ahora=1000).cursos is None


@pytest.mark.parametrize("valor, motivo", [
    (token({"v": 1, "u": "a", "c": [2], "exp": 999}), "vencido"),
    (token({"v": 1, "u": "a", "c": [2], "exp": 2000}, clave="otra"), "firma"),
    (token({"v": 2, "u": "a", "c": [2], "exp": 2000}), "versión"),
    (token({"v": 1, "u": "a", "c": ["2"], "exp": 2000}), "cursos"),
    ("no-es-un-token", "mal formado"),
    ("a.b.c", "mal formado"),
])
def test_tokens_rechazados(valor, motivo):
    with pytest.raises(TokenInvalido, match=motivo):
        verificar(valor, CLAVE, ahora=1000)


def test_cursos_cambiados_en_el_navegador_no_pasan():
    original = token({"v": 1, "u": "a", "c": [2], "exp": 2000})
    cuerpo, firma = original.split(".")
    otro = _b64(json.dumps({"v": 1, "u": "a", "c": [2, 3, 4], "exp": 2000}).encode())
    with pytest.raises(TokenInvalido, match="firma"):
        verificar(f"{otro}.{firma}", CLAVE, ahora=1000)


@pytest.fixture
def cliente():
    yield TestClient(app)
    app.dependency_overrides.clear()


def _con_config(**valores):
    app.dependency_overrides[obtener_configuracion] = lambda: Configuracion(**valores)


def test_sin_campus_no_se_filtra():
    assert obtener_identidad(None, Configuracion(campus_clave="")) is None


def test_con_campus_y_sin_token_solo_material_general():
    assert obtener_identidad(None, Configuracion(campus_clave=CLAVE)) == identidad.ANONIMO


def test_token_vencido_es_401_para_que_el_widget_pida_otro(cliente):
    _con_config(campus_clave=CLAVE, embeddings_proveedor="hash")
    r = cliente.post("/consulta", json={"pregunta": "hola"},
                     headers={"X-Token-Campus": token({"v": 1, "u": "a", "c": [2], "exp": 1})})
    assert r.status_code == 401
    assert "vencido" in r.json()["detail"]
