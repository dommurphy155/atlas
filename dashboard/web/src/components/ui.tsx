import { ReactNode, useEffect, useId, useRef } from "react";

/* Shared primitives. Everything here is graphite + amber, hairline borders,
   tight radii. No gradients, no glow, no drop-shadow cards. */

export function PageHead({
  title,
  sub,
  actions,
}: {
  title: string;
  sub?: string;
  actions?: ReactNode;
}) {
  return (
    <div className="page-head">
      <div>
        <h1 className="page-title">{title}</h1>
        {sub && <div className="page-sub">{sub}</div>}
      </div>
      {actions && <div className="page-actions">{actions}</div>}
    </div>
  );
}

export function Card({
  title,
  sub,
  link,
  children,
  style,
}: {
  title?: string;
  sub?: string;
  link?: ReactNode;
  children: ReactNode;
  style?: React.CSSProperties;
}) {
  return (
    <div className="card" style={style}>
      {(title || sub) && (
        <div className="card-head">
          {title && <h2 className="card-title">{title}</h2>}
          {sub && <div className="card-sub">{sub}</div>}
          {link}
        </div>
      )}
      {children}
    </div>
  );
}

export function Strip({
  items,
}: {
  items: {
    label: string;
    value: ReactNode;
    unit?: string;
    foot?: string;
    icon?: ReactNode;
    tone?: "bad" | "warn" | "ok";
  }[];
}) {
  return (
    <div className="strip">
      {items.map((it) => (
        <div className="strip-item" key={it.label}>
          <div className="strip-label">
            {it.icon}
            {it.label}
          </div>
          <div
            className="strip-value"
            style={
              it.tone === "bad"
                ? { color: "var(--bad)" }
                : it.tone === "warn"
                  ? { color: "var(--warn)" }
                  : it.tone === "ok"
                    ? { color: "var(--ok)" }
                    : undefined
            }
          >
            {it.value}
            {it.unit && <span className="unit">{it.unit}</span>}
          </div>
          {it.foot && <div className="strip-foot">{it.foot}</div>}
        </div>
      ))}
    </div>
  );
}

export function StatusBar({
  ok,
  name,
  meta,
  right,
}: {
  ok: boolean | null;
  name: string;
  meta?: string;
  right?: ReactNode;
}) {
  const color = ok === null ? "var(--text-3)" : ok ? "var(--ok)" : "var(--bad)";
  return (
    <div className="statusbar">
      <span className="dot" style={{ background: color }} />
      <span className="status-name">{name}</span>
      {meta && <span className="status-meta">{meta}</span>}
      <span className="grow" />
      {right}
    </div>
  );
}

export function Badge({
  tone = "muted",
  children,
}: {
  tone?: "ok" | "warn" | "bad" | "info" | "muted";
  children: ReactNode;
}) {
  return <span className={`badge ${tone}`}>{children}</span>;
}

export function Empty({ icon, children }: { icon?: ReactNode; children: ReactNode }) {
  return (
    <div className="state">
      {icon}
      <div>{children}</div>
    </div>
  );
}

/** Full-page load failure shown ONLY when no data has ever loaded. Pages
 *  keep rendering their last good data through transient poll failures and
 *  surface those as a stale banner instead (see StaleBanner). */
export function LoadError({
  message,
  onRetry,
}: {
  message: string;
  onRetry: () => void;
}) {
  return (
    <Card>
      <Empty icon={null}>
        <div role="alert">
          <div>Could not load this page.</div>
          <div style={{ marginTop: 8 }}>{message}</div>
          <button type="button" className="btn" style={{ marginTop: 12 }} onClick={onRetry}>
            Retry
          </button>
        </div>
      </Empty>
    </Card>
  );
}

/** Non-blocking "showing last good data" strip for transient poll failures. */
export function StaleBanner({ message }: { message: string }) {
  return (
    <div className="stale-banner" role="status">
      Showing the last loaded data — the latest refresh failed ({message}).
    </div>
  );
}

export function KV({ rows }: { rows: [string, ReactNode][] }) {
  return (
    <dl className="kv">
      {rows.map(([k, v]) => (
        <div key={k} style={{ display: "contents" }}>
          <dt>{k}</dt>
          <dd>{v}</dd>
        </div>
      ))}
    </dl>
  );
}

export function Bar({
  segments,
}: {
  segments: { value: number; color: string; label: string }[];
}) {
  const total = segments.reduce((a, s) => a + s.value, 0) || 1;
  return (
    <>
      <div className="bar">
        {segments.map((s) => (
          <div
            className="bar-seg"
            key={s.label}
            style={{ width: `${(s.value / total) * 100}%`, background: s.color }}
          />
        ))}
      </div>
      <div className="legend">
        {segments.map((s) => (
          <span key={s.label}>
            <span className="kdot" style={{ background: s.color }} />
            {s.label} {s.value}
          </span>
        ))}
      </div>
    </>
  );
}

/** Minimal sparkline — real samples only, no chart library. */
export function Spark({
  data,
  color = "var(--accent)",
}: {
  data: number[];
  color?: string;
}) {
  if (!data.length) return <div className="spark" />;
  const w = 100;
  const h = 30;
  const max = Math.max(...data, 1);
  const min = Math.min(...data, 0);
  const span = max - min || 1;
  const pts = data
    .map((v, i) => {
      const x = (i / (data.length - 1 || 1)) * w;
      const y = h - ((v - min) / span) * h;
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(" ");
  const cur = data[data.length - 1];
  const label = `Trend: current ${cur}, peak ${max}, low ${min}`;
  return (
    <svg
      className="spark"
      viewBox={`0 0 ${w} ${h}`}
      preserveAspectRatio="none"
      role="img"
      aria-label={label}
    >
      <title>{label}</title>
      <polyline
        points={pts}
        fill="none"
        stroke={color}
        strokeWidth="1.25"
        vectorEffect="non-scaling-stroke"
      />
    </svg>
  );
}

export function Modal({
  title,
  onClose,
  children,
  actions,
}: {
  title: string;
  onClose: () => void;
  children: ReactNode;
  actions?: ReactNode;
}) {
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    // Move focus into the dialog on open; restore it on close. Without this
    // keyboard users Tab through the page behind the scrim.
    const prevFocus = document.activeElement as HTMLElement | null;
    const prevOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    const first = box.current?.querySelector<HTMLElement>(
      'button, input, select, textarea, [href], [tabindex]:not([tabindex="-1"])',
    );
    first?.focus();
    return () => {
      document.body.style.overflow = prevOverflow;
      prevFocus?.focus?.();
    };
  }, []);
  useEffect(() => {
    const h = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
      if (e.key !== "Tab") return;
      // Keep focus inside the dialog: a modal that lets Tab escape into the
      // page behind it is a keyboard trap in the wrong direction.
      const items = box.current?.querySelectorAll<HTMLElement>(
        'button, input, select, textarea, [href], [tabindex]:not([tabindex="-1"])',
      );
      if (!items || items.length === 0) return;
      const first = items[0];
      const last = items[items.length - 1];
      if (e.shiftKey && document.activeElement === first) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && document.activeElement === last) {
        e.preventDefault();
        first.focus();
      }
    };
    window.addEventListener("keydown", h);
    return () => window.removeEventListener("keydown", h);
  }, [onClose]);
  return (
    <div className="modal-scrim" onClick={onClose}>
      <div
        className="modal"
        role="dialog"
        aria-modal="true"
        aria-label={title}
        ref={box}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="modal-title">{title}</div>
        {children}
        {actions && <div className="modal-actions">{actions}</div>}
      </div>
    </div>
  );
}

/** Password re-auth field, used by every mutating action. */
export function PasswordField({
  value,
  onChange,
  label = "Confirm with your password",
}: {
  value: string;
  onChange: (v: string) => void;
  label?: string;
}) {
  const inputId = useId();
  return (
    <div className="field">
      <label htmlFor={inputId}>{label}</label>
      <input
        id={inputId}
        className="input"
        type="password"
        value={value}
        onChange={(e) => onChange(e.target.value)}
        autoComplete="current-password"
      />
    </div>
  );
}

export function fmt(n: number | null | undefined): string {
  if (n === null || n === undefined) return "—";
  return n.toLocaleString();
}

/** Milliseconds → seconds, always. 1234 → "1.2s", 340 → "0.3s". */
export function secs(ms: number | null | undefined): string {
  if (ms === null || ms === undefined) return "—";
  if (ms < 100) return `${(ms / 1000).toFixed(2)}s`;
  return `${(ms / 1000).toFixed(1)}s`;
}

/* Canonical date helpers live in lib/dates (one dialect product-wide);
   these re-exports keep existing page imports working. */
export { relTime as ago, clockTime as clock, absTime, isoTime } from "../lib/dates";
