import { useCallback, type Dispatch, type SetStateAction } from "react";
import { api, errorMessage } from "../../lib/api";
import { Session, Tab } from "./types";
import { markerFor, type Attachment } from "./attachments";
import {
  PaneKey, Slot, nextTabSeq, getDraft, clearDraft, restoreDraft,
} from "./slotState";

/* Title helper: first prompt becomes the session name (single-spaced,
   capped) so the sidebar reads like a conversation list. */
export function titleFromPrompt(prompt: string): string {
  return prompt.replace(/\s+/g, " ").trim().slice(0, 48) || "New session";
}

type SendDeps = {
  slotRef: { current: Record<PaneKey, Slot> };
  setSlot: (key: PaneKey) => (f: (prev: Slot) => Slot) => void;
  sessions: Session[];
  setSessions: (f: (prev: Session[]) => Session[]) => void;
  setTabs: (f: (prev: Tab[]) => Tab[]) => void;
  setActiveTab: Dispatch<SetStateAction<string>>;
  /* Pane id list follows draft-materialise / history-adopt id swaps. */
  onIdSwap?: (oldId: string, newId: string) => void;
  displayOf: (agent: string) => string;
  subscribe: (sid: string, after?: number) => void;
  unsubscribe: (sid: string) => void;
  loadInto: (s: Session, slot: PaneKey) => Promise<void>;
  loadSessions: (agent: string) => Promise<void>;
  activeAgent: string;
  lastMutationAt: { current: number };
  toast: (msg: string, kind?: "bad" | "ok") => void;
};

let localSeq = 0;
/* Unique optimistic-message id: Date.now() alone collided for two sends
   in the same millisecond, so a failed send removed both bubbles. */
export function nextLocalId(): string {
  return `u-${Date.now()}-${++localSeq}`;
}

/* sendInto: optimistic bubble -> (draft? materialise the real session)
   -> API send -> title adoption / history-row adoption follow-up.
   A draft (unsent new chat) has no backend row until this first send:
   create it titled from the prompt, swap tab/slot/list ids in place so
   the conversation continues seamlessly, then send. If anything fails
   the pane reverts to the unsent draft — no empty session is left in
   the list (the backend also filters message-less rows out of it). */
export function useSend(deps: SendDeps) {
  const {
    slotRef, setSlot, sessions, setSessions, setTabs,
    setActiveTab, onIdSwap, displayOf, subscribe, unsubscribe, loadInto, loadSessions,
    activeAgent, lastMutationAt, toast,
  } = deps;

  const sendInto = useCallback(async (text: string, slot: PaneKey,
                                      attachments: Attachment[] = [],
                                      lane: "" | "voice" | "planner" = "") => {
      const cur = slotRef.current[slot];
      const sid = cur.sid;
      if (!sid) return;
      const set = setSlot(slot);
      // The optimistic bubble carries its own id so a failed send can remove
      // exactly this message from exactly this slot, even if the user switched
      // panes while the request was in flight.
      const localId = nextLocalId();
      // Guard on sid: the pane may have switched conversations between
      // reading slotRef and this updater running — never paint this
      // bubble (or busy state) into the wrong conversation.
      const wasBusy = cur.busy;
      set((prev) =>
        prev.sid === sid
          ? {
              ...prev,
              // Send-while-busy: bubble queues behind the running
              // turn; never wipe its streaming/thinking/activity.
              queued: prev.busy ? prev.queued + 1 : prev.queued,
              messages: [
                ...prev.messages,
                {
                  id: localId,
                  session_id: sid,
                  role: "user",
                  // Same marker lines the backend persists, so the
                  // optimistic bubble shows previews immediately.
                  content: attachments.length
                    ? `${text}${text ? "\n\n" : ""}${attachments.map(markerFor).join("\n")}`
                    : text,
                  ts: Date.now() / 1000,
                },
              ],
              streaming: prev.busy ? prev.streaming : "",
              activity: prev.busy ? prev.activity : "Thinking…",
              busy: true,
            }
          : prev,
      );
      const draft = getDraft(sid);
      // Id the message is actually sent to: the draft's real session
      // once materialised, otherwise the session already open.
      let targetSid = sid;
      let materialised: Session | null = null;

      try {
        if (draft) {
          const title = titleFromPrompt(text || attachments[0]?.name || "");
          const created = await api.chatNewSession(
            draft.agent, draft.model || "", draft.cwd || "", title, draft.permission_mode || "",
            localStorage.getItem(`atlas-effort-${sid}`) || "");
          materialised = {
            ...created.session,
            title,
            display: displayOf(draft.agent),
            permission_mode:
              created.session.permission_mode || draft.permission_mode,
          };
          targetSid = materialised.id;
          lastMutationAt.current = Date.now();
          clearDraft(sid);
          // The session becomes real exactly now: it enters the list
          // (titled from the prompt), and tab + slot swap ids in place
          // keeping the optimistic bubble, so the greeting is already
          // gone and the turn streams into the same pane.
          setSessions((prev) => [
            materialised as Session,
            ...prev.filter((x) => x.id !== targetSid),
          ]);
          setTabs((prev) =>
            prev.map((t) =>
              t.id === sid
                ? { kind: "agent", id: targetSid, agent: draft.agent, label: title, status: "active" }
                : t,
            ),
          );
          // Follow the swap only if this draft is still the active tab;
          // never steal focus back from a tab opened meanwhile.
          setActiveTab((prev) => (prev === sid ? targetSid : prev));
          onIdSwap?.(sid, targetSid);
          set((prev) =>
            prev.sid === sid
              ? {
                  ...prev,
                  sid: targetSid,
                  messages: prev.messages.map((m) => ({
                    ...m,
                    session_id: targetSid,
                  })),
                }
              : prev,
          );
          subscribe(targetSid, 0);
        }
        // Carry the locally chosen mode on every send: for a
        // discovered-history row this is what lands it on the adopted
        // row; for owned rows it matches the PATCHed value.
        const localMode =
          draft?.permission_mode ||
          sessions.find((x) => x.id === sid)?.permission_mode ||
          "";
        // History row with a picked folder: it lands on the adopted
        // row via this send. Owned rows already PATCHed it.
        const localCwd =
          sessions.find((x) => x.id === sid)?.cwd_picked
            ? sessions.find((x) => x.id === sid)?.cwd || ""
            : "";
        const r = await api.chatSend(
          targetSid, text, localMode, localCwd,
          attachments.map((a) => a.id),
          localStorage.getItem(`atlas-effort-${sid}`) || sessions.find((x) => x.id === sid)?.effort || "",
          sessions.find((x) => x.id === sid)?.model || "", lane);

        // First successful send unlocks the PWA install offer (it used
        // to ambush people on login / over the composer).
        try {
          if (!localStorage.getItem("atlas-first-chat-sent")) {
            localStorage.setItem("atlas-first-chat-sent", "1");
            window.dispatchEvent(new Event("atlas-first-chat-sent"));
          }
        } catch {
          /* private mode: no install offer, no harm */
        }

        // A session created from the default title should adopt its first
        // prompt as a name, so the sidebar reads like a conversation list
        // instead of "claude session" repeated twenty times. Discovered rows
        // are not ours to rename, so only owned sessions get this treatment.
        const owned = sessions.find((x) => x.id === sid);
        if (owned && owned.source !== "history") {
          const isDefault =
            !owned.title || owned.title === `${owned.agent} session`;
          if (isDefault) {
            const title = titleFromPrompt(text || attachments[0]?.name || "");
            setSessions((prev) =>
              prev.map((x) => (x.id === sid ? { ...x, title } : x)),
            );
            setTabs((prev) =>
              prev.map((x) => (x.id === sid ? { ...x, label: title } : x)),
            );
            api.chatRename(sid, title).catch(() => {});
          }
        }

        if (r?.adopted && r.session_id && r.session_id !== sid) {
          // The backend adopted this history row; follow it to the owned id so
          // live status frames land on a session the UI is actually showing.
          const detail = await api.chatSession(r.session_id).catch(() => null);
          const adopted = detail?.session;
          if (adopted) {
            const title = titleFromPrompt(text || attachments[0]?.name || "");
            const isDefault =
              !adopted.title || adopted.title === `${adopted.agent} session`;
            if (isDefault) api.chatRename(adopted.id, title).catch(() => {});
            const s: Session = {
              ...adopted,
              title: isDefault ? title : adopted.title,
              display: displayOf(adopted.agent),
            };
            // The discovered row and its tab are the same conversation: replace
            // them with the owned row instead of leaving both in the list.
            lastMutationAt.current = Date.now();
            unsubscribe(sid);
            setSessions((prev) => [
              s,
              ...prev.filter((x) => x.id !== s.id && x.id !== sid),
            ]);
            setTabs((prev) => [
              ...prev.filter((t) => t.id !== sid && t.id !== s.id),
              {
                kind: "agent",
                id: s.id,
                agent: s.agent,
                label: s.title || `${s.agent}-${nextTabSeq()}`,
                status: s.status,
              },
            ]);
            if (slot === "a") setActiveTab(s.id);
            onIdSwap?.(sid, s.id);
            await loadInto(s, slot);
          } else {
            await loadSessions(activeAgent);
          }
        }
      } catch (e: unknown) {
        if (draft && materialised) {
          // Created but the send failed: revert to the unsent draft so
          // no empty session lingers in the list and the user can retry
          // from exactly where they were. The backend row stays
          // message-less, so the list filter hides it and the empty-row
          // prune eventually removes it.
          restoreDraft(draft);
          unsubscribe(targetSid);
          setSessions((prev) => prev.filter((x) => x.id !== targetSid));
          setTabs((prev) =>
            prev.map((t) =>
              t.id === targetSid
                ? { kind: "agent", id: sid, agent: draft.agent, label: draft.title, status: "idle" }
                : t,
            ),
          );
          setActiveTab((prev) => (prev === targetSid ? sid : prev));
          onIdSwap?.(targetSid, sid);
          set((prev) =>
            prev.sid === targetSid
              ? {
                  ...prev,
                  sid,
                  messages: prev.messages.filter((m) => m.id !== localId),
                  busy: false,
                  activity: "",
                  streaming: "",
                }
              : prev,
          );
        } else {
          // Draft create failed (pane is still the draft) or a real
          // session send failed: drop the optimistic bubble either way.
          set((prev) =>
            prev.sid === sid
              ? {
                  ...prev,
                  messages: prev.messages.filter((m) => m.id !== localId),
                  queued: wasBusy ? Math.max(0, prev.queued - 1) : prev.queued,
                  busy: wasBusy ? prev.busy : false,
                  activity: wasBusy ? prev.activity : "",
                  streaming: wasBusy ? prev.streaming : "",
                }
              : prev,
          );
          if (!draft && !wasBusy) {
            setSessions((prev) =>
              prev.map((s) => (s.id === sid ? { ...s, status: "failed" } : s)),
            );
          }
        }
        toast(`Send failed: ${errorMessage(e)}`, "bad");
      }
  }, [slotRef, setSlot, sessions, setSessions, setTabs, setActiveTab, onIdSwap, displayOf, subscribe, unsubscribe, loadInto, loadSessions, activeAgent, onIdSwap, lastMutationAt, toast]);

  return { sendInto };
}
