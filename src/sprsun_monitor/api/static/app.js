/**
 * Phase 3 Sprsun Dashboard state controller.
 * - Metadata-first bootstrap (/api/v1/metadata + /api/v1/calibration)
 * - 25 s incremental tail polling on 6h/24h raw presets with deduplication & fallback
 * - Active-circulation DHW tank-bleed highlight (B8 - B2 > 0.5 C && pump_output_pct > 0)
 * - AbortController cancellation on tab/preset/model switches
 */

import { ApiClient, ApiError } from "/static/api.js";
import { DashboardCharts, createTimeFormatter } from "/static/charts.js";

const PRESET_MS = {
  "6h": 6 * 3600 * 1000,
  "24h": 24 * 3600 * 1000,
  "7d": 7 * 86400 * 1000,
  "30d": 30 * 86400 * 1000,
  "90d": 90 * 86400 * 1000,
  season: 180 * 86400 * 1000,
};

const TAIL_RESYNC_GAP_MS = 10 * 60 * 1000;
const TODAY_ENERGY_REFRESH_MS = 5 * 60 * 1000;
const RAW_MAX_SPAN_MS = 48 * 3600 * 1000;

const OPERATING_STATE_LABELS = {
  heating: "Heating",
  defrost: "Defrost",
  standby: "Standby",
  shutdown: "Shutdown",
};

const api = new ApiClient();
const charts = new DashboardCharts();

const state = {
  metadata: null,
  calibration: null,
  tz: "Europe/Warsaw",
  fastIntervalMs: 25_000,
  activeTab: "overview",
  preset: "24h",
  customStart: null, // ISO string or null
  customEnd: null,
  model: "vi",
  telemetryRes: "auto",
  energyBucket: "auto",
  dailySigMetric: "total",
  energyProfileCache: null,
  foulingMinSamples: 10,
  snapshotReason: "",
  showRefrigerant: false,
  showStateBands: true,
  hideConstantBits: false,
  paused: false,
  telemetryCache: null, // Latest full/merged TelemetryResponse
  telemetryCacheKey: null,
  relaysCache: null,
  lastTelemetryTsMs: null,
  lastTailSyncWallMs: 0,
  lastLiveTs: null,
  lastTodayEnergyWallMs: 0,
  pollTimerId: null,
};

const $ = (id) => document.getElementById(id);

function showBanner(message, { isError = false } = {}) {
  const el = $("error-banner");
  const txt = $("error-banner-text");
  if (!el || !txt) return;
  txt.textContent = message;
  el.classList.remove("is-hidden");
  el.classList.toggle("is-error", isError);
}

function hideBanner() {
  const el = $("error-banner");
  if (el) el.classList.add("is-hidden");
}

function fmt(val, decimals = 1, unit = "") {
  if (val === null || val === undefined || Number.isNaN(val)) return "—";
  return `${Number(val).toFixed(decimals)}${unit ? ` ${unit}` : ""}`;
}

function formatAge(ageS) {
  if (ageS === null || ageS === undefined) return "no data";
  if (ageS < 60) return `${Math.round(ageS)}s ago`;
  if (ageS < 3600) return `${Math.round(ageS / 60)}m ago`;
  return `${(ageS / 3600).toFixed(1)}h ago`;
}

function buildWindowParams({ forFouling = false } = {}) {
  const params = { tz: state.tz };
  if (state.customStart) {
    params.start = state.customStart;
    if (state.customEnd) params.end = state.customEnd;
    return params;
  }
  if (forFouling && !["30d", "90d", "season"].includes(state.preset)) {
    params.preset = "season";
  } else {
    params.preset = state.preset;
  }
  return params;
}

function canTailPoll() {
  return (
    !state.paused &&
    !state.customStart &&
    (state.preset === "6h" || state.preset === "24h") &&
    (state.telemetryRes === "auto" || state.telemetryRes === "raw")
  );
}

/* ---------------- Live KPI Rendering ---------------- */

function buildTelemetryCacheKey(resolution) {
  const win = state.customStart
    ? `custom:${state.customStart}:${state.customEnd || ""}`
    : `preset:${state.preset}`;
  return `${win}|res:${resolution}|tz:${state.tz}`;
}

function effectiveRelayResolution() {
  if (state.telemetryRes !== "raw") {
    return state.telemetryRes;
  }
  if (state.customStart) {
    const startMs = Date.parse(state.customStart);
    const endMs = state.customEnd ? Date.parse(state.customEnd) : Date.now();
    if (!Number.isNaN(startMs) && !Number.isNaN(endMs) && endMs - startMs > RAW_MAX_SPAN_MS) {
      return "auto";
    }
    return "raw";
  }
  const presetMs = PRESET_MS[state.preset] || PRESET_MS["24h"];
  return presetMs > RAW_MAX_SPAN_MS ? "auto" : "raw";
}

function setActuatorPill(id, label, active, { isDefrost = false } = {}) {
  const el = $(id);
  if (!el) return;
  const txt = el.querySelector(".act-text");
  if (txt) txt.textContent = label;
  el.classList.toggle("is-on", Boolean(active) && !isDefrost);
  el.classList.toggle("is-defrost", Boolean(active) && isDefrost);
  el.classList.toggle("is-off", !active);
}

function renderLiveKpis(live) {
  const statePill = $("operating-state-pill");
  const pill = $("status-pill");
  const dhwCard = $("kpi-dhw");
  const modelBadge = $("kpi-model-badge");
  const b8Val = $("kpi-b8-val");
  const dhwTrend = $("kpi-dhw-trend");
  const b3Sub = $("kpi-b3-sub");
  if (modelBadge) modelBadge.textContent = state.model.toUpperCase();

  if (!live || !live.has_data) {
    state.lastLiveTs = null;
    if (statePill) {
      statePill.textContent = "Offline";
      statePill.className = "pill pill-state-offline";
    }
    if (pill) {
      pill.textContent = "No telemetry yet";
      pill.className = "pill pill-warn";
    }
    $("kpi-b2-b1").textContent = "—";
    $("kpi-delta-t").textContent = "ΔT: —";
    if (b8Val) b8Val.textContent = "—";
    if (dhwTrend) {
      dhwTrend.textContent = "";
      dhwTrend.className = "kpi-trend";
    }
    $("kpi-b8-minus-b2").textContent = "B8 − B2: —";
    $("kpi-b3").textContent = "—";
    if (b3Sub) b3Sub.textContent = "Coil B9: —";
    $("kpi-total-w").textContent = "—";
    if (dhwCard) dhwCard.classList.remove("kpi-warn");

    setActuatorPill("pill-comp", "Compressor: —", false);
    setActuatorPill("pill-pump", "Pump CO: —", false);
    setActuatorPill("pill-fan", "Outdoor Fan: —", false);
    setActuatorPill("pill-d03", "4-Way Valve (D03): —", false);
    setActuatorPill("pill-d06", "Crankcase (D06): —", false);
    setActuatorPill("pill-d05", "Chassis (D05): —", false);

    [
      "tech-b4",
      "tech-b5",
      "tech-b6",
      "tech-b7",
      "tech-b9",
      "tech-evap",
      "tech-sh-suction",
      "tech-sh-discharge",
      "tech-eev-main",
      "tech-eev-evi",
      "tech-unit-status",
      "tech-power-breakdown",
    ].forEach((id) => {
      const el = $(id);
      if (el) el.textContent = "—";
    });
    return;
  }

  state.lastLiveTs = !live.is_stale && live.ts ? live.ts : null;

  const opState = live.operating_state || null;
  if (statePill) {
    const label = opState && OPERATING_STATE_LABELS[opState] ? OPERATING_STATE_LABELS[opState] : "Offline";
    const cls = opState && OPERATING_STATE_LABELS[opState] ? `pill-state-${opState}` : "pill-state-offline";
    statePill.textContent = label;
    statePill.className = `pill ${cls}`;
  }

  if (pill) {
    const ageLabel = formatAge(live.sample_age_s);
    pill.textContent = live.is_stale ? `Stale • ${ageLabel}` : `Live • ${ageLabel}`;
    pill.className = `pill ${live.is_stale ? "pill-warn" : "pill-ok"}`;
  }

  const t = live.temperatures || {};
  const p = live.pressures || {};
  const a = live.actuators || {};
  const pw = live.power_w || {};
  const fc02 = live.fc02 || {};
  const cand = live.candidates || {};

  $("kpi-b2-b1").textContent = `${fmt(t.outlet_temp_c, 1, "°C")} / ${fmt(t.inlet_temp_c, 1, "°C")}`;
  $("kpi-delta-t").textContent = `ΔT: ${fmt(t.delta_t_c, 1, "K")}`;

  // Highlight B8 - B2 > 0.5 C tank-bleed ONLY when circulation is active (pump_output_pct > 0)
  const pumpActive = a.pump_output_pct !== null && a.pump_output_pct !== undefined && a.pump_output_pct > 0;
  const isTankBleed =
    pumpActive &&
    t.dhw_minus_outlet_c !== null &&
    t.dhw_minus_outlet_c !== undefined &&
    t.dhw_minus_outlet_c > 0.5;

  if (b8Val) b8Val.textContent = fmt(t.hot_water_temp_c, 1, "°C");
  if (dhwTrend) {
    const slope = live.dhw_trend_c_per_h;
    if (slope === null || slope === undefined || Number.isNaN(slope)) {
      dhwTrend.textContent = "";
      dhwTrend.className = "kpi-trend";
    } else {
      const sign = slope > 0 ? "+" : "";
      const arrow = slope > 0.05 ? "↑" : slope < -0.05 ? "↓" : "→";
      dhwTrend.textContent = `${arrow} ${sign}${Number(slope).toFixed(2)} °C/h`;
      dhwTrend.className = `kpi-trend ${slope > 0.05 ? "trend-up" : slope < -0.05 ? "trend-down" : "trend-flat"}`;
    }
  }
  const bleedNote = isTankBleed
    ? " • Tank bleed into CO"
    : !pumpActive && t.dhw_minus_outlet_c !== null && t.dhw_minus_outlet_c !== undefined && t.dhw_minus_outlet_c > 0.5
      ? " • Pump OFF"
      : "";
  $("kpi-b8-minus-b2").textContent = `B8 − B2: ${fmt(t.dhw_minus_outlet_c, 1, "K")}${bleedNote}`;
  if (dhwCard) {
    dhwCard.classList.toggle("kpi-warn", isTankBleed);
  }

  $("kpi-b3").textContent = fmt(t.outdoor_temp_c, 1, "°C");
  if (b3Sub) {
    if (opState === "defrost") {
      b3Sub.innerHTML = `<span class="kpi-soak-note">defrost soak</span> • Coil B9: ${fmt(t.coil_temp_c, 1, "°C")}`;
    } else {
      b3Sub.textContent = `Coil B9: ${fmt(t.coil_temp_c, 1, "°C")}`;
    }
  }

  const useVi = state.model === "vi";
  const totalW = useVi ? pw.total_w_vi : pw.total_w_direct;
  const compW = useVi ? pw.comp_w_vi : pw.comp_w_direct;
  const heatersW = (pw.chassis_heater_w || 0) + (pw.crank_heater_w || 0) + (pw.backup_heater_w || 0);
  $("kpi-total-w").textContent = fmt(totalW, 0, "W");

  // 6-pill live actuator strip
  const compActive = a.comp_act_speed_rps !== null && a.comp_act_speed_rps !== undefined && a.comp_act_speed_rps > 0;
  const fanActive = a.fan_rpm !== null && a.fan_rpm !== undefined && a.fan_rpm > 0;
  const d03Active = fc02.do3_four_way_valve_candidate === true;
  const d06Active = fc02.do6_crank_heater === true;
  const d05Active = fc02.do5_chassis_heater_candidate === true;

  setActuatorPill(
    "pill-comp",
    `Compressor: ${compActive ? fmt(a.comp_act_speed_rps, 1, "rps") : "OFF"}`,
    compActive
  );
  setActuatorPill(
    "pill-pump",
    `Pump CO: ${pumpActive ? fmt(pw.pump_w, 0, "W") : "OFF"}`,
    pumpActive
  );
  setActuatorPill(
    "pill-fan",
    `Outdoor Fan: ${fanActive ? fmt(a.fan_rpm, 0, "rpm") : "OFF"}`,
    fanActive
  );
  setActuatorPill(
    "pill-d03",
    `4-Way Valve (D03): ${d03Active ? "ON (Defrost)" : fc02.do3_four_way_valve_candidate === false ? "OFF" : "—"}`,
    d03Active,
    { isDefrost: true }
  );
  setActuatorPill(
    "pill-d06",
    `Crankcase (D06): ${d06Active ? "ON" : fc02.do6_crank_heater === false ? "OFF" : "—"}`,
    d06Active
  );
  setActuatorPill(
    "pill-d05",
    `Chassis (D05): ${d05Active ? "ON" : fc02.do5_chassis_heater_candidate === false ? "OFF" : "—"}`,
    d05Active
  );

  // Native <details> technical drawer readouts
  $("tech-b4").textContent = fmt(t.discharge_gas_temp_c, 1, "°C");
  $("tech-b5").textContent = fmt(t.suction_gas_temp_c, 1, "°C");
  $("tech-b6").textContent = fmt(p.discharge_pressure_bar, 1, "bar");
  $("tech-b7").textContent = fmt(p.suction_pressure_bar, 1, "bar");
  $("tech-b9").textContent = fmt(t.coil_temp_c, 1, "°C");
  $("tech-evap").textContent = fmt(t.evaporation_temp_c, 1, "°C");
  $("tech-sh-suction").textContent = fmt(t.suction_superheat_k, 1, "K");
  $("tech-sh-discharge").textContent = fmt(cand.drive_temp_candidate, 1, "K");
  $("tech-eev-main").textContent = fmt(cand.unknown_eev_or_ctrl_207, 0, "steps");
  $("tech-eev-evi").textContent = fmt(cand.unknown_eev_or_ctrl_309, 0, "steps");
  $("tech-unit-status").textContent =
    cand.unit_status_candidate !== undefined && cand.unit_status_candidate !== null
      ? String(cand.unit_status_candidate)
      : "—";
  $("tech-power-breakdown").textContent =
    `Comp ${fmt(compW, 0, "W")} • Fan ${fmt(pw.fan_w, 0, "W")} • Pump ${fmt(pw.pump_w, 0, "W")} • Heaters ${fmt(heatersW, 0, "W")} • Standby ${fmt(pw.standby_w, 0, "W")}`;
}

async function fetchTodayEnergy() {
  const el = $("kpi-today-kwh");
  const anchorDate = state.lastLiveTs ? new Date(state.lastLiveTs) : new Date();
  const localDay = new Intl.DateTimeFormat("en-CA", {
    timeZone: state.tz,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(anchorDate);
  const startLocal = `${localDay}T00:00:00`;

  try {
    const energy = await api.getEnergy(
      {
        start: startLocal,
        bucket: "raw",
        model: state.model,
        tz: state.tz,
      },
      "today-energy"
    );
    if (!energy) return; // Aborted
    const tot = energy.totals || {};
    const kwh = energy.model === "vi" ? tot.total_kwh_vi : tot.total_kwh_direct;
    if (el) el.textContent = `Today: ${fmt(kwh, 2, "kWh")}`;
    state.lastTodayEnergyWallMs = Date.now();
  } catch (err) {
    if (err instanceof ApiError && err.status === 422) {
      if (el) el.textContent = "Today: 0.00 kWh";
      state.lastTodayEnergyWallMs = Date.now();
    } else if (el) {
      el.textContent = "Today: —";
    }
  }
}

/* ---------------- Overview Telemetry & Incremental Tail Merge ---------------- */

function mergeTailTelemetry(base, delta, windowMs) {
  if (!base || base.resolution !== "raw" || delta.resolution !== "raw") {
    return delta;
  }
  const lastTsMs =
    base.ts.length > 0 ? Date.parse(base.ts[base.ts.length - 1]) : -Infinity;

  const newIndices = [];
  for (let i = 0; i < delta.ts.length; i += 1) {
    if (Date.parse(delta.ts[i]) > lastTsMs) {
      newIndices.push(i);
    }
  }
  if (newIndices.length === 0) {
    return base;
  }

  const mergedTs = [...base.ts];
  const mergedGap = [...(base.gap_capped || [])];
  for (const idx of newIndices) {
    mergedTs.push(delta.ts[idx]);
    mergedGap.push(Boolean(delta.gap_capped?.[idx]));
  }

  const mergedSeries = {};
  for (const [k, arr] of Object.entries(base.series)) {
    if (!Array.isArray(arr)) {
      mergedSeries[k] = arr;
      continue;
    }
    const next = [...arr];
    const deltaArr = delta.series?.[k];
    for (const idx of newIndices) {
      next.push(Array.isArray(deltaArr) ? deltaArr[idx] : null);
    }
    mergedSeries[k] = next;
  }

  const mergedBits = {};
  for (const [bitKey, bitObj] of Object.entries(base.relays?.bits || {})) {
    const nextVals = [...(bitObj.values || [])];
    const deltaVals = delta.relays?.bits?.[bitKey]?.values || [];
    for (const idx of newIndices) {
      nextVals.push(deltaVals[idx] ?? null);
    }
    mergedBits[bitKey] = { values: nextVals };
  }

  // Trim points older than window start anchored on latest timestamp
  const newestMs = Date.parse(mergedTs[mergedTs.length - 1]);
  const cutoffMs = newestMs - windowMs;
  let trimCount = 0;
  while (trimCount < mergedTs.length && Date.parse(mergedTs[trimCount]) < cutoffMs) {
    trimCount += 1;
  }

  if (trimCount > 0) {
    mergedTs.splice(0, trimCount);
    mergedGap.splice(0, trimCount);
    for (const arr of Object.values(mergedSeries)) {
      if (Array.isArray(arr)) arr.splice(0, trimCount);
    }
    for (const bitObj of Object.values(mergedBits)) {
      if (Array.isArray(bitObj.values)) bitObj.values.splice(0, trimCount);
    }
  }

  return {
    ...base,
    end: delta.end,
    sample_count: mergedTs.length,
    ts: mergedTs,
    gap_capped: mergedGap,
    series: mergedSeries,
    relays: { mode: "stepped", bits: mergedBits },
  };
}

function updateOverviewBadges(telemetry) {
  const resBadge = $("telemetry-res-badge");
  if (resBadge) resBadge.textContent = `${telemetry.resolution} (${telemetry.sample_count} pts)`;
  const candBadge = $("candidate-overlay-badge");
  if (candBadge) {
    candBadge.classList.toggle("is-hidden", telemetry.resolution !== "raw");
  }
}

function updateRelaysBadge(telemetry) {
  const modeBadge = $("relays-mode-badge");
  if (modeBadge && telemetry) {
    modeBadge.textContent = telemetry.relays?.mode === "duty_cycle" ? "duty cycle %" : "stepped 0/1";
  }
}

async function fetchFullOverview({ resetZoom = false } = {}) {
  if (resetZoom) charts.resetZoom();
  const params = {
    ...buildWindowParams(),
    resolution: state.telemetryRes,
    model: state.model,
  };
  const telemetry = await api.getTelemetry(params, "telemetry");
  if (!telemetry) return; // Aborted

  state.telemetryCache = telemetry;
  state.telemetryCacheKey = buildTelemetryCacheKey(state.telemetryRes);
  state.lastTelemetryTsMs =
    telemetry.ts.length > 0 ? Date.parse(telemetry.ts[telemetry.ts.length - 1]) : null;
  state.lastTailSyncWallMs = Date.now();

  updateOverviewBadges(telemetry);
  charts.renderOverview(telemetry, state.metadata, {
    showRefrigerant: state.showRefrigerant,
    showStateBands: state.showStateBands,
    preserveZoom: !resetZoom,
    tz: state.tz,
  });
}

async function pollLiveAndTail() {
  // Always pass selected model on /api/v1/live
  try {
    const live = await api.getLive({ model: state.model });
    if (live) {
      renderLiveKpis(live);
    }
  } catch (err) {
    if (err instanceof ApiError) {
      showBanner(`Live update failed (${err.status || "network"}): ${err.detail}`, { isError: true });
    }
  }

  if (
    !state.paused &&
    document.visibilityState === "visible" &&
    Date.now() - state.lastTodayEnergyWallMs >= TODAY_ENERGY_REFRESH_MS
  ) {
    fetchTodayEnergy();
  }

  if (state.activeTab !== "overview" || !canTailPoll()) {
    return;
  }

  const elapsedSinceSync = Date.now() - state.lastTailSyncWallMs;
  if (
    state.lastTelemetryTsMs === null ||
    !state.telemetryCache ||
    state.telemetryCache.resolution !== "raw" ||
    elapsedSinceSync > TAIL_RESYNC_GAP_MS
  ) {
    try {
      await fetchFullOverview({ resetZoom: false });
      hideBanner();
    } catch (err) {
      if (err instanceof ApiError) {
        showBanner(`Telemetry resync failed (${err.status || "network"}): ${err.detail}`, { isError: true });
      }
    }
    return;
  }

  // start = last_ts - 1 s (omitting end), always passing model & tz; fallback to full on 422
  const startIso = new Date(state.lastTelemetryTsMs - 1000).toISOString();
  try {
    const delta = await api.getTelemetry(
      {
        start: startIso,
        resolution: "raw",
        model: state.model,
        tz: state.tz,
      },
      "telemetry-tail"
    );
    if (!delta) return; // Aborted

    const windowMs = PRESET_MS[state.preset] || PRESET_MS["24h"];
    const merged = mergeTailTelemetry(state.telemetryCache, delta, windowMs);
    state.telemetryCache = merged;
    state.lastTelemetryTsMs =
      merged.ts.length > 0 ? Date.parse(merged.ts[merged.ts.length - 1]) : null;
    state.lastTailSyncWallMs = Date.now();

    updateOverviewBadges(merged);
    charts.renderOverview(merged, state.metadata, {
      showRefrigerant: state.showRefrigerant,
      showStateBands: state.showStateBands,
      preserveZoom: true,
      tz: state.tz,
    });
    hideBanner();
  } catch (err) {
    if (err instanceof ApiError && err.status === 422) {
      // Fallback to full preset fetch on 422
      try {
        await fetchFullOverview({ resetZoom: false });
        hideBanner();
      } catch (fallbackErr) {
        if (fallbackErr instanceof ApiError) {
          showBanner(`Telemetry refresh failed: ${fallbackErr.detail}`, { isError: true });
        }
      }
    } else if (err instanceof ApiError) {
      showBanner(`Tail poll failed (${err.status || "network"}): ${err.detail}`, { isError: true });
    }
  }
}

/* ---------------- Energy, Fouling & Diagnostics Tabs ---------------- */

function renderDailySignatureOnly() {
  const profile = state.energyProfileCache;
  if (!profile) return;
  const { fit, completeCount, spreadC } = charts.renderDailyEnergySignature(profile, {
    tz: state.tz,
    metric: state.dailySigMetric,
  });
  const statusEl = $("daily-sig-status");
  if (!statusEl) return;
  statusEl.classList.remove("is-hidden", "badge-fit-ok");
  if (fit !== null) {
    const sign = fit.slope > 0 ? "+" : "";
    statusEl.textContent = `Slope: ${sign}${fit.slope.toFixed(2)} kWh/°C • R² ${fit.r2.toFixed(2)}`;
    statusEl.classList.add("badge-fit-ok");
  } else {
    statusEl.textContent = `Collecting baseline: ${completeCount}/5 complete days • ${spreadC.toFixed(1)}/4.0 °C spread (fit unlocks at ≥5d & ≥4 °C)`;
  }
}

function renderEnergyProfileCharts(profile) {
  state.energyProfileCache = profile;
  const bucketBadge = $("active-power-bucket-badge");
  if (bucketBadge) {
    bucketBadge.textContent = `${profile.bucket_size} (${profile.active_power.length} pts)`;
  }
  const activeNote = $("active-power-note");
  if (activeNote) {
    activeNote.textContent = `Active heating buckets (${profile.bucket_size}, defrost + 3 min soak excluded) • Color = Return B1 (°C)`;
  }
  const dailyNote = $("daily-sig-note");
  if (dailyNote) {
    const expanded = Date.parse(profile.daily_start) < Date.parse(profile.start);
    dailyNote.textContent = expanded
      ? "Local-day kWh vs. clean daily avg B3 (last 30d window)"
      : "Local-day kWh vs. clean daily avg B3";
  }

  charts.renderActivePowerVsOutdoor(profile, { tz: state.tz });
  renderDailySignatureOnly();
}

async function fetchEnergyTab() {
  const winParams = buildWindowParams();
  const [energyRes, profileRes] = await Promise.allSettled([
    api.getEnergy({ ...winParams, bucket: state.energyBucket, model: state.model }),
    api.getEnergyTemperatureProfile({ ...winParams, model: state.model }),
  ]);

  const energy = energyRes.status === "fulfilled" ? energyRes.value : null;
  if (energy) {
    const useVi = energy.model === "vi";
    const tot = energy.totals;
    const totalKwh = useVi ? tot.total_kwh_vi : tot.total_kwh_direct;
    const compKwh = useVi ? tot.comp_kwh_vi : tot.comp_kwh_direct;
    const auxKwh = tot.fan_kwh + tot.pump_kwh;
    const heatStbyKwh =
      tot.chassis_heater_kwh + tot.crank_heater_kwh + tot.backup_heater_kwh + tot.standby_kwh;

    $("en-total").textContent = fmt(totalKwh, 2, "kWh");
    $("en-comp").textContent = `${fmt(compKwh, 2, "kWh")} (${energy.model.toUpperCase()})`;
    $("en-aux").textContent = fmt(auxKwh, 2, "kWh");
    $("en-heat-stby").textContent = fmt(heatStbyKwh, 2, "kWh");
    $("en-coverage").textContent = `${fmt(energy.coverage_pct, 1, "%")} (${fmt(energy.valid_hours, 1, "h")})`;
    $("en-run-gaps").textContent = `${fmt(energy.compressor_run_hours, 1, "h")} / ${energy.gap_capped_count} gaps`;

    charts.renderEnergy(energy, { tz: state.tz });
  }

  const profile = profileRes.status === "fulfilled" ? profileRes.value : null;
  if (profile) {
    renderEnergyProfileCharts(profile);
  } else {
    const statusEl = $("daily-sig-status");
    if (statusEl) statusEl.classList.add("is-hidden");
  }

  if (energyRes.status === "rejected" && energyRes.reason instanceof ApiError) {
    throw energyRes.reason;
  }
}

async function fetchFoulingTab() {
  const params = {
    ...buildWindowParams({ forFouling: true }),
    model: state.model,
    min_samples: state.foulingMinSamples,
  };
  const fouling = await api.getFouling(params);
  if (!fouling) return;
  charts.renderFouling(fouling, { tz: state.tz });
}

function renderErrorsTable(errors, fmtTime) {
  const tbody = $("table-errors")?.querySelector("tbody");
  if (!tbody) return;
  tbody.innerHTML = "";
  if (!errors || errors.length === 0) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 6;
    td.className = "empty-cell";
    td.textContent = "No poll errors or retries recorded in this window.";
    tr.appendChild(td);
    tbody.appendChild(tr);
    return;
  }
  for (const row of errors) {
    const tr = document.createElement("tr");
    const errEntries = Object.entries(row.errors || {})
      .map(([k, v]) => `${k}: ${v}`)
      .join("; ");
    const cells = [
      fmtTime.full(Date.parse(row.ts)),
      row.tier,
      row.ok ? "OK (retried)" : "FAILED",
      `${fmt(row.poll_latency_ms, 0, "ms")}`,
      String(row.recovered_retries),
      errEntries || "—",
    ];
    for (const txt of cells) {
      const td = document.createElement("td");
      td.textContent = txt;
      tr.appendChild(td);
    }
    tbody.appendChild(tr);
  }
}

function renderSnapshotsTable(items, fmtTime) {
  const tbody = $("table-snapshots")?.querySelector("tbody");
  if (!tbody) return;
  tbody.innerHTML = "";
  if (!items || items.length === 0) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 4;
    td.className = "empty-cell";
    td.textContent = "No slow-tier config snapshots recorded yet.";
    tr.appendChild(td);
    tbody.appendChild(tr);
    return;
  }

  for (const snap of items) {
    const tr = document.createElement("tr");
    const tdTime = document.createElement("td");
    tdTime.textContent = fmtTime.full(Date.parse(snap.ts));
    const tdReason = document.createElement("td");
    tdReason.textContent = snap.reason;
    const tdLat = document.createElement("td");
    tdLat.textContent = fmt(snap.poll_latency_ms, 0, "ms");

    const tdDiff = document.createElement("td");
    if (!snap.diff || snap.diff.length === 0) {
      tdDiff.textContent = snap.reason === "startup" ? "Baseline captured" : "No changes";
    } else {
      for (const d of snap.diff) {
        const chip = document.createElement("span");
        chip.className = "diff-chip";
        const label = d.key ? `${d.name} (${d.address_key})` : d.name;
        const unit = d.unit ? ` ${d.unit}` : "";
        const oldTxt = d.old_decoded !== null && d.old_decoded !== undefined ? `${d.old_decoded}${unit}` : "∅";
        const newTxt = d.new_decoded !== null && d.new_decoded !== undefined ? `${d.new_decoded}${unit}` : "∅";
        chip.textContent = `${label}: ${oldTxt} → ${newTxt}`;
        tdDiff.appendChild(chip);
      }
    }
    tr.append(tdTime, tdReason, tdLat, tdDiff);
    tbody.appendChild(tr);
  }
}

function renderCalibrationTable(cal, fmtTime) {
  const tbody = $("table-calibration")?.querySelector("tbody");
  const metaEl = $("calibration-meta");
  if (!tbody) return;
  tbody.innerHTML = "";
  if (!cal) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 4;
    td.className = "empty-cell";
    td.textContent = "Calibration unavailable.";
    tr.appendChild(td);
    tbody.appendChild(tr);
    return;
  }
  if (metaEl) {
    const updated = cal.updated_at ? fmtTime.full(Date.parse(cal.updated_at)) : "—";
    metaEl.textContent = `Active row "${cal.name}" • updated ${updated}${cal.notes ? ` • ${cal.notes}` : ""}`;
  }
  const pairs = [
    ["Default Model", cal.default_comp_model.toUpperCase(), "Inverter Efficiency", fmt(cal.inverter_efficiency, 3)],
    ["Motor Power Factor", fmt(cal.motor_pf, 3), "Inverter Overhead", fmt(cal.inverter_active_overhead_w, 1, "W")],
    ["Fan Idle / Max", `${fmt(cal.fan_idle_w, 1)} / ${fmt(cal.fan_max_w, 1)} W`, "Fan Reference RPM", fmt(cal.fan_ref_rpm, 0, "rpm")],
    ["Pump Min / Var", `${fmt(cal.pump_min_w, 1)} / ${fmt(cal.pump_var_w, 1)} W`, "Standby Electronics", fmt(cal.standby_w, 1, "W")],
    ["Chassis Heater (D05)", fmt(cal.chassis_heater_w, 1, "W"), "Crankcase Heater (D06)", fmt(cal.crank_heater_w, 1, "W")],
    ["Backup Heater (D09)", fmt(cal.backup_heater_w, 1, "W"), "Profile Name", cal.name],
  ];
  for (const [k1, v1, k2, v2] of pairs) {
    const tr = document.createElement("tr");
    for (const txt of [k1, v1, k2, v2]) {
      const td = document.createElement("td");
      td.textContent = txt;
      tr.appendChild(td);
    }
    tbody.appendChild(tr);
  }
}

async function fetchDiagnosticsTab() {
  const fmtTime = createTimeFormatter(state.tz);
  const relayRes = effectiveRelayResolution();
  const relayCacheKey = buildTelemetryCacheKey(relayRes);
  const reuseCache =
    state.telemetryCache && state.telemetryCacheKey === relayCacheKey;

  const relaysPromise = reuseCache
    ? Promise.resolve(state.telemetryCache)
    : api
        .getTelemetry(
          {
            ...buildWindowParams(),
            resolution: relayRes,
            model: state.model,
          },
          "diagnostics-relays"
        )
        .catch(() => null);

  const [diagRes, snapsRes, calRes, relaysRes] = await Promise.allSettled([
    api.getDiagnostics({ ...buildWindowParams(), bucket: "auto", error_limit: 50 }),
    api.getConfigSnapshots({ limit: 30, reason: state.snapshotReason || undefined }),
    api.getCalibration(),
    relaysPromise,
  ]);

  const diag = diagRes.status === "fulfilled" ? diagRes.value : null;
  const snaps = snapsRes.status === "fulfilled" ? snapsRes.value : null;
  const cal = calRes.status === "fulfilled" && calRes.value ? calRes.value : state.calibration;
  const relayTelemetry = relaysRes.status === "fulfilled" ? relaysRes.value : null;

  if (diag) {
    const f = diag.summary.fast;
    const s = diag.summary.slow;
    $("diag-bucket-badge").textContent = diag.bucket;
    $("diag-fast-ok").textContent =
      f.ok_rate_pct !== null ? `${fmt(f.ok_rate_pct, 1, "%")} (${f.ok_cycles}/${f.total_cycles})` : "No cycles";
    $("diag-fast-lat").textContent =
      f.p50_latency_ms !== null
        ? `${fmt(f.p50_latency_ms, 0)} / ${fmt(f.p95_latency_ms, 0)} / ${fmt(f.max_latency_ms, 0)} ms`
        : "—";
    $("diag-fast-err").textContent = `${f.total_recovered_retries} retries / ${f.total_errors} errs`;
    $("diag-slow-ok").textContent =
      s.ok_rate_pct !== null ? `${fmt(s.ok_rate_pct, 1, "%")} (${s.ok_cycles}/${s.total_cycles})` : "No cycles";
    $("diag-slow-lat").textContent =
      s.p50_latency_ms !== null ? `${fmt(s.p50_latency_ms, 0)} / ${fmt(s.max_latency_ms, 0)} ms` : "—";

    charts.renderDiagnostics(diag, { tz: state.tz });
    renderErrorsTable(diag.recent_errors, fmtTime);
  }

  if (relayTelemetry) {
    state.relaysCache = relayTelemetry;
    updateRelaysBadge(relayTelemetry);
    charts.renderRelays(relayTelemetry, state.metadata, {
      hideConstantBits: state.hideConstantBits,
      tz: state.tz,
    });
  }

  if (snaps) {
    renderSnapshotsTable(snaps.items, fmtTime);
  }
  if (cal) {
    state.calibration = cal;
    renderCalibrationTable(cal, fmtTime);
  }

  if (diagRes.status === "rejected" && diagRes.reason instanceof ApiError) {
    throw diagRes.reason;
  }
}

/* ---------------- Active Tab Orchestration ---------------- */

async function loadActiveTab({ resetZoom = false } = {}) {
  api.abort("telemetry");
  api.abort("telemetry-tail");
  api.abort("diagnostics-relays");
  api.abort("energy");
  api.abort("energy-profile");
  api.abort("fouling");
  api.abort("diagnostics");
  api.abort("snapshots");

  try {
    if (state.activeTab === "overview") {
      await fetchFullOverview({ resetZoom });
    } else if (state.activeTab === "energy") {
      await fetchEnergyTab();
    } else if (state.activeTab === "fouling") {
      await fetchFoulingTab();
    } else if (state.activeTab === "diagnostics") {
      await fetchDiagnosticsTab();
    }
    hideBanner();
  } catch (err) {
    if (err instanceof ApiError) {
      showBanner(`Request failed (${err.status || "network"}): ${err.detail}`, { isError: true });
    }
  }
}

function setActiveTab(tab) {
  state.activeTab = tab;
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    const active = btn.dataset.tab === tab;
    btn.classList.toggle("is-active", active);
    btn.setAttribute("aria-selected", String(active));
    btn.setAttribute("tabindex", active ? "0" : "-1");
    if (active) {
      btn.scrollIntoView?.({ block: "nearest", inline: "nearest" });
    }
  });
  document.querySelectorAll(".tab-panel").forEach((panel) => {
    panel.hidden = panel.id !== `panel-${tab}`;
  });
  loadActiveTab({ resetZoom: false }).then(() => {
    requestAnimationFrame(() => charts.resizeAll());
  });
}

function setModel(model) {
  state.model = model;
  document.querySelectorAll("#model-group .btn-seg").forEach((btn) => {
    btn.classList.toggle("is-active", btn.dataset.model === model);
  });
  // Refresh live KPIs + Today kWh + active tab so VI/Direct never mix
  api
    .getLive({ model: state.model })
    .then((live) => {
      if (live) renderLiveKpis(live);
    })
    .catch(() => {});
  fetchTodayEnergy();
  loadActiveTab({ resetZoom: false });
}

function setPreset(preset) {
  state.preset = preset;
  state.customStart = null;
  state.customEnd = null;
  $("custom-start").value = "";
  $("custom-end").value = "";
  document.querySelectorAll("#preset-group .btn-seg").forEach((btn) => {
    btn.classList.toggle("is-active", btn.dataset.preset === preset);
  });
  loadActiveTab({ resetZoom: true });
}

function startPollingTimer() {
  if (state.pollTimerId !== null) {
    clearInterval(state.pollTimerId);
  }
  state.pollTimerId = setInterval(() => {
    if (document.visibilityState !== "visible" || state.paused) {
      return;
    }
    pollLiveAndTail();
  }, state.fastIntervalMs);
}

/* ---------------- Event Binding & Bootstrap ---------------- */

function bindEvents() {
  $("error-banner-close")?.addEventListener("click", hideBanner);

  $("preset-group")?.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-preset]");
    if (!btn) return;
    setPreset(btn.dataset.preset);
  });

  $("model-group")?.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-model]");
    if (!btn) return;
    setModel(btn.dataset.model);
  });

  $("custom-range-form")?.addEventListener("submit", (e) => {
    e.preventDefault();
    const startVal = $("custom-start").value;
    const endVal = $("custom-end").value;
    if (!startVal) {
      showBanner("Select a start date/time for a custom range.");
      return;
    }
    state.customStart = startVal;
    state.customEnd = endVal || null;
    document.querySelectorAll("#preset-group .btn-seg").forEach((btn) => {
      btn.classList.remove("is-active");
    });
    loadActiveTab({ resetZoom: true });
  });

  $("pause-btn")?.addEventListener("click", () => {
    state.paused = !state.paused;
    const btn = $("pause-btn");
    btn.textContent = state.paused ? "Resume" : "Pause";
    btn.setAttribute("aria-pressed", String(state.paused));
    btn.classList.toggle("is-paused", state.paused);
    if (!state.paused) {
      pollLiveAndTail();
    }
  });

  $("refresh-btn")?.addEventListener("click", () => {
    api
      .getLive({ model: state.model })
      .then((live) => {
        if (live) renderLiveKpis(live);
      })
      .catch(() => {});
    fetchTodayEnergy();
    loadActiveTab({ resetZoom: false });
  });

  const tabBtns = Array.from(document.querySelectorAll(".tab-btn"));
  tabBtns.forEach((btn, idx) => {
    btn.addEventListener("click", () => setActiveTab(btn.dataset.tab));
    btn.addEventListener("keydown", (e) => {
      let targetIdx = null;
      if (e.key === "ArrowRight") {
        targetIdx = (idx + 1) % tabBtns.length;
      } else if (e.key === "ArrowLeft") {
        targetIdx = (idx - 1 + tabBtns.length) % tabBtns.length;
      } else if (e.key === "Home") {
        targetIdx = 0;
      } else if (e.key === "End") {
        targetIdx = tabBtns.length - 1;
      } else if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        setActiveTab(btn.dataset.tab);
        return;
      }
      if (targetIdx !== null) {
        e.preventDefault();
        tabBtns.forEach((b, j) => b.setAttribute("tabindex", j === targetIdx ? "0" : "-1"));
        tabBtns[targetIdx].focus();
      }
    });
  });

  $("telemetry-res-select")?.addEventListener("change", (e) => {
    state.telemetryRes = e.target.value;
    loadActiveTab({ resetZoom: false });
  });

  $("toggle-state-bands")?.addEventListener("change", (e) => {
    state.showStateBands = e.target.checked;
    if (state.telemetryCache) {
      charts.renderOverview(state.telemetryCache, state.metadata, {
        showRefrigerant: state.showRefrigerant,
        showStateBands: state.showStateBands,
        preserveZoom: true,
        tz: state.tz,
      });
    }
  });

  $("toggle-refrigerant")?.addEventListener("change", (e) => {
    state.showRefrigerant = e.target.checked;
    if (state.telemetryCache) {
      charts.renderOverview(state.telemetryCache, state.metadata, {
        showRefrigerant: state.showRefrigerant,
        showStateBands: state.showStateBands,
        preserveZoom: true,
        tz: state.tz,
      });
    }
  });

  $("toggle-hide-constant")?.addEventListener("change", (e) => {
    state.hideConstantBits = e.target.checked;
    if (state.relaysCache) {
      charts.renderRelays(state.relaysCache, state.metadata, {
        hideConstantBits: state.hideConstantBits,
        tz: state.tz,
      });
    }
  });

  $("energy-bucket-select")?.addEventListener("change", (e) => {
    state.energyBucket = e.target.value;
    if (state.activeTab === "energy") loadActiveTab();
  });

  $("daily-sig-metric-group")?.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-sig-metric]");
    if (!btn) return;
    state.dailySigMetric = btn.dataset.sigMetric;
    document.querySelectorAll("#daily-sig-metric-group .btn-seg").forEach((b) => {
      b.classList.toggle("is-active", b.dataset.sigMetric === state.dailySigMetric);
    });
    renderDailySignatureOnly();
  });

  $("fouling-min-samples")?.addEventListener("change", (e) => {
    const n = Math.max(1, Math.min(500, Number(e.target.value) || 10));
    state.foulingMinSamples = n;
    e.target.value = String(n);
    if (state.activeTab === "fouling") loadActiveTab();
  });

  $("snapshot-reason-select")?.addEventListener("change", (e) => {
    state.snapshotReason = e.target.value;
    if (state.activeTab === "diagnostics") loadActiveTab();
  });

  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible" && !state.paused) {
      pollLiveAndTail();
    }
  });

  window.matchMedia?.("(prefers-color-scheme: dark)")?.addEventListener("change", () => {
    if (state.activeTab === "overview" && state.telemetryCache) {
      charts.renderOverview(state.telemetryCache, state.metadata, {
        showRefrigerant: state.showRefrigerant,
        showStateBands: state.showStateBands,
        preserveZoom: true,
        tz: state.tz,
      });
    } else {
      loadActiveTab({ resetZoom: false });
    }
  });
}

async function bootstrap() {
  bindEvents();

  let calWarning = null;
  const [metaResult, calResult] = await Promise.allSettled([
    api.getMetadata(),
    api.getCalibration(),
  ]);

  if (metaResult.status === "fulfilled" && metaResult.value) {
    const m = metaResult.value;
    state.metadata = m;
    state.tz = m.display_timezone || "Europe/Warsaw";
    state.fastIntervalMs = Math.max(5_000, Math.round((m.fast_interval_s || 25) * 1000));
    $("device-title").textContent = m.device?.model || "Sprsun Heat Pump Monitor";
    $("device-subtitle").textContent =
      `${m.device?.controller || "Carel"} • FW ${m.device?.firmware || "?"} • Read-Only Local Dashboard`;
    $("tz-pill").textContent = state.tz;
  } else {
    showBanner("Failed to load /api/v1/metadata — dashboard labels may be incomplete.", {
      isError: true,
    });
  }

  if (calResult.status === "fulfilled" && calResult.value) {
    state.calibration = calResult.value;
    state.model = calResult.value.default_comp_model || "vi";
  } else {
    state.model = "vi";
    calWarning =
      "Active power calibration unavailable (DB starting or unreachable); defaulting to VI model.";
  }

  document.querySelectorAll("#model-group .btn-seg").forEach((btn) => {
    btn.classList.toggle("is-active", btn.dataset.model === state.model);
  });

  if (calWarning) {
    showBanner(calWarning);
  }

  try {
    const live = await api.getLive({ model: state.model });
    if (live) renderLiveKpis(live);
  } catch (err) {
    if (err instanceof ApiError) {
      showBanner(`Live telemetry unavailable (${err.status || "network"}): ${err.detail}`, {
        isError: true,
      });
    }
  }

  fetchTodayEnergy();
  await loadActiveTab({ resetZoom: true });
  startPollingTimer();
}

bootstrap();
