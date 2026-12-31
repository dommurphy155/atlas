import AgentIcon from "../AgentIcon";
import type { StatusCard as StatusCardData } from "./operator";

/* Operator status card from a tool_result meta {card:{title,rows}}.
   Rows read as label/value with an optional status pill; an agent
   name in the label gets its real logo (never recoloured). */
const AGENT_WORDS: Record<string, string> = {
  atlas: "atlas",
  claude: "claude",
  codex: "codex",
  hermes: "hermes",
  opencode: "opencode",
  pi: "pi",
};

function agentFor(label: string): string {
  const first = label.toLowerCase().split(/[\s·:-]+/)[0];
  return AGENT_WORDS[first] || "";
}

function statusTone(status: string): string {
  const s = status.toLowerCase();
  if (/work|run|active|review/.test(s)) return "info";
  if (/done|ok|complete|verified|idle|ready/.test(s)) return "ok";
  if (/need|block|wait|approval|pause/.test(s)) return "warn";
  if (/fail|error|disconnect/.test(s)) return "bad";
  return "muted";
}

export default function StatusCard({ card }: { card: StatusCardData }) {
  return (
    <section className="atlas-card" aria-label={card.title}>
      <header className="atlas-card-head">
        {card.agent && <AgentIcon agent={card.agent} size={16} />}
        <h3>{card.title}</h3>
      </header>
      <dl className="atlas-card-rows">
        {card.rows.map((row, i) => {
          const agent = agentFor(row.label);
          return (
            <div className="atlas-card-row" key={`${row.label}-${i}`}>
              <dt>
                {agent && <AgentIcon agent={agent} size={14} />}
                <span>{row.label}</span>
              </dt>
              <dd>
                {row.value && <span>{row.value}</span>}
                {row.status && (
                  <span className={`atlas-status-pill ${statusTone(row.status)}`}>
                    {row.status}
                  </span>
                )}
              </dd>
            </div>
          );
        })}
      </dl>
    </section>
  );
}
