import { createContext, useContext, useState, ReactNode } from "react";
import { CheckCircle2, AlertTriangle, XCircle } from "lucide-react";

type Kind = "ok" | "warn" | "bad";
type Toast = { id: number; key: string; msg: string; kind: Kind };
type Push = (msg: string, kind?: Kind, key?: string) => void;

const Ctx = createContext<Push>(() => {});
export function useToast() {
  return useContext(Ctx);
}

/* Three on screen, no more. A toast with a `key` stands for one thing — a
   repeated failure replaces its own line instead of stacking a second copy, so
   an outage says one thing once rather than the same thing twenty times.
   Identical unkeyed toasts dedupe the same way (same message + kind). */
const MAX = 3;
let seq = 0;

export function ToastProvider({ children }: { children: ReactNode }) {
  const [items, setItems] = useState<Toast[]>([]);

  const push: Push = (msg, kind = "ok", key = "") => {
    const id = ++seq;
    setItems((x) => {
      const kept = x.filter(
        (t) => !(key ? t.key === key : t.msg === msg && t.kind === kind),
      );
      return [...kept, { id, key, msg, kind }].slice(-MAX);
    });
    setTimeout(() => setItems((x) => x.filter((t) => t.id !== id)), 3600);
  };

  return (
    <Ctx.Provider value={push}>
      {children}
      <div className="toast-wrap" role="status" aria-live="polite">
        {items.map((t) => (
          <div className={`toast ${t.kind}`} key={t.id}>
            {t.kind === "ok" && <CheckCircle2 size={15} strokeWidth={1.75} />}
            {t.kind === "warn" && <AlertTriangle size={15} strokeWidth={1.75} />}
            {t.kind === "bad" && <XCircle size={15} strokeWidth={1.75} />}
            <span>{t.msg}</span>
          </div>
        ))}
      </div>
    </Ctx.Provider>
  );
}
