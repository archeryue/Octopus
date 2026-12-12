import { Component, type ErrorInfo, type ReactNode } from "react";

/**
 * Where a render error stops. Without one, React unmounts the whole tree for
 * one component's throw: on 2026-12-12 a tab still running the previous
 * release met a Connector page whose fields had changed, and all of Octopus
 * went white until a reload. Each boundary keeps its error to its own part of
 * the page and says so there.
 *
 * `resetKey` clears the error when what it shows changes (a new message, the
 * same page reopened); `fallback` is told the error and how to try again.
 */
export class ErrorBoundary extends Component<
  {
    children: ReactNode;
    fallback: (error: Error, retry: () => void) => ReactNode;
    resetKey?: unknown;
    /** Which part of the page this is, for the console. */
    label: string;
  },
  { error: Error | null }
> {
  state: { error: Error | null } = { error: null };

  static getDerivedStateFromError(error: unknown): { error: Error } {
    return { error: error instanceof Error ? error : new Error(String(error)) };
  }

  componentDidCatch(error: unknown, info: ErrorInfo): void {
    console.error(`[${this.props.label}] could not be drawn`, error, info.componentStack);
  }

  componentDidUpdate(prev: { resetKey?: unknown }): void {
    if (this.state.error && prev.resetKey !== this.props.resetKey) this.setState({ error: null });
  }

  private retry = (): void => this.setState({ error: null });

  render(): ReactNode {
    return this.state.error ? this.props.fallback(this.state.error, this.retry) : this.props.children;
  }
}
