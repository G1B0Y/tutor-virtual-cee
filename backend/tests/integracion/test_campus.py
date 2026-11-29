"""Materiales leídos del campus Moodle (app/campus.py) contra la base real y un campus simulado.

Cada caso es algo que puede pasar en el campus: curso nuevo, PDF nuevo, reemplazado, renombrado, oculto, borrado,
PDF escaneado, campus caído o una descarga que falla a la mitad.
"""

import hashlib
import io
import json
from pathlib import Path

import httpx
import pytest
from pypdf import PdfWriter

from app.campus import ClienteCampus, ErrorDeCampus, sincronizar, tipo_de
from app.identidad import ANONIMO, Identidad, aplicar
from app.ingesta import cargar_documento
from app.rag.busqueda import buscar_fragmentos, indice_lexico
from app.rag.embeddings import EmbeddingsHash

CORPUS = Path(__file__).resolve().parents[3] / "corpus" / "prueba"
INVENTARIOS = (CORPUS / "separata_gestion_inventarios.pdf").read_bytes()
LEAN = (CORPUS / "separata_lean_herramientas_estadisticas.pdf").read_bytes()
TEMARIO = (CORPUS / "temario_gestion_proyectos_pmbok.pdf").read_bytes()


def _escaneado() -> bytes:
    escritor = PdfWriter()
    escritor.add_blank_page(width=200, height=200)
    salida = io.BytesIO()
    escritor.write(salida)
    return salida.getvalue()


class CampusFalso:
    """Imita local/cee/tutor/materiales.php y archivo.php del plugin local_cee."""

    def __init__(self):
        self.cursos = {}
        self.materiales = {}  # clave -> dict con "contenido"
        self.descargas = 0
        self.caido = False
        self.falla_descarga = False
        self._id = 0

    def curso(self, id_, codigo, nombre):
        self.cursos[id_] = {"id": id_, "codigo": codigo, "nombre": nombre, "inicio": None, "fin": None}

    def material(self, clave, curso_id, actividad, contenido, archivo="material.pdf", general=False):
        self._id += 1
        self.materiales[clave] = {"clave": clave, "curso_id": curso_id, "actividad": actividad, "general": general,
                                  "archivo": archivo, "contenido": contenido, "archivo_id": self._id}

    def _lista(self):
        documentos = []
        for m in self.materiales.values():
            c = ({"id": 1, "codigo": "CEE", "nombre": None} if m["general"] else self.cursos[m["curso_id"]])
            documentos.append({
                "clave": m["clave"], "curso_id": c["id"], "curso_codigo": c["codigo"], "curso": c["nombre"],
                "general": m["general"], "actividad": m["actividad"], "archivo": m["archivo"],
                "titulo": f"{c['nombre'] or 'General'} – {m['actividad']}",
                "sha1": hashlib.sha1(m["contenido"]).hexdigest(), "bytes": len(m["contenido"]),
                "modificado": "2026-11-28T00:00:00-05:00", "archivo_id": m["archivo_id"],
            })
        contenido = {"cursos": list(self.cursos.values()), "documentos": documentos, "omitidos": []}
        version = hashlib.sha1(json.dumps(contenido, sort_keys=True).encode()).hexdigest()
        return {"formato": 1, "version": version, **contenido}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.caido:
            raise httpx.ConnectError("campus apagado")
        if request.headers.get("x-clave-tutor") != "clave":
            return httpx.Response(401)
        if request.url.path.endswith("materiales.php"):
            lista = self._lista()
            if request.headers.get("if-none-match") == f'"{lista["version"]}"':
                return httpx.Response(304)
            return httpx.Response(200, json=lista)
        if request.url.path.endswith("archivo.php"):
            id_ = int(request.url.params["id"])
            for m in self.materiales.values():
                if m["archivo_id"] == id_:
                    if self.falla_descarga:
                        return httpx.Response(500)
                    self.descargas += 1
                    return httpx.Response(200, content=m["contenido"])
            return httpx.Response(404)
        return httpx.Response(404)


@pytest.fixture
def campus():
    return CampusFalso()


def _cliente(campus):
    return ClienteCampus("http://campus", "clave", transporte=httpx.MockTransport(campus))


def _vigentes(db):
    return {t: (c, v) for t, c, v in db.execute(
        """SELECT d.titulo, d.curso, v.version FROM documentos d
             JOIN versiones_documento v ON v.documento_id = d.id AND v.estado = 'vigente'
             JOIN campus_materiales m ON m.documento_id = d.id""").fetchall()}


def _sincronizar(db, campus):
    return sincronizar(db, EmbeddingsHash(), _cliente(campus))


def test_curso_nuevo_con_materiales_se_carga_solo(db, campus):
    campus.curso(2, "GLI-2026", "Gestión Logística")
    campus.material("cm10", 2, "Sesión 1: Inventarios", INVENTARIOS)
    campus.material("cm11/Lecturas/lean.pdf", 2, "Lecturas – lean", LEAN)

    resultado = _sincronizar(db, campus)

    assert resultado.fallas == 0
    assert _vigentes(db) == {
        "Gestión Logística – Sesión 1: Inventarios": ("Gestión Logística", 1),
        "Gestión Logística – Lecturas – lean": ("Gestión Logística", 1),
    }
    assert db.execute("SELECT codigo FROM campus_cursos").fetchall() == [("GLI-2026",)]
    # Los fragmentos se pueden buscar como cualquier otro documento.
    assert db.execute("SELECT count(*) FROM fragmentos_vigentes WHERE curso = 'Gestión Logística'").fetchone()[0] > 0


def test_sin_cambios_no_descarga_nada(db, campus):
    campus.curso(2, "GLI", "Gestión Logística")
    campus.material("cm10", 2, "Inventarios", INVENTARIOS)
    _sincronizar(db, campus)

    resultado = _sincronizar(db, campus)

    assert resultado.sin_cambios
    assert campus.descargas == 1


def test_curso_nuevo_despues_se_agrega_sin_tocar_los_demas(db, campus):
    campus.curso(2, "GLI", "Gestión Logística")
    campus.material("cm10", 2, "Inventarios", INVENTARIOS)
    _sincronizar(db, campus)

    campus.curso(3, "GP", "Gestión de Proyectos")
    campus.material("cm20", 3, "Sílabo", TEMARIO)
    _sincronizar(db, campus)

    assert campus.descargas == 2
    assert set(_vigentes(db)) == {"Gestión Logística – Inventarios", "Gestión de Proyectos – Sílabo"}
    assert db.execute("SELECT tipo FROM documentos WHERE titulo = 'Gestión de Proyectos – Sílabo'").fetchone()[0] \
        == "temario"


def test_pdf_reemplazado_deja_solo_la_version_nueva(db, campus):
    campus.curso(2, "GLI", "Gestión Logística")
    campus.material("cm10", 2, "Sesión 1", INVENTARIOS)
    _sincronizar(db, campus)
    campus.materiales["cm10"]["contenido"] = LEAN

    _sincronizar(db, campus)

    assert _vigentes(db) == {"Gestión Logística – Sesión 1": ("Gestión Logística", 2)}
    documento = db.execute("SELECT documento_id FROM campus_materiales WHERE clave = 'cm10'").fetchone()[0]
    assert db.execute("SELECT count(*) FROM versiones_documento WHERE documento_id = %s",
                      (documento,)).fetchone()[0] == 1
    textos = " ".join(t for (t,) in db.execute(
        "SELECT texto FROM fragmentos_vigentes WHERE documento_id = %s", (documento,)).fetchall())
    assert "inventario de seguridad" not in textos.lower()


def test_curso_renombrado_solo_cambia_titulo_sin_recalcular(db, campus):
    campus.curso(2, "GLI", "Gestión Logística")
    campus.material("cm10", 2, "Sesión 1", INVENTARIOS)
    _sincronizar(db, campus)
    antes = db.execute("SELECT array_agg(id ORDER BY id) FROM fragmentos").fetchone()[0]

    campus.curso(2, "GLI", "Gestión Logística Integral")
    resultado = _sincronizar(db, campus)

    assert campus.descargas == 1
    assert _vigentes(db) == {"Gestión Logística Integral – Sesión 1": ("Gestión Logística Integral", 1)}
    assert db.execute("SELECT array_agg(id ORDER BY id) FROM fragmentos").fetchone()[0] == antes
    assert any("actualizado" in m for m in resultado.mensajes)


def test_material_que_desaparece_se_borra_con_sus_fragmentos(db, campus):
    """Borrado, ocultado, restringido o de un curso oculto: para el tutor es lo mismo (ya no está en la lista)."""
    campus.curso(2, "GLI", "Gestión Logística")
    campus.material("cm10", 2, "Inventarios", INVENTARIOS)
    campus.material("cm11", 2, "Lean", LEAN)
    _sincronizar(db, campus)
    documento = db.execute("SELECT documento_id FROM campus_materiales WHERE clave = 'cm11'").fetchone()[0]

    del campus.materiales["cm11"]
    _sincronizar(db, campus)

    assert set(_vigentes(db)) == {"Gestión Logística – Inventarios"}
    assert db.execute("SELECT count(*) FROM documentos WHERE id = %s", (documento,)).fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM campus_materiales").fetchone()[0] == 1


def test_curso_borrado_quita_todo_lo_suyo(db, campus):
    campus.curso(2, "GLI", "Gestión Logística")
    campus.material("cm10", 2, "Inventarios", INVENTARIOS)
    _sincronizar(db, campus)

    campus.materiales.clear()
    campus.cursos.clear()
    _sincronizar(db, campus)

    assert _vigentes(db) == {}
    assert db.execute("SELECT count(*) FROM campus_cursos").fetchone()[0] == 0


def test_material_que_vuelve_a_aparecer_se_carga_otra_vez(db, campus):
    campus.curso(2, "GLI", "Gestión Logística")
    campus.material("cm10", 2, "Inventarios", INVENTARIOS)
    _sincronizar(db, campus)
    oculto = campus.materiales.pop("cm10")
    _sincronizar(db, campus)

    campus.materiales["cm10"] = oculto
    _sincronizar(db, campus)

    assert set(_vigentes(db)) == {"Gestión Logística – Inventarios"}


def test_pdf_escaneado_se_anota_y_no_se_reintenta(db, campus):
    campus.curso(2, "GLI", "Gestión Logística")
    campus.material("cm10", 2, "Escaneo", _escaneado())
    campus.material("cm11", 2, "Inventarios", INVENTARIOS)

    primero = _sincronizar(db, campus)
    campus.curso(2, "GLI", "Gestión Logística (renombrado)")  # otra versión de la lista
    _sincronizar(db, campus)

    assert any("no tiene texto" in m for m in primero.mensajes)
    assert campus.descargas == 2  # el escaneado se bajó una sola vez
    assert db.execute("SELECT estado FROM campus_materiales WHERE clave = 'cm10'").fetchone()[0] == "error"


def test_pdf_bueno_reemplazado_por_escaneado_ya_no_se_usa(db, campus):
    campus.curso(2, "GLI", "Gestión Logística")
    campus.material("cm10", 2, "Sesión 1", INVENTARIOS)
    _sincronizar(db, campus)

    campus.materiales["cm10"]["contenido"] = _escaneado()
    _sincronizar(db, campus)

    assert _vigentes(db) == {}


def test_campus_caido_no_borra_nada(db, campus):
    campus.curso(2, "GLI", "Gestión Logística")
    campus.material("cm10", 2, "Inventarios", INVENTARIOS)
    _sincronizar(db, campus)

    campus.caido = True
    with pytest.raises(ErrorDeCampus):
        _sincronizar(db, campus)

    assert set(_vigentes(db)) == {"Gestión Logística – Inventarios"}


def test_descarga_fallida_se_reintenta_en_la_siguiente_revision(db, campus):
    campus.curso(2, "GLI", "Gestión Logística")
    campus.material("cm10", 2, "Inventarios", INVENTARIOS)
    campus.falla_descarga = True

    resultado = _sincronizar(db, campus)
    assert resultado.fallas == 1 and _vigentes(db) == {}

    campus.falla_descarga = False
    resultado = _sincronizar(db, campus)  # la versión no se guardó: no hay 304
    assert resultado.fallas == 0
    assert set(_vigentes(db)) == {"Gestión Logística – Inventarios"}


def test_clave_incorrecta_es_un_error_del_campus(db, campus):
    with pytest.raises(ErrorDeCampus, match="401"):
        sincronizar(db, EmbeddingsHash(), ClienteCampus("http://campus", "otra", transporte=httpx.MockTransport(campus)))


def test_mismo_titulo_en_dos_cursos_son_dos_documentos(db, campus):
    campus.curso(2, "A", "Curso")
    campus.curso(3, "B", "Curso")
    campus.material("cm10", 2, "Sílabo", TEMARIO)
    campus.material("cm20", 3, "Sílabo", INVENTARIOS)

    _sincronizar(db, campus)

    assert db.execute("SELECT count(DISTINCT documento_id) FROM campus_materiales").fetchone()[0] == 2


def test_tipo_por_nombre():
    assert tipo_de({"actividad": "Sílabo del curso", "archivo": "x.pdf"}) == "temario"
    assert tipo_de({"actividad": "Clase 3", "archivo": "diapositivas-clase3.pdf"}) == "presentacion"
    assert tipo_de({"actividad": "Guía de laboratorio", "archivo": "g.pdf"}) == "manual"
    assert tipo_de({"actividad": "Lectura 1", "archivo": "l.pdf"}) == "separata"


def _cursos_visibles(db):
    return {c for (c,) in db.execute("SELECT DISTINCT coalesce(curso, 'general') FROM fragmentos_vigentes").fetchall()}


@pytest.fixture
def dos_cursos(db, campus):
    """Dos cursos del campus y el reglamento en la portada (material general)."""
    campus.material("cm1", None, "Reglamento académico", (CORPUS / "reglamento_academico_cee.pdf").read_bytes(),
                    general=True)
    campus.curso(2, "GLI", "Gestión Logística")
    campus.curso(3, "LSS", "Lean Six Sigma")
    campus.material("cm10", 2, "Inventarios", INVENTARIOS)
    campus.material("cm20", 3, "Herramientas estadísticas", LEAN)
    _sincronizar(db, campus)
    return db


def test_alumno_busca_solo_en_sus_cursos_y_el_material_general(dos_cursos):
    db = dos_cursos
    aplicar(db, Identidad(usuario="a", cursos=(2,)))
    assert _cursos_visibles(db) == {"general", "Gestión Logística"}


def test_sin_token_solo_material_general(dos_cursos):
    db = dos_cursos
    aplicar(db, ANONIMO)
    assert _cursos_visibles(db) == {"general"}


def test_gestion_ve_todos_los_cursos(dos_cursos):
    db = dos_cursos
    aplicar(db, Identidad(usuario="g", cursos=None))
    assert {"Gestión Logística", "Lean Six Sigma"} <= _cursos_visibles(db)


def test_busqueda_hibrida_no_trae_fragmentos_de_otro_curso(dos_cursos):
    db = dos_cursos
    emb = EmbeddingsHash()
    pregunta = "¿Qué herramientas estadísticas usa Lean Six Sigma?"
    vector = emb.codificar([pregunta], es_consulta=True)[0]
    aplicar(db, Identidad(usuario="a", cursos=(2,)))
    encontrados = buscar_fragmentos(db, vector, 10, texto=pregunta, umbral=2.0)
    assert encontrados and all("Lean Six Sigma –" not in f.titulo for f in encontrados)

    aplicar(db, Identidad(usuario="b", cursos=(3,)))
    encontrados = buscar_fragmentos(db, vector, 10, texto=pregunta, umbral=2.0)
    assert any(f.titulo.startswith("Lean Six Sigma –") for f in encontrados)


def test_el_indice_lexico_es_uno_para_todos_los_alumnos(dos_cursos):
    db = dos_cursos
    aplicar(db, Identidad(usuario="a", cursos=(2,)))
    primero = indice_lexico(db)
    aplicar(db, Identidad(usuario="b", cursos=(3,)))
    assert indice_lexico(db) is primero
    # y deja el filtro de quien pregunta como estaba
    assert db.execute("SELECT current_setting('tutor.cursos')").fetchone()[0] == "0,3"


def test_lo_cargado_a_mano_se_quita_porque_el_campus_es_la_unica_fuente(db, campus):
    cargar_documento(db, EmbeddingsHash(), CORPUS / "temario_lean_six_sigma.pdf", "Temario manual", "temario", "Lean")
    db.execute("""INSERT INTO faqs (pregunta, respuesta, embedding)
                  VALUES ('¿Horario?', 'De 9 a 6', (SELECT embedding FROM fragmentos LIMIT 1))""")
    campus.curso(2, "GLI", "Gestión Logística")
    campus.material("cm10", 2, "Inventarios", INVENTARIOS)

    resultado = _sincronizar(db, campus)

    assert db.execute("SELECT count(*) FROM documentos WHERE titulo = 'Temario manual'").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM faqs WHERE activa").fetchone()[0] == 0
    assert set(_vigentes(db)) == {"Gestión Logística – Inventarios"}
    assert any("cargado a mano" in m for m in resultado.mensajes)


def test_lo_cargado_a_mano_tambien_se_quita_si_el_campus_no_cambio(db, campus):
    campus.curso(2, "GLI", "Gestión Logística")
    campus.material("cm10", 2, "Inventarios", INVENTARIOS)
    _sincronizar(db, campus)
    cargar_documento(db, EmbeddingsHash(), CORPUS / "temario_lean_six_sigma.pdf", "Temario manual", "temario", "Lean")

    resultado = _sincronizar(db, campus)  # el campus responde 304

    assert not resultado.sin_cambios
    assert db.execute("SELECT count(*) FROM documentos WHERE titulo = 'Temario manual'").fetchone()[0] == 0


def test_material_general_de_la_portada_lo_ven_todos(dos_cursos):
    db = dos_cursos
    assert db.execute("SELECT curso FROM documentos WHERE titulo = 'General – Reglamento académico'").fetchone() == (None,)
    for quien in (ANONIMO, Identidad(usuario="a", cursos=(2,))):
        aplicar(db, quien)
        assert "General – Reglamento académico" in {t for (t,) in db.execute(
            "SELECT DISTINCT titulo FROM fragmentos_vigentes").fetchall()}


def test_material_general_no_se_marca_como_renombrado_en_cada_vuelta(dos_cursos, campus):
    campus.curso(2, "GLI", "Gestión Logística (nuevo nombre)")  # otra versión de la lista
    resultado = _sincronizar(dos_cursos, campus)
    assert not any("General" in m for m in resultado.mensajes)
