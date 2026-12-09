import { Message, ChatEvent } from "./types";

let tabSeq = 1;

export function nextTabSeq() {
  return tabSeq++;
}

export type Slot = {
  sid: string;
  messages: Message[];
  events: ChatEvent[];
  streaming: string;
  activity: string;
  busy: boolean;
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

export const emptySlot = (): Slot => ({
  sid: "",
  messages: [],
  events: [],
  streaming: "",
  activity: "",
  busy: false,
  after: 0,
  shown: PAGE,
});
