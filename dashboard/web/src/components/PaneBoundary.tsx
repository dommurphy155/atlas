import { Component, ErrorInfo, ReactNode } from "react";
import { AlertTriangle } from "lucide-react";

/* One page throwing must not take the workspace with it. A pane that crashes
   shows what it was and a way back; the other pane, the tabs and the sidebar
   all keep working. */
type Props = { children: ReactNode; onReset?: () => void };
type State = { err: Error | null };

export default class PaneBoundary extends Component<Props, State> {
  state: State = { err: null };

  static getDerivedStateFromError(err: Error): State {
    return { err };
  }

  componentDidCatch(err: Error, info: ErrorInfo) {
    console.error("[atlas] pane crashed", err, info.componentStack);
  }

  render() {
    const { err } = this.state;
    if (!err) return this.props.children;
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
