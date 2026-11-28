import { Component, ErrorInfo, ReactNode } from 'react';

interface Props {
  /** What this boundary protects, used in the fallback copy. */
  label: string;
  children: ReactNode;
}

interface State {
  error: Error | null;
}

/**
 * Keeps one broken panel from taking the whole app down.
 *
 * React unmounts the entire tree when a render throws and nothing catches it.
 * That is exactly what happened when MarketPanel hit `undefined.toLocaleString()`
 * — the Overview page went white, and so did every navigation control on it.
 * A panel that cannot render should say so, in place, and leave the rest usable.
 */
export default class ErrorBoundary extends Component<Props, State> {
  state: State = { error: null };

  static getDerivedStateFromError(error: Error): State {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    // Real console error so the failure is visible in devtools, not swallowed.
    console.error(`[ErrorBoundary] ${this.props.label} failed to render`, error, info.componentStack);
  }

  render() {
    const { error } = this.state;
    if (!error) return this.props.children;
    return (
      <div
        role="alert"
        className="bg-rose-950/30 border border-rose-800/60 rounded-lg p-4 font-mono text-xs text-rose-200"
      >
        <div className="flex items-center justify-between mb-2">
          <span className="font-bold uppercase tracking-wide">
            {this.props.label} could not be rendered
          </span>
          <button
            type="button"
            onClick={() => this.setState({ error: null })}
            className="px-2 py-0.5 rounded border border-rose-700/70 hover:bg-rose-900/40 transition-colors cursor-pointer"
          >
            Retry
          </button>
        </div>
        <p className="text-rose-300/80 break-words">{error.message}</p>
        <p className="mt-1 text-[10px] text-rose-400/60">
          The rest of the app is still running. This panel is isolated so one failed
          render cannot blank the dashboard.
        </p>
      </div>
    );
  }
}
