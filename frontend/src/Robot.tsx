import { useId } from "react";

/**
 * Isotipo del CEE (la «C» negra, roja y gris) en vectores, en un lienzo de 256 × 256.
 * Medido sobre tema-cee/pix/isotipo.png del campus.
 */
function Isotipo({ recorte, transform }: { recorte: string; transform: string }) {
  return (
    <g transform={transform}>
      <defs>
        <clipPath id={recorte}>
          <path d="M94 37 H256 L218 94 H90 L38 130 L96 166 H254 L212 218 H94 A91 90.5 0 0 1 94 37 Z" />
        </clipPath>
      </defs>
      <g clipPath={`url(#${recorte})`}>
        <rect width="256" height="256" fill="#000" />
        <path d="M172 37 H260 L222 94 H90 Z" fill="#959595" />
        <path d="M38 130 L-10 154 V260 H233 L96 166 Z" fill="#861522" />
        <path d="M96 166 H260 V260 H233 Z" fill="#959595" />
      </g>
    </g>
  );
}

/**
 * Robot del tutor: busto blanco con visor oscuro y el isotipo del CEE en el pecho.
 * Pensado para ir sobre el círculo rojo del botón y de la cabecera.
 */
export default function Robot({ className }: { className?: string }) {
  const recorte = `isotipo-${useId().replace(/:/g, "")}`;
  return (
    <svg className={className} viewBox="0 0 64 64" aria-hidden="true" focusable="false">
      {/* Antena */}
      <line x1="32" y1="7" x2="32" y2="13" stroke="#fff" strokeWidth="2" strokeLinecap="round" />
      <circle className="robot-antena" cx="32" cy="6" r="2.6" fill="#fff" />

      {/* Orejas */}
      <rect x="12.5" y="18" width="4" height="9" rx="2" fill="#d6d6d6" />
      <rect x="47.5" y="18" width="4" height="9" rx="2" fill="#d6d6d6" />

      {/* Cabeza y visor */}
      <rect x="15" y="12" width="34" height="21" rx="9" fill="#fff" />
      <rect x="19.5" y="16" width="25" height="13" rx="6.5" fill="#141414" />
      <g className="robot-ojos" fill="#fff">
        <ellipse cx="27" cy="21.5" rx="2.6" ry="2.8" />
        <ellipse cx="37" cy="21.5" rx="2.6" ry="2.8" />
      </g>
      <path d="M28.5 25.6 Q32 27.6 35.5 25.6" fill="none" stroke="#fff" strokeWidth="1.4" strokeLinecap="round" />

      {/* Cuello y cuerpo */}
      <rect x="27" y="32" width="10" height="4" fill="#d6d6d6" />
      <rect x="12" y="35" width="40" height="34" rx="11" fill="#fff" />

      {/* Isotipo del CEE en el pecho: 20 de ancho, centrado en (32, 48) */}
      <Isotipo recorte={recorte} transform="translate(21.9 38.05) scale(0.078)" />
    </svg>
  );
}
