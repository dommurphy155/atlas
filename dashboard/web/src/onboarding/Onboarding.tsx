/* Onboarding overlay shell — the POC's App.tsx glide stage, minus the
 * fake dashboard screen. Lazy-loaded from App.tsx so the logos/CSS only
 * ship when onboarding actually shows (first launch or Settings re-run).
 * Geist is already loaded by the dashboard's main.tsx. */
import { useEffect, useRef, useState } from "react";
import {
  OnboardingProvider,
  useOnboarding,
  type Screen,
} from "./state";
import {
  markLocalComplete,
  postComplete,
  postSelections,
  type OnboardingSelections,
} from "./api";
import { Stars } from "./components/ui";
import { Welcome, Agents, Provider, Finish } from "./pages/screens";
import { Docs } from "./pages/docs";
import "./styles/onboarding.css";

const VIEWS: Record<Screen, () => React.ReactNode> = {
  welcome: Welcome,
  agents: Agents,
  provider: Provider,
  finish: Finish,
  docs: Docs,
};

function Shell() {
  const { screen, direction } = useOnboarding();
  const [leaving, setLeaving] = useState<Screen | null>(null);
  const prev = useRef(screen);
  useEffect(() => {
    if (prev.current !== screen) {
      const old = prev.current;
      prev.current = screen;
      setLeaving(old);
      const t = setTimeout(() => setLeaving(null), 520);
      return () => clearTimeout(t);
    }
  }, [screen]);
  const View = VIEWS[screen];
  const Leaving = leaving ? VIEWS[leaving] : null;
  const dir = direction === 1 ? "fwd" : "back";
  return (
    <div className="ob-root" role="dialog" aria-modal="true" aria-label="Atlas onboarding">
      <div className="nebula n1" />
      <div className="nebula n2" />
      <Stars />
      <div className="planet" />
      <div className="stage">
        {Leaving && leaving !== screen && (
          <div className={`screen leaving ${dir}`} aria-hidden="true">
            <Leaving />
          </div>
        )}
        <div className={`screen entering ${dir}`} key={screen}>
          <View />
        </div>
      </div>
    </div>
  );
}

export default function Onboarding({
  initial,
  onDone,
}: {
  initial?: OnboardingSelections | null;
  /** Leave onboarding to a real dashboard page (overview/keypool/…). */
  onDone: (page: string) => void;
}) {
  return (
    <OnboardingProvider
      initial={initial}
      onSelections={postSelections}
      onComplete={(page, sel, skipped) => {
        // Local first, backend best-effort: never trap the user in the
        // overlay because an endpoint is missing or slow.
        markLocalComplete(sel);
        postComplete(sel, skipped);
        onDone(page);
      }}
    >
      <Shell />
    </OnboardingProvider>
  );
}
