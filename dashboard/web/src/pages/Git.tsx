import { useCallback, useEffect, useRef, useState } from "react";
import {
  ArrowDown,
  ArrowUp,
  Check,
  ChevronsUpDown,
  Folder,
  GitBranch,
  GitCommitHorizontal,
  RefreshCw,
  Search,
} from "lucide-react";
import {
  api,
  errorMessage,
  type GitDiffResult,
  type GitFile,
  type GitLogResult,
  type GitRepoInfo,
  type GitReposResult,
  type GitStatus,
} from "../lib/api";
import { usePolling } from "../lib/usePolling";
import { useToast } from "../components/Toast";
import {
  Badge,
  Card,
  Empty,
  LoadError,
  Modal,
  PageHead,
  StaleBanner,
  ago,
  absTime,
  fmt,
} from "../components/ui";
import GlassMenu from "./chat/GlassMenu";
import DiffView from "./chat/DiffView";
import { parseUnifiedDiff } from "./chat/diff";

const REPO_KEY = "atlas.git.repo";

/* Git panel (Monitoring > Git): the repository for the current chat
   folder, or any repo picked from recents/search. Real git through the
   backend (argv only, bounded); push always goes through the confirm
   dialog, pull is fast-forward only and labelled as such. */

function fileState(f: GitFile): { label: string; tone: "ok" | "warn" | "bad" | "info" | "muted" } {
  if (f.conflict) return { label: "conflict", tone: "bad" };
  if (f.untracked) return { label: "untracked", tone: "info" };
  const staged = f.index !== "." && f.index !== " ";
  const unstaged = f.worktree !== "." && f.worktree !== " ";
  if (staged && unstaged) return { label: "staged + modified", tone: "warn" };
  if (staged) return { label: f.index === "A" ? "added" : f.index === "R" ? "renamed" : f.index === "D" ? "deleted (staged)" : "staged", tone: "ok" };
  return { label: f.worktree === "D" ? "deleted" : "modified", tone: "warn" };
}

export default function Git() {
  const toast = useToast();
  const [repos, setRepos] = useState<GitReposResult | null>(null);
  const [selected, setSelected] = useState("");
  const [status, setStatus] = useState<GitStatus | null>(null);
  const [log, setLog] = useState<GitLogResult | null>(null);
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState("");
  const [result, setResult] = useState<{ ok: boolean; text: string } | null>(null);
  const [message, setMessage] = useState("");
  const [pushOpen, setPushOpen] = useState(false);
  const [setUpstream, setSetUpstream] = useState(false);
  const [expanded, setExpanded] = useState<{ path: string; staged: boolean } | null>(null);
  const [diffs, setDiffs] = useState<Record<string, GitDiffResult | "loading" | string>>({});

  const selectedRef = useRef("");
  selectedRef.current = selected;

  const loadAll = useCallback(async (path: string) => {
    if (!path) return;
    try {
      const st = await api.gitStatus(path);
      if (selectedRef.current !== path) return;
      setStatus(st);
      setErr("");
      if (st.is_repo) {
        const lg = await api.gitLog(path).catch(() => null);
        if (selectedRef.current === path) setLog(lg);
      } else {
        setLog(null);
      }
    } catch (e: unknown) {
      if (selectedRef.current === path) setErr(errorMessage(e));
    }
  }, []);

  /* First load: repo picker data decides the opening repo — the last
     picked repo (localStorage), else the backend default (last chat
     folder if it is a repo, else the most recent repo). */
  useEffect(() => {
    let alive = true;
    api
      .gitRepos()
      .then((r) => {
        if (!alive) return;
        setRepos(r);
        const saved = (() => {
          try { return localStorage.getItem(REPO_KEY) || ""; } catch { return ""; }
        })();
        const initial = saved || r.default.root || r.default.path;
        setSelected(initial);
        selectedRef.current = initial;
        void loadAll(initial);
      })
      .catch((e: unknown) => alive && setErr(errorMessage(e)));
    return () => { alive = false; };
  }, [loadAll]);

  /* Keep status honest while the panel is open (agents edit files
     under it); mutations and manual refresh reload immediately. */
  usePolling(() => {
    if (selectedRef.current) void loadAll(selectedRef.current);
  }, 15000);

  const pick = (info: GitRepoInfo) => {
    const path = info.root || info.path;
    setSelected(path);
    selectedRef.current = path;
    setStatus(null);
    setLog(null);
    setExpanded(null);
    setResult(null);
    try { localStorage.setItem(REPO_KEY, path); } catch { /* private mode */ }
    void loadAll(path);
    /* Shared recents with the chat folder picker. */
    api.gitPickRepo(info.path).then(setRepos).catch(() => {});
  };

  const mutate = async (
    label: string,
    fn: () => Promise<{ output?: string }>,
    doneText: string,
  ) => {
    if (!selected || busy) return;
    setBusy(label);
    try {
      const r = await fn();
      setResult({ ok: true, text: r.output ? `${doneText}\n${r.output}` : doneText });
      toast(doneText);
      setDiffs({});
      await loadAll(selected);
      api.gitRepos().then(setRepos).catch(() => {});
    } catch (e: unknown) {
      const text = errorMessage(e);
      setResult({ ok: false, text });
      toast(text.split("\n")[0], "bad", "git-action");
    } finally {
      setBusy("");
    }
  };

  const toggleDiff = async (f: GitFile, staged: boolean) => {
    const key = `${staged ? "s" : "w"}:${f.path}`;
    if (expanded?.path === f.path && expanded.staged === staged) {
      setExpanded(null);
      return;
    }
    setExpanded({ path: f.path, staged });
    if (diffs[key] && diffs[key] !== "loading") return;
    setDiffs((d) => ({ ...d, [key]: "loading" }));
    try {
      const r = await api.gitDiff(selected, f.path, staged);
      setDiffs((d) => ({ ...d, [key]: r }));
    } catch (e: unknown) {
      setDiffs((d) => ({ ...d, [key]: errorMessage(e) }));
    }
  };

  if (err && !status && !repos) return <LoadError message={err} onRetry={() => window.location.reload()} />;
  if (!repos || !selected)
    return (
      <>
        <div className="skeleton" style={{ height: 46, marginBottom: 12 }} />
        <div className="skeleton" style={{ height: 120, marginBottom: 12 }} />
        <div className="skeleton" style={{ height: 320 }} />
      </>
    );

  const branch = status?.branch;
  const counts = status?.counts;
  const isRepo = !!status?.is_repo;
  const canPush = isRepo && branch && !branch.detached && !branch.unborn;
  const needsUpstream = canPush && !branch.upstream;

  return (
    <>
      {err && status && <StaleBanner message={err} />}
      <PageHead
        title="Git"
        sub={
          status
            ? isRepo
              ? `${status.root_display} · ${branch?.detached ? "detached HEAD" : branch?.head || "no branch"}`
              : `${status.display} is not a git repository`
            : "loading repository…"
        }
        actions={
          <>
            <RepoPicker repos={repos} selected={selected} status={status} onPick={pick} />
            <button className="btn" onClick={() => void loadAll(selected)} disabled={!!busy}>
              <RefreshCw size={14} strokeWidth={1.75} /> Refresh
            </button>
            {isRepo && (
              <>
                <button
                  className="btn"
                  disabled={!!busy || !branch?.upstream}
                  title={branch?.upstream ? "Pull (fast-forward only)" : "No upstream to pull from"}
                  onClick={() => void mutate("pull", () => api.gitPull(selected), "Pull complete")}
                >
                  <ArrowDown size={14} strokeWidth={1.75} />
                  {busy === "pull" ? "Pulling…" : "Pull"}
                </button>
                <button
                  className="btn btn-primary"
                  disabled={!!busy || !canPush}
                  title={
                    branch?.detached
                      ? "Detached HEAD — check out a branch first"
                      : branch?.unborn
                        ? "No commits yet"
                        : "Push (asks first)"
                  }
                  onClick={() => { setSetUpstream(!!needsUpstream); setPushOpen(true); }}
                >
                  <ArrowUp size={14} strokeWidth={1.75} /> Push
                </button>
              </>
            )}
          </>
        }
      />

      {result && (
        <div className={`git-result ${result.ok ? "ok" : "bad"}`} role="status">
          <pre>{result.text}</pre>
          <button type="button" className="card-link" onClick={() => setResult(null)}>
            dismiss
          </button>
        </div>
      )}

      {!status ? (
        <div className="skeleton" style={{ height: 320 }} />
      ) : !isRepo ? (
        <Card title="Not a git repository" sub={status.display}>
          <Empty>
            This folder is not inside a git worktree. Pick a repository
            from the repo picker above — recents come from your chat
            folders, and search finds any folder on this machine.
          </Empty>
        </Card>
      ) : (
        <>
          <div className="strip git-strip">
            <div className="strip-item">
              <div className="strip-label"><GitBranch size={12} /> Branch</div>
              <div className="strip-value git-branch-value">
                {branch?.detached ? "detached" : branch?.head || "—"}
              </div>
              <div className="strip-foot mono">
                {branch?.unborn
                  ? "no commits yet"
                  : branch?.oid
                    ? branch.oid.slice(0, 10)
                    : ""}
                {branch?.detached && branch?.oid ? ` @ ${branch.oid.slice(0, 10)}` : ""}
              </div>
            </div>
            <div className="strip-item">
              <div className="strip-label">Upstream</div>
              <div className="strip-value git-branch-value">
                {branch?.upstream || "none"}
              </div>
              <div className="strip-foot">
                {branch?.upstream
                  ? `${fmt(branch.ahead ?? 0)} ahead · ${fmt(branch.behind ?? 0)} behind`
                  : status.remotes.length
                    ? `remotes: ${status.remotes.join(", ")}`
                    : "no remotes configured"}
              </div>
            </div>
            <div className="strip-item">
              <div className="strip-label">Working tree</div>
              <div className="strip-value">
                {counts?.dirty ? fmt(counts.total) : "clean"}
              </div>
              <div className="strip-foot">
                {counts?.dirty
                  ? `${counts.staged} staged · ${counts.unstaged} modified · ${counts.untracked} untracked`
                  : "nothing to commit"}
              </div>
            </div>
            <div className="strip-item">
              <div className="strip-label">Conflicts</div>
              <div
                className="strip-value"
                style={counts?.conflicts ? { color: "var(--bad)" } : undefined}
              >
                {fmt(counts?.conflicts ?? 0)}
              </div>
              <div className="strip-foot">
                {status.operation
                  ? `${status.operation} in progress`
                  : "no operation in progress"}
              </div>
            </div>
          </div>

          {status.files.some((f) => /(^|\/)(data|\.env|.*key.*|.*secret.*|.*token.*)/i.test(f.path)) && (
            <div className="git-banner" role="alert">
              ⚠ Some changed files look like runtime data / secrets
              ({status.files.filter((f) => /(^|\/)(data|\.env|.*key.*|.*secret.*|.*token.*)/i.test(f.path)).slice(0, 3).map((f) => f.path).join(", ")}).
              Staging “all” would commit them — stage files individually and check .gitignore first.
            </div>
          )}
          {status.operation && (
            <div className="git-banner" role="alert">
              A {status.operation} is in progress
              {counts?.conflicts
                ? ` with ${counts.conflicts} conflicted file${counts.conflicts === 1 ? "" : "s"}. Resolve them, stage the resolutions, then commit.`
                : ". Stage and commit to finish it, or abort it from a terminal."}
            </div>
          )}

          <div className="grid grid-2-wide git-grid">
            <Card
              title="Changes"
              sub={
                counts?.dirty
                  ? `${counts.total} changed file${counts.total === 1 ? "" : "s"}${status.files_truncated ? ` (showing first ${status.files.length})` : ""}`
                  : "working tree clean"
              }
              link={
                counts?.dirty ? (
                  <span className="row tight">
                    <button
                      className="btn btn-sm"
                      disabled={!!busy}
                      onClick={() => {
                        const risky = status.files.filter((f) => /(^|\/)(data|\.env|.*key.*|.*secret.*|.*token.*)/i.test(f.path));
                        if (risky.length && !window.confirm(`Stage ALL including ${risky.length} data/secret-looking file(s)?\n${risky.slice(0,5).map((f)=>f.path).join("\n")}`)) return;
                        void mutate("stage", () => api.gitStage(selected, [], true), "Staged all changes");
                      }}
                    >
                      Stage all
                    </button>
                    <button
                      className="btn btn-sm"
                      disabled={!!busy || !counts.staged}
                      onClick={() => void mutate("unstage", () => api.gitUnstage(selected, [], true), "Unstaged all changes")}
                    >
                      Unstage all
                    </button>
                  </span>
                ) : undefined
              }
            >
              {!status.files.length ? (
                <Empty>No changes. The working tree matches HEAD.</Empty>
              ) : (
                <div className="git-files">
                  {status.files.map((f) => {
                    const st = fileState(f);
                    const stagedPart = !f.untracked && !f.conflict && f.index !== "." && f.index !== " ";
                    const workPart = f.untracked || f.conflict || (f.worktree !== "." && f.worktree !== " ");
                    const isOpen = expanded?.path === f.path;
                    const diffKey = isOpen ? `${expanded.staged ? "s" : "w"}:${f.path}` : "";
                    const diffData = isOpen ? diffs[diffKey] : undefined;
                    return (
                      <div className="git-file" key={f.path}>
                        <div className="git-file-row">
                          <span className="git-xy mono" title={`index ${f.index} · worktree ${f.worktree}`}>
                            {f.index}{f.worktree}
                          </span>
                          <span className="git-file-path mono" title={f.path}>
                            {f.orig_path ? `${f.orig_path} → ${f.path}` : f.path}
                          </span>
                          <Badge tone={st.tone}>{st.label}</Badge>
                          <span className="git-file-actions">
                            {workPart && (
                              <button
                                type="button"
                                className="btn btn-sm btn-ghost"
                                aria-expanded={isOpen && !expanded.staged}
                                onClick={() => void toggleDiff(f, false)}
                              >
                                {f.untracked ? "View" : "Diff"}
                              </button>
                            )}
                            {stagedPart && workPart && (
                              <button
                                type="button"
                                className="btn btn-sm btn-ghost"
                                aria-expanded={isOpen && expanded.staged}
                                onClick={() => void toggleDiff(f, true)}
                              >
                                Staged diff
                              </button>
                            )}
                            {stagedPart && !workPart && (
                              <button
                                type="button"
                                className="btn btn-sm btn-ghost"
                                aria-expanded={isOpen && expanded.staged}
                                onClick={() => void toggleDiff(f, true)}
                              >
                                Diff
                              </button>
                            )}
                            {workPart && !f.conflict && (
                              <button
                                type="button"
                                className="btn btn-sm"
                                disabled={!!busy}
                                onClick={() => void mutate("stage", () => api.gitStage(selected, [f.path]), `Staged ${f.path}`)}
                              >
                                Stage
                              </button>
                            )}
                            {stagedPart && (
                              <button
                                type="button"
                                className="btn btn-sm"
                                disabled={!!busy}
                                onClick={() => void mutate("unstage", () => api.gitUnstage(selected, [f.path]), `Unstaged ${f.path}`)}
                              >
                                Unstage
                              </button>
                            )}
                          </span>
                        </div>
                        {isOpen && (
                          <div className="git-diff-wrap">
                            {diffData === "loading" || diffData === undefined ? (
                              <div className="skeleton" style={{ height: 80 }} />
                            ) : typeof diffData === "string" ? (
                              <div className="form-error">{diffData}</div>
                            ) : diffData.note ? (
                              <Empty>{diffData.note}</Empty>
                            ) : diffData.binary ? (
                              <Empty>Binary file — no text diff.</Empty>
                            ) : !diffData.diff.trim() ? (
                              <Empty>No diff for this file{expanded.staged ? " in the index" : ""}.</Empty>
                            ) : (
                              <>
                                {(() => {
                                  const parsed = parseUnifiedDiff(diffData.diff, f.path);
                                  return parsed ? (
                                    <DiffView diff={parsed} />
                                  ) : (
                                    <pre className="git-raw-diff mono">{diffData.diff}</pre>
                                  );
                                })()}
                                {diffData.truncated && (
                                  <div className="hint">Diff truncated — the full change is larger than the panel shows.</div>
                                )}
                              </>
                            )}
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              )}
            </Card>

            <div className="git-side">
              <Card
                title="Commit"
                sub={counts?.staged ? `${counts.staged} staged file${counts.staged === 1 ? "" : "s"}` : "nothing staged"}
              >
                <div className="field">
                  <label htmlFor="git-commit-message">Message</label>
                  <textarea
                    id="git-commit-message"
                    className="input git-message"
                    rows={3}
                    value={message}
                    onChange={(e) => setMessage(e.target.value)}
                    placeholder="What changed, and why"
                    maxLength={4000}
                  />
                </div>
                <button
                  className="btn btn-primary btn-block"
                  disabled={!!busy || !counts?.staged || !message.trim() || !!counts?.conflicts}
                  title={counts?.conflicts ? "Resolve conflicts first" : undefined}
                  onClick={() =>
                    void mutate(
                      "commit",
                      async () => {
                        const r = await api.gitCommit(selected, message.trim());
                        setMessage("");
                        return r;
                      },
                      "Committed",
                    )
                  }
                >
                  <GitCommitHorizontal size={14} strokeWidth={1.75} />
                  {busy === "commit" ? "Committing…" : "Commit staged changes"}
                </button>
                <div className="hint" style={{ marginTop: 8 }}>
                  Pull is fast-forward only. Push always asks first.
                </div>
              </Card>

              <Card title="Recent commits" sub={log?.unborn ? "no commits yet" : undefined}>
                {!log ? (
                  <div className="skeleton" style={{ height: 120 }} />
                ) : !log.commits.length ? (
                  <Empty>No commits yet. Stage files and make the first commit.</Empty>
                ) : (
                  <div className="activity">
                    {log.commits.map((c) => (
                      <div className="activity-row git-log-row" key={c.hash}>
                        <span className="mono git-log-hash" title={c.hash}>{c.short}</span>
                        <span className="git-log-subject" title={c.subject}>{c.subject}</span>
                        <span className="git-log-meta">
                          {c.author} · <span title={absTime(c.date)}>{ago(c.date)}</span>
                        </span>
                      </div>
                    ))}
                  </div>
                )}
              </Card>
            </div>
          </div>
        </>
      )}

      {pushOpen && status && branch && (
        <Modal
          title="Push to remote?"
          onClose={() => setPushOpen(false)}
          actions={
            <>
              <button className="btn" onClick={() => setPushOpen(false)} disabled={!!busy}>
                Cancel
              </button>
              <button
                className="btn btn-primary"
                disabled={!!busy}
                onClick={() => {
                  setPushOpen(false);
                  void mutate(
                    "push",
                    () => api.gitPush(selected, needsUpstream ? setUpstream : false),
                    "Push complete",
                  );
                }}
              >
                <ArrowUp size={14} strokeWidth={1.75} /> Confirm push
              </button>
            </>
          }
        >
          <div className="git-push-summary">
            <div>
              Push <span className="mono">{branch.head}</span> from{" "}
              <span className="mono">{status.root_display}</span>
              {branch.upstream ? (
                <>
                  {" "}to <span className="mono">{branch.upstream}</span>
                  {branch.ahead != null && (
                    <> — {branch.ahead} commit{branch.ahead === 1 ? "" : "s"} ahead
                    {branch.behind ? `, ${branch.behind} behind (push may be rejected)` : ""}</>
                  )}
                </>
              ) : (
                <> — this branch has no upstream yet</>
              )}
              .
            </div>
            {needsUpstream && (
              status.remotes.length ? (
                <label className="git-check">
                  <input
                    type="checkbox"
                    checked={setUpstream}
                    onChange={(e) => setSetUpstream(e.target.checked)}
                  />
                  <span>
                    Set upstream to{" "}
                    <span className="mono">
                      {status.remotes.includes("origin") ? "origin" : status.remotes[0]}/{branch.head}
                    </span>{" "}
                    and push
                  </span>
                </label>
              ) : (
                <div className="form-error">
                  No remotes are configured for this repository, so there
                  is nowhere to push. Add a remote from a terminal first.
                </div>
              )
            )}
            {counts && counts.dirty && (
              <div className="hint">
                {counts.total} uncommitted change{counts.total === 1 ? "" : "s"} stay local — only commits are pushed.
              </div>
            )}
          </div>
        </Modal>
      )}
    </>
  );
}

/* Repo picker: recents/search like the chat folder picker, annotated
   with repo state (branch + change count, or not-a-repo). */
function RepoPicker({
  repos,
  selected,
  status,
  onPick,
}: {
  repos: GitReposResult;
  selected: string;
  status: GitStatus | null;
  onPick: (info: GitRepoInfo) => void;
}) {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [results, setResults] = useState<GitRepoInfo[] | null>(null);
  const [searching, setSearching] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);
  const seq = useRef(0);

  useEffect(() => {
    if (!open) return;
    setQuery("");
    setResults(null);
    inputRef.current?.focus();
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const q = query.trim();
    if (!q) {
      setResults(null);
      setSearching(false);
      return;
    }
    const mine = ++seq.current;
    setSearching(true);
    const t = setTimeout(() => {
      api
        .gitRepoSearch(q)
        .then((r) => { if (seq.current === mine) setResults(r.results); })
        .catch(() => { if (seq.current === mine) setResults([]); })
        .finally(() => { if (seq.current === mine) setSearching(false); });
    }, 180);
    return () => clearTimeout(t);
  }, [query, open]);

  const label = status?.root_name || status?.name
    || selected.replace(/\/+$/, "").split("/").pop() || "repository";
  const rows = results ?? repos.recents;

  const row = (info: GitRepoInfo) => {
    const path = info.root || info.path;
    const active = path === selected;
    return (
      <button
        key={`${info.path}:${path}`}
        type="button"
        role="menuitemradio"
        aria-checked={active}
        className={`folder-item ${active ? "on" : ""}`}
        title={path}
        onClick={() => { setOpen(false); onPick(info); }}
      >
        <span className="folder-item-ic">
          {info.is_repo ? <GitBranch size={17} strokeWidth={1.75} /> : <Folder size={17} strokeWidth={1.75} />}
        </span>
        <span className="folder-item-text">
          <span className="folder-item-name">{info.root_name || info.name}</span>
          <span className="folder-item-path">
            {info.root_display || info.display}
            {info.is_repo
              ? ` · ${info.branch?.detached ? "detached" : info.branch?.head || ""}${info.counts?.dirty ? ` · ${info.counts.total} changes` : " · clean"}`
              : " · not a repo"}
          </span>
        </span>
        {active && <Check size={17} strokeWidth={2} className="folder-item-check" />}
      </button>
    );
  };

  return (
    <div className="git-picker-wrap">
      <button
        type="button"
        className="btn git-picker-btn"
        onClick={() => setOpen((v) => !v)}
        aria-haspopup="menu"
        aria-expanded={open}
        title={`Repository: ${selected}`}
      >
        <GitBranch size={14} strokeWidth={1.75} />
        <span className="git-picker-label">{label}</span>
        <ChevronsUpDown size={12} strokeWidth={1.75} />
      </button>
      <GlassMenu open={open} onClose={() => setOpen(false)} placement="down" label="Repository" className="folder-menu">
        <div className="folder-search">
          <Search size={15} strokeWidth={1.75} />
          <input
            ref={inputRef}
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && results?.length) {
                e.preventDefault();
                setOpen(false);
                onPick(results[0]);
              }
            }}
            placeholder="Search folders…"
            aria-label="Search folders"
          />
        </div>
        <div className="folder-list">
          {results === null && repos.recents.length > 0 && (
            <div className="folder-section">Recent</div>
          )}
          {rows.map(row)}
          {results !== null && results.length === 0 && !searching && (
            <div className="folder-empty">No folders found</div>
          )}
          {searching && <div className="folder-empty">Searching…</div>}
          {results === null && repos.recents.length === 0 && (
            <div className="folder-empty">Search to pick a repository</div>
          )}
        </div>
      </GlassMenu>
    </div>
  );
}
