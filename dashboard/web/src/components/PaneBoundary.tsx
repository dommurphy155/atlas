import { Component, ErrorInfo, ReactNode } from "react";
import { AlertTriangle } from "lucide-react";
import { isChunkLoadError, reloadOnceForStaleChunk } from "../lib/chunkReload";

/* One page throwing must not take the workspace with it. A pane that crashes
   shows what it was and a way back; the other pane, the tabs and the sidebar
   all keep working. */
type Props = { children: ReactNode; onReset?: () => void };
type State = { err: Error | null; updating?: boolean };

export default class PaneBoundary extends Component<Props, State> {
  state: State = { err: null };

  static getDerivedStateFromError(err: Error): State {
    return { err };
  }

  componentDidCatch(err: Error, info: ErrorInfo) {
    // A lazy chunk from the previous deploy 404ing ("Importing a module
    // script failed") is a stale shell, not a crash: reload once for the
    // fresh build instead of showing the error card. The reload guard
    // stops a loop if the new build is genuinely broken — then the card
    // below shows as before.
    if (isChunkLoadError(err) && reloadOnceForStaleChunk()) {
      this.setState({ updating: true });
      return;
    }
    console.error("[atlas] pane crashed", err, info.componentStack);
  }

  render() {
    const { err, updating } = this.state;
    if (!err) return this.props.children;
    if (updating) {
      return (
        <div className="card" style={{ margin: "var(--s-5)" }} aria-busy="true">
          <div style={{ padding: "var(--s-4)", color: "var(--text-2)", fontSize: 12 }}>
            Updating Atlas…
          </div>
        </div>
      );
    }
    return (
      <div className="card" style={{ margin: "var(--s-5)" }}>
        <div className="card-head">
          <div className="card-title">
            <AlertTriangle size={14} strokeWidth={1.75} /> This page stopped responding
          </div>
        </div>
        <div style={{ padding: "var(--s-4)", color: "var(--text-2)", fontSize: 12 }}>
          <div className="mono" style={{ marginBottom: "var(--s-3)", wordBreak: "break-word" }}>
            {err.message || String(err)}
          </div>
          <button
            className="btn"
            onClick={() => {
              // A stale chunk cannot heal by resetting the boundary:
              // React.lazy caches its failed/undefined result, so the
              // pane would re-crash instantly. Only a real reload
              // fetches the fresh shell + chunks.
              if (isChunkLoadError(err)) {
                window.location.reload();
                return;
              }
              this.setState({ err: null });
              this.props.onReset?.();
            }}
          >
            Reload this page
          </button>
        </div>
      </div>
    );
  }
}
