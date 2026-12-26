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
  foulingMinSamples: 10,
  snapshotReason: "",
  showRefrigerant: false,
  hideConstantBits: false,
  paused: false,
  telemetryCache: null, // Latest full/merged TelemetryResponse
  lastTelemetryTsMs: null,
  lastTailSyncWallMs: 0,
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

function renderLiveKpis(live) {
  const pill = $("status-pill");
  const dhwCard = $("kpi-dhw");
  const modelBadge = $("kpi-model-badge");
  if (modelBadge) modelBadge.textContent = state.model.toUpperCase();

  if (!live || !live.has_data) {
    if (pill) {
      pill.textContent = "No telemetry yet";
      pill.className = "pill pill-warn";
    }
    $("kpi-b2-b1").textContent = "—";
    $("kpi-delta-t").textContent = "ΔT: —";
    $("kpi-b8").textContent = "—";
    $("kpi-b8-minus-b2").textContent = "B8 − B2: —";
    $("kpi-b3").textContent = "—";
    $("kpi-b9").textContent = "Coil B9: —";
    $("kpi-b4-b5").textContent = "—";
    $("kpi-b6-b7").textContent = "P: —";
    $("kpi-total-w").textContent = "—";
    $("kpi-power-breakdown").textContent = "Comp: — • Fan: — • Pump: —";
    $("kpi-comp-rps").textContent = "—";
    $("kpi-fan-pump-heaters").textContent = "Fan: — • Pump: —";
    if (dhwCard) dhwCard.classList.remove("kpi-warn");
    return;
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

  $("kpi-b2-b1").textContent = `${fmt(t.outlet_temp_c, 1, "°C")} / ${fmt(t.inlet_temp_c, 1, "°C")}`;
  $("kpi-delta-t").textContent = `ΔT: ${fmt(t.delta_t_c, 1, "°C")}`;

  // Fix #4: Highlight B8 - B2 > 0.5 C tank-bleed ONLY when circulation is active (pump_output_pct > 0)
  const pumpActive = a.pump_output_pct !== null && a.pump_output_pct !== undefined && a.pump_output_pct > 0;
  const isTankBleed =
    pumpActive &&
    t.dhw_minus_outlet_c !== null &&
    t.dhw_minus_outlet_c !== undefined &&
    t.dhw_minus_outlet_c > 0.5;

  $("kpi-b8").textContent = fmt(t.hot_water_temp_c, 1, "°C");
  const bleedNote = isTankBleed
    ? " • Tank bleed into CO"
    : !pumpActive && t.dhw_minus_outlet_c > 0.5
      ? " • Pump OFF"
      : "";
  $("kpi-b8-minus-b2").textContent = `B8 − B2: ${fmt(t.dhw_minus_outlet_c, 1, "°C")}${bleedNote}`;
  if (dhwCard) {
    dhwCard.classList.toggle("kpi-warn", isTankBleed);
  }

  $("kpi-b3").textContent = fmt(t.outdoor_temp_c, 1, "°C");
  $("kpi-b9").textContent = `Coil B9: ${fmt(t.coil_temp_c, 1, "°C")}`;

  $("kpi-b4-b5").textContent = `${fmt(t.discharge_gas_temp_c, 1, "°C")} / ${fmt(t.suction_gas_temp_c, 1, "°C")}`;
  $("kpi-b6-b7").textContent = `B6 ${fmt(p.discharge_pressure_bar, 1)} / B7 ${fmt(p.suction_pressure_bar, 1)} bar • SH ${fmt(t.suction_superheat_k, 1, "K")}`;

  const useVi = state.model === "vi";
  const totalW = useVi ? pw.total_w_vi : pw.total_w_direct;
  const compW = useVi ? pw.comp_w_vi : pw.comp_w_direct;
  const heatersW = (pw.chassis_heater_w || 0) + (pw.crank_heater_w || 0) + (pw.backup_heater_w || 0);
  $("kpi-total-w").textContent = fmt(totalW, 0, "W");
  $("kpi-power-breakdown").textContent =
    `Comp ${fmt(compW, 0, "W")} • Fan ${fmt(pw.fan_w, 0, "W")} • Pump ${fmt(pw.pump_w, 0, "W")} • Htr ${fmt(heatersW, 0, "W")}`;

  const heatersActive = [];
  if (fc02.do6_crank_heater === true) heatersActive.push("D06");
  if (fc02.do5_chassis_heater_candidate === true) heatersActive.push("D05?");
  const heaterTxt = heatersActive.length ? ` • ${heatersActive.join("+")}` : "";
  $("kpi-comp-rps").textContent =
    `${fmt(a.comp_act_speed_rps, 1, "rps")} (${fmt(a.comp_act_capacity_pct, 0, "%")})`;
  $("kpi-fan-pump-heaters").textContent =
    `Fan ${fmt(a.fan_rpm, 0, "rpm")} • Pump ${fmt(a.pump_output_pct, 0, "%")}${heaterTxt}`;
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
  const modeBadge = $("relays-mode-badge");
  if (modeBadge) {
    modeBadge.textContent = telemetry.relays?.mode === "duty_cycle" ? "duty cycle %" : "stepped 0/1";
  }
  const candBadge = $("candidate-overlay-badge");
  if (candBadge) {
    candBadge.classList.toggle("is-hidden", telemetry.resolution !== "raw");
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
  state.lastTelemetryTsMs =
    telemetry.ts.length > 0 ? Date.parse(telemetry.ts[telemetry.ts.length - 1]) : null;
  state.lastTailSyncWallMs = Date.now();

  updateOverviewBadges(telemetry);
  charts.renderOverview(telemetry, state.metadata, {
    showRefrigerant: state.showRefrigerant,
    hideConstantBits: state.hideConstantBits,
    preserveZoom: !resetZoom,
    tz: state.tz,
  });
}

async function pollLiveAndTail() {
  // Always pass selected model on /api/v1/live (Fix #5)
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

  // Fix #5: start = last_ts - 1 s (omitting end), always passing model & tz; fallback to full on 422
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
      hideConstantBits: state.hideConstantBits,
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

async function fetchEnergyTab() {
  const params = {
    ...buildWindowParams(),
    bucket: state.energyBucket,
    model: state.model,
  };
  const energy = await api.getEnergy(params);
  if (!energy) return;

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
  const [diag, snaps, cal] = await Promise.all([
    api.getDiagnostics({ ...buildWindowParams(), bucket: "auto", error_limit: 50 }),
    api.getConfigSnapshots({ limit: 30, reason: state.snapshotReason || undefined }),
    api.getCalibration().catch(() => state.calibration),
  ]);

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

  if (snaps) {
    renderSnapshotsTable(snaps.items, fmtTime);
  }
  if (cal) {
    state.calibration = cal;
    renderCalibrationTable(cal, fmtTime);
  }
}

/* ---------------- Active Tab Orchestration ---------------- */

async function loadActiveTab({ resetZoom = false } = {}) {
  api.abort("telemetry");
  api.abort("telemetry-tail");
  api.abort("energy");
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
  });
  document.querySelectorAll(".tab-panel").forEach((panel) => {
    panel.classList.toggle("is-hidden", panel.id !== `panel-${tab}`);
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
  // Refresh live KPIs + active tab so VI/Direct never mix
  api
    .getLive({ model: state.model })
    .then((live) => {
      if (live) renderLiveKpis(live);
    })
    .catch(() => {});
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
    loadActiveTab({ resetZoom: false });
  });

  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => setActiveTab(btn.dataset.tab));
  });

  $("telemetry-res-select")?.addEventListener("change", (e) => {
    state.telemetryRes = e.target.value;
    loadActiveTab({ resetZoom: false });
  });

  $("toggle-refrigerant")?.addEventListener("change", (e) => {
    state.showRefrigerant = e.target.checked;
    if (state.telemetryCache) {
      charts.renderOverview(state.telemetryCache, state.metadata, {
        showRefrigerant: state.showRefrigerant,
        hideConstantBits: state.hideConstantBits,
        preserveZoom: true,
        tz: state.tz,
      });
    }
  });

  $("toggle-hide-constant")?.addEventListener("change", (e) => {
    state.hideConstantBits = e.target.checked;
    if (state.telemetryCache) {
      charts.renderOverview(state.telemetryCache, state.metadata, {
        showRefrigerant: state.showRefrigerant,
        hideConstantBits: state.hideConstantBits,
        preserveZoom: true,
        tz: state.tz,
      });
    }
  });

  $("energy-bucket-select")?.addEventListener("change", (e) => {
    state.energyBucket = e.target.value;
    if (state.activeTab === "energy") loadActiveTab();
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
        hideConstantBits: state.hideConstantBits,
        preserveZoom: true,
        tz: state.tz,
      });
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

  await loadActiveTab({ resetZoom: true });
  startPollingTimer();
}

bootstrap();
