import { useCallback, useEffect, useRef, useState } from "react";
import { BrainCircuit } from "lucide-react";
import { api, isUnavailable } from "../../../lib/api";
import { brainLabel, brainTitle, parseBrain, type BrainInfo } from "./operator";

/* The brain pill: always-visible provider/model/cost for Atlas.
   GET /api/chat/atlas/brain?lane=voice. A 404/501 (backend lane not
   landed) reads honestly as "Brain · not wired yet", never a fake
   model name. Polls slowly; a switch mid-turn shows up within 30s,
   and status events in the transcript announce it immediately. */
export function useBrain(lane: "voice" | "planner" = "voice") {
  const [brain, setBrain] = useState<BrainInfo | null>(null);
  const [unavailable, setUnavailable] = useState(false);
  const live = useRef(true);

  const refresh = useCallback(async () => {
    try {
      const r = await api.atlasBrain(lane);
      if (!live.current) return;
      setBrain(parseBrain(r));
      setUnavailable(false);
    } catch (e) {
      if (!live.current) return;
      if (isUnavailable(e)) {
        setUnavailable(true);
        setBrain(null);
      }
      // Transient errors keep the last-known brain.
    }
  }, [lane]);

  useEffect(() => {
    live.current = true;
    void refresh();
    const t = window.setInterval(() => void refresh(), 30_000);
    return () => {
      live.current = false;
      window.clearInterval(t);
    };
  }, [refresh]);

  return { brain, unavailable, refresh };
}

export default function BrainPill({
  lane = "voice",
  onClick,
  brain: brainProp,
  unavailable: unavailableProp,
}: {
  lane?: "voice" | "planner";
  onClick?: () => void;
  brain?: BrainInfo | null;
  unavailable?: boolean;
}) {
  const own = useBrain(lane);
  const brain = brainProp !== undefined ? brainProp : own.brain;
  const unavailable =
    unavailableProp !== undefined ? unavailableProp : own.unavailable;
  const label = unavailable ? "Brain · not wired yet" : brainLabel(brain);
  const title = unavailable
    ? "The operator brain endpoint isn't available yet (404/501). Atlas chat and voice fall back gracefully; nothing is spent."
    : brainTitle(brain);
  const paid = brain?.tier === "paid";
  const inner = (
    <>
      <BrainCircuit size={13} strokeWidth={1.75} aria-hidden="true" />
      <span className="atlas-brain-label">{label}</span>
      {brain?.available && (
        <span
          className={`atlas-brain-dot ${paid ? "paid" : "free"}`}
          aria-hidden="true"
        />
      )}
    </>
  );
  if (!onClick)
    return (
      <span className="atlas-brain-pill" title={title} role="status">
        {inner}
      </span>
    );
  return (
    <button
      type="button"
      className="atlas-brain-pill"
      title={title}
      aria-label={`${label}. Operator brain settings`}
      onClick={onClick}
    >
      {inner}
    </button>
  );
}
