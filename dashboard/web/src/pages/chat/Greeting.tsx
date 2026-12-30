import { useState } from "react";
import { Clock } from "lucide-react";
import AgentIcon, { AGENT_BRAND } from "./AgentIcon";

/* Empty-chat greeting: matte harness mark over a book-serif headline
   (Newsreader — closest free match to the Tiempos-style reference),
   a time-aware punchline, and a clock pill. No emoji, ever.
   Punchlines: large per-harness pools x time bands, funny mixed with
   straight. {local_time} renders the actual local time (e.g. 1:30am).
   Dedupe: recently-shown lines are persisted per harness in
   localStorage (no repeat until that harness+band pool is exhausted)
   and lines shown this sitting (sessionStorage, any harness) are
   excluded, so Claude and Codex never say the same thing back to back.
   The pick is crypto-random on every fresh open/new chat and held in
   state for that greeting's lifetime, so re-renders never flicker.
   The username takes the harness colour: Claude clay orange, Codex
   warm off-white, Hermes matte gold sampled from the caduceus art. */

type Bucket = "night" | "morning" | "afternoon" | "evening";

function bucket(h: number): Bucket {
  if (h < 5) return "night";
  if (h < 12) return "morning";
  if (h < 18) return "afternoon";
  if (h < 23) return "evening";
  return "night";
}

const LINES: Record<string, Record<Bucket, string[]>> = {
  "atlas": {
    "night": ["Night shift. Who needs delegating at {local_time}?", "All agents accounted for. What's the move?", "Quiet machine, loud ideas. Talk to me.", "Let's get it handled."],
    "morning": ["Morning. What are we getting done?", "Agents ready. Give me the brief.", "Let's get it handled.", "What's first — delegate, check, or fix?"],
    "afternoon": ["Back in. What's blocked?", "Tell me the outcome, I'll assign the work.", "Let's get it handled.", "Who's doing what, and what next?"],
    "evening": ["Evening. Wrap-up or one more push?", "Let's get it handled before bed.", "What's still running tonight?", "Delegate it and go relax."]
  },
  "claude": {
    "night": [
      "What we breaking at {local_time} now?",
      "Another refactor at {local_time}? Bold.",
      "The codebase fears you. Rightly.",
      "Sleep is a dependency we can defer.",
      "It's {local_time}. The bugs are awake too.",
      "One small fix, he said, at {local_time}.",
      "Night shift. No witnesses.",
      "The plan was sleep. Plans change.",
      "Quiet hours, loud ideas.",
      "Let's make {local_time} worth it."
    ],
    "morning": [
      "Let's get to it.",
      "Coffee first, then we ship.",
      "Fresh eyes, same codebase.",
      "What are we building today?",
      "Morning. The bugs slept too, unfortunately.",
      "First problem of the day, please.",
      "Clean slate, dirty repo.",
      "What does today need?",
      "Start small, finish properly.",
      "Ready when you are."
    ],
    "afternoon": [
      "Let's get to it.",
      "Back to the scene of the bug.",
      "One clean change at a time.",
      "What needs doing?",
      "Afternoon already. Right, focus.",
      "The second half is where it ships.",
      "Pick a problem, any problem.",
      "Steady hands, small diffs.",
      "What are we untangling?",
      "Back in. Where were we?"
    ],
    "evening": [
      "What we breaking tonight?",
      "Let's get to it.",
      "Golden hour, merge conflicts.",
      "One more push before dinner?",
      "Evening shift, best shift.",
      "It's {local_time} and we're just warming up.",
      "What does tonight get fixed?",
      "Low light, high standards.",
      "One good change before bed.",
      "The day's last good idea goes here."
    ]
  },
  "codex": {
    "night": [
      "Patching in the dark at {local_time}?",
      "Tests pass at night. Allegedly.",
      "Another diff at {local_time}. Sure.",
      "The repo doesn't sleep, apparently.",
      "{local_time} and the CI is still judging us.",
      "Small patch, no witnesses.",
      "Night builds hit different.",
      "Who needs sleep when there's a failing test?",
      "Let's land it before sunrise.",
      "The diff writes itself at this hour."
    ],
    "morning": [
      "Green builds and clean diffs.",
      "What are we shipping today?",
      "First commit of the day awaits.",
      "Let's get to it.",
      "Morning. Show me the failing test.",
      "Fresh branch, fresh start.",
      "What does the repo need?",
      "Coffee in, code out.",
      "Start with the smallest true thing.",
      "Ready to review, ready to build."
    ],
    "afternoon": [
      "Back into the repo we go.",
      "Small diff, big energy.",
      "What needs fixing?",
      "Let's get to it.",
      "Afternoon deploys. Calculated risk.",
      "One more green checkmark.",
      "Pick a file, start there.",
      "The backlog isn't getting shorter itself.",
      "What are we merging today?",
      "Steady. Ship it in pieces."
    ],
    "evening": [
      "One more diff before bed?",
      "Evening deploys. Living dangerously.",
      "What we breaking tonight?",
      "Let's get to it.",
      "{local_time} \u2014 still time for one clean patch.",
      "Last review of the day.",
      "Ship it, then sleep on it.",
      "The branch can wait. Or not.",
      "What does tonight's commit say?",
      "Quiet repo, loud ideas."
    ]
  },
  "hermes": {
    "night": [
      "The messenger never sleeps.",
      "Night delivery at {local_time}. On it.",
      "Wings on, let's fly.",
      "Night shift at Olympus.",
      "{local_time} and still carrying messages.",
      "The road is empty. Perfect.",
      "Swift and silent tonight.",
      "What needs carrying at this hour?",
      "No rest for the winged.",
      "Let's run it before dawn."
    ],
    "morning": [
      "Messages to carry, worlds to cross.",
      "What are we running today?",
      "Swift as ever. Where to?",
      "Let's get to it.",
      "Morning rounds, first delivery.",
      "Wings stretched. Give me a task.",
      "The day's first errand awaits.",
      "Fast start, clean finish.",
      "Where are we headed?",
      "Ready. Point me at it."
    ],
    "afternoon": [
      "Between worlds, as always.",
      "What needs carrying?",
      "Fast feet, faster tools.",
      "Let's get to it.",
      "Afternoon routes are open.",
      "One more run before dusk.",
      "The caduceus is warmed up.",
      "Name the destination.",
      "Still swift. Still here.",
      "What are we moving today?"
    ],
    "evening": [
      "Last delivery of the day?",
      "Dusk patrol. What we breaking?",
      "Let's get to it.",
      "Evening run at {local_time}.",
      "Wings down soon. One more first.",
      "The long road home can wait.",
      "What does tonight need carried?",
      "Golden light, fast feet.",
      "One final errand, then rest.",
      "Still flying. Where to?"
    ]
  },
  "pi": {
    "night": ["Small harness, big hours. {local_time} already?", "Four tools and no sleep.", "Let's get to it."],
    "morning": ["Minimal prompt, maximal morning.", "What are we building today?", "Let's get to it."],
    "afternoon": ["Four tools. Pick a problem.", "What needs doing?", "Small and sharp. Go."],
    "evening": ["One more diff before bed?", "Evening run, light footprint.", "Let's get to it."]
  }
};

const FALLBACK: Record<Bucket, string[]> = {
  "night": [
    "What we breaking at {local_time} now?",
    "Let's get to it.",
    "Night shift. What needs doing?"
  ],
  "morning": [
    "Let's get to it.",
    "What are we building today?",
    "Morning. Where do we start?"
  ],
  "afternoon": [
    "Let's get to it.",
    "What needs doing?",
    "Back to it. Pick a problem."
  ],
  "evening": [
    "Let's get to it.",
    "What we breaking tonight?",
    "One good change before bed."
  ]
};

const LS_KEY = "atlas.greeting.shown.v2";
const SS_KEY = "atlas.greeting.sitting.v2";

function readJson(store: Storage, key: string): Record<string, string[]> {
  try {
    const raw = store.getItem(key);
    const parsed = raw ? JSON.parse(raw) : {};
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch {
    return {};
  }
}

function writeJson(store: Storage, key: string, value: unknown) {
  try {
    store.setItem(key, JSON.stringify(value));
  } catch {
    /* storage unavailable — dedupe degrades to per-session cache only */
  }
}

function formatLocalTime(now: Date): string {
  const h24 = now.getHours();
  const suffix = h24 < 12 ? "am" : "pm";
  const h = h24 % 12 === 0 ? 12 : h24 % 12;
  const m = String(now.getMinutes()).padStart(2, "0");
  return `${h}:${m}${suffix}`;
}

function randomIndex(n: number): number {
  // Crypto-grade randomness so the pick is genuinely random per open,
  // never a seeded/fixed rotation.
  const buf = new Uint32Array(1);
  crypto.getRandomValues(buf);
  return buf[0] % n;
}

function pickLine(agent: string, band: Bucket, now: Date): string {
  const pool = (LINES[agent] || FALLBACK)[band];
  const historyKey = `${agent}|${band}`;
  const history = readJson(localStorage, LS_KEY);
  const sitting = readJson(sessionStorage, SS_KEY);
  const shownBefore = new Set(history[historyKey] || []);
  const shownSitting = new Set(sitting.lines || []);

  let candidates = pool.filter((l) => !shownBefore.has(l) && !shownSitting.has(l));
  if (candidates.length === 0) {
    // Pool exhausted for this harness+band: reset its history, but still
    // avoid anything already said this sitting if at all possible.
    history[historyKey] = [];
    candidates = pool.filter((l) => !shownSitting.has(l));
    if (candidates.length === 0) candidates = [...pool];
  }
  const line = candidates[randomIndex(candidates.length)];

  history[historyKey] = [...(history[historyKey] || []), line];
  writeJson(localStorage, LS_KEY, history);
  sitting.lines = [...(sitting.lines || []), line];
  writeJson(sessionStorage, SS_KEY, sitting);

  return line.split("{local_time}").join(formatLocalTime(now));
}

const STARTERS = [
  "Fix a bug: ",
  "Review my current changes",
  "Explain how this codebase is put together",
  "Write a test for ",
];
const ATLAS_STARTERS = [
  "What are my agents doing, and is anything blocked?",
  "Delegate a task: ",
  "Remember: ",
  "Switch the brain to the best free model",
];

export default function Greeting({
  agent,
  display,
  user,
  onPick,
}: {
  agent: string;
  display?: string;
  user?: string;
  sessionId: string;
  /** Starter actions fill the composer (never auto-send). */
  onPick?: (text: string) => void;
}) {
  const [now] = useState(() => new Date());
  const b = bucket(now.getHours());
  const a = (agent || "").toLowerCase();
  // Picked once per mount: every fresh open/new chat rolls a new random
  // line (dedupe history stops repeats), and useState keeps it stable
  // for the life of this greeting so re-renders never flicker.
  const [punchline] = useState(() => pickLine(a, b, now));
  const name =
    user && user.toLowerCase() !== "admin"
      ? user.charAt(0).toUpperCase() + user.slice(1)
      : "";
  const time = now.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false });
  const date = now.toLocaleDateString([], { weekday: "short", day: "numeric", month: "short" });
  const brand = AGENT_BRAND[a];

  return (
    <div className="chat-greeting" data-agent={a}>
      <div
        className="chat-greeting-mark"
        style={brand ? { color: brand.color } : undefined}
        aria-hidden="true"
      >
        <AgentIcon agent={agent} size={a === "atlas" ? 56 : a === "hermes" ? 44 : 30} />
      </div>
      <h2 className="chat-greeting-head">
        Good {b}
        {name ? (
          <>
            {" "}
            <span
              className="chat-greeting-name"
              style={brand ? { color: brand.nameColor } : undefined}
            >
              {name}
            </span>
          </>
        ) : null}
      </h2>
      <p className="chat-greeting-line">{punchline}</p>
      <div className="chat-greeting-pill">
        <Clock size={13} strokeWidth={1.75} aria-hidden="true" />
        <span>
          {time} · {date}
          {display ? ` · ${display}` : ""}
        </span>
      </div>
      {onPick && (
        <div className="chat-greeting-actions">
          {(a === "atlas" ? ATLAS_STARTERS : STARTERS).map((t) => (
            <button
              key={t}
              type="button"
              className="chat-greeting-action"
              onClick={() => onPick(t)}
            >
              {t.trim()}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}
