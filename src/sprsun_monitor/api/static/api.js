/**
 * Thin fetch() client for the read-only Sprsun Phase 3 API.
 * Uses per-slot AbortController cancellation so tab/preset changes
 * immediately abort superseded in-flight requests.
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
   * Perform a GET request, cancelling any prior request in the same `slot`.
   * Returns `null` when superseded by an abort.
   *
   * @param {string} slot
   * @param {string} path
   * @param {Record<string, string | number | boolean | null | undefined>} [params]
   */
  async get(slot, path, params = {}) {
    this.abort(slot);
    const controller = new AbortController();
    this._controllers.set(slot, controller);

    const qs = new URLSearchParams();
    for (const [k, v] of Object.entries(params)) {
      if (v !== null && v !== undefined && v !== "") {
        qs.set(k, String(v));
      }
    }
    const query = qs.toString();
    const url = `${this.baseUrl}${path}${query ? `?${query}` : ""}`;

    try {
      const resp = await fetch(url, {
        method: "GET",
        headers: { Accept: "application/json" },
        signal: controller.signal,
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
      if (this._controllers.get(slot) === controller) {
        this._controllers.delete(slot);
      }
    }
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
}
