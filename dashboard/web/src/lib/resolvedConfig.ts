/* Flatten the resolved-config payload into display rows.
 *
 * resolved.local is a nested object (active_source, custom/managed
 * slots, env_overrides); rendering it with String(v) produced the
 * literal "[object Object]" row on the Config page. Nested objects
 * become their own labelled rows (local · custom · base url), arrays
 * join, booleans read yes/no, empty reads as an em dash. Depth is
 * capped so a future deeper payload degrades to JSON, never to
 * "[object Object]". */

export interface ResolvedRow {
  key: string;
  label: string;
  value: string;
  depth: number;
}

const MAX_DEPTH = 3;

export function formatResolvedValue(v: unknown): string {
  if (v === null || v === undefined || v === "") return "—";
  if (typeof v === "boolean") return v ? "yes" : "no";
  if (Array.isArray(v))
    return v.length ? v.map((x) => formatResolvedValue(x)).join(", ") : "—";
  if (typeof v === "object") {
    try {
      return JSON.stringify(v);
    } catch {
      return "—";
    }
  }
  return String(v);
}

function humanise(key: string): string {
  return key.replace(/_/g, " ");
}

export function flattenResolved(
  resolved: Record<string, unknown> | null | undefined,
  labels: Record<string, string> = {},
): ResolvedRow[] {
  const rows: ResolvedRow[] = [];
  const walk = (
    obj: Record<string, unknown>,
    prefix: string,
    labelPrefix: string,
    depth: number,
  ) => {
    for (const [k, v] of Object.entries(obj)) {
      const key = prefix ? `${prefix}.${k}` : k;
      const label =
        depth === 0 && labels[k]
          ? labels[k]
          : labelPrefix
            ? `${labelPrefix} · ${humanise(k)}`
            : humanise(k);
      if (
        v !== null &&
        typeof v === "object" &&
        !Array.isArray(v) &&
        depth < MAX_DEPTH &&
        Object.keys(v as Record<string, unknown>).length > 0
      ) {
        walk(v as Record<string, unknown>, key, label, depth + 1);
      } else {
        rows.push({ key, label, value: formatResolvedValue(v), depth });
      }
    }
  };
  if (resolved) walk(resolved, "", "", 0);
  return rows;
}
