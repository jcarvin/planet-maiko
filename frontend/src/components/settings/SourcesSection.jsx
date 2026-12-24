import { useCallback, useEffect, useState } from "react";
import { Play, RefreshCw, AlertCircle, CheckCircle2, Loader } from "@icons";
import { api } from "../../api/client";
import { relativeTime } from "../../utils/dates";

/**
 * Sources: Claude bridges (plugins/bridge.py) that read MCP-only tools
 * like Slack through the user's own Claude Code. Lists each bridge with
 * its schedule, last run and latest error, plus a "Run now" button.
 *
 * Per-bridge settings (enabled, interval, allowed tools) live in the
 * bridge's own config section under Integrations; this panel is status
 * and a manual trigger.
 */
const POLL_MS = 5000;

function StatusBadge({ run, running }) {
  if (running) {
    return (
      <span style={{ display: "inline-flex", alignItems: "center", gap: 4, color: "var(--text-dim)" }}>
        <Loader size={10} /> Running
      </span>
    );
  }
  if (!run) return <span style={{ color: "var(--text-muted)" }}>Never run</span>;
  if (run.status === "success") {
    return (
      <span style={{ display: "inline-flex", alignItems: "center", gap: 4, color: "var(--text-dim)" }}>
        <CheckCircle2 size={10} /> OK
      </span>
    );
  }
  return (
    <span style={{ display: "inline-flex", alignItems: "center", gap: 4, color: "var(--urgent)" }}>
      <AlertCircle size={10} /> Failed
    </span>
  );
}

function BridgeRow({ bridge, onRun, starting }) {
  const run = bridge.last_run;
  const lastError = (bridge.history || []).find((r) => r.status === "failed")?.error;
  const showError = run?.status === "failed" ? run.error : null;
  const busy = bridge.running || starting;

  return (
    <div className="integration-section" style={{ marginBottom: 12 }}>
      <div style={{ display: "flex", alignItems: "center", gap: 12, flexWrap: "wrap" }}>
        <strong>{bridge.label || bridge.name}</strong>
        <span style={{ fontSize: 12, color: bridge.enabled ? "var(--text-dim)" : "var(--text-muted)" }}>
          {bridge.enabled ? "On" : "Off"} · every {bridge.interval_minutes} min
        </span>
        <span style={{ fontSize: 12 }}>
          <StatusBadge run={run} running={bridge.running} />
        </span>
        {run?.finished_at && (
          <span style={{ fontSize: 12, color: "var(--text-muted)" }}>
            {relativeTime(run.finished_at)}
            {run.status === "success" &&
              ` · ${run.items_accepted} item${run.items_accepted === 1 ? "" : "s"}` +
              (run.items_dropped ? `, ${run.items_dropped} skipped` : "")}
          </span>
        )}
        <button
          className="btn btn-sm"
          style={{ marginLeft: "auto" }}
          onClick={() => onRun(bridge.name)}
          disabled={busy || !bridge.enabled}
          title={bridge.enabled ? "Run this source now" : "Turn this source on first"}
        >
          <Play size={10} /> {busy ? "Running…" : "Run now"}
        </button>
      </div>
      {showError && (
        <div style={{ fontSize: 12, color: "var(--urgent)", marginTop: 6, whiteSpace: "pre-wrap" }}>
          {showError}
        </div>
      )}
      {!showError && lastError && (
        <div style={{ fontSize: 12, color: "var(--text-muted)", marginTop: 6 }}>
          Earlier error: {lastError}
        </div>
      )}
      {(run?.rejected_tools?.length > 0) && (
        <div style={{ fontSize: 12, color: "var(--text-muted)", marginTop: 6 }}>
          Skipped tools (not read-only): {run.rejected_tools.map((r) => r.tool).join(", ")}
        </div>
      )}
    </div>
  );
}

export default function SourcesSection({ onMessage }) {
  const [bridges, setBridges] = useState(null);
  const [loadError, setLoadError] = useState(null);
  const [starting, setStarting] = useState({});

  const refresh = useCallback(async () => {
    try {
      setBridges(await api.getBridges());
      setLoadError(null);
    } catch (e) {
      setLoadError(e.message || "Couldn't load sources");
    }
  }, []);

  useEffect(() => { refresh(); }, [refresh]);

  const anyRunning = (bridges || []).some((b) => b.running);
  useEffect(() => {
    if (!anyRunning) return undefined;
    const t = setInterval(refresh, POLL_MS);
    return () => clearInterval(t);
  }, [anyRunning, refresh]);

  const handleRun = async (name) => {
    setStarting((s) => ({ ...s, [name]: true }));
    try {
      await api.runBridge(name);
      onMessage?.(`Started ${name}`);
    } catch (e) {
      onMessage?.(`Couldn't start ${name}: ${e.message}`);
    } finally {
      setStarting((s) => ({ ...s, [name]: false }));
      refresh();
    }
  };

  return (
    <section className="settings-collapsible">
      <div className="collapsible-header" style={{ cursor: "default" }}>
        <span>Sources</span>
        <button
          className="btn btn-sm"
          onClick={refresh}
          style={{ marginLeft: "auto" }}
          title="Refresh"
        >
          <RefreshCw size={10} />
        </button>
      </div>
      <div className="collapsible-body">
        <div className="setup-hint">
          Sources read tools like Slack through your own Claude Code, using
          only read-only tools. They never send, post or change anything.
        </div>
        {loadError && (
          <div style={{ fontSize: 12, color: "var(--urgent)", marginTop: 8 }}>{loadError}</div>
        )}
        {bridges && bridges.length === 0 && (
          <div className="setup-hint" style={{ marginTop: 12 }}>
            No sources yet. They show up here once one is installed.
          </div>
        )}
        {bridges && bridges.length > 0 && (
          <div style={{ marginTop: 12 }}>
            {bridges.map((b) => (
              <BridgeRow
                key={b.name}
                bridge={b}
                onRun={handleRun}
                starting={!!starting[b.name]}
              />
            ))}
          </div>
        )}
      </div>
    </section>
  );
}
