// Formats d'affichage (fr-FR) : nombres, tokens, durées, tailles, coûts, dates locales.
// Fonctions pures, sans DOM : testées par tests/test_console_format.cjs.

export const DASH = "—";
const integer = new Intl.NumberFormat("fr-FR", { maximumFractionDigits: 0 });
const oneDecimal = new Intl.NumberFormat("fr-FR", { maximumFractionDigits: 1 });
const usdFormat = new Intl.NumberFormat("fr-FR", {
  style: "currency",
  currency: "USD",
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

const known = (value) =>
  value !== null && value !== undefined && value !== "" && Number.isFinite(Number(value));

/** Entier groupé à la française : 1 234 567. */
export function int(value) {
  return known(value) ? integer.format(Math.round(Number(value))) : DASH;
}

/** Nombre avec au plus `digits` décimales (virgule décimale). */
export function num(value, digits = 1) {
  if (!known(value)) return DASH;
  return new Intl.NumberFormat("fr-FR", { maximumFractionDigits: digits }).format(Number(value));
}

const TOKEN_UNITS = [
  [1e9, "Md"],
  [1e6, "M"],
  [1e3, "k"],
];

/** Tokens en forme courte : 980, 12,3 k, 4,5 M, 1,2 Md (la valeur exacte va dans l'infobulle). */
export function tokens(value) {
  if (!known(value)) return DASH;
  const n = Number(value),
    abs = Math.abs(n);
  for (const [size, unit] of TOKEN_UNITS) {
    if (abs >= size * 0.9995) {
      const scaled = n / size;
      const text =
        Math.abs(scaled) >= 100 ? integer.format(Math.round(scaled)) : oneDecimal.format(scaled);
      return `${text} ${unit}`;
    }
  }
  return integer.format(Math.round(n));
}

/** Valeur exacte d'un nombre de tokens, pour une infobulle. */
export function tokensExact(value) {
  return known(value) ? `${int(value)} tokens` : "Non mesuré";
}

/** Durée lisible : 340 ms, 1,2 s, 12 s, 1 min 12 s, 2 h 05 min, 3 j 4 h. */
export function duration(ms) {
  if (!known(ms)) return DASH;
  const value = Number(ms);
  if (value < 0) return DASH;
  if (value === 0) return "0 ms";
  if (value < 1) return "< 1 ms";
  if (value < 1000) return `${Math.round(value)} ms`;
  if (value < 10000) return `${oneDecimal.format(Math.floor(value / 100) / 10)} s`;
  const seconds = Math.round(value / 1000);
  if (seconds < 60) return `${seconds} s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) {
    const rest = seconds % 60;
    return rest ? `${minutes} min ${rest} s` : `${minutes} min`;
  }
  const hours = Math.floor(minutes / 60);
  if (hours < 24) {
    const rest = minutes % 60;
    return rest ? `${hours} h ${String(rest).padStart(2, "0")} min` : `${hours} h`;
  }
  const days = Math.floor(hours / 24),
    rest = hours % 24;
  return rest ? `${days} j ${rest} h` : `${days} j`;
}

/** Taille en octets : 12 o, 3,4 Ko, 1,2 Mo, 2,1 Go. */
export function bytes(value) {
  if (!known(value)) return DASH;
  const n = Number(value);
  if (n < 1024) return `${int(n)} o`;
  const units = ["Ko", "Mo", "Go", "To"];
  let scaled = n / 1024,
    i = 0;
  while (scaled >= 1024 && i < units.length - 1) {
    scaled /= 1024;
    i++;
  }
  return `${scaled >= 100 ? int(scaled) : oneDecimal.format(scaled)} ${units[i]}`;
}

/** Ratio (0..1) en pourcentage : 96 %, 0,5 %. */
export function percent(ratio, digits = 0) {
  if (!known(ratio)) return DASH;
  const value = Number(ratio) * 100;
  const shown = value > 0 && value < 1 && digits === 0 ? 1 : digits;
  return `${new Intl.NumberFormat("fr-FR", { maximumFractionDigits: shown }).format(value)} %`;
}

/** Coût estimé en dollars : 436,88 $US ; moins d'un centime : < 0,01 $US. */
export function usd(value) {
  if (!known(value)) return DASH;
  const n = Number(value);
  if (n > 0 && n < 0.005) return `< ${usdFormat.format(0.01)}`;
  return usdFormat.format(n);
}

/** Fourchette basse-haute (même valeur : une seule) ; `fmt` formate chaque borne. */
export function range(low, high, fmt = tokens) {
  const hasLow = known(low),
    hasHigh = known(high);
  if (!hasLow && !hasHigh) return DASH;
  if (!hasLow) return `≤ ${fmt(high)}`;
  // * Bornes égales une fois arrondies (14,4 M – 14,4 M) : une seule valeur.
  if (!hasHigh || Number(low) === Number(high) || fmt(low) === fmt(high)) return fmt(low);
  return `${fmt(low)} – ${fmt(high)}`;
}

/** Millisecondes depuis l'époque, depuis des ns (nombre ou chaîne) ou des ms. */
export function toMs(value, unit = "ns") {
  if (!known(value)) return null;
  const n = Number(value);
  return unit === "ns" ? n / 1e6 : n;
}

const pad = (n, size = 2) => String(n).padStart(size, "0");

// ! Une heure calculée (origine + décalage relatif) peut tomber à 1e-4 ms sous la milliseconde exacte : la date
//   est prise avec une marge d'une microseconde pour qu'une même heure s'affiche pareil partout.
const at = (ms) => new Date(Math.floor(Number(ms) + 0.001));

/** Heure locale HH:MM:SS. */
export function clock(ms) {
  if (!known(ms)) return DASH;
  const d = at(ms);
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

/** Heure locale à la milliseconde : HH:MM:SS,mmm. */
export function clockMs(ms) {
  if (!known(ms)) return DASH;
  return `${clock(ms)},${pad(at(ms).getMilliseconds(), 3)}`;
}

/** Date et heure locales courtes : 07/12 14:03. */
export function dateTime(ms, withYear = false) {
  if (!known(ms)) return DASH;
  const d = new Date(Number(ms));
  const day = `${pad(d.getDate())}/${pad(d.getMonth() + 1)}${withYear ? "/" + d.getFullYear() : ""}`;
  return `${day} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

/** Fin d'une période qui commence à `startMs` : l'heure seule le même jour, sinon la date et l'heure (une session de
 * plusieurs jours ne doit pas sembler finir le jour de son début). */
export function spanEnd(startMs, endMs) {
  if (!known(endMs)) return DASH;
  if (!known(startMs)) return dateTime(endMs);
  return sameDay(startMs, endMs) ? clock(endMs) : dateTime(endMs);
}

/** Début → fin : heures seules le même jour, sinon date et heure des deux côtés (« 04/11 17:52 → 09/11 22:33 »). */
export function spanLabel(startMs, endMs) {
  const start = known(startMs) && known(endMs) && !sameDay(startMs, endMs) ? dateTime(startMs) : clock(startMs);
  return `${start} → ${spanEnd(startMs, endMs)}`;
}

function sameDay(aMs, bMs) {
  const a = new Date(Number(aMs)),
    b = new Date(Number(bMs));
  return a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate();
}

/** Date et heure complètes, pour une infobulle. */
export function fullDate(ms) {
  if (!known(ms)) return DASH;
  return new Date(Number(ms)).toLocaleString("fr-FR", {
    weekday: "short",
    day: "numeric",
    month: "long",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

/** Ancienneté : à l'instant, il y a 12 s, il y a 3 min, il y a 2 h, hier à 14:03, 07/12 14:03. */
export function ago(ms, now = Date.now()) {
  if (!known(ms)) return DASH;
  const delta = now - Number(ms);
  if (delta < 0) return clock(ms);
  if (delta < 5000) return "à l’instant";
  if (delta < 60000) return `il y a ${Math.floor(delta / 1000)} s`;
  if (delta < 3600000) return `il y a ${Math.floor(delta / 60000)} min`;
  const then = new Date(Number(ms)),
    today = new Date(now);
  const sameDay = then.toDateString() === today.toDateString();
  if (sameDay) return `il y a ${Math.floor(delta / 3600000)} h`;
  const yesterday = new Date(now - 86400000);
  if (then.toDateString() === yesterday.toDateString())
    return `hier à ${pad(then.getHours())}:${pad(then.getMinutes())}`;
  return dateTime(ms, then.getFullYear() !== today.getFullYear());
}

/** Fuseau horaire local (nom IANA), affiché près des heures. */
export function timeZone() {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "heure locale";
  } catch {
    return "heure locale";
  }
}

/** Pluriel simple : plural(2, "appel") -> "2 appels". */
export function plural(count, word, many = word + "s") {
  return `${int(count)} ${Math.abs(Number(count)) >= 2 ? many : word}`;
}
