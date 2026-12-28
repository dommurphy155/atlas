/* Onboarding state — ported from the POC's state/onboarding.tsx.
 * Differences: no fake "dashboard" screen (Launch goes to the real
 * Overview), no ?screen= deep-link / persisted screen (always starts at
 * Welcome, including Settings re-runs), and Skip/Finish/Continue report
 * selections to the host instead of only mutating local state. Draft
 * selections persist locally so a refresh mid-flow keeps them. */
import {
  createContext,
  useContext,
  useEffect,
  useState,
  type ReactNode,
} from "react";
import {
  localSelections,
  saveLocalSelections,
  type OnboardingSelections,
} from "./api";

export type Screen = "welcome" | "agents" | "provider" | "finish" | "docs";

export const ORDER: Screen[] = ["welcome", "agents", "provider", "finish", "docs"];

type State = {
  screen: Screen;
  returnScreen: Screen;
  direction: 1 | -1;
  agents: string[];
  providers: string[];
  setScreen: (s: Screen) => void;
  toggle: (k: "agents" | "providers", id: string) => void;
  selectAll: (k: "agents" | "providers", ids: string[]) => void;
  /** POST current selections to the backend (best-effort). */
  saveSelections: () => void;
  /** Complete onboarding (POST + localStorage) and leave to a real page. */
  finish: (page?: string) => void;
  /** Skip: complete as skipped and leave to Overview. */
  skip: () => void;
};

const Ctx = createContext<State>(null!);

const DEFAULTS: OnboardingSelections = {
  agents: ["claude", "codex", "hermes"],
  providers: ["openrouter"],
};

export function OnboardingProvider({
  children,
  initial,
  onSelections,
  onComplete,
}: {
  children: ReactNode;
  /** Selections from the backend, when it has any. */
  initial?: OnboardingSelections | null;
  onSelections: (sel: OnboardingSelections) => void;
  onComplete: (page: string, sel: OnboardingSelections, skipped: boolean) => void;
}) {
  const [s, setS] = useState(() => {
    const draft = localSelections();
    return {
      screen: "welcome" as Screen,
      returnScreen: "welcome" as Screen,
      direction: 1 as 1 | -1,
      agents: initial?.agents.length
        ? initial.agents
        : draft.agents.length
          ? draft.agents
          : DEFAULTS.agents,
      providers: initial?.providers.length
        ? initial.providers
        : draft.providers.length
          ? draft.providers
          : DEFAULTS.providers,
    };
  });

  useEffect(() => {
    saveLocalSelections({ agents: s.agents, providers: s.providers });
  }, [s.agents, s.providers]);

  const selections = (): OnboardingSelections => ({
    agents: s.agents,
    providers: s.providers,
  });

  const value: State = {
    ...s,
    setScreen: (screen) =>
      setS((p) => ({
        ...p,
        screen,
        returnScreen:
          screen === "docs" && p.screen !== "docs" ? p.screen : p.returnScreen,
        direction:
          screen === "docs"
            ? 1
            : p.screen === "docs"
              ? -1
              : ORDER.indexOf(screen) >= ORDER.indexOf(p.screen)
                ? 1
                : -1,
      })),
    toggle: (k, id) =>
      setS((p) => ({
        ...p,
        [k]: p[k].includes(id) ? p[k].filter((x) => x !== id) : [...p[k], id],
      })),
    selectAll: (k, ids) => setS((p) => ({ ...p, [k]: ids })),
    saveSelections: () => onSelections(selections()),
    finish: (page = "overview") => onComplete(page, selections(), false),
    skip: () => onComplete("overview", selections(), true),
  };
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}

export const useOnboarding = () => useContext(Ctx);
