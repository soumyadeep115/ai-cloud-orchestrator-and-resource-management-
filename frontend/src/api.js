const API_BASE = import.meta.env.VITE_API_BASE_URL || "http://localhost:8000";
// Only needed if EVENTS_API_KEY is set in backend/.env (protects POST/PATCH/DELETE on /scheduled-events).
const EVENTS_API_KEY = import.meta.env.VITE_EVENTS_API_KEY || "";
const REQUEST_TIMEOUT_MS = 20000;

export class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
  }
}

async function fetchWithTimeout(url, { signal, ...opts } = {}) {
  const controller = new AbortController();
  // Forward the caller's abort (a newer poll started / component unmounted)
  // as well as our own timeout, so requests can never pile up.
  if (signal) signal.addEventListener("abort", () => controller.abort());
  const timeoutId = setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
  try {
    return await fetch(url, { ...opts, signal: controller.signal });
  } finally {
    clearTimeout(timeoutId);
  }
}

// FastAPI returns `detail` as a string (HTTPException) or a list of {loc, msg} (validation errors).
export function formatDetail(detail) {
  if (!detail) return "";
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail
      .map((e) => {
        const field = Array.isArray(e.loc) ? e.loc.filter((x) => x !== "body").join(".") : "";
        return field ? `${field}: ${e.msg}` : e.msg;
      })
      .join("; ");
  }
  return JSON.stringify(detail);
}

async function request(method, path, { body, signal, write = false } = {}) {
  const headers = {};
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (write && EVENTS_API_KEY) headers["X-API-Key"] = EVENTS_API_KEY;
  const res = await fetchWithTimeout(`${API_BASE}${path}`, {
    method,
    signal,
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!res.ok) {
    let detail = "";
    try {
      detail = formatDetail((await res.json()).detail);
    } catch {
      /* body wasn't JSON */
    }
    throw new ApiError(`${method} ${path} failed: ${res.status}${detail ? ` — ${detail}` : ""}`, res.status);
  }
  if (res.status === 204) return null;
  return res.json();
}

const getJson = (path, signal) => request("GET", path, { signal });

export const fetchClusters = (signal) => getJson("/clusters", signal);

export const fetchClusterMetrics = (id, limit = 60, signal) =>
  getJson(`/clusters/${id}/metrics?limit=${limit}`, signal);

// Read-only: what would the orchestrator do right now? (commit=false)
export const fetchDecisionPreview = (id, signal) => getJson(`/clusters/${id}/decision`, signal);

export const fetchDecisions = (id, limit = 50, signal) =>
  getJson(`/clusters/${id}/decisions?limit=${limit}`, signal);

// NOTE: every call to /predict also logs a row in the `predictions` table.
export const fetchPrediction = (id, signal) => getJson(`/clusters/${id}/predict`, signal);

export const fetchHealth = (signal) => getJson("/health", signal);

export const fetchCostSummary = (id, minutes = 30, signal) =>
  getJson(`/clusters/${id}/cost?minutes=${minutes}`, signal);

// ---- Scheduled events --------------------------------------------------
export const fetchEvents = (clusterId, signal) =>
  getJson(`/scheduled-events${clusterId ? `?cluster_id=${clusterId}` : ""}`, signal);

export const fetchEvent = (id, signal) => getJson(`/scheduled-events/${id}`, signal);

// Estimate for unsaved form values. Nothing is stored or scaled.
export const previewEvent = (payload, eventId, signal) =>
  request("POST", `/scheduled-events/preview${eventId ? `?event_id=${eventId}` : ""}`, { body: payload, signal });

export const createEvent = (payload, allowPast = false) =>
  request("POST", `/scheduled-events${allowPast ? "?allow_past=true" : ""}`, { body: payload, write: true });

export const updateEvent = (id, payload, allowPast = false) =>
  request("PATCH", `/scheduled-events/${id}${allowPast ? "?allow_past=true" : ""}`, { body: payload, write: true });

export const setEventEnabled = (id, enabled) =>
  request("POST", `/scheduled-events/${id}/${enabled ? "enable" : "disable"}`, { write: true });

export const cancelEvent = (id) => request("POST", `/scheduled-events/${id}/cancel`, { write: true });

export const deleteEvent = (id) => request("DELETE", `/scheduled-events/${id}`, { write: true });