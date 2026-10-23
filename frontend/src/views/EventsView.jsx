import { useCallback, useEffect, useMemo, useState } from "react";
import {
  cancelEvent,
  createEvent,
  deleteEvent,
  fetchEvent,
  fetchEvents,
  previewEvent,
  setEventEnabled,
  updateEvent,
} from "../api";
import Badge from "../components/ui/Badge";
import Panel, { Empty, ErrorBanner } from "../components/ui/Panel";
import Stat, { StatGrid } from "../components/ui/Stat";
import usePolling from "../hooks/usePolling";
import { fmt, fmtTime, isNum, timeAgo } from "../lib/format";

const STATUS_TONE = {
  scheduled: "info",
  preparing: "warn",
  active: "good",
  completed: "muted",
  disabled: "muted",
  cancelled: "bad",
};

// Where the number came from. "measured" is real telemetry; the others are NOT measurements.
const METHOD = {
  historical: { tone: "good", text: "measured history" },
  operator_assumptions: { tone: "warn", text: "operator estimate" },
  fallback: { tone: "bad", text: "no estimate" },
};

const EMPTY_FORM = {
  event_name: "",
  start: "",
  end: "",
  expected_users: "",
  requests_per_user: "",
  peak_window_seconds: "60",
  peak_fraction: "0.2",
  min_replicas: "",
  max_replicas: "",
  enabled: true,
  allow_past: false,
};

// <input type="datetime-local"> works in local time without a zone; the API requires an offset.
const toLocalInput = (iso) => {
  const d = new Date(iso);
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}`;
};
const toIso = (local) => new Date(local).toISOString();

const numOrNull = (s) => (s === "" || s === null || s === undefined ? null : Number(s));

function formFromEvent(ev) {
  return {
    event_name: ev.event_name,
    start: toLocalInput(ev.start_time),
    end: toLocalInput(ev.end_time),
    expected_users: ev.expected_users ?? "",
    requests_per_user: ev.requests_per_user ?? "",
    peak_window_seconds: String(ev.peak_window_seconds),
    peak_fraction: String(ev.peak_fraction),
    min_replicas: ev.min_replicas ?? "",
    max_replicas: ev.max_replicas ?? "",
    enabled: ev.enabled,
    allow_past: false,
  };
}

function payloadFromForm(f, clusterId) {
  return {
    cluster_id: clusterId,
    event_name: f.event_name.trim(),
    enabled: f.enabled,
    start_time: toIso(f.start),
    end_time: toIso(f.end),
    expected_users: numOrNull(f.expected_users),
    requests_per_user: numOrNull(f.requests_per_user),
    peak_window_seconds: Number(f.peak_window_seconds),
    peak_fraction: Number(f.peak_fraction),
    min_replicas: numOrNull(f.min_replicas),
    max_replicas: numOrNull(f.max_replicas),
  };
}

const formReady = (f) =>
  f.event_name.trim() !== "" && f.start !== "" && f.end !== "" && new Date(f.end) > new Date(f.start);

const fmtWindow = (a, b) => {
  const day = (t) => new Date(t).toLocaleDateString([], { month: "short", day: "numeric" });
  return `${day(a)} ${fmtTime(a).slice(0, 5)} → ${day(b) === day(a) ? "" : `${day(b)} `}${fmtTime(b).slice(0, 5)}`;
};

function MethodBadge({ method }) {
  const m = METHOD[method] ?? { tone: "muted", text: method ?? "—" };
  return <Badge tone={m.tone}>{m.text}</Badge>;
}

function Field({ label, hint, children }) {
  return (
    <label className="block">
      <span className="block text-[10px] uppercase tracking-wide text-text-muted mb-1">{label}</span>
      {children}
      {hint && <span className="block text-[10px] text-text-muted/70 mt-1">{hint}</span>}
    </label>
  );
}

const inputCls =
  "w-full bg-transparent border border-hairline rounded px-2 py-1.5 text-xs font-mono text-text-primary focus:outline-none focus:border-accent/60";

// ---------------------------------------------------------------------------
// Estimate card: used for the live form preview AND for a saved event.
// ---------------------------------------------------------------------------
function EstimateCard({ estimate, title }) {
  if (!estimate) return null;
  const d = estimate.details ?? {};
  const hist = d.historical;
  const ass = d.operator_assumptions;
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-[10px] uppercase tracking-wide text-text-muted">{title}</span>
        <MethodBadge method={estimate.method} />
        <span className="text-[11px] font-mono text-text-muted">{estimate.label}</span>
      </div>
      <StatGrid>
        <Stat
          label="Est. peak req/s"
          value={fmt(estimate.peak_rate_rps, 2)}
          tone="warn"
          hint="estimate · avg over peak window"
        />
        <Stat
          label="Replicas needed"
          value={estimate.required_replicas ?? "—"}
          hint={`C=${estimate.safe_req_per_replica} req/s · +${fmt(estimate.headroom * 100, 0)}% headroom`}
        />
        <Stat
          label="Target replicas"
          value={estimate.target_replicas ?? "—"}
          tone="violet"
          hint={estimate.capped_by ? `capped by ${estimate.capped_by}` : "after min/max bounds"}
        />
        <Stat
          label="Basis"
          value={estimate.method === "historical" ? "measured" : estimate.method === "fallback" ? "none" : "assumed"}
          hint="not live traffic"
        />
      </StatGrid>
      {ass && (
        <p className="text-[11px] font-mono text-text-muted leading-relaxed">
          operator assumptions: {ass.expected_users} users × {ass.requests_per_user} req/user × {ass.peak_fraction} ÷{" "}
          {ass.peak_window_seconds}s = {fmt(ass.peak_rate_rps, 2)} req/s
        </p>
      )}
      {hist?.instances_used?.length > 0 && (
        <p className="text-[11px] font-mono text-text-muted leading-relaxed">
          measured from {hist.instances_used.length} earlier instance(s):{" "}
          {hist.instances_used.map((i) => `#${i.event_id} peak ${fmt(i.peak_window_avg_rps, 2)} req/s (${i.samples} samples)`).join(" · ")}
        </p>
      )}
      {(estimate.warnings ?? []).map((w) => (
        <p key={w} className="text-[11px] font-mono text-warn border-l-2 border-warn/40 pl-3">
          {w}
        </p>
      ))}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Create / edit form with live preview
// ---------------------------------------------------------------------------
function EventForm({ clusterId, clusterName, editing, onSaved, onCancel }) {
  const [form, setForm] = useState(editing ? formFromEvent(editing) : EMPTY_FORM);
  const [preview, setPreview] = useState(null);
  const [previewError, setPreviewError] = useState(null);
  const [saveError, setSaveError] = useState(null);
  const [saving, setSaving] = useState(false);

  const set = (k) => (e) => setForm((f) => ({ ...f, [k]: e.target.type === "checkbox" ? e.target.checked : e.target.value }));

  // Debounced preview straight from the backend, so the preview and the saved value use the same code.
  useEffect(() => {
    if (!formReady(form)) {
      setPreview(null);
      setPreviewError(null);
      return undefined;
    }
    const controller = new AbortController();
    const id = setTimeout(async () => {
      try {
        const res = await previewEvent(payloadFromForm(form, clusterId), editing?.id, controller.signal);
        setPreview(res);
        setPreviewError(null);
      } catch (e) {
        if (e.name === "AbortError") return;
        setPreview(null);
        setPreviewError(e.message);
      }
    }, 500);
    return () => {
      clearTimeout(id);
      controller.abort();
    };
  }, [form, clusterId, editing?.id]);

  const submit = async (e) => {
    e.preventDefault();
    setSaving(true);
    setSaveError(null);
    try {
      const payload = payloadFromForm(form, clusterId);
      const saved = editing
        ? await updateEvent(editing.id, { ...payload, cluster_id: undefined }, form.allow_past)
        : await createEvent(payload, form.allow_past);
      onSaved(saved);
    } catch (err) {
      setSaveError(err.message);
    } finally {
      setSaving(false);
    }
  };

  return (
    <Panel
      title={editing ? `Edit event #${editing.id}` : "New scheduled event"}
      subtitle={`target cluster: ${clusterName} · the replica count is calculated for you — enter expected demand, not req/s`}
      right={
        <button type="button" onClick={onCancel} className="text-[11px] font-mono text-text-muted hover:text-text-primary">
          close
        </button>
      }
    >
      <form onSubmit={submit} className="space-y-5">
        <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
          <Field label="Event name" hint="same name = same event, so earlier runs can inform this one">
            <input className={inputCls} value={form.event_name} onChange={set("event_name")} maxLength={120} required />
          </Field>
          <Field label="Start (your local time)">
            <input type="datetime-local" className={inputCls} value={form.start} onChange={set("start")} required />
          </Field>
          <Field label="End (your local time)">
            <input type="datetime-local" className={inputCls} value={form.end} onChange={set("end")} required />
          </Field>
          <Field label="Expected users" hint="U · leave blank if unknown">
            <input type="number" min="0" step="1" className={inputCls} value={form.expected_users} onChange={set("expected_users")} />
          </Field>
          <Field label="Requests per user" hint="R · during the event">
            <input type="number" min="0" step="any" className={inputCls} value={form.requests_per_user} onChange={set("requests_per_user")} />
          </Field>
          <Field label="Peak window (seconds)" hint="T">
            <input type="number" min="1" step="1" className={inputCls} value={form.peak_window_seconds} onChange={set("peak_window_seconds")} required />
          </Field>
          <Field label="Peak fraction (0–1)" hint="F · share of requests inside the peak window">
            <input type="number" min="0.01" max="1" step="0.01" className={inputCls} value={form.peak_fraction} onChange={set("peak_fraction")} required />
          </Field>
          <Field label="Min replicas" hint="optional floor during the event">
            <input type="number" min="1" step="1" className={inputCls} value={form.min_replicas} onChange={set("min_replicas")} />
          </Field>
          <Field label="Max replicas" hint="optional cap for this event">
            <input type="number" min="1" step="1" className={inputCls} value={form.max_replicas} onChange={set("max_replicas")} />
          </Field>
        </div>

        <div className="flex flex-wrap gap-x-6 gap-y-2 text-[11px] font-mono text-text-muted">
          <label className="flex items-center gap-2 cursor-pointer select-none">
            <input type="checkbox" checked={form.enabled} onChange={set("enabled")} className="accent-accent" />
            enabled
          </label>
          <label className="flex items-center gap-2 cursor-pointer select-none">
            <input type="checkbox" checked={form.allow_past} onChange={set("allow_past")} className="accent-accent" />
            allow a time in the past (record a finished run so it can inform future estimates)
          </label>
        </div>

        <div className="rounded-md border border-hairline bg-panel-2 p-4">
          {!formReady(form) && (
            <p className="text-xs font-mono text-text-muted">Enter a name and a valid start/end to see the estimate preview.</p>
          )}
          {formReady(form) && previewError && <ErrorBanner>{previewError}</ErrorBanner>}
          {formReady(form) && !previewError && !preview && <p className="text-xs font-mono text-text-muted">Calculating preview…</p>}
          {preview && (
            <div className="space-y-3">
              <EstimateCard estimate={preview.estimate} title="Preview (not saved)" />
              <p className="text-[11px] font-mono text-text-muted">
                preparation would start {fmtTime(preview.preparation_starts_at)} · status if saved:{" "}
                <Badge tone={STATUS_TONE[preview.status_if_saved]}>{preview.status_if_saved}</Badge>
              </p>
            </div>
          )}
        </div>

        {saveError && <ErrorBanner>{saveError}</ErrorBanner>}
        <div className="flex gap-3">
          <button
            type="submit"
            disabled={saving || !formReady(form)}
            className="rounded-md border border-accent/40 bg-accent/10 text-accent px-4 py-1.5 text-xs font-mono disabled:opacity-40"
          >
            {saving ? "saving…" : editing ? "Save changes" : "Create event"}
          </button>
          <button type="button" onClick={onCancel} className="rounded-md border border-hairline px-4 py-1.5 text-xs font-mono text-text-muted">
            Cancel
          </button>
        </div>
      </form>
    </Panel>
  );
}

// ---------------------------------------------------------------------------
// Detail of one saved event: estimate vs live observations, and why it scaled
// ---------------------------------------------------------------------------
function EventDetail({ eventId, refreshMs }) {
  const fetcher = useCallback((s) => fetchEvent(eventId, s), [eventId]);
  const { data: ev, error } = usePolling(fetcher, eventId, refreshMs || 15000, eventId !== null);

  if (error && !ev) return <ErrorBanner>{error.message}</ErrorBanner>;
  if (!ev) return <p className="text-sm font-mono text-text-muted">Loading…</p>;

  const live = ev.live ?? {};
  const last = live.last_decision;
  const target = ev.estimate?.target_replicas;

  return (
    <Panel
      title={`Event #${ev.id} — ${ev.event_name}`}
      subtitle={`${fmtWindow(ev.start_time, ev.end_time)} · preparation starts ${fmtTime(ev.preparation_starts_at)}`}
      right={<Badge tone={STATUS_TONE[ev.status]}>{ev.status}</Badge>}
    >
      <div className="space-y-6">
        <EstimateCard estimate={ev.estimate} title="Estimate" />

        <div>
          <div className="text-[10px] uppercase tracking-wide text-text-muted mb-2">Live observations (measured / model — not the estimate)</div>
          <StatGrid>
            <Stat
              label="Measured req/s now"
              value={fmt(live.measured?.request_rate_rps, 2)}
              tone="good"
              hint={live.measured ? `telemetry · ${timeAgo(live.measured.ts)}` : "no fresh telemetry"}
            />
            <Stat
              label="ML forecast req/s"
              value={fmt(last?.ml_predicted_rps, 2)}
              tone="accent"
              hint="60 s model forecast (last decision)"
            />
            <Stat
              label="Replicas (last decision)"
              value={last?.replicas_after_decision ?? "—"}
              hint={last ? `${timeAgo(last.ts)} · mode ${last.mode ?? "?"}` : "no decisions yet"}
            />
            <Stat
              label="Event target"
              value={target ?? "—"}
              tone="violet"
              hint={ev.scaling_applies ? "floor in force now" : "floor not in force"}
            />
          </StatGrid>
        </div>

        {last && (
          <div className="space-y-2">
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-[10px] uppercase tracking-wide text-text-muted">Latest decision</span>
              <Badge tone={last.trigger === "event" ? "violet" : "muted"}>trigger: {last.trigger ?? "—"}</Badge>
              {last.event_id === ev.id && <Badge tone="violet">this event</Badge>}
            </div>
            <p className="text-sm text-text-muted font-mono leading-relaxed border-l-2 border-hairline pl-3">{last.reasoning}</p>
          </div>
        )}

        {ev.overlaps?.length > 0 && (
          <p className="text-[11px] font-mono text-warn border-l-2 border-warn/40 pl-3">
            Overlaps with {ev.overlaps.map((o) => `#${o.id} ${o.event_name}`).join(", ")} — the highest replica target applies.
          </p>
        )}
      </div>
    </Panel>
  );
}

// ---------------------------------------------------------------------------
// View
// ---------------------------------------------------------------------------
export default function EventsView({ ctx }) {
  const { selectedId, cluster, refreshMs } = ctx;
  const listFetcher = useCallback((s) => fetchEvents(selectedId, s), [selectedId]);
  const { data: events, error, refresh } = usePolling(listFetcher, selectedId, refreshMs || 15000, selectedId !== null);

  const [mode, setMode] = useState(null); // null | "new" | event object being edited
  const [openId, setOpenId] = useState(null);
  const [actionError, setActionError] = useState(null);

  const sorted = useMemo(() => events ?? [], [events]);
  const counts = useMemo(
    () => sorted.reduce((acc, e) => ({ ...acc, [e.status]: (acc[e.status] ?? 0) + 1 }), {}),
    [sorted],
  );

  const act = async (fn) => {
    setActionError(null);
    try {
      await fn();
      refresh();
    } catch (e) {
      setActionError(e.message);
    }
  };

  const onSaved = (saved) => {
    setMode(null);
    setOpenId(saved.id);
    refresh();
  };

  return (
    <div className="space-y-6">
      <StatGrid>
        <Stat label="Events" value={sorted.length} hint={`cluster ${cluster?.name ?? ""}`} />
        <Stat label="Preparing / active" value={(counts.preparing ?? 0) + (counts.active ?? 0)} tone="good" hint="replica floor in force" />
        <Stat label="Scheduled" value={counts.scheduled ?? 0} tone="accent" />
        <Stat label="Completed" value={counts.completed ?? 0} />
      </StatGrid>

      {actionError && <ErrorBanner>{actionError}</ErrorBanner>}

      {mode && (
        <EventForm
          key={mode === "new" ? "new" : mode.id}
          clusterId={selectedId}
          clusterName={cluster?.name ?? `#${selectedId}`}
          editing={mode === "new" ? null : mode}
          onSaved={onSaved}
          onCancel={() => setMode(null)}
        />
      )}

      <Panel
        title="Scheduled events"
        subtitle="planned spikes — capacity is raised before start_time; afterwards normal scaling resumes (no forced scale-down)"
        right={
          <button
            onClick={() => setMode("new")}
            className="rounded-md border border-accent/40 bg-accent/10 text-accent px-3 py-1 text-[11px] font-mono"
          >
            + new event
          </button>
        }
      >
        {error && !events && <ErrorBanner>{error.message}</ErrorBanner>}
        {events && sorted.length === 0 && <Empty>No events for this cluster yet. Create one to pre-scale before a known spike.</Empty>}
        {sorted.length > 0 && (
          <div className="overflow-x-auto -mx-1">
            <table className="w-full text-left text-xs font-mono">
              <thead>
                <tr className="text-[10px] uppercase tracking-wide text-text-muted border-b border-hairline">
                  <th className="py-2 px-1 font-normal">Event</th>
                  <th className="py-2 px-1 font-normal">Window</th>
                  <th className="py-2 px-1 font-normal">Status</th>
                  <th className="py-2 px-1 font-normal">Est. req/s</th>
                  <th className="py-2 px-1 font-normal">Basis</th>
                  <th className="py-2 px-1 font-normal">Target pods</th>
                  <th className="py-2 px-1 font-normal text-right">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-hairline">
                {sorted.map((e) => {
                  const terminal = e.status === "completed" || e.status === "cancelled";
                  const live = e.status === "preparing" || e.status === "active";
                  return (
                    <tr key={e.id} className="align-top">
                      <td className="py-2 px-1">
                        <button onClick={() => setOpenId(openId === e.id ? null : e.id)} className="text-left hover:text-accent">
                          #{e.id} {e.event_name}
                        </button>
                      </td>
                      <td className="py-2 px-1 whitespace-nowrap">{fmtWindow(e.start_time, e.end_time)}</td>
                      <td className="py-2 px-1">
                        <Badge tone={STATUS_TONE[e.status]}>{e.status}</Badge>
                      </td>
                      <td className="py-2 px-1 tabular-nums">{isNum(e.estimate?.peak_rate_rps) ? fmt(e.estimate.peak_rate_rps, 2) : "—"}</td>
                      <td className="py-2 px-1">{e.estimate ? <MethodBadge method={e.estimate.method} /> : "—"}</td>
                      <td className="py-2 px-1 tabular-nums">{e.estimate?.target_replicas ?? "—"}</td>
                      <td className="py-2 px-1">
                        <div className="flex flex-wrap justify-end gap-2 text-[11px]">
                          {!terminal && (
                            <button className="text-text-muted hover:text-accent" onClick={() => setMode(e)}>
                              edit
                            </button>
                          )}
                          {!terminal && (
                            <button className="text-text-muted hover:text-accent" onClick={() => act(() => setEventEnabled(e.id, !e.enabled))}>
                              {e.enabled ? "disable" : "enable"}
                            </button>
                          )}
                          {!terminal && (
                            <button
                              className="text-text-muted hover:text-bad"
                              onClick={() => window.confirm(`Cancel "${e.event_name}"? It will never scale again.`) && act(() => cancelEvent(e.id))}
                            >
                              cancel
                            </button>
                          )}
                          {!live && (
                            <button
                              className="text-text-muted hover:text-bad"
                              onClick={() => window.confirm(`Delete "${e.event_name}" permanently?`) && act(() => deleteEvent(e.id))}
                            >
                              delete
                            </button>
                          )}
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </Panel>

      {openId !== null && sorted.some((e) => e.id === openId) && <EventDetail eventId={openId} refreshMs={refreshMs} />}
    </div>
  );
}