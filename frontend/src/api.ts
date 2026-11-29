let apiUrl: string = import.meta.env.VITE_API_URL ?? "http://localhost:8000";

/** Dirección de la API. En `tutor-cee.js` sale del atributo `data-api` del <script> que lo carga. */
export function usarApi(url: string): void {
  apiUrl = url.replace(/\/+$/, "");
}

/** Dirección del campus que entrega el token con los cursos del alumno (`data-token` del <script>, p. ej.
 * `/local/cee/tutor/token.php`). Se pide con la sesión de Moodle; sin ella, el tutor responde solo con el material
 * general. */
let tokenUrl: string | null = null;
let token: { valor: string; vence: number } | null = null;

export function usarToken(url: string): void {
  tokenUrl = url;
}

async function tokenCampus(renovar = false): Promise<string | null> {
  if (!tokenUrl) return null;
  if (!renovar && token && token.vence - 60 > Date.now() / 1000) return token.valor;
  token = null;
  try {
    const r = await fetch(tokenUrl, { credentials: "same-origin", cache: "no-store" });
    if (!r.ok) return null;
    const d = (await r.json()) as { token?: string; vence?: number };
    if (!d.token || !d.vence) return null;
    token = { valor: d.token, vence: d.vence };
    return d.token;
  } catch {
    return null; // campus sin responder: se pregunta igual, solo con el material general
  }
}

export type EstadoServicio = { estado: "ok" | "error"; detalle?: string };

export type RespuestaSalud = {
  estado: "ok" | "degradado";
  servicios: { base: EstadoServicio; ollama: EstadoServicio & { modelos?: string[] } };
};

export async function consultarSalud(senal?: AbortSignal): Promise<RespuestaSalud> {
  const respuesta = await fetch(`${apiUrl}/salud`, { signal: senal });
  if (!respuesta.ok) throw new Error(`HTTP ${respuesta.status}`);
  return respuesta.json() as Promise<RespuestaSalud>;
}

export type EstadoRespuesta = "respondida" | "faq" | "orientacion" | "sin_evidencia" | "sin_llm" | "ocupado";

export type Fuente = { titulo: string; pagina: number | null };

export type RespuestaConsulta = {
  estado: EstadoRespuesta;
  respuesta: string;
  fuentes: Fuente[];
  ms: number;
};

export const LARGO_MAXIMO_PREGUNTA = 500;

/** El alumno pasó el límite de preguntas por minuto (HTTP 429): el tutor está bien, solo hay que esperar. */
export class LimiteDePreguntas extends Error {}

/** Seguimientos ("ese curso", "¿y el tema dos?"): `anterior` es la pregunta previa del alumno en este chat y
 * `documento`, el documento de la respuesta previa. Solo viajan en la consulta; el servidor no los guarda. */
export async function consultar(
  pregunta: string,
  anterior?: string,
  documento?: string,
  senal?: AbortSignal,
): Promise<RespuestaConsulta> {
  const enviar = async (renovar: boolean) => {
    const valor = await tokenCampus(renovar);
    return fetch(`${apiUrl}/consulta`, {
      method: "POST",
      headers: { "Content-Type": "application/json", ...(valor ? { "X-Token-Campus": valor } : {}) },
      body: JSON.stringify({ pregunta, ...(anterior ? { anterior } : {}), ...(documento ? { documento } : {}) }),
      signal: senal,
    });
  };
  let respuesta = await enviar(false);
  // Token vencido (o el reloj de la PC adelantado): se pide otro al campus y se reintenta una vez.
  if (respuesta.status === 401 && tokenUrl) respuesta = await enviar(true);
  if (respuesta.status === 429) {
    const cuerpo = (await respuesta.json().catch(() => ({}))) as { detail?: string };
    throw new LimiteDePreguntas(cuerpo.detail ?? "Hiciste muchas preguntas seguidas. Espera un momento.");
  }
  if (!respuesta.ok) throw new Error(`HTTP ${respuesta.status}`);
  return respuesta.json() as Promise<RespuestaConsulta>;
}
