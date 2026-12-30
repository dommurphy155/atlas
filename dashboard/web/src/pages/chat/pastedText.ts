/* Large pasted text behaves like an attachment: it sits as a chip above
   the composer instead of filling the textarea, so Dominic can keep
   typing his own instruction. The full text is still sent verbatim. */

export type PastedBlock = { id: string; text: string };

export const PASTE_MIN_LINES = 8;
export const PASTE_MIN_CHARS = 800;
export const LONG_MESSAGE_LINES = 12;
export const LONG_MESSAGE_CHARS = 1500;

export function normaliseLineEndings(text: string): string {
  return text.replace(/\r\n?/g, "\n");
}

export function lineCount(text: string): number {
  const t = normaliseLineEndings(text);
  if (!t) return 0;
  const lines = t.split("\n");
  // A trailing newline terminates the last line; it is not an extra line.
  return t.endsWith("\n") ? lines.length - 1 : lines.length;
}

export function isLargePaste(text: string): boolean {
  const t = normaliseLineEndings(text);
  return lineCount(t) >= PASTE_MIN_LINES || t.length >= PASTE_MIN_CHARS;
}

export function makePastedBlock(text: string): PastedBlock {
  const id =
    typeof crypto !== "undefined" && "randomUUID" in crypto
      ? crypto.randomUUID()
      : `paste-${Date.now()}-${Math.random().toString(36).slice(2, 9)}`;
  return { id, text: normaliseLineEndings(text) };
}

export function pastedPreview(text: string): string {
  const first =
    normaliseLineEndings(text)
      .split("\n")
      .map((l) => l.trim())
      .find(Boolean) || "Pasted text";
  return first.length > 72 ? `${first.slice(0, 71)}…` : first;
}

/** Typed instruction first, then each pasted block clearly delimited.
    Pasted content itself is preserved character-for-character (line
    endings normalised only). */
export function composeWithPasted(
  typed: string,
  blocks: PastedBlock[],
): string {
  const parts: string[] = [];
  const instruction = typed.trim();
  if (instruction) parts.push(instruction);
  blocks.forEach((block, i) => {
    const label =
      blocks.length > 1
        ? `Pasted text ${i + 1} of ${blocks.length} (${lineCount(block.text)} lines)`
        : `Pasted text (${lineCount(block.text)} lines)`;
    parts.push(`--- ${label} ---\n${block.text}\n--- End pasted text ---`);
  });
  return parts.join("\n\n");
}

export function isLongMessage(text: string): boolean {
  return (
    lineCount(text) > LONG_MESSAGE_LINES || text.length > LONG_MESSAGE_CHARS
  );
}

/** First portion of a long user message for the collapsed bubble. */
export function collapsedPreview(text: string): string {
  const lines = normaliseLineEndings(text).split("\n");
  let preview = lines.slice(0, 10).join("\n");
  if (preview.length > 1200) preview = `${preview.slice(0, 1200).trimEnd()}…`;
  // Do not leave an unclosed code fence swallowing the Show more button.
  const fences = preview.split("\n").filter((l) => /^\s*```/.test(l)).length;
  if (fences % 2 === 1) preview += "\n```";
  return preview;
}

export function parsePastedBlocks(raw: string | null): PastedBlock[] {
  if (!raw) return [];
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.filter(
      (b): b is PastedBlock =>
        !!b &&
        typeof b === "object" &&
        typeof (b as PastedBlock).id === "string" &&
        typeof (b as PastedBlock).text === "string" &&
        (b as PastedBlock).text.length > 0,
    );
  } catch {
    return [];
  }
}

export function loadPastedBlocks(key: string): PastedBlock[] {
  try {
    return parsePastedBlocks(localStorage.getItem(key));
  } catch {
    return [];
  }
}

export function savePastedBlocks(key: string, blocks: PastedBlock[]): void {
  try {
    if (blocks.length) localStorage.setItem(key, JSON.stringify(blocks));
    else localStorage.removeItem(key);
  } catch {
    /* storage full/unavailable: blocks still live in component state */
  }
}
