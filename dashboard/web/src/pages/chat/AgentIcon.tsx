// Distinct visual identity per agent, drawn as inline SVG so it stays crisp and
// themable (no emoji, no external assets). Each has its own colour + glyph.
export default function AgentIcon({
  agent,
  size = 18,
}: {
  agent: string;
  size?: number;
}) {
  const a = (agent || "").toLowerCase();
  if (a === "claude") {
    // Anthropic-style starburst in warm orange.
    return (
      <svg width={size} height={size} viewBox="0 0 24 24" aria-hidden="true">
        <g stroke="#e8a33d" strokeWidth="2.4" strokeLinecap="round">
          <path d="M12 3v18M3 12h18M5.6 5.6l12.8 12.8M18.4 5.6L5.6 18.4" />
        </g>
      </svg>
    );
  }
  if (a === "codex") {
    // Cube outline in cool blue.
    return (
      <svg
        width={size}
        height={size}
        viewBox="0 0 24 24"
        fill="none"
        stroke="#6b8ba8"
        strokeWidth="1.8"
        strokeLinejoin="round"
        aria-hidden="true"
      >
        <path d="M12 2l9 5v10l-9 5-9-5V7z" />
        <path d="M12 7l4.5 2.5v5L12 17l-4.5-2.5v-5z" />
      </svg>
    );
  }
  if (a === "hermes") {
    // H monogram in green.
    return (
      <svg width={size} height={size} viewBox="0 0 24 24" aria-hidden="true">
        <rect
          x="2.5"
          y="2.5"
          width="19"
          height="19"
          rx="4"
          fill="none"
          stroke="#6cab80"
          strokeWidth="1.8"
        />
        <text
          x="12"
          y="16.5"
          textAnchor="middle"
          fontSize="11"
          fontWeight="700"
          fill="#6cab80"
          fontFamily="Inter, sans-serif"
        >
          H
        </text>
      </svg>
    );
  }
  // Generic tool icon for terminals / unknown.
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.8"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <rect x="3" y="4" width="18" height="16" rx="2" />
      <path d="M7 9l3 3-3 3M13 15h4" />
    </svg>
  );
}
