import { Message, ChatEvent, Session, PermissionMode } from "./types";

let tabSeq = 1;

export function nextTabSeq() {
  return tabSeq++;
}

/* Split panes: up to four sessions side by side (a = main/active tab,
   b/c/d = added panes). Every slot-keyed hook speaks PaneKey so frames,
   sends and loads route to whichever pane owns the session. */
export type PaneKey = "a" | "b" | "c" | "d";
export const PANE_KEYS: PaneKey[] = ["a", "b", "c", "d"];
export const MAX_PANES = 4;
/* Sensible visible maximum per screen: phones stack two, anything
   wider can grid up to four (2x2 on iPad, four across on wide). */
export function maxPanesForWidth(w: number): number {
  return w <= 700 ? 2 : MAX_PANES;
}

export type Slot = {
  sid: string;
  messages: Message[];
  events: ChatEvent[];
  streaming: string;
  thinking: string;
  activity: string;
  busy: boolean;
  queued: number; // follow-ups waiting behind the running turn
  after: number; // last seq applied, for reconnect
  shown: number; // how many trailing messages are rendered
};

// How many trailing messages to render before "Show more" is offered.
export const PAGE = 40;

// Last-loaded transcript per session id, so reopening or switching back is
// instant while the fresh copy loads behind it. Bounded: an unbounded
// module-global cache grew for the life of the page.
const CACHE_CAP = 24;
class BoundedCache extends Map<string, { messages: Message[]; events: ChatEvent[] }> {
  override set(
    key: string,
    value: { messages: Message[]; events: ChatEvent[] },
  ) {
    if (this.has(key)) this.delete(key);
    super.set(key, value);
    while (this.size > CACHE_CAP) {
      const oldest = this.keys().next().value;
      if (oldest === undefined) break;
      this.delete(oldest);
    }
    return this;
  }
}
export const transcriptCache = new BoundedCache();

// Ids with a load in flight, so hover-prefetch and click don't double-fetch.
export const loading = new Set<string>();

/* Unsent new chats ("drafts"). A fresh chat is NOT a session until its
   first message is sent: opening one (New Session, auto-open on entering
   Chat, harness switch) registers a draft here and opens a tab for it,
   but creates no backend row and no Sessions-list entry. Abandoning or
   closing the tab leaves nothing behind. useSend materialises the real
   session on first send and swaps the draft id for the real one.
   Drafts are deliberately not persisted (Chat filters them out of the
   saved workspace), so a reload starts from a fresh draft instead of
   resurrecting a phantom tab. */
let draftSeq = 0;
const drafts = new Map<string, Session>();

export function isDraftId(id: unknown): id is string {
  return typeof id === "string" && id.startsWith("draft-");
}

export function createDraft(agent: string, display: string, cwd = ""): Session {
  const now = Math.floor(Date.now() / 1000);
  const draft: Session = {
    id: `draft-${Date.now()}-${++draftSeq}`,
    agent,
    title: `New ${display || agent} session`,
    model: "",
    cwd,
    status: "idle",
    agent_ref: "",
    created_at: now,
    updated_at: now,
    display: display || agent,
    draft: true,
    permission_mode: "approve_for_me",
  };
  drafts.set(draft.id, draft);
  return draft;
}

export function getDraft(id: string): Session | null {
  return drafts.get(id) ?? null;
}

/* Put a draft back (first send failed after materialising: the pane
   reverts to the unsent draft so the user can simply retry). */
export function restoreDraft(draft: Session): void {
  drafts.set(draft.id, draft);
}

export function clearDraft(id: string): void {
  drafts.delete(id);
}

/* Mode picked on an unsent draft: stored on the draft itself so the
   first send materialises the session with it (useSend reads it). */
export function setDraftMode(id: string, mode: PermissionMode): void {
  const d = drafts.get(id);
  if (d) d.permission_mode = mode;
}

/* Folder picked on an unsent draft: rides the draft and materialises
   as the session cwd on first send (useSend reads it). */
export function setDraftCwd(id: string, cwd: string): void {
  const d = drafts.get(id);
  if (d) d.cwd = cwd;
}

/* Native model lane picked on an unsent draft ("" = Atlas routing):
   rides the draft and materialises as the session model on send. */
export function setDraftModel(id: string, model: string): void {
  const d = drafts.get(id);
  if (d) d.model = model;
}

export const emptySlot = (): Slot => ({
  sid: "",
  messages: [],
  events: [],
  streaming: "",
  thinking: "",
  activity: "",
  busy: false,
  queued: 0,
  after: 0,
  shown: PAGE,
});
