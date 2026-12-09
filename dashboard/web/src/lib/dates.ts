/* THE date/time module. Every page uses these helpers - one dialect:
   relative for recent lists, absolute "9 Dec 2026, 03:30" elsewhere,
   always with a machine ISO value + absolute title for exactness. */
/** Coerce any timestamp shape to epoch SECONDS, or NaN when unparseable.
 *  History/discovered payloads may carry ISO strings; owned rows carry ints.
 *  NEVER do `stringTs * 1000` - that is the "Invalid Date" bug. */
export function toEpochSeconds(v: number | string | null | undefined): number {
  if (v == null || v === "") return NaN;
  if (typeof v === "number") return Number.isFinite(v) && v > 0 ? Math.trunc(v) : NaN;
  const t = Date.parse(v);
  return Number.isNaN(t) ? NaN : Math.trunc(t / 1000);
}

function toDate(v: number | string | null | undefined): Date | null {
  const sec = toEpochSeconds(v);
  if (!Number.isFinite(sec)) return null;
  const d = new Date(sec * 1000);
  return Number.isNaN(d.getTime()) ? null : d;
}

export function relTime(tsIn: number | string | null | undefined): string {
  const ts = toEpochSeconds(tsIn);
  if (!Number.isFinite(ts)) return "";
  if (!ts) return "";
  const d = Math.max(0, Date.now() / 1000 - ts);
  if (d < 60) return "just now";
  if (d < 3600) return `${Math.floor(d / 60)}m ago`;
  if (d < 86400) return `${Math.floor(d / 3600)}h ago`;
  return `${Math.floor(d / 86400)}d ago`;
}

export function absTime(tsIn: number | string | null | undefined): string {
  const d = toDate(tsIn);
  if (!d) return "";
  return d.toLocaleString([], {
    day: "numeric",
    month: "short",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

export function absTimeSec(tsIn: number | string | null | undefined): string {
  const d = toDate(tsIn);
  if (!d) return "";
  return d.toLocaleString([], {
    day: "numeric",
    month: "short",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

export function isoTime(tsIn: number | string | null | undefined): string {
  const d = toDate(tsIn);
  return d ? d.toISOString() : "";
}

export function clockTime(tsIn: number | string | null | undefined): string {
  const d = toDate(tsIn);
  if (!d) return "";
  return d.toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

/** Compact: "Today 03:30" / "Yesterday 03:30" / "9 Dec 03:30" (browser-local). */
export function shortDate(tsIn: number | string | null | undefined): string {
  const maybe = toDate(tsIn);
  if (!maybe) return "";
  const d = maybe;
  const now = new Date();
  const hm = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false });
  const sameDay =
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate();
  const y = new Date(now);
  y.setDate(now.getDate() - 1);
  const isYesterday =
    d.getFullYear() === y.getFullYear() &&
    d.getMonth() === y.getMonth() &&
    d.getDate() === y.getDate();
  if (sameDay) return `Today ${hm}`;
  if (isYesterday) return `Yesterday ${hm}`;
  return d.toLocaleDateString([], { day: "numeric", month: "short" }) + ` ${hm}`;
}
