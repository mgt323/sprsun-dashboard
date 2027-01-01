/**
 * Thin fetch() client for the Sprsun API (GET telemetry + Phase 4b/4c control & calibration).
 * Uses per-slot AbortController cancellation so tab/preset changes immediately abort
 * superseded in-flight requests, while `slot = null` allows independent batch/modal calls.
 */

export class ApiError extends Error {
  constructor(status, detail, url) {
    super(detail || `HTTP ${status}`);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail || `HTTP ${status}`;
    this.url = url;
  }
}

export class ApiClient {
  constructor(baseUrl = "") {
    this.baseUrl = baseUrl;
    /** @type {Map<string, AbortController>} */
    this._controllers = new Map();
  }

  /**
   * Abort any in-flight request registered under `slot`.
   * @param {string} slot
   */
  abort(slot) {
    const prev = this._controllers.get(slot);
    if (prev) {
      prev.abort();
      this._controllers.delete(slot);
    }
  }

  /** Abort all tracked in-flight requests. */
  abortAll() {
    for (const ctrl of this._controllers.values()) {
      ctrl.abort();
    }
    this._controllers.clear();
  }

  /**
   * Perform an HTTP request.
   * When `slot` is non-null, any prior request in the same `slot` is aborted.
   * When `signal` is provided, aborting `signal` also cancels this request.
   * Returns `null` when aborted.
   *
   * @param {string} method
   * @param {string | null} slot
   * @param {string} path
   * @param {{ params?: Record<string, any>, body?: any, signal?: AbortSignal | null }} [opts]
   */
  async request(method, slot, path, { params = {}, body = undefined, signal = null } = {}) {
    let slotController = null;
    let effectiveSignal = signal || undefined;

    if (slot) {
      this.abort(slot);
      slotController = new AbortController();
      this._controllers.set(slot, slotController);
      if (signal) {
        if (signal.aborted) {
          slotController.abort();
        } else {
          signal.addEventListener("abort", () => slotController?.abort(), { once: true });
        }
      }
      effectiveSignal = slotController.signal;
    }

    const qs = new URLSearchParams();
    for (const [k, v] of Object.entries(params || {})) {
      if (v !== null && v !== undefined && v !== "") {
        qs.set(k, String(v));
      }
    }
    const query = qs.toString();
    const url = `${this.baseUrl}${path}${query ? `?${query}` : ""}`;

    const headers = { Accept: "application/json" };
    if (body !== undefined) {
      headers["Content-Type"] = "application/json";
    }

    try {
      const resp = await fetch(url, {
        method,
        headers,
        body: body !== undefined ? JSON.stringify(body) : undefined,
        signal: effectiveSignal,
      });
      if (!resp.ok) {
        let detail = resp.statusText || `HTTP ${resp.status}`;
        try {
          const errJson = await resp.json();
          if (errJson && typeof errJson.detail === "string") {
            detail = errJson.detail;
          } else if (errJson && errJson.detail) {
            detail = JSON.stringify(errJson.detail);
          }
        } catch {
          // Non-JSON error body; keep statusText
        }
        throw new ApiError(resp.status, detail, url);
      }
      return await resp.json();
    } catch (err) {
      if (err && err.name === "AbortError") {
        return null;
      }
      if (err instanceof ApiError) {
        throw err;
      }
      throw new ApiError(0, err?.message || "Network error", url);
    } finally {
      if (slot && slotController && this._controllers.get(slot) === slotController) {
        this._controllers.delete(slot);
      }
    }
  }

  /**
   * Perform a GET request, cancelling any prior request in the same `slot`.
   * Returns `null` when superseded by an abort.
   *
   * @param {string} slot
   * @param {string} path
   * @param {Record<string, string | number | boolean | null | undefined>} [params]
   */
  get(slot, path, params = {}) {
    return this.request("GET", slot, path, { params });
  }

  getHealth() {
    return this.get("health", "/health");
  }

  getMetadata() {
    return this.get("metadata", "/api/v1/metadata");
  }

  getCalibration() {
    return this.get("calibration", "/api/v1/calibration");
  }

  getLive({ model } = {}) {
    return this.get("live", "/api/v1/live", { model });
  }

  getWeatherForecast({ tz } = {}) {
    return this.get("weather-forecast", "/api/v1/weather", {
      include_forecast: true,
      forecast_hours: 48,
      tz,
    });
  }

  getTelemetry(params = {}, slot = "telemetry") {
    return this.get(slot, "/api/v1/telemetry", params);
  }

  getEnergy(params = {}, slot = "energy") {
    return this.get(slot, "/api/v1/energy", params);
  }

  getEnergyTemperatureProfile(params = {}, slot = "energy-profile") {
    return this.get(slot, "/api/v1/energy/temperature-profile", params);
  }

  getEnergyCalendar(params = {}, slot = "energy-calendar") {
    return this.get(slot, "/api/v1/energy/calendar", params);
  }

  getFouling(params = {}) {
    return this.get("fouling", "/api/v1/fouling", params);
  }

  getDiagnostics(params = {}) {
    return this.get("diagnostics", "/api/v1/diagnostics", params);
  }

  getConfigSnapshots(params = {}) {
    return this.get("snapshots", "/api/v1/config-snapshots", params);
  }

  getSettings() {
    return this.get("settings", "/api/v1/settings");
  }

  // Phase 4e read-only auxiliary LAN telemetry endpoints
  getAuxLive() {
    return this.get("aux-live", "/api/v1/aux/live");
  }

  getAuxHistory(params = {}, slot = "aux-history") {
    return this.get(slot, "/api/v1/aux/history", params);
  }

  // Phase 4b/4c control & calibration endpoints
  getControlStatus() {
    return this.get("control-status", "/api/v1/control/status");
  }

  previewControl(payload, { signal = null } = {}) {
    return this.request("POST", null, "/api/v1/control/preview", { body: payload, signal });
  }

  enqueueControlCommand(payload, { signal = null } = {}) {
    return this.request("POST", null, "/api/v1/control/commands", { body: payload, signal });
  }

  getControlCommands(params = {}) {
    return this.get("control-commands", "/api/v1/control/commands", params);
  }

  getControlCommand(commandId, { slot = null, signal = null } = {}) {
    return this.request(
      "GET",
      slot,
      `/api/v1/control/commands/${encodeURIComponent(commandId)}`,
      { signal }
    );
  }

  cancelControlCommand(commandId) {
    return this.request(
      "POST",
      null,
      `/api/v1/control/commands/${encodeURIComponent(commandId)}/cancel`
    );
  }

  getControlAudit(params = {}) {
    return this.get("control-audit", "/api/v1/control/audit", params);
  }

  updateCalibration(payload) {
    return this.request("PUT", null, "/api/v1/calibration", { body: payload });
  }
}
