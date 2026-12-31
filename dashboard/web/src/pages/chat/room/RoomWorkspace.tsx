import {
  useCallback, useEffect, useMemo, useRef, useState, type ReactNode,
} from "react";
import {
  Archive, ArrowRight, Check, ChevronDown, CircleStop, GitCompareArrows,
  History, LayoutDashboard, ListChecks, PanelRight, Plus, Reply,
  RotateCcw, Search, Send, ShieldAlert, Square, X,
} from "lucide-react";
import { api, BASE, errorMessage } from "../../../lib/api";
import { useToast } from "../../../components/Toast";
import AgentIcon, { AGENT_BRAND } from "../AgentIcon";
import FolderPicker from "../FolderPicker";
import Markdown from "../Markdown";
import AmbientThinking from "../AmbientThinking";
import { meaningfulThinking } from "../busyStatus";
import PastedTextChips, { LongUserMessage } from "../PastedTextChips";
import { useAutosizeTextarea } from "../autosize";
import {
  composeWithPasted, isLargePaste, loadPastedBlocks, makePastedBlock,
  savePastedBlocks, type PastedBlock,
} from "../pastedText";
import PermissionsButton from "../permissions";
import { ApprovalDetail } from "../ApprovalCard";
import { humanToolLabel, redactIds } from "../toolLabels";
import type { PermissionMode } from "../types";
import { absTime, relTime } from "../../../lib/dates";
import {
  humaniseDiffStats, humaniseDigest, humaniseResultJson,
  staleLabel, stateWords,
} from "../../../lib/humanise";
import {
  BOARD_COLUMNS, BoardColumnId, IDENTITIES, Room, RoomAgent, RoomApproval,
  dedupeRoomApprovals,
  RoomCheckpoint, RoomDetail, RoomMember, RoomTask, TimelineItem,
  basename, fmtElapsed, fmtTokens, identityOf, isActiveStatus,
  isAttentionStatus, parseMentionsClient, statusLabel,
} from "./roomTypes";

/* Multi-Chat room as a group chat: one shared thread (Hermes
   orchestrates, Claude is the sole writer, Codex reviews read-only),
   participants strip with stacked logos + role labels, typing/working
   indicators from live member status, @mention directing, one shared
   composer. Roster rail keeps per-agent controls; inspector keeps
   board / changes / approvals / digest. Presentation only — every
   state hook, API call and the room websocket below is unchanged, and
   nothing renders agent activity the backend did not report. */

const PUNCHLINES = [
  "Three harnesses walk into a repo.",
  "Hermes plans. Claude writes. Codex judges.",
  "One group chat. One writer, one reviewer.",
  "Say the goal. Watch the team argue productively.",
  "Delegation, but make it observable.",
  "The floor is sequential. The standards are not.",
];

type InspectorTab = "board" | "changes" | "approvals" | "digest";

/* Live member fields from room/live.py: thinking tail, text tail,
   current tool. These were populated by the backend but never read
   by the UI, so Multi-Chat showed generic typing only. */
function memberActivity(member: RoomMember): { label: string; ambient: string } {
  const verb = (member.verb || member.current_verb || member.activity || "").trim();
  if ((member.status || "").toLowerCase() === "awaiting_approval")
    return { label: "Waiting for approval…", ambient: "" };
  if (member.tool)
    return { label: humanToolLabel(member.tool, member.tool_detail) + "…", ambient: "" };
  if ((member.text || "").trim()) return { label: "Replying…", ambient: "" };
  if (meaningfulThinking(member.thinking || ""))
    return { label: "Thinking…", ambient: member.thinking || "" };
  if (verb && !/^(thinking|working|active)…?$/i.test(verb))
    return { label: verb.endsWith("…") ? verb : verb + "…", ambient: meaningfulThinking(verb) ? verb : "" };
  if ((member.status || "").toLowerCase() === "thinking")
    return { label: "Thinking…", ambient: "" };
  return { label: "Working…", ambient: "" };
}

function Mark({ agent, size = 18 }: { agent: string; size?: number }) {
  if (agent === "dominic") {
    return (
      <span className="room-avatar" style={{ width: size, height: size }}
        aria-hidden="true">D</span>
    );
  }
  if (agent === "system") {
    return (
      <span className="room-avatar system" style={{ width: size, height: size }}
        aria-hidden="true">A</span>
    );
  }
  return <AgentIcon agent={agent} size={size} />;
}

function StatusPill({ status }: { status?: string }) {
  const s = (status || "idle").toLowerCase();
  const cls = isAttentionStatus(s) ? "attention"
    : isActiveStatus(s) ? "active"
    : s === "failed" ? "failed"
    : s === "done" ? "done" : "idle";
  return <span className={`room-pill ${cls}`}>{statusLabel(s)}</span>;
}

function parseBodyJson(body: string): Record<string, unknown> | null {
  const t = (body || "").trim();
  if (!t.startsWith("{")) return null;
  try {
    const v = JSON.parse(t) as unknown;
    return v && typeof v === "object" ? (v as Record<string, unknown>) : null;
  } catch {
    return null;
  }
}

const str = (v: unknown): string => (typeof v === "string" ? v : "");

export default function RoomWorkspace({ user, proxyDown = false }: { user?: string; proxyDown?: boolean }) {
  const toast = useToast();
  const [rooms, setRooms] = useState<Room[]>([]);
  const [archivedRooms, setArchivedRooms] = useState<Room[]>([]);
  const [showArchived, setShowArchived] = useState(false);
  const [query, setQuery] = useState("");
  const [searchResults, setSearchResults] = useState<Room[] | null>(null);
  const [loading, setLoading] = useState(true);
  const [backendError, setBackendError] = useState("");
  const [activeId, setActiveId] = useState<string>("");
  // Draft room: no list entry (and no backend row) until first message.
  const [draft, setDraft] = useState<{ cwd: string } | null>({ cwd: "" });
  const [detail, setDetail] = useState<RoomDetail | null>(null);
  const [timeline, setTimeline] = useState<TimelineItem[]>([]);
  const [tasks, setTasks] = useState<RoomTask[]>([]);
  const [board, setBoard] = useState<Record<string, RoomTask[]>>({});
  const [approvals, setApprovals] = useState<RoomApproval[]>([]);
  // Decided cards vanish on the tap, before the reload lands.
  const [resolvedApprovalIds, setResolvedApprovalIds] =
    useState<ReadonlySet<string>>(() => new Set());
  const [approvalsAvailable, setApprovalsAvailable] = useState(true);
  const [checkpoints, setCheckpoints] = useState<RoomCheckpoint[]>([]);
  const [digest, setDigest] = useState<{ content: string; version?: number } | null>(null);
  const [changes, setChanges] = useState<{
    files: { path: string; additions?: number; deletions?: number }[];
    available?: boolean;
  } | null>(null);
  const [inspectorOpen, setInspectorOpen] = useState(
    () => typeof window !== "undefined" && window.innerWidth > 1500,
  );
  const [inspectorTab, setInspectorTab] = useState<InspectorTab>("board");
  const [composer, setComposerState] = useState(() => {
    try { return localStorage.getItem("atlas.room.draft.draft") || ""; } catch { return ""; }
  });
  const draftsRef = useRef<Record<string, string>>({});
  const [pastedBlocks, setPastedBlocksState] = useState<PastedBlock[]>(
    () => loadPastedBlocks("atlas.room.pasted.draft"));
  const pastedRef = useRef<Record<string, PastedBlock[]>>({});
  const setPastedBlocks = (blocks: PastedBlock[]) => {
    setPastedBlocksState(blocks);
    const key = activeIdRef.current || "draft";
    pastedRef.current[key] = blocks;
    savePastedBlocks(`atlas.room.pasted.${key}`, blocks);
  };
  const setComposer = (v: string) => {
    setComposerState(v);
    const key = activeIdRef.current || "draft";
    draftsRef.current[key] = v;
    try {
      if (v) localStorage.setItem(`atlas.room.draft.${key}`, v);
      else localStorage.removeItem(`atlas.room.draft.${key}`);
    } catch { /* best-effort */ }
  };
  const restoreDraft = (key: string) => {
    let v = draftsRef.current[key];
    if (v === undefined) {
      try { v = localStorage.getItem(`atlas.room.draft.${key}`) || ""; } catch { v = ""; }
    }
    setComposerState(v);
    let blocks = pastedRef.current[key];
    if (blocks === undefined)
      blocks = loadPastedBlocks(`atlas.room.pasted.${key}`);
    setPastedBlocksState(blocks);
  };
  const [sending, setSending] = useState(false);
  const [reply, setReply] = useState<{ id: string; agent: string } | null>(null);
  const [mentionOpen, setMentionOpen] = useState(false);
  const [mentionSel, setMentionSel] = useState(0);
  const [expandedTasks, setExpandedTasks] = useState<Set<string>>(new Set());
  const [handover, setHandover] = useState<Record<string, unknown>>({});
  const [compareSel, setCompareSel] = useState<string[]>([]);
  const [compareResult, setCompareResult] = useState<string>("");
  const [nowTick, setNowTick] = useState(() => Date.now());
  const composerRef = useRef<HTMLTextAreaElement | null>(null);
  useAutosizeTextarea(composerRef, composer, [pastedBlocks.length]);
  // Escape closes the inspector/board sheet at every width (swarm4:
  // sheet covered composer+Send and ignored Escape on iPad).
  useEffect(() => {
    if (!inspectorOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !mentionOpen) {
        e.preventDefault();
        setInspectorOpen(false);
        composerRef.current?.focus();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [inspectorOpen, mentionOpen]);
  const timelineRef = useRef<HTMLDivElement | null>(null);
  const activeIdRef = useRef("");
  useEffect(() => { activeIdRef.current = activeId; }, [activeId]);

  const room = detail?.room ?? null;
  const members = useMemo(() => {
    const byAgent = new Map((detail?.members ?? []).map((m) => [m.agent, m]));
    return IDENTITIES.map((id) => ({
      identity: id,
      member: (byAgent.get(id.agent) ?? { agent: id.agent }) as RoomMember,
    }));
  }, [detail]);
  const memberOf = useCallback(
    (agent: string) => members.find((m) => m.identity.agent === agent)?.member,
    [members],
  );
  const modeOf = useCallback((agent: string): PermissionMode => {
    const fromRoom = room?.permission_modes?.[agent as RoomAgent];
    return fromRoom ?? memberOf(agent)?.permission_mode
      ?? identityOf(agent).defaultMode;
  }, [room, memberOf]);

  // Live presence for the group thread: agents the backend currently
  // reports as thinking/working/queued/delegated get a typing row.
  const activeAgents = members.filter(({ identity, member }) =>
    identity.agent !== "dominic" && isActiveStatus(member.status));
  const typingKey = activeAgents
    .map(({ identity, member }) => `${identity.agent}:${member.status}`)
    .join(",");

  const loadRooms = useCallback(async () => {
    try {
      const [active, archived] = await Promise.all([
        api.roomList("", false), api.roomList("", true),
      ]);
      setRooms(active.rooms || []);
      setArchivedRooms(archived.rooms || []);
      setBackendError("");
    } catch (e) {
      setBackendError(errorMessage(e));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { void loadRooms(); }, [loadRooms]);

  useEffect(() => {
    const q = query.trim();
    if (q.length < 2) { setSearchResults(null); return; }
    const t = setTimeout(() => {
      api.roomSearch(q)
        .then((r) => setSearchResults(r.rooms || []))
        .catch(() => setSearchResults([]));
    }, 250);
    return () => clearTimeout(t);
  }, [query]);

  const loadRoom = useCallback(async (roomId: string) => {
    const [d, tl, tk, ap, cp] = await Promise.allSettled([
      api.roomGet(roomId),
      api.roomTimeline(roomId, 0, 300),
      api.roomTasks(roomId),
      api.roomApprovals(roomId),
      api.roomCheckpoints(roomId),
    ]);
    if (activeIdRef.current !== roomId) return;
    if (d.status === "fulfilled") setDetail(d.value);
    if (tl.status === "fulfilled") setTimeline(tl.value.items || []);
    if (tk.status === "fulfilled") {
      setTasks(tk.value.tasks || []);
      setBoard(tk.value.board || {});
    }
    if (ap.status === "fulfilled") {
      setApprovals(ap.value.approvals || []);
      setApprovalsAvailable(ap.value.available !== false);
    }
    if (cp.status === "fulfilled") setCheckpoints(cp.value.checkpoints || []);
  }, []);

  const clearInspector = useCallback(() => {
    setTasks([]);
    setBoard({});
    setApprovals([]);
    setApprovalsAvailable(true);
    setCheckpoints([]);
    setDigest(null);
    setChanges(null);
    setHandover({});
    setCompareSel([]);
    setCompareResult("");
    setExpandedTasks(new Set());
  }, []);

  const openRoom = useCallback((roomId: string) => {
    restoreDraft(roomId);
    setDraft(null);
    setActiveId(roomId);
    activeIdRef.current = roomId;
    setDetail(null);
    setTimeline([]);
    setReply(null);
    clearInspector();
    void loadRoom(roomId);
  }, [loadRoom, clearInspector]);

  const newDraft = useCallback(() => {
    restoreDraft("draft");
    setActiveId("");
    activeIdRef.current = "";
    setDetail(null);
    setTimeline([]);
    clearInspector();
    setReply(null);
    setDraft({ cwd: room?.cwd || "" });
    requestAnimationFrame(() => composerRef.current?.focus());
    // room?.cwd is a convenience default only.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Live updates: room WS push (snapshot + timeline) with a slow poll as
  // the safety net, same posture as the chat workspace.
  useEffect(() => {
    if (!activeId) return;
    const poll = setInterval(() => { if (!document.hidden) void loadRoom(activeId); }, 30000);
    let ws: WebSocket | null = null;
    let closed = false;
    let retry: ReturnType<typeof setTimeout> | null = null;
    const connect = () => {
      if (closed) return;
      const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
      ws = new WebSocket(
        `${proto}//${window.location.host}${BASE}/api/room/rooms/${activeId}/ws`);
      ws.onopen = () => ws?.send(JSON.stringify({ t: "subscribe", after_seq: 0 }));
      ws.onmessage = (ev) => {
        try {
          const frame = JSON.parse(String(ev.data)) as Record<string, unknown>;
          if (frame.t === "ping") ws?.send(JSON.stringify({ t: "pong" }));
          if (frame.t === "snapshot" && frame.room) {
            setDetail((prev) => ({
              room: frame.room as Room,
              members: (frame.members as RoomMember[]) ?? prev?.members,
              budget: (frame.budget as RoomDetail["budget"]) ?? prev?.budget,
              counts: (frame.counts as Record<string, number>) ?? prev?.counts,
            }));
          }
          if (frame.t === "timeline" && Array.isArray(frame.items)) {
            setTimeline((prev) => {
              const seen = new Set(prev.map((i) => i.id));
              const fresh = (frame.items as TimelineItem[])
                .filter((i) => !seen.has(i.id));
              return fresh.length
                ? [...prev, ...fresh].sort((a, b) => a.seq - b.seq) : prev;
            });
          }
          if (frame.t === "event") void loadRoom(activeId);
        } catch { /* malformed frame: poll remains authority */ }
      };
      ws.onclose = () => { if (!closed) retry = setTimeout(connect, 4000); };
    };
    connect();
    return () => {
      closed = true;
      clearInterval(poll);
      if (retry) clearTimeout(retry);
      ws?.close();
    };
  }, [activeId, loadRoom]);

  useEffect(() => {
    const el = timelineRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [timeline.length, activeId, typingKey]);

  useEffect(() => {
    const t = setInterval(() => setNowTick(Date.now()), 1000);
    return () => clearInterval(t);
  }, []);

  useEffect(() => {
    if (!activeId || !inspectorOpen) return;
    let live = true;
    if (inspectorTab === "digest") {
      api.roomDigest(activeId)
        .then((r) => { if (live && activeIdRef.current === activeId) setDigest(r.digest); })
        .catch(() => { if (live) setDigest(null); });
    }
    if (inspectorTab === "changes") {
      api.roomChanges(activeId)
        .then((c) => { if (live && activeIdRef.current === activeId) setChanges(c); })
        .catch(() => { if (live) setChanges(null); });
    }
    return () => { live = false; };
  }, [activeId, inspectorOpen, inspectorTab, timeline.length]);

  const send = async () => {
    const content = composeWithPasted(composer, pastedBlocks);
    if (!content || sending) return;
    setSending(true);
    try {
      let roomId = activeId;
      if (!roomId) {
        // Draft materialises on first message — title from the message.
        const title = content.replace(/@\w+\s*/g, "").slice(0, 80) || "New room";
        const created = await api.roomCreate(title, draft?.cwd || "");
        roomId = created.room.id;
        setDraft(null);
        setActiveId(roomId);
        activeIdRef.current = roomId;
        setDetail(created);
      }
      const result = await api.roomPostMessage(
        roomId, content, reply?.id || "", reply?.agent || "");
      setComposer("");
      setPastedBlocks([]);
      // First send materialises a draft room under a new id; clear the
      // draft-key copy too so sent blocks cannot resurrect in a new room.
      pastedRef.current.draft = [];
      savePastedBlocks("atlas.room.pasted.draft", []);
      setReply(null);
      if (result.unknown_mentions?.length) {
        toast(`Unknown @${result.unknown_mentions.join(", @")} — sent to ${
          result.routed_to.map((a) => identityOf(a).name).join(", ")}`);
      }
      if (result.dispatch === "unavailable") {
        toast("Message saved. Dispatcher is not live yet, so no agent was woken.");
      }
      await loadRoom(roomId);
      await loadRooms();
    } catch (e) {
      toast(`Could not send: ${errorMessage(e)}`, "bad");
    } finally {
      setSending(false);
    }
  };

  const act = async (fn: () => Promise<unknown>, okMsg?: string) => {
    try {
      await fn();
      if (okMsg) toast(okMsg);
      if (activeId) await loadRoom(activeId);
      await loadRooms();
    } catch (e) {
      toast(errorMessage(e), "bad");
    }
  };

  const resolveApproval = (approval: RoomApproval,
                           decision: "allow_once" | "always" | "deny") => {
    if (!activeId) return;
    const roomId = activeId;
    const ids = approval.ids?.length ? approval.ids : [approval.id];
    // Vanish immediately (pinned, inspector, timeline, counts);
    // restored only if delivery fails outright.
    setResolvedApprovalIds((prev) => new Set([...prev, ...ids]));
    void (async () => {
      const results = await Promise.allSettled(ids.map(
        (id) => api.roomResolveApproval(roomId, id, decision)));
      if (results.every((r) => r.status === "rejected")) {
        setResolvedApprovalIds((prev) => {
          const next = new Set(prev);
          ids.forEach((id) => next.delete(id));
          return next;
        });
        toast(errorMessage(
          (results[0] as PromiseRejectedResult).reason), "bad");
      } else {
        toast(decision === "deny" ? "Denied"
          : decision === "always" ? "Approved — remembered" : "Approved");
      }
      await loadRoom(roomId);
      await loadRooms();
    })();
  };

  const toggleHandover = async (task: RoomTask) => {
    const next = new Set(expandedTasks);
    if (next.has(task.id)) next.delete(task.id);
    else {
      next.add(task.id);
      if (activeId && !handover[task.id]) {
        try {
          const r = await api.roomTask(activeId, task.id);
          setHandover((prev) => ({ ...prev, [task.id]: r.handover ?? r.task }));
        } catch { /* envelope on the card still shows */ }
      }
    }
    setExpandedTasks(next);
  };

  const mentionState = parseMentionsClient(composer);
  const mentionQuery = useMemo(() => {
    const m = composer.match(/(?:^|\s)@([A-Za-z]*)$/);
    return m ? m[1].toLowerCase() : null;
  }, [composer]);
  const mentionOptions = useMemo(() => {
    if (mentionQuery === null) return [];
    const opts = IDENTITIES.filter((i) => i.agent !== "dominic")
      .map((i) => ({ agent: i.agent, identity: i }));
    opts.push({
      agent: "all",
      identity: {
        agent: "all", name: "@all", shortRole: "Everyone",
        role: "Everyone — 3 activations",
        personality: "Hermes, Claude and Codex each get this message.",
        defaultMode: "ask" as PermissionMode,
      },
    });
    return opts.filter((o) => o.agent.startsWith(mentionQuery));
  }, [mentionQuery]);

  const insertMention = (agent: string) => {
    setComposer(composer.replace(/(?:^|\s)@[A-Za-z]*$/,
      (m: string) => `${m.startsWith(" ") || m.startsWith("\n") ? m[0] : ""}@${agent} `));
    setMentionOpen(false);
    requestAnimationFrame(() => composerRef.current?.focus());
  };

  // Participants strip directing: tap a participant to @mention them in
  // the shared composer (same server mention grammar as typing it).
  const mentionAgent = (agent: string) => {
    if (!new RegExp(`(^|\\s)@${agent}\\b`).test(composer)) {
      setComposer(`@${agent} ${composer}`.trimEnd() + (composer ? "" : " "));
    }
    requestAnimationFrame(() => composerRef.current?.focus());
  };

  const budget = detail?.budget;
  const steps = budget?.steps ?? 0;
  const soft = budget?.soft_steps ?? room?.budgets?.coordination_soft ?? 12;
  const hard = budget?.hard_steps ?? room?.budgets?.coordination_hard ?? 20;
  const punchline = PUNCHLINES[
    Math.abs([...(room?.id || "draft")].reduce((a, c) => a + c.charCodeAt(0), 0))
    % PUNCHLINES.length
  ];
  const listedRooms = searchResults ?? rooms;
  const pendingApprovals = dedupeRoomApprovals(approvals).filter(
    (a) => !(a.ids || [a.id]).some((id) => resolvedApprovalIds.has(id)));
  const anyActive = activeAgents.length > 0;
  // Latest message per author carries that agent's live status pill;
  // older messages keep just their time (status is now, not then).
  const lastByAuthor = new Map<string, string>();
  for (const item of timeline) lastByAuthor.set(item.author, item.id);

  const renderRosterCard = (
    identity: (typeof IDENTITIES)[number], member: RoomMember,
  ) => {
    const isHuman = identity.agent === "dominic";
    const status = isHuman
      ? (pendingApprovals.length ? "needs_you" : "idle")
      : (member.status || "idle");
    const verb = memberActivity(member).label;
    const elapsed = member.elapsed_s
      ?? (member.started_at && isActiveStatus(status)
        ? Math.floor(nowTick / 1000) - member.started_at : undefined);
    const tokens = member.tokens
      ?? ((member.tokens_in || 0) + (member.tokens_out || 0) || undefined)
      ?? budget?.by_agent?.[identity.agent]?.tokens_total;
    return (
      <div key={identity.agent}
        className={`room-roster-card ${isAttentionStatus(status) ? "attention" : ""}`}>
        <div className="room-roster-head">
          <Mark agent={identity.agent} size={22} />
          <div className="room-roster-id">
            <span className="room-roster-name"
              style={{ color: AGENT_BRAND[identity.agent]?.nameColor }}>
              {isHuman ? (user ? user[0].toUpperCase() + user.slice(1) : identity.name) : identity.name}
              {identity.shortRole && identity.agent !== "dominic" && (
                <span className="room-lead">{identity.shortRole}</span>
              )}
            </span>
            <span className="room-roster-role">{identity.role}</span>
          </div>
          <StatusPill status={status} />
        </div>
        <p className="room-roster-personality">{identity.personality}</p>
        {!isHuman && (
          <div className="room-roster-meta">
            <span title="Actual routed model">
              {member.model || "model not routed yet"}
            </span>
            {(elapsed !== undefined || tokens) && (
              <span>{[fmtElapsed(elapsed), fmtTokens(tokens)]
                .filter(Boolean).join(" · ")}</span>
            )}
          </div>
        )}
        {verb && isActiveStatus(status) && (
          <div className="room-roster-verb">{verb}</div>
        )}
        {!isHuman && !isActiveStatus(status) && (() => {
          const stuck = tasks.find((t) => t.to_agent === identity.agent
            && ["in_progress", "accepted", "verifying"].includes(t.state));
          const stale = stuck
            ? staleLabel(stuck.updated_at ?? stuck.state_changed_at ?? stuck.created_at, nowTick)
            : "";
          return stuck ? (
            <div className="room-roster-verb stale">
              Board says {stateWords(stuck.state)} but {identity.name} is{" "}
              {stateWords(status)}{stale ? ` · ${stale}` : ""}
            </div>
          ) : null;
        })()}
        {!isHuman && (
          <div className="room-roster-actions">
            <PermissionsButton
              agent={identity.agent}
              mode={modeOf(identity.agent)}
              disabled={!activeId}
              modes={identity.agent === "codex"
                ? ["ask", "approve_for_me"] : undefined}
              onChange={(mode) => {
                if (!activeId) return;
                void act(
                  () => api.roomSetMemberPermission(activeId, identity.agent, mode),
                  `${identity.name}: ${mode === "full" ? "Full access" : mode}`,
                );
              }}
            />
            <button type="button" className="room-icon-btn"
              disabled={!activeId || !isActiveStatus(status)}
              title={`Stop ${identity.name}`}
              aria-label={`Stop ${identity.name}`}
              onClick={() => activeId && void act(
                () => api.roomStop(activeId, identity.agent),
                `Stopping ${identity.name}`)}>
              <Square size={13} strokeWidth={2} />
            </button>
          </div>
        )}
        {identity.agent === "codex" && (
          <div className="room-roster-note">Read-only snapshot. Writes are blocked, not just discouraged.</div>
        )}
      </div>
    );
  };

  const renderRoomRow = (r: Room) => (
    <button key={r.id} type="button"
      className={`room-list-row ${r.id === activeId ? "on" : ""}`}
      onClick={() => openRoom(r.id)}>
      <span className="room-list-main">
        <span className="room-list-title">{r.title || "Untitled room"}</span>
        <span className="room-list-meta">
          {basename(r.cwd) || "no folder"}
          {r.updated_at ? ` · ${relTime(r.updated_at)}` : ""}
          {r.status === "paused" ? " · paused" : ""}
          {r.status !== "archived" && staleLabel(r.updated_at, nowTick, 24 * 3600 * 1000)
            ? " · stale" : ""}
        </span>
        {r.snippet && <span className="room-list-snippet">{r.snippet}</span>}
      </span>
      {r.status === "archived" && (
        <span className="room-pill idle">Archived</span>
      )}
    </button>
  );

  const approvalCard = (a: RoomApproval, compact = false) => (
    <div key={a.id} className={`room-approval ${compact ? "compact" : ""}`} role="group" aria-live="assertive" aria-atomic="true" data-approval-pending="true" tabIndex={-1} aria-label={`Approval requested from ${a.agent ? identityOf(a.agent).name : "agent"}. Press Tab to reach Allow once or Deny.`}>
      <div className="room-approval-head">
        <ShieldAlert size={16} strokeWidth={1.75} />
        <strong>Needs you</strong>
        {a.agent && <><Mark agent={a.agent} size={16} />
          <span>{identityOf(a.agent).name}</span></>}
        {a.risk && <span className="room-pill attention">{a.risk}</span>}
      </div>
      <ApprovalDetail
        detail={redactIds(a.action || a.command || a.detail || a.kind || "Approval requested")}
      />
      {(a.scope || a.why) && (
        <div className="room-approval-meta">
          {a.scope && <span>Scope: {a.scope}</span>}
          {a.why && <span>{a.why}</span>}
        </div>
      )}
      <div className="room-approval-actions">
        <button type="button" className="room-btn primary"
          onClick={() => resolveApproval(a, "allow_once")}>Allow once</button>
        <button type="button" className="room-btn"
          title="Remembered for this agent + tool + command pattern + folder, this room session only"
          onClick={() => resolveApproval(a, "always")}>Don&apos;t ask again</button>
        <button type="button" className="room-btn danger"
          onClick={() => resolveApproval(a, "deny")}>Deny</button>
      </div>
      {!compact && (
        <div className="room-approval-note">
          “Don’t ask again” binds to agent + tool + command pattern + folder
          for this room session (max 24h). Hard-deny rules and Stop All
          always outrank it.
        </div>
      )}
    </div>
  );

  const taskOf = (item: TimelineItem) =>
    tasks.find((t) => t.id === item.task_id);

  const handoverBlock = (task: RoomTask) => {
    const env = (task.envelope ?? {}) as Record<string, unknown>;
    const extra = handover[task.id] as
      { events?: unknown[]; messages?: unknown[] } | undefined;
    const rows: [string, string][] = [
      ["Assigned", `${identityOf(task.from_agent || str(env.from) || "hermes").name} → ${identityOf(task.to_agent || str(env.to)).name}`],
      ["Type", task.type || str(env.type)],
      ["Intent", task.intent || str(env.intent)],
      ["Objective", task.objective || str(env.objective)],
      ["Scope", Array.isArray(env.scope_files) ? env.scope_files.join(", ") : ""],
      ["Forbidden", Array.isArray(env.forbidden_paths) ? env.forbidden_paths.join(", ") : ""],
      ["Acceptance", Array.isArray(env.acceptance_criteria)
        ? env.acceptance_criteria.join(" · ") : ""],
      ["Context provided", Array.isArray(env.context_refs)
        ? env.context_refs.join(", ") : ""],
      ["Output format", str(env.output_format)],
      ["Budget", env.budget && typeof env.budget === "object"
        ? Object.entries(env.budget as Record<string, unknown>)
            .map(([k, v]) => `${k.replace(/_/g, " ")}: ${String(v)}`).join(" · ")
        : ""],
      ["State", `${stateWords(task.state)} · cycle ${task.cycle ?? 0}`],
    ].filter(([, v]) => v) as [string, string][];
    return (
      <div className="room-handover">
        {rows.map(([k, v]) => (
          <div key={k} className="room-handover-row">
            <span>{k}</span><span>{v}</span>
          </div>
        ))}
        <details>
          <summary>Full envelope, verbatim</summary>
          <pre>{JSON.stringify(env, null, 2)}</pre>
        </details>
        {extra?.events && extra.events.length > 0 && (
          <details>
            <summary>Lifecycle ({extra.events.length})</summary>
            <pre>{JSON.stringify(extra.events, null, 2)}</pre>
          </details>
        )}
      </div>
    );
  };

  const boardCard = (task: RoomTask) => {
    const blocker = task.blocker ?? {};
    const reason = str(blocker.reason) || str(blocker.needs);
    const expanded = expandedTasks.has(task.id);
    return (
      <div key={task.id} className={`room-board-card ${task.muted ? "muted" : ""}`}>
        <div className="room-board-card-head">
          <Mark agent={task.to_agent || "hermes"} size={16} />
          <strong>{task.intent || task.objective || task.type || "Task"}</strong>
        </div>
        <div className="room-board-card-meta">
          {identityOf(task.from_agent || "hermes").name}
          {" → "}{identityOf(task.to_agent || "").name}
          {` · ${stateWords(task.state)}`}
          {(task.cycle ?? 0) > 0 && ` · cycle ${task.cycle}`}
          {task.elapsed_s !== undefined && ` · ${fmtElapsed(task.elapsed_s)}`}
          {fmtTokens((task.tokens_in || 0) + (task.tokens_out || 0))
            && ` · ${fmtTokens((task.tokens_in || 0) + (task.tokens_out || 0))}`}
          {task.checkpoint_ref && ` · checkpoint ${task.checkpoint_ref.slice(0, 8)}`}
        </div>
        {reason && <div className="room-board-card-blocker">{reason}</div>}
        {["in_progress", "accepted", "verifying", "assigned", "proposed"].includes(task.state)
          && staleLabel(task.updated_at ?? task.state_changed_at ?? task.created_at, nowTick) && (
          <div className="room-stale-flag">
            {staleLabel(task.updated_at ?? task.state_changed_at ?? task.created_at, nowTick)}
            {" "}— check the timeline or Stop All, then re-delegate.
          </div>
        )}
        <button type="button" className="room-link"
          aria-expanded={expanded} onClick={() => void toggleHandover(task)}>
          Handover record <ChevronDown size={12} />
        </button>
        {expanded && handoverBlock(task)}
      </div>
    );
  };

  const timelineCard = (
    item: TimelineItem,
    opts: { grouped?: boolean; latest?: boolean } = {},
  ) => {
    const identity = identityOf(item.author);
    const task = taskOf(item);
    const json = parseBodyJson(item.body);
    const when = item.ts ? absTime(item.ts) : "";
    const isHuman = item.author === "dominic";
    const member = memberOf(item.author);
    const head = (
      <div className="room-msg-head">
        <span className="room-msg-name"
          style={{ color: AGENT_BRAND[item.author]?.nameColor }}>
          {isHuman ? (user ? user[0].toUpperCase() + user.slice(1) : "Dominic") : identity.name}
        </span>
        {identity.shortRole && (
          <span className="room-msg-role">{identity.shortRole}</span>
        )}
        {member?.model && !isHuman && (
          <span className="room-msg-model">{member.model}</span>
        )}
        {opts.latest && !isHuman && item.author !== "system" && member?.status && (
          <StatusPill status={member.status} />
        )}
        {when && <time>{when}</time>}
        {!isHuman && item.author !== "system" && (
          <button type="button" className="room-icon-btn subtle"
            title={`Reply to ${identity.name}`}
            aria-label={`Reply to ${identity.name}`}
            onClick={() => {
              setReply({ id: item.id, agent: item.author });
              composerRef.current?.focus();
            }}>
            <Reply size={13} />
          </button>
        )}
      </div>
    );
    // One group thread: agents left (avatar + name/role/time above the
    // bubble), the user right in a blue/purple bubble. Consecutive
    // messages from one author group under a single head.
    const row = (bubble: ReactNode) => (
      <div key={item.id}
        className={`room-row ${isHuman ? "human" : "agent"}${opts.grouped ? " grouped" : ""}`}>
        <span className="room-row-avatar" aria-hidden="true">
          <Mark agent={item.author} size={20} />
        </span>
        <div className="room-row-main">
          {head}
          {bubble}
        </div>
      </div>
    );

    if (item.kind === "system_note" || item.kind === "status") {
      return (
        <div key={item.id} className="room-system-note" role="note">
          <span>{item.body}</span>
          {when && <time>{when}</time>}
        </div>
      );
    }

    if (item.kind === "delegation") {
      const from = task?.from_agent || str(json?.from) || item.author;
      const to = task?.to_agent || str(json?.to) || "";
      const expanded = task ? expandedTasks.has(task.id) : false;
      return row(
        <article className="room-card room-bubble delegation">
          <div className="room-card-kicker">Delegation</div>
          <div className="room-delegation-flow">
            <Mark agent={from} size={20} />
            <span>{identityOf(from).name}</span>
            <ArrowRight size={15} />
            <Mark agent={to || "claude"} size={20} />
            <span>{identityOf(to).name}</span>
            {task && (() => {
              const stale = ["in_progress", "accepted", "verifying",
                "assigned", "proposed"].includes(task.state)
                ? staleLabel(task.updated_at ?? task.state_changed_at
                    ?? task.created_at, nowTick)
                : "";
              return stale
                ? <span className="room-pill attention" title={stale}>
                    stale · {stateWords(task.state)}
                  </span>
                : <StatusPill status={task.state === "in_progress"
                    ? "working" : task.state} />;
            })()}
          </div>
          <div className="room-card-title">
            {task?.intent || str(json?.intent) || item.body}
          </div>
          {(task?.objective || str(json?.objective)) && (
            <p className="room-card-body">{task?.objective || str(json?.objective)}</p>
          )}
          {task && ["in_progress", "accepted", "verifying", "assigned",
            "proposed"].includes(task.state)
            && staleLabel(task.updated_at ?? task.state_changed_at
              ?? task.created_at, nowTick) && (
            <div className="room-stale-flag">
              {staleLabel(task.updated_at ?? task.state_changed_at
                ?? task.created_at, nowTick)}
              {memberOf(to)?.status && !isActiveStatus(memberOf(to)?.status)
                ? ` — board says ${stateWords(task.state)} but ${identityOf(to).name} is ${stateWords(memberOf(to)?.status || "idle")}. Stop All, then re-delegate.`
                : " — check the timeline or Stop All, then re-delegate."}
            </div>
          )}
          {task && (
            <>
              <button type="button" className="room-link"
                aria-expanded={expanded}
                onClick={() => void toggleHandover(task)}>
                Handover record <ChevronDown size={12} />
              </button>
              {expanded && handoverBlock(task)}
            </>
          )}
        </article>,
      );
    }

    if (item.kind === "plan") {
      const lines = item.body.split("\n").filter((l) => l.trim());
      return row(
        <article className="room-card room-bubble plan">
          <div className="room-card-kicker"><ListChecks size={13} /> Plan</div>
          <ul className="room-plan-list">
            {lines.map((line, i) => {
              const done = /^\s*[-*]\s*\[[xX]\]/.test(line);
              const text = line.replace(/^\s*(?:[-*]\s*(?:\[[ xX]\]\s*)?|\d+[.)]\s*)/, "");
              return (
                <li key={i} className={done ? "done" : ""}>
                  <span className="room-check">{done && <Check size={11} />}</span>
                  <span>{text}</span>
                </li>
              );
            })}
          </ul>
        </article>,
      );
    }

    if (item.kind === "tool_group") {
      const firstLine = item.body.split("\n")[0];
      return row(
        <article className="room-card room-bubble tool-group">
          <details>
            <summary>{firstLine ? humanToolLabel(firstLine) : "Tool activity"}</summary>
            <pre>{redactIds(item.body)}</pre>
          </details>
        </article>,
      );
    }

    if (item.kind === "approval") {
      const match = pendingApprovals.find(
        (a) => a.id === str(json?.approval_id) || a.id === str(json?.id)
          || (item.task_id && a.task_id === item.task_id));
      return row(
        <article className="room-card room-bubble approval-card">
          <p className="room-card-body">
            {str(json?.action) || str(json?.command) || item.body}
          </p>
          {match ? approvalCard(match, true)
            : <div className="room-card-note">Approval resolved or expired.</div>}
        </article>,
      );
    }

    if (item.kind === "result") {
      const cp = checkpoints.find((c) => c.task_id && c.task_id === item.task_id);
      const verdict = task?.verdict ?? {};
      return row(
        <article className="room-card room-bubble result">
          <div className="room-card-kicker">
            {str(verdict.verdict) ? `Verdict: ${str(verdict.verdict)}` : "Result"}
            {cp && <span> · checkpoint {cp.ref?.slice(0, 8) || cp.id.slice(0, 8)}</span>}
          </div>
          {str(json?.summary) || !json ? (
            <Markdown text={str(json?.summary) || item.body} />
          ) : (
            <div className="room-result-rows">
              {(humaniseResultJson(json) ?? []).map((r) => (
                <div key={r.label} className="room-handover-row">
                  <span>{r.label}</span><span>{r.value}</span>
                </div>
              ))}
              <details>
                <summary>Raw result, verbatim</summary>
                <pre>{item.body}</pre>
              </details>
            </div>
          )}
          {cp?.diff_stats && humaniseDiffStats(cp.diff_stats) && (
            <div className="room-card-note">
              Changes: {humaniseDiffStats(cp.diff_stats)}
            </div>
          )}
          <div className="room-card-actions">
            {cp && activeId && (
              <button type="button" className="room-btn"
                onClick={() => void act(
                  () => api.roomRollbackRequest(activeId, cp.id),
                  "Rollback approval requested — nothing changes until you approve")}>
                <RotateCcw size={13} /> Request rollback
              </button>
            )}
            {task && (
              <button type="button" className="room-link"
                onClick={() => void toggleHandover(task)}>
                Handover record <ChevronDown size={12} />
              </button>
            )}
          </div>
          {task && expandedTasks.has(task.id) && handoverBlock(task)}
        </article>,
      );
    }

    return row(
      <article className={`room-msg room-bubble ${isHuman ? "human" : ""}`}>
        {isHuman ? <LongUserMessage text={item.body} />
          : <Markdown text={item.body} />}
        {item.mentions && item.mentions.length > 0 && (
          <div className="room-mention-chips">
            {item.mentions.map((m) => (
              <span key={m} className="room-mention-chip">
                <Mark agent={m} size={12} /> @{m}
              </span>
            ))}
          </div>
        )}
      </article>,
    );
  };

  const inspector = (
    <aside className={`room-inspector ${inspectorOpen ? "open" : ""}`}
      aria-label="Room inspector">
      <div className="room-inspector-head">
        <div className="room-inspector-tabs" role="tablist">
          {([
            ["board", "Board"], ["changes", "Changes"],
            ["approvals", `Approvals${pendingApprovals.length
              ? ` (${pendingApprovals.length})` : ""}`],
            ["digest", "Digest"],
          ] as [InspectorTab, string][]).map(([id, label]) => (
            <button key={id} type="button" role="tab"
              aria-selected={inspectorTab === id}
              className={inspectorTab === id ? "on" : ""}
              onClick={() => setInspectorTab(id)}>{label}</button>
          ))}
        </div>
        <button type="button" className="room-icon-btn"
          aria-label="Close inspector" onClick={() => setInspectorOpen(false)}>
          <X size={15} />
        </button>
      </div>
      <div className="room-inspector-body">
        {inspectorTab === "board" && (
          tasks.length === 0 ? (
            <div className="room-empty">
              <LayoutDashboard size={20} />
              <p>No tasks yet. When Hermes delegates, the task lands here
                and stays — pending through completed or failed.</p>
            </div>
          ) : (
            <div className="room-board">
              {BOARD_COLUMNS.map((col) => {
                const colTasks = board[col.id as BoardColumnId] ?? [];
                return (
                  <section key={col.id} className="room-board-col">
                    <h3>{col.label} <span>{colTasks.length}</span></h3>
                    {colTasks.length === 0
                      ? <div className="room-board-empty">—</div>
                      : colTasks.map(boardCard)}
                  </section>
                );
              })}
            </div>
          )
        )}
        {inspectorTab === "changes" && (
          <div className="room-changes">
            {changes?.files && changes.files.length > 0 ? (
              <ul className="room-file-list">
                {changes.files.map((f) => (
                  <li key={f.path}><span>{f.path}</span>
                    <span className="room-file-stats">
                      {f.additions !== undefined && `+${f.additions}`}
                      {f.deletions !== undefined && ` −${f.deletions}`}
                    </span></li>
                ))}
              </ul>
            ) : (
              <p className="room-note">
                No live diff available yet. Checkpoints below carry the
                recorded diff stats per completed coding task.
              </p>
            )}
            <h3 className="room-subhead"><History size={14} /> Checkpoints</h3>
            {checkpoints.length === 0 ? (
              <div className="room-empty"><p>No checkpoints yet. Every
                completed coding task creates one before it counts as done.</p></div>
            ) : checkpoints.map((cp) => (
              <div key={cp.id} className="room-checkpoint">
                <label>
                  <input type="checkbox"
                    checked={compareSel.includes(cp.id)}
                    onChange={(e) => setCompareSel((prev) => e.target.checked
                      ? [...prev.slice(-1), cp.id]
                      : prev.filter((x) => x !== cp.id))} />
                  <span>
                    <strong>{cp.summary || cp.ref || cp.id}</strong>
                    <small>
                      {cp.kind || "git"} · {cp.created_by || "agent"}
                      {cp.created_at ? ` · ${relTime(cp.created_at)}` : ""}
                      {cp.rollback_state ? ` · ${cp.rollback_state}` : ""}
                    </small>
                  </span>
                </label>
                {activeId && (
                  <button type="button" className="room-btn"
                    onClick={() => void act(
                      () => api.roomRollbackRequest(activeId, cp.id),
                      "Rollback approval requested")}>
                    <RotateCcw size={13} /> Rollback…
                  </button>
                )}
              </div>
            ))}
            {compareSel.length === 2 && activeId && (
              <button type="button" className="room-btn primary"
                onClick={() => void act(async () => {
                  const r = await api.roomCompareCheckpoints(
                    activeId, compareSel[0], compareSel[1]);
                  setCompareResult(r.available === false
                    ? "Live file compare is not available yet — both checkpoint records are shown above."
                    : r.files.map((f) => f.path).join("\n") || "No file differences.");
                })}>
                <GitCompareArrows size={14} /> Compare selected
              </button>
            )}
            {compareResult && <pre className="room-compare-result">{compareResult}</pre>}
          </div>
        )}
        {inspectorTab === "approvals" && (
          pendingApprovals.length === 0 ? (
            <div className="room-empty">
              <ShieldAlert size={20} />
              <p>{approvalsAvailable
                ? `No approvals waiting. Approval cards queue here and pin above the composer.${
                    (board.pending?.length ?? 0) > 0
                      ? ` The board shows ${board.pending.length} pending task${board.pending.length === 1 ? "" : "s"} — pending means queued work, not an approval.`
                      : ""}`
                : "Approvals arrive with the dispatcher — no agent can ask yet, and none can approve itself."}</p>
            </div>
          ) : pendingApprovals.map((a) => approvalCard(a))
        )}
        {inspectorTab === "digest" && (
          digest?.content ? (
            <>
              <div className="room-note">
                Room state Hermes routes on (v{digest.version ?? 0}),
                derived from the board — not a chat summary. Steps here
                count the busiest chain; the header counts the whole room.
              </div>
              <pre className="room-digest">{humaniseDigest(digest.content)}</pre>
              <details className="room-digest-raw">
                <summary>Verbatim digest</summary>
                <pre className="room-digest">{digest.content}</pre>
              </details>
            </>
          ) : (
            <div className="room-empty"><p>{activeId
              ? "No digest yet. It is derived from board, ledger and timeline state as the room works."
              : "Draft room — no digest until the first message creates the room."}</p></div>
          )
        )}
      </div>
    </aside>
  );

  return (
    <div className={`room-shell ${inspectorOpen ? "with-inspector" : ""}`}>
      <div className="room-rail">
        <section className="room-rooms" aria-label="Rooms">
          <div className="room-rail-head">
            <span>Rooms</span>
            <button type="button" className="room-new-btn" onClick={newDraft}>
              <Plus size={14} /> New room
            </button>
          </div>
          <div className="room-search">
            <Search size={14} />
            <input value={query} onChange={(e) => setQuery(e.target.value)}
              placeholder="Search rooms, messages, tasks"
              aria-label="Search rooms" />
            {query && (
              <button type="button" aria-label="Clear search"
                onClick={() => setQuery("")}><X size={13} /></button>
            )}
          </div>
          {backendError ? (
            <div className="room-empty">
              <p>Room backend unavailable: {backendError}</p>
              <button type="button" className="room-btn"
                onClick={() => { setLoading(true); void loadRooms(); }}>
                Retry</button>
            </div>
          ) : loading ? (
            <div className="room-empty"><p>Loading rooms…</p></div>
          ) : listedRooms.length === 0 ? (
            <div className="room-empty">
              <p>{searchResults ? "No rooms match that search."
                : "No rooms yet. Start one below — it appears here after your first message."}</p>
            </div>
          ) : (
            <div className="room-list">{listedRooms.map(renderRoomRow)}</div>
          )}
          {archivedRooms.length > 0 && !searchResults && (
            <>
              <button type="button" className="room-archived-toggle"
                aria-expanded={showArchived}
                onClick={() => setShowArchived((v) => !v)}>
                <Archive size={13} /> Archived ({archivedRooms.length})
                <ChevronDown size={13} />
              </button>
              {showArchived && (
                <div className="room-list archived">
                  {archivedRooms.map((r) => (
                    <div key={r.id} className="room-archived-row">
                      {renderRoomRow(r)}
                      <button type="button" className="room-btn"
                        onClick={() => void act(
                          () => api.roomRestore(r.id), "Room restored")}>
                        Restore</button>
                    </div>
                  ))}
                </div>
              )}
            </>
          )}
        </section>
        <section className="room-roster" aria-label="Team roster">
          <div className="room-rail-head"><span>Team</span></div>
          {members.map(({ identity, member }) =>
            renderRosterCard(identity, member))}
        </section>
      </div>

      <div className="room-centre">
        <header className="room-header">
          <div className="room-header-main">
            {activeId && room ? (
              <input className="room-title-input" defaultValue={room.title}
                key={room.id + room.title} aria-label="Room title"
                onBlur={(e) => {
                  const title = e.target.value.trim();
                  if (title && title !== room.title) {
                    void act(() => api.roomPatch(activeId, { title }));
                  }
                }} />
            ) : (
              <span className="room-title-input draft">New room</span>
            )}
            <FolderPicker
              refuseBroad
              cwd={activeId ? room?.cwd || "" : draft?.cwd || ""}
              onChange={(path) => {
                if (activeId) void act(() => api.roomPatch(activeId, { cwd: path }));
                else setDraft({ cwd: path });
              }}
            />
            {!activeId && (
              <span className="room-draft-note">
                Draft — saved on first message
              </span>
            )}
          </div>
          <div className="room-header-right">
            <div className="room-budget" title={
              `Coordination steps ${steps} of ${soft} soft / ${hard} hard · ` +
              `${fmtTokens(budget?.tokens) || "0 tok"} · review cycles ` +
              `${budget?.cycles ?? 0}/${budget?.max_cycles ?? 3}`}>
              <span>{steps}/{soft} steps</span>
              <span className="room-budget-bar">
                <span style={{ width: `${Math.min(100, (steps / hard) * 100)}%` }}
                  className={steps >= soft ? "warn" : ""} />
              </span>
              <span>{fmtTokens(budget?.tokens) || "0 tok"}</span>
              <span>{budget?.cycles ?? 0}/{budget?.max_cycles ?? 3} cycles</span>
            </div>
            {activeId && room?.status !== "archived" && (
              <button type="button" className="room-icon-btn"
                title="Archive room" aria-label="Archive room"
                onClick={() => void act(async () => {
                  await api.roomArchive(activeId);
                  newDraft();
                }, "Room archived — state retained")}>
                <Archive size={15} />
                <span className="room-archive-label">Archive</span>
              </button>
            )}
            <button type="button" className="room-inspector-btn"
              title="Inspector: board, changes, approvals, digest"
              aria-label="Toggle inspector (board, changes, approvals, digest)"
              aria-expanded={inspectorOpen}
              onClick={() => setInspectorOpen((v) => !v)}>
              <PanelRight size={16} />
              <span>Board</span>
              {pendingApprovals.length > 0 && (
                <span className="room-inspector-badge">{pendingApprovals.length}</span>
              )}
            </button>
            <button type="button"
              className={`room-stop-all ${anyActive ? "" : "idle"}`}
              title={anyActive ? "Stop all agents in this room"
                : "No agent is running — Stop All still clears stale work"}
              disabled={!activeId}
              onClick={() => activeId && void act(
                () => api.roomStopAll(activeId), "Stop All sent")}>
              <CircleStop size={15} /> Stop All
            </button>
          </div>
        </header>

        <div className="room-participants" aria-label="Participants">
          <div className="room-participant-stack" aria-hidden="true">
            {members.map(({ identity }) => (
              <span key={identity.agent} className="room-stack-avatar">
                <Mark agent={identity.agent} size={20} />
              </span>
            ))}
          </div>
          <div className="room-participant-list">
            {members.map(({ identity, member }) => {
              const isHuman = identity.agent === "dominic";
              const status = isHuman
                ? (pendingApprovals.length ? "needs_you" : "idle")
                : member.status;
              const label = (
                <>
                  <span className="room-participant-name">
                    {isHuman
                      ? (user ? user[0].toUpperCase() + user.slice(1) : identity.name)
                      : identity.name}
                  </span>
                  <span className="room-participant-role">{identity.shortRole}</span>
                  <StatusPill status={status} />
                </>
              );
              return isHuman ? (
                <span key={identity.agent} className="room-participant human">
                  {label}
                </span>
              ) : (
                <button key={identity.agent} type="button"
                  className="room-participant"
                  title={`Direct this at @${identity.agent}`}
                  aria-label={`Mention ${identity.name}, ${identity.shortRole}`}
                  onClick={() => mentionAgent(identity.agent)}>
                  {label}
                </button>
              );
            })}
          </div>
        </div>

        <div className="room-timeline" ref={timelineRef}>
          {timeline.length === 0 ? (
            <div className="room-greeting">
              <div className="room-greeting-marks" aria-hidden="true">
                {["hermes", "claude", "codex"].map((a) => (
                  <span key={a} className="room-stack-avatar large">
                    <AgentIcon agent={a} size={30} />
                  </span>
                ))}
              </div>
              <h2>{punchline}</h2>
              <p>
                One group chat: <strong>Hermes</strong> orchestrates by
                default, <strong>@claude</strong> is the sole writer,{" "}
                <strong>@codex</strong> reviews read-only,{" "}
                <strong>@all</strong> wakes everyone. Tap a participant
                above or type @ to direct a message.
              </p>
              <div className="room-greeting-chips">
                {[
                  "Plan this change, delegate the implementation, then get it reviewed: ",
                  "@claude implement ",
                  "@codex review the current diff for bugs",
                ].map((seed) => (
                  <button key={seed} type="button"
                    onClick={() => {
                      setComposer(seed);
                      composerRef.current?.focus();
                    }}>{seed.trim()}</button>
                ))}
              </div>
            </div>
          ) : timeline.filter((item, i) => {
              /* Dedupe legacy duplicates: a RESULT card identical to the
                 preceding agent message (same author/body, no task). */
              if (item.kind !== "result" || item.task_id) return true;
              const prev = timeline[i - 1];
              return !(prev && prev.author === item.author
                && prev.body.trim() === item.body.trim());
            }).map((item, i, arr) => timelineCard(item, {
              grouped: i > 0 && arr[i - 1].author === item.author
                && item.kind === "text" && arr[i - 1].kind === "text",
              latest: lastByAuthor.get(item.author) === item.id,
            }))}
          {activeAgents.map(({ identity, member }) => {
            const { label: activityLabel, ambient } = memberActivity(member);
            const elapsed = member.elapsed_s
              ?? (member.started_at
                ? Math.floor(nowTick / 1000) - member.started_at : undefined);
            const doing = {
              thinking: "is thinking", working: "is working",
              active: "is working", queued: "is queued",
              delegated: "has delegated",
            }[(member.status || "").toLowerCase()] ?? "is working";
            return (
              <div key={`typing-${identity.agent}`}
                className="room-row agent room-typing" role="status"
                aria-label={`${identity.name} ${doing}`}>
                <span className="room-row-avatar" aria-hidden="true">
                  <Mark agent={identity.agent} size={20} />
                </span>
                <div className="room-row-main">
                  <div className="room-msg-head">
                    <span className="room-msg-name"
                      style={{ color: AGENT_BRAND[identity.agent]?.nameColor }}>
                      {identity.name}
                    </span>
                    <span className="room-msg-role">{identity.shortRole}</span>
                    <StatusPill status={member.status} />
                  </div>
                  <div className="room-bubble room-typing-bubble">
                    <span className="chat-spin" aria-hidden="true" />
                    <span className="room-typing-label">
                      {activityLabel}
                      {elapsed !== undefined ? ` · ${fmtElapsed(elapsed)}` : ""}
                    </span>
                    {ambient && (
                      <AmbientThinking text={ambient} className="room-ambient" />
                    )}
                  </div>
                </div>
              </div>
            );
          })}
        </div>

        {pendingApprovals.length > 0 && (
          <div className="room-pinned-approvals">
            {approvalCard(pendingApprovals[0], true)}
            {pendingApprovals.length > 1 && (
              <button type="button" className="room-link"
                onClick={() => {
                  setInspectorTab("approvals");
                  setInspectorOpen(true);
                }}>
                +{pendingApprovals.length - 1} more in the approvals queue
              </button>
            )}
          </div>
        )}

        <div className="room-composer">
          {proxyDown && (
            <div className="room-proxy-note" role="status">
              Proxy is stopped — sending saves your message to the room, but
              agents can’t reply until it’s started (banner above). Your
              draft is kept per room if sending fails.
            </div>
          )}
          {reply && (
            <div className="room-reply-chip">
              <Reply size={13} />
              Replying to {identityOf(reply.agent).name} — goes to @{reply.agent}
              <button type="button" aria-label="Remove reply target"
                onClick={() => setReply(null)}><X size={13} /></button>
            </div>
          )}
          {mentionOpen && mentionOptions.length > 0 && (
            <div className="room-mention-menu" role="listbox"
              aria-label="Mention an agent">
              {mentionOptions.map((opt, i) => (
                <button key={opt.agent} type="button" role="option"
                  aria-selected={i === mentionSel}
                  className={i === mentionSel ? "on" : ""}
                  onMouseEnter={() => setMentionSel(i)}
                  onClick={() => insertMention(opt.agent)}>
                  {opt.agent === "all"
                    ? <span className="room-mention-all">
                        <AgentIcon agent="hermes" size={16} />
                        <AgentIcon agent="claude" size={16} />
                        <AgentIcon agent="codex" size={16} />
                      </span>
                    : <Mark agent={opt.agent} size={20} />}
                  <span className="room-mention-text">
                    <strong>@{opt.agent}</strong>
                    <small>{opt.identity.shortRole} — {opt.identity.personality}</small>
                  </span>
                  {opt.agent !== "all" && (
                    <StatusPill status={memberOf(opt.agent)?.status} />
                  )}
                </button>
              ))}
            </div>
          )}
          <PastedTextChips blocks={pastedBlocks}
            onChange={setPastedBlocks} />
          <div className="room-composer-box">
            <textarea
              ref={composerRef}
              value={composer}
              rows={1}
              placeholder="Message the room…"
              aria-label="Message the room"
              onPaste={(e) => {
                const text = e.clipboardData?.getData("text/plain") || "";
                if (text && isLargePaste(text)) {
                  e.preventDefault();
                  setPastedBlocks([...pastedBlocks, makePastedBlock(text)]);
                  requestAnimationFrame(() => composerRef.current?.focus());
                }
              }}
              onChange={(e) => {
                setComposer(e.target.value);
                setMentionOpen(/(?:^|\s)@[A-Za-z]*$/.test(e.target.value));
                setMentionSel(0);
              }}
              onKeyDown={(e) => {
                if (mentionOpen && mentionOptions.length > 0) {
                  if (e.key === "ArrowDown") {
                    e.preventDefault();
                    setMentionSel((s) => (s + 1) % mentionOptions.length);
                    return;
                  }
                  if (e.key === "ArrowUp") {
                    e.preventDefault();
                    setMentionSel((s) =>
                      (s - 1 + mentionOptions.length) % mentionOptions.length);
                    return;
                  }
                  if (e.key === "Enter" || e.key === "Tab") {
                    e.preventDefault();
                    insertMention(mentionOptions[mentionSel].agent);
                    return;
                  }
                  if (e.key === "Escape") { setMentionOpen(false); return; }
                }
                if (e.key === "Enter" && !e.shiftKey) {
                  e.preventDefault();
                  void send();
                }
              }}
            />
            <button type="button" className="room-send"
              disabled={(!composer.trim() && !pastedBlocks.length) || sending}
              aria-label="Send to room" onClick={() => void send()}>
              <Send size={16} />
            </button>
          </div>
          <div className="room-composer-hint">
            <span>
              Goes to {reply && mentionState.mentions.length === 0
                ? `@${reply.agent}`
                : mentionState.routed.map((a) => `@${a}`).join(" + ")}
              {mentionState.unknown.length > 0 && (
                <span className="room-unknown">
                  {" "}· unknown @{mentionState.unknown.join(", @")} (still sends)
                </span>
              )}
            </span>
            <span>Enter to send · Shift+Enter for a new line</span>
          </div>
        </div>
      </div>

      {inspectorOpen && (
        <button type="button" className="room-inspector-backdrop"
          aria-label="Close inspector"
          onClick={() => setInspectorOpen(false)} />
      )}
      {inspector}
    </div>
  );
}
