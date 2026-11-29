import { useEffect, useRef, useState, type FormEvent } from "react";
import {
  consultar,
  consultarSalud,
  LARGO_MAXIMO_PREGUNTA,
  LimiteDePreguntas,
  type EstadoRespuesta,
  type Fuente,
} from "./api";
import Robot from "./Robot";

type Conexion = "revisando" | "disponible" | "degradado" | "sin-conexion";

const TEXTO_CONEXION: Record<Conexion, string> = {
  revisando: "Revisando conexión…",
  disponible: "Disponible",
  degradado: "Funcionando con limitaciones",
  "sin-conexion": "El tutor no está disponible en este momento",
};

type Mensaje =
  | { id: number; de: "alumno"; texto: string }
  | { id: number; de: "bot"; texto: string; estado?: EstadoRespuesta | "error"; fuentes?: Fuente[] };

type MensajeNuevo = Mensaje extends infer M ? (M extends Mensaje ? Omit<M, "id"> : never) : never;

const BIENVENIDA: Mensaje = {
  id: 0,
  de: "bot",
  texto: "Hola, soy el tutor virtual del CEE. Pregúntame sobre tus cursos: temarios, módulos, separatas o el reglamento.",
};

// El estado del servicio se guarda 2 minutos en la sesión del navegador: el punto del botón
// no consulta al tutor en cada página del campus.
const CLAVE_SALUD = "tutor-cee-salud";
const VIGENCIA_SALUD_MS = 2 * 60 * 1000;

function saludGuardada(): Conexion | null {
  try {
    const g = JSON.parse(sessionStorage.getItem(CLAVE_SALUD) ?? "null") as { c: Conexion; t: number } | null;
    return g && Date.now() - g.t < VIGENCIA_SALUD_MS ? g.c : null;
  } catch {
    return null;
  }
}

function guardarSalud(c: Conexion): void {
  try {
    sessionStorage.setItem(CLAVE_SALUD, JSON.stringify({ c, t: Date.now() }));
  } catch {
    // Sin sessionStorage (modo privado estricto): se consulta cada vez.
  }
}

function textoFuente(f: Fuente): string {
  return f.pagina ? `${f.titulo}, pág. ${f.pagina}` : f.titulo;
}

export function Widget() {
  const [abierto, setAbierto] = useState(false);
  const [conexion, setConexion] = useState<Conexion>(() => saludGuardada() ?? "revisando");
  const [mensajes, setMensajes] = useState<Mensaje[]>([BIENVENIDA]);
  const [pregunta, setPregunta] = useState("");
  const [pensando, setPensando] = useState(false);
  const siguienteId = useRef(1);
  const finDeMensajes = useRef<HTMLDivElement>(null);

  const actualizarConexion = (c: Conexion) => {
    guardarSalud(c);
    setConexion(c);
  };

  // Al cargar la página y al abrir el chat, salvo que haya un estado de hace menos de 2 minutos.
  useEffect(() => {
    if (saludGuardada()) return;
    const control = new AbortController();
    consultarSalud(control.signal)
      .then((r) => actualizarConexion(r.estado === "ok" ? "disponible" : "degradado"))
      .catch(() => {
        if (!control.signal.aborted) actualizarConexion("sin-conexion");
      });
    return () => control.abort();
  }, [abierto]);

  useEffect(() => {
    finDeMensajes.current?.scrollIntoView?.({ block: "end" });
  }, [mensajes, pensando]);

  const agregar = (m: MensajeNuevo) =>
    setMensajes((actuales) => [...actuales, { ...m, id: siguienteId.current++ } as Mensaje]);

  async function enviar(e: FormEvent) {
    e.preventDefault();
    const texto = pregunta.trim();
    if (texto.length < 2 || pensando) return;
    const anterior = [...mensajes].reverse().find((m) => m.de === "alumno")?.texto;
    // El documento de la última respuesta con fuente (aunque después haya un "no encontré"): "ese curso".
    const ultimaRespondida = [...mensajes].reverse().find((m) => m.de === "bot" && m.estado === "respondida");
    const documento = ultimaRespondida?.de === "bot" ? ultimaRespondida.fuentes?.[0]?.titulo : undefined;
    agregar({ de: "alumno", texto });
    setPregunta("");
    setPensando(true);
    try {
      const r = await consultar(texto, anterior, documento);
      agregar({ de: "bot", texto: r.respuesta, estado: r.estado, fuentes: r.fuentes });
      actualizarConexion("disponible");
    } catch (error) {
      if (error instanceof LimiteDePreguntas) {
        agregar({ de: "bot", estado: "ocupado", texto: error.message });
      } else {
        agregar({ de: "bot", estado: "error", texto: "No pude conectarme con el tutor. Intenta de nuevo en unos minutos." });
        actualizarConexion("sin-conexion");
      }
    } finally {
      setPensando(false);
    }
  }

  const deshabilitado = conexion === "sin-conexion" || pensando;

  return (
    <div className="tutor">
      {abierto && (
        <section className="tutor-panel" role="dialog" aria-label="Tutor Virtual del CEE">
          <header className="tutor-cabecera">
            <Robot className="tutor-avatar" />
            <div className="tutor-titulo">
              <strong>Tutor Virtual CEE</strong>
              <span className={`tutor-estado tutor-estado--${conexion}`}>{TEXTO_CONEXION[conexion]}</span>
            </div>
            <button type="button" className="tutor-cerrar" onClick={() => setAbierto(false)} aria-label="Cerrar">
              ×
            </button>
          </header>
          <div className="tutor-mensajes" aria-live="polite">
            {mensajes.map((m) => (
              <div
                key={m.id}
                className={`tutor-mensaje tutor-mensaje--${m.de}${m.de === "bot" && m.estado ? ` tutor-mensaje--${m.estado}` : ""}`}
              >
                <p>{m.texto}</p>
                {m.de === "bot" && m.fuentes && m.fuentes.length > 0 && (
                  <div className="tutor-fuentes">
                    <span>Fuentes:</span>
                    <ul>
                      {m.fuentes.map((f) => (
                        <li key={textoFuente(f)}>{textoFuente(f)}</li>
                      ))}
                    </ul>
                  </div>
                )}
              </div>
            ))}
            {pensando && <div className="tutor-mensaje tutor-mensaje--bot tutor-pensando">Buscando en los materiales del CEE…</div>}
            <div ref={finDeMensajes} />
          </div>
          <p className="tutor-aviso">Asistente automatizado: puede equivocarse. Revisa siempre las fuentes.</p>
          <form className="tutor-entrada" onSubmit={enviar}>
            <input
              type="text"
              value={pregunta}
              onChange={(e) => setPregunta(e.target.value)}
              maxLength={LARGO_MAXIMO_PREGUNTA}
              placeholder={conexion === "sin-conexion" ? "El tutor no está disponible" : "Escribe tu pregunta"}
              disabled={deshabilitado}
              aria-label="Tu pregunta"
            />
            <button type="submit" disabled={deshabilitado || pregunta.trim().length < 2}>
              Enviar
            </button>
          </form>
        </section>
      )}
      <div className="tutor-lanzador">
        <button
          type="button"
          className="tutor-boton"
          onClick={() => setAbierto((a) => !a)}
          aria-expanded={abierto}
          aria-label={abierto ? "Cerrar el tutor virtual" : `Abrir el tutor virtual (${TEXTO_CONEXION[conexion]})`}
        >
          {abierto ? "×" : <Robot />}
        </button>
        {!abierto && conexion !== "revisando" && (
          <span className={`tutor-punto tutor-punto--${conexion}`} title={TEXTO_CONEXION[conexion]} />
        )}
      </div>
    </div>
  );
}
