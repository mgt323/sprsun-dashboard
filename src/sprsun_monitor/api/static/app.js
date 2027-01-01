/**
 * Sprsun Dashboard state controller.
 * - Metadata-first bootstrap (/api/v1/metadata + /api/v1/calibration)
 * - 25 s incremental tail polling on 6h/24h raw presets with deduplication & fallback
 * - Active-circulation DHW tank-bleed highlight (B8 - B2 > 0.5 C && pump_output_pct > 0)
 * - Live PL/EN switching without refetching cached data
 * - AbortController cancellation on tab/preset/model switches
 */

import { ApiClient, ApiError } from "/static/api.js";
import { DashboardCharts } from "/static/charts.js";
import { createSchematic } from "/static/schematic.js";
import { createCalibrationController } from "/static/calibration.js";
import { createSettingsController } from "/static/settings.js";
import { initWidgetDetails, renderEfficiency, renderForecast, renderWeather } from "/static/widgets.js";
import {
  PLURALS,
  applyDomTranslations,
  createLocaleTimeFormatter,
  formatAge,
  formatAxisNumber,
  formatNumber,
  formatSignedNumber,
  formatUnit,
  formatYmd,
  getLang,
  getLocale,
  pluralize,
  setLang,
  t,
  translateOperatingState,
  translateRegisterLabel,
  translateSnapshotReason,
} from "/static/i18n.js";

const PRESET_MS = {
  "6h": 6 * 3600 * 1000,
  "24h": 24 * 3600 * 1000,
  "7d": 7 * 86400 * 1000,
  "30d": 30 * 86400 * 1000,
  "90d": 90 * 86400 * 1000,
  season: 180 * 86400 * 1000,
};

const FORECAST_RETRY_MS = 5 * 60_000;
const TAIL_RESYNC_GAP_MS = 10 * 60 * 1000;
const TODAY_ENERGY_REFRESH_MS = 5 * 60 * 1000;
const RAW_MAX_SPAN_MS = 48 * 3600 * 1000;

const KNOWN_OPERATING_STATES = new Set(["heating", "defrost", "standby", "shutdown"]);

const api = new ApiClient();
const charts = new DashboardCharts();
let settingsCtrl = null;
let calibrationCtrl = null;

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
  energyCalMode: "month",
  energyCalYear: null,
  energyCalMonth: null,
  dailySigMetric: "total",
  foulingMinSamples: 10,
  snapshotReason: "",
  showRefrigerant: false,
  showStateBands: true,
  showIndoorTemp: true,
  hideConstantBits: false,
  paused: false,
  liveCache: null,
  auxLiveCache: null,
  auxHistoryCache: null,
  todayEnergyKwh: undefined, // number | null | "zero"
  todayScop: null,
  todayDate: null,
  telemetryCache: null, // Latest full/merged TelemetryResponse
  telemetryCacheKey: null,
  energyCache: null,
  energyProfileCache: null,
  energyCalendarCache: null,
  foulingCache: null,
  diagnosticsCache: null,
  snapshotsCache: null,
  relaysCache: null,
  settingsCache: null,
  lastTelemetryTsMs: null,
  lastTailSyncWallMs: 0,
  lastLiveTs: null,
  lastTodayEnergyWallMs: 0,
  pollTimerId: null,
  // Hourly outlook with its own cadence, independent of the history range.
  forecast: { rows: null, failed: false, attemptMs: 0 },
};

const $ = (id) => document.getElementById(id);
const renderSchematic = createSchematic($("circuit"));

// Kept as a builder so a visible banner follows a later language switch.
let bannerMessage = null;

function showBanner(message, { isError = false } = {}) {
  const el = $("error-banner");
  const txt = $("error-banner-text");
  if (!el || !txt) return;
  bannerMessage = message;
  const text = message();
  if (txt.textContent !== text) txt.textContent = text;
  el.classList.remove("is-hidden");
  el.classList.toggle("is-error", isError);
}

function hideBanner() {
  const el = $("error-banner");
  if (el) el.classList.add("is-hidden");
}

// A successful history request must not hide an ongoing live telemetry failure.
let liveError = null;

function clearRequestBanner() {
  if (liveError) showBanner(liveError, { isError: true });
  else hideBanner();
}

function statusLabel(err) {
  return err?.status || t("banner.network");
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

function renderDeviceSubtitle() {
  const titleEl = $("device-title");
  const subEl = $("device-subtitle");
  if (!state.metadata) {
    if (titleEl) titleEl.textContent = t("doc.title");
    if (subEl) subEl.textContent = t("brand.subtitleLoading");
    return;
  }
  const m = state.metadata;
  if (titleEl) titleEl.textContent = m.device?.model || t("doc.title");
  if (subEl) {
    subEl.textContent = t("brand.subtitleFmt", {
      controller: m.device?.controller || "Carel",
      fw: m.device?.firmware || "?",
    });
  }
}

function updateStatusPillTitle() {
  const pill = $("status-pill");
  if (pill) {
    pill.title = t("status.ageTitleWithTz", { tz: state.tz });
  }
  const tzEl = $("settings-tz-value");
  if (tzEl) {
    tzEl.textContent = state.tz;
  }
}

function isSidebarExpanded() {
  return document.documentElement.dataset.sidebar === "expanded";
}

function syncTooltips() {
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    const label = btn.querySelector(".nav-label")?.textContent?.trim();
    if (label) btn.dataset.tooltip = label;
  });
  const toggleBtn = $("sidebar-toggle");
  if (toggleBtn) {
    const label = isSidebarExpanded()
      ? t("controls.sidebarCollapse")
      : t("controls.sidebarExpand");
    toggleBtn.title = label;
    toggleBtn.setAttribute("aria-label", label);
    toggleBtn.setAttribute("aria-expanded", String(isSidebarExpanded()));
    toggleBtn.dataset.tooltip = label;
  }
  const themeBtn = $("theme-btn");
  if (themeBtn) {
    const isLight = document.documentElement.dataset.theme === "light";
    const label = isLight ? t("controls.darkTheme") : t("controls.lightTheme");
    themeBtn.title = label;
    themeBtn.setAttribute("aria-label", label);
    themeBtn.dataset.tooltip = label;
    const lblSpan = $("theme-btn-label");
    if (lblSpan) lblSpan.textContent = label;
  }
  const pauseBtn = $("pause-btn");
  if (pauseBtn) {
    const label = state.paused ? t("controls.resumeTitle") : t("controls.pauseTitle");
    pauseBtn.title = label;
    pauseBtn.setAttribute("aria-label", label);
    pauseBtn.dataset.tooltip = label;
  }
  const refreshBtn = $("refresh-btn");
  if (refreshBtn) {
    const label = t("controls.refreshTitle");
    refreshBtn.title = label;
    refreshBtn.dataset.tooltip = label;
  }
}

function updatePauseButton() {
  const btn = $("pause-btn");
  if (!btn) return;
  const pauseIcon = btn.querySelector(".icon-pause");
  const playIcon = btn.querySelector(".icon-play");
  if (pauseIcon) pauseIcon.toggleAttribute("hidden", state.paused);
  if (playIcon) playIcon.toggleAttribute("hidden", !state.paused);
  btn.setAttribute("aria-pressed", String(state.paused));
  btn.classList.toggle("is-paused", state.paused);
  syncTooltips();
}

function updateLangSwitcherUi(lang) {
  document.querySelectorAll("[data-lang]").forEach((btn) => {
    const active = btn.dataset.lang === lang;
    btn.classList.toggle("is-active", active);
    btn.setAttribute("aria-pressed", String(active));
  });
}

function syncThemeUi(theme) {
  const isLight = theme === "light";
  const themeBtn = $("theme-btn");
  if (themeBtn) themeBtn.setAttribute("aria-pressed", String(isLight));
  document.querySelectorAll("[data-theme-choice]").forEach((btn) => {
    const active = btn.dataset.themeChoice === (isLight ? "light" : "dark");
    btn.classList.toggle("is-active", active);
    btn.setAttribute("aria-pressed", String(active));
  });
  syncTooltips();
}

function setTheme(theme) {
  const next = theme === "light" ? "light" : "dark";
  document.documentElement.dataset.theme = next;
  try {
    localStorage.setItem("sprsun_theme", next);
  } catch { /* Still switch themes when browser storage is unavailable. */ }
  syncThemeUi(next);
  rerenderActiveTabFromCache();
}

function syncModelUi(model) {
  document.querySelectorAll("[data-model]").forEach((btn) => {
    const active = btn.dataset.model === model;
    btn.classList.toggle("is-active", active);
    btn.setAttribute("aria-pressed", String(active));
  });
}

function updateRangeDropdownLabel() {
  const labelEl = $("range-dropdown-label");
  if (!labelEl) return;
  if (state.customStart) {
    labelEl.textContent = t("controls.customShort");
  } else if (state.preset === "season") {
    labelEl.textContent = t("controls.season");
  } else {
    labelEl.textContent = state.preset;
  }
}

function syncNavIndicator() {
  const nav = $("nav-list");
  const ind = $("nav-indicator");
  if (!nav || !ind) return;
  const active = nav.querySelector(".tab-btn.is-active");
  if (!active || active.offsetWidth === 0 || active.offsetHeight === 0) {
    nav.classList.remove("has-indicator");
    ind.style.opacity = "0";
    return;
  }
  nav.classList.add("has-indicator");
  ind.style.width = `${active.offsetWidth}px`;
  ind.style.height = `${active.offsetHeight}px`;
  ind.style.transform = `translate3d(${active.offsetLeft}px, ${active.offsetTop}px, 0)`;
  ind.style.opacity = "1";
}

function syncPresetIndicator() {
  const group = $("preset-group");
  const ind = $("preset-indicator");
  if (!group || !ind) return;
  const active = group.querySelector(".btn-seg.is-active");
  if (!active || active.offsetWidth === 0 || state.customStart) {
    group.classList.remove("has-indicator");
    ind.style.opacity = "0";
    return;
  }
  group.classList.add("has-indicator");
  ind.style.width = `${active.offsetWidth}px`;
  ind.style.transform = `translate3d(${active.offsetLeft}px, 0, 0)`;
  ind.style.opacity = "1";
}

let sidebarResizeTimer = null;
function setSidebarExpanded(expanded) {
  const next = Boolean(expanded);
  document.documentElement.dataset.sidebar = next ? "expanded" : "collapsed";
  try {
    localStorage.setItem("sprsun_sidebar_expanded", String(next));
  } catch { /* Optional storage. */ }
  syncTooltips();
  if (sidebarResizeTimer !== null) clearTimeout(sidebarResizeTimer);
  sidebarResizeTimer = setTimeout(() => {
    sidebarResizeTimer = null;
    syncNavIndicator();
    charts.resizeAll();
  }, 220);
  requestAnimationFrame(() => syncNavIndicator());
}

const supportsNativePopover =
  typeof HTMLElement !== "undefined" &&
  Object.hasOwn(HTMLElement.prototype, "popover");
let lastRangeTrigger = null;

function positionRangePopoverFallback(trigger) {
  const popover = $("range-popover");
  if (!popover || !trigger) return;
  const rect = trigger.getBoundingClientRect();
  const popWidth = Math.min(popover.offsetWidth || 280, window.innerWidth - 24);
  const left = Math.max(12, Math.min(window.innerWidth - popWidth - 12, rect.right - popWidth));
  const top = Math.min(window.innerHeight - 160, rect.bottom + 8);
  popover.style.top = `${Math.max(8, top)}px`;
  popover.style.left = `${left}px`;
}

function setRangeTriggersExpanded(expanded) {
  $("range-btn")?.setAttribute("aria-expanded", String(expanded));
  $("range-dropdown-btn")?.setAttribute("aria-expanded", String(expanded));
}

function closeRangePopover() {
  const popover = $("range-popover");
  if (!popover) return;
  if (supportsNativePopover) {
    try {
      if (popover.matches(":popover-open")) popover.hidePopover();
    } catch { /* Ignore state errors. */ }
  } else {
    popover.hidden = true;
    popover.classList.remove("is-open-fallback");
  }
  setRangeTriggersExpanded(false);
}

function toggleRangePopover(trigger) {
  const popover = $("range-popover");
  if (!popover) return;
  lastRangeTrigger = trigger;
  if (supportsNativePopover) {
    popover.hidden = false;
    try {
      if (popover.matches(":popover-open")) {
        popover.hidePopover();
      } else {
        popover.showPopover({ source: trigger });
      }
    } catch {
      popover.togglePopover?.();
    }
  } else {
    const willOpen = popover.hidden;
    popover.hidden = !willOpen;
    popover.classList.toggle("is-open-fallback", willOpen);
    setRangeTriggersExpanded(willOpen);
    if (willOpen) positionRangePopoverFallback(trigger);
  }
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

function renderCopWidget() {
  const live = state.liveCache;
  renderEfficiency(live?.has_data ? live.cop : null, state.metadata?.cop_estimation, state.todayScop);
}

function renderTodayEnergy() {
  renderCopWidget();
  const el = $("kpi-today-kwh");
  if (!el) return;
  if (state.todayEnergyKwh === undefined) {
    el.textContent = t("kpi.today", { value: "—" });
  } else if (state.todayEnergyKwh === "zero") {
    el.textContent = t("kpi.today", { value: formatUnit(0, 2, "kWh") });
  } else if (state.todayEnergyKwh === null) {
    el.textContent = t("kpi.today", { value: "—" });
  } else {
    el.textContent = t("kpi.today", { value: formatUnit(state.todayEnergyKwh, 2, "kWh") });
  }
}

function renderAuxLive(auxLive) {
  state.auxLiveCache = auxLive;
  const devices = Array.isArray(auxLive?.devices) ? auxLive.devices : [];
  const thermo = devices.find((d) => d.role === "indoor_thermostat") || null;
  const plug = devices.find((d) => d.role === "dhw_heater_plug") || null;

  const indoorTempEl = $("aux-indoor-temp");
  const indoorSetpEl = $("aux-indoor-setpoint");
  const indoorBadgeEl = $("aux-indoor-badge");
  if (thermo && thermo.has_data) {
    if (indoorTempEl) indoorTempEl.textContent = formatUnit(thermo.temp_c, 1, "°C");
    if (indoorSetpEl) {
      indoorSetpEl.textContent = t("aux.setpoint", {
        value: formatUnit(thermo.setpoint_c, 1, "°C"),
      });
    }
    if (indoorBadgeEl) {
      const age = formatAge(thermo.age_s);
      indoorBadgeEl.textContent = thermo.stale ? t("aux.stale", { age }) : t("aux.live", { age });
      indoorBadgeEl.className = `badge aux-freshness ${thermo.stale ? "is-stale" : "is-ok"}`;
    }
  } else {
    if (indoorTempEl) indoorTempEl.textContent = "—";
    if (indoorSetpEl) indoorSetpEl.textContent = t("aux.setpoint", { value: "—" });
    if (indoorBadgeEl) {
      indoorBadgeEl.textContent = t("aux.noData");
      indoorBadgeEl.className = "badge aux-freshness";
    }
  }

  const heaterPowerEl = $("aux-heater-power");
  const heaterMetaEl = $("aux-heater-meta");
  const heaterStatusEl = $("aux-heater-status");
  const heaterBadgeEl = $("aux-heater-badge");
  if (plug && plug.has_data) {
    if (heaterPowerEl) heaterPowerEl.textContent = formatUnit(plug.power_w, 0, "W");
    if (heaterMetaEl) {
      heaterMetaEl.textContent = t("aux.plugMeta", {
        voltage: formatUnit(plug.voltage_v, 1, "V"),
        current: formatUnit(plug.current_ma, 0, "mA"),
      });
    }
    if (heaterStatusEl) {
      const heating = plug.is_heating === true;
      heaterStatusEl.textContent = t(heating ? "aux.heating" : "aux.idle");
      heaterStatusEl.className = `pill aux-heater-pill ${heating ? "is-heating" : "is-idle"}`;
    }
    if (heaterBadgeEl) {
      const age = formatAge(plug.age_s);
      heaterBadgeEl.hidden = false;
      heaterBadgeEl.textContent = plug.stale ? t("aux.stale", { age }) : t("aux.live", { age });
      heaterBadgeEl.className = `badge aux-freshness ${plug.stale ? "is-stale" : "is-ok"}`;
    }
  } else {
    if (heaterPowerEl) heaterPowerEl.textContent = "—";
    if (heaterMetaEl) heaterMetaEl.textContent = "—";
    if (heaterStatusEl) {
      heaterStatusEl.textContent = t("aux.noData");
      heaterStatusEl.className = "pill aux-heater-pill is-idle";
    }
    if (heaterBadgeEl) {
      heaterBadgeEl.hidden = true;
    }
  }
}

function renderLiveKpis(live) {
  state.liveCache = live;
  renderSchematic(live, state.paused);
  renderCopWidget();
  // Open-Meteo may still be fresh when the controller has no telemetry.
  renderWeather(live?.weather, live?.has_data ? live.temperatures?.outdoor_temp_c : null, {
    model: state.metadata?.weather?.model,
    loading: !live,
  });
  const statePill = $("operating-state-pill");
  const pill = $("status-pill");
  const dhwCard = $("kpi-dhw");
  const b8Val = $("kpi-b8-val");
  const dhwTrend = $("kpi-dhw-trend");
  const b3Sub = $("kpi-b3-sub");
  syncModelUi(state.model);

  if (!live || !live.has_data) {
    state.lastLiveTs = null;
    if (statePill) {
      statePill.textContent = translateOperatingState(null);
      statePill.className = "pill pill-state-offline";
    }
    if (pill) {
      // `null` means no response yet; a response without data is a real gap.
      pill.textContent = t(live ? "status.noTelemetry" : "status.connecting");
      pill.className = `pill ${live ? "pill-warn" : "pill-muted"}`;
    }
    $("kpi-b2-b1").textContent = "—";
    $("kpi-delta-t").textContent = "ΔT: —";
    const spEmpty = $("kpi-setpoint-val");
    if (spEmpty) spEmpty.textContent = "—";
    if (b8Val) b8Val.textContent = "—";
    if (dhwTrend) {
      dhwTrend.textContent = "";
      dhwTrend.className = "kpi-trend";
    }
    $("kpi-b8-minus-b2").textContent = t("kpi.dhwDiff", { value: "—" });
    $("kpi-b3").textContent = "—";
    if (b3Sub) b3Sub.textContent = t("kpi.coilSub", { value: "—" });
    $("kpi-total-w").textContent = "—";
    if (dhwCard) dhwCard.classList.remove("kpi-warn");

    setActuatorPill("pill-comp", t("actuators.comp", { value: "—" }), false);
    setActuatorPill("pill-pump", t("actuators.pump", { value: "—" }), false);
    setActuatorPill("pill-fan", t("actuators.fan", { value: "—" }), false);
    setActuatorPill("pill-d03", t("actuators.d03", { value: "—" }), false);
    setActuatorPill("pill-d06", t("actuators.d06", { value: "—" }), false);
    setActuatorPill("pill-d05", t("actuators.d05", { value: "—" }), false);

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
      "tech-target-temp",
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
    const label = translateOperatingState(opState);
    const cls =
      opState && KNOWN_OPERATING_STATES.has(opState)
        ? `pill-state-${opState}`
        : "pill-state-offline";
    statePill.textContent = label;
    statePill.className = `pill ${cls}`;
  }

  if (pill) {
    const ageLabel = formatAge(live.sample_age_s);
    pill.textContent = live.is_stale
      ? t("status.stale", { age: ageLabel })
      : t("status.live", { age: ageLabel });
    pill.className = `pill ${live.is_stale ? "pill-warn" : "pill-ok"}`;
  }

  const temps = live.temperatures || {};
  const p = live.pressures || {};
  const a = live.actuators || {};
  const pw = live.power_w || {};
  const fc02 = live.fc02 || {};
  const cand = live.candidates || {};

  $("kpi-b2-b1").textContent = `${formatUnit(temps.outlet_temp_c, 1, "°C")} / ${formatUnit(temps.inlet_temp_c, 1, "°C")}`;
  $("kpi-delta-t").textContent = `ΔT: ${formatUnit(temps.delta_t_c, 1, "K")}`;
  const spVal = $("kpi-setpoint-val");
  if (spVal) {
    spVal.textContent = formatUnit(cand.active_target_temp_candidate, 1, "°C");
  }

  // Highlight B8 - B2 > 0.5 C tank-bleed ONLY when circulation is active (pump_output_pct > 0)
  const pumpActive =
    a.pump_output_pct !== null && a.pump_output_pct !== undefined && a.pump_output_pct > 0;
  const isTankBleed =
    pumpActive &&
    temps.dhw_minus_outlet_c !== null &&
    temps.dhw_minus_outlet_c !== undefined &&
    temps.dhw_minus_outlet_c > 0.5;

  if (b8Val) b8Val.textContent = formatUnit(temps.hot_water_temp_c, 1, "°C");
  if (dhwTrend) {
    const slope = live.dhw_trend_c_per_h;
    if (slope === null || slope === undefined || Number.isNaN(slope)) {
      dhwTrend.textContent = "";
      dhwTrend.className = "kpi-trend";
    } else {
      const arrow = slope > 0.05 ? "↑" : slope < -0.05 ? "↓" : "→";
      dhwTrend.textContent = `${arrow} ${formatSignedNumber(slope, 2)} °C/h`;
      dhwTrend.className = `kpi-trend ${slope > 0.05 ? "trend-up" : slope < -0.05 ? "trend-down" : "trend-flat"}`;
    }
  }
  const bleedNote = isTankBleed
    ? t("kpi.bleedNote")
    : !pumpActive &&
        temps.dhw_minus_outlet_c !== null &&
        temps.dhw_minus_outlet_c !== undefined &&
        temps.dhw_minus_outlet_c > 0.5
      ? t("kpi.pumpOffNote")
      : "";
  $("kpi-b8-minus-b2").textContent = `${t("kpi.dhwDiff", { value: formatUnit(temps.dhw_minus_outlet_c, 1, "K") })}${bleedNote}`;
  if (dhwCard) {
    dhwCard.classList.toggle("kpi-warn", isTankBleed);
  }

  $("kpi-b3").textContent = formatUnit(temps.outdoor_temp_c, 1, "°C");
  if (b3Sub) {
    const coilText = t("kpi.coilSub", { value: formatUnit(temps.coil_temp_c, 1, "°C") });
    if (opState === "defrost") {
      b3Sub.textContent = "";
      const note = document.createElement("span");
      note.className = "kpi-soak-note";
      note.textContent = t("kpi.defrostSoak");
      b3Sub.append(note, ` · ${coilText}`);
    } else {
      b3Sub.textContent = coilText;
    }
  }

  const useVi = state.model === "vi";
  const totalW = useVi ? pw.total_w_vi : pw.total_w_direct;
  const compW = useVi ? pw.comp_w_vi : pw.comp_w_direct;
  const heatersW = (pw.chassis_heater_w || 0) + (pw.crank_heater_w || 0) + (pw.backup_heater_w || 0);
  $("kpi-total-w").textContent = formatUnit(totalW, 0, "W");

  // 6-pill live actuator strip
  const compActive =
    a.comp_act_speed_rps !== null &&
    a.comp_act_speed_rps !== undefined &&
    a.comp_act_speed_rps > 0;
  const fanActive = a.fan_rpm !== null && a.fan_rpm !== undefined && a.fan_rpm > 0;
  const d03Active = fc02.do3_four_way_valve_candidate === true;
  const d06Active = fc02.do6_crank_heater === true;
  const d05Active = fc02.do5_chassis_heater_candidate === true;
  const offWord = t("actuators.off");
  const onWord = t("actuators.on");

  setActuatorPill(
    "pill-comp",
    t("actuators.comp", {
      value: compActive ? formatUnit(a.comp_act_speed_rps, 1, "rps") : offWord,
    }),
    compActive
  );
  setActuatorPill(
    "pill-pump",
    pumpActive
      ? t("actuators.pumpOn", { value: formatUnit(pw.pump_w, 0, "W") })
      : t("actuators.pump", { value: offWord }),
    pumpActive
  );
  setActuatorPill(
    "pill-fan",
    t("actuators.fan", { value: fanActive ? formatUnit(a.fan_rpm, 0, "rpm") : offWord }),
    fanActive
  );
  setActuatorPill(
    "pill-d03",
    t("actuators.d03", {
      value: d03Active
        ? t("actuators.onDefrost")
        : fc02.do3_four_way_valve_candidate === false
          ? offWord
          : "—",
    }),
    d03Active,
    { isDefrost: true }
  );
  setActuatorPill(
    "pill-d06",
    t("actuators.d06", {
      value: d06Active ? onWord : fc02.do6_crank_heater === false ? offWord : "—",
    }),
    d06Active
  );
  setActuatorPill(
    "pill-d05",
    t("actuators.d05", {
      value: d05Active ? onWord : fc02.do5_chassis_heater_candidate === false ? offWord : "—",
    }),
    d05Active
  );

  // Native <details> technical drawer readouts
  $("tech-b4").textContent = formatUnit(temps.discharge_gas_temp_c, 1, "°C");
  $("tech-b5").textContent = formatUnit(temps.suction_gas_temp_c, 1, "°C");
  $("tech-b6").textContent = formatUnit(p.discharge_pressure_bar, 1, "bar");
  $("tech-b7").textContent = formatUnit(p.suction_pressure_bar, 1, "bar");
  $("tech-b9").textContent = formatUnit(temps.coil_temp_c, 1, "°C");
  $("tech-evap").textContent = formatUnit(temps.evaporation_temp_c, 1, "°C");
  $("tech-sh-suction").textContent = formatUnit(temps.suction_superheat_k, 1, "K");
  $("tech-sh-discharge").textContent = formatUnit(cand.drive_temp_candidate, 1, "K");

  const eevMain = cand.unknown_eev_or_ctrl_207;
  $("tech-eev-main").textContent =
    eevMain !== null && eevMain !== undefined && !Number.isNaN(Number(eevMain))
      ? `${formatNumber(eevMain, 0)} ${pluralize(eevMain, PLURALS.step)}`
      : "—";
  const eevEvi = cand.unknown_eev_or_ctrl_309;
  $("tech-eev-evi").textContent =
    eevEvi !== null && eevEvi !== undefined && !Number.isNaN(Number(eevEvi))
      ? `${formatNumber(eevEvi, 0)} ${pluralize(eevEvi, PLURALS.step)}`
      : "—";
  $("tech-unit-status").textContent =
    cand.unit_status_candidate !== undefined && cand.unit_status_candidate !== null
      ? String(cand.unit_status_candidate)
      : "—";
  const targetTempEl = $("tech-target-temp");
  if (targetTempEl) {
    targetTempEl.textContent = formatUnit(cand.active_target_temp_candidate, 1, "°C");
  }
  $("tech-power-breakdown").textContent = t("drawer.powerBreakdownFmt", {
    comp: formatUnit(compW, 0, "W"),
    fan: formatUnit(pw.fan_w, 0, "W"),
    pump: formatUnit(pw.pump_w, 0, "W"),
    heaters: formatUnit(heatersW, 0, "W"),
    standby: formatUnit(pw.standby_w, 0, "W"),
  });
}

function currentEnergyDay() {
  return formatYmd(state.lastLiveTs ? new Date(state.lastLiveTs) : new Date(), state.tz);
}

async function fetchTodayEnergy() {
  const localDay = currentEnergyDay();
  const startLocal = `${localDay}T00:00:00`;
  if (state.todayDate !== localDay) {
    state.todayDate = localDay;
    state.todayScop = null;
    state.todayEnergyKwh = undefined;
    renderTodayEnergy();
  }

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
    state.todayScop = energy.est_scop ?? null;
    const tot = energy.totals || {};
    state.todayEnergyKwh = energy.model === "vi" ? tot.total_kwh_vi : tot.total_kwh_direct;
    renderTodayEnergy();
    state.lastTodayEnergyWallMs = Date.now();
  } catch (err) {
    state.todayScop = null;
    if (err instanceof ApiError && err.status === 422) {
      state.todayEnergyKwh = "zero";
      renderTodayEnergy();
      state.lastTodayEnergyWallMs = Date.now();
    } else {
      state.todayEnergyKwh = null;
      renderTodayEnergy();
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
  if (resBadge && telemetry) {
    const resLabel = telemetry.resolution === "raw" ? t("overview.resRaw").toLowerCase() : telemetry.resolution;
    resBadge.textContent = t("overview.resPts", { res: resLabel, count: telemetry.sample_count });
  }
  const candBadge = $("candidate-overlay-badge");
  if (candBadge && telemetry) {
    candBadge.classList.toggle("is-hidden", telemetry.resolution !== "raw");
  }
}

function updateRelaysBadge(telemetry) {
  const modeBadge = $("relays-mode-badge");
  if (modeBadge && telemetry) {
    modeBadge.textContent =
      telemetry.relays?.mode === "duty_cycle" ? t("diag.modeDuty") : t("diag.modeStepped");
  }
}

function mergeLiveAuxIntoHistory(auxLive, { render = true } = {}) {
  if (state.customStart) return false;
  const devices = Array.isArray(auxLive?.devices) ? auxLive.devices : [];
  const thermo = devices.find((d) => d.role === "indoor_thermostat");
  if (!thermo || !thermo.has_data || !thermo.ts || thermo.temp_c === null || thermo.temp_c === undefined) {
    return false;
  }
  const tMs = Date.parse(thermo.ts);
  if (Number.isNaN(tMs)) return false;

  if (!state.auxHistoryCache) {
    state.auxHistoryCache = { bucket_minutes: 1, points: [] };
  }
  if ((state.auxHistoryCache.bucket_minutes || 1) > 1) return false;

  const points = Array.isArray(state.auxHistoryCache.points) ? [...state.auxHistoryCache.points] : [];
  const lastMs = points.length > 0 ? Date.parse(points[points.length - 1].ts) : -Infinity;
  if (tMs <= lastMs) return false;

  points.push({
    ts: thermo.ts,
    device_key: thermo.device_key,
    role: thermo.role,
    indoor_temp_c: thermo.temp_c,
    setpoint_c: thermo.setpoint_c,
    sample_count: 1,
  });

  const windowMs = PRESET_MS[state.preset] || PRESET_MS["24h"];
  const cutoffMs = tMs - windowMs;
  let trimCount = 0;
  while (trimCount < points.length && Date.parse(points[trimCount].ts) < cutoffMs) {
    trimCount += 1;
  }
  if (trimCount > 0) points.splice(0, trimCount);

  state.auxHistoryCache = { ...state.auxHistoryCache, points };
  if (render && state.activeTab === "overview" && state.telemetryCache) {
    charts.renderOverview(state.telemetryCache, state.metadata, {
      showRefrigerant: state.showRefrigerant,
      showStateBands: state.showStateBands,
      showIndoorTemp: state.showIndoorTemp,
      auxHistory: state.auxHistoryCache,
      preserveZoom: true,
      tz: state.tz,
    });
  }
  return true;
}

async function fetchFullOverview({ resetZoom = false } = {}) {
  if (resetZoom) charts.resetZoom();
  const params = {
    ...buildWindowParams(),
    resolution: state.telemetryRes,
    model: state.model,
  };
  const [telRes, auxHistRes] = await Promise.allSettled([
    api.getTelemetry(params, "telemetry"),
    api.getAuxHistory({ ...buildWindowParams(), role: "indoor_thermostat" }, "aux-history"),
  ]);
  if (telRes.status === "rejected") {
    throw telRes.reason;
  }
  const telemetry = telRes.value;
  if (!telemetry) return; // Aborted
  if (auxHistRes.status === "fulfilled" && auxHistRes.value) {
    state.auxHistoryCache = auxHistRes.value;
    if ((state.auxHistoryCache.points || []).length === 0 && state.auxLiveCache) {
      mergeLiveAuxIntoHistory(state.auxLiveCache, { render: false });
    }
  } else if (auxHistRes.status === "rejected") {
    state.auxHistoryCache = null;
  }

  state.telemetryCache = telemetry;
  state.telemetryCacheKey = buildTelemetryCacheKey(state.telemetryRes);
  state.lastTelemetryTsMs =
    telemetry.ts.length > 0 ? Date.parse(telemetry.ts[telemetry.ts.length - 1]) : null;
  state.lastTailSyncWallMs = Date.now();

  updateOverviewBadges(telemetry);
  charts.renderOverview(telemetry, state.metadata, {
    showRefrigerant: state.showRefrigerant,
    showStateBands: state.showStateBands,
    showIndoorTemp: state.showIndoorTemp,
    auxHistory: state.auxHistoryCache,
    preserveZoom: !resetZoom,
    tz: state.tz,
  });
}

async function refreshLive() {
  const [liveRes, auxRes] = await Promise.allSettled([
    api.getLive({ model: state.model }),
    api.getAuxLive(),
  ]);
  if (auxRes.status === "fulfilled" && auxRes.value) {
    renderAuxLive(auxRes.value);
    mergeLiveAuxIntoHistory(auxRes.value, { render: true });
  }
  if (liveRes.status === "rejected") {
    const err = liveRes.reason;
    if (!(err instanceof ApiError)) {
      console.error(err);
      return;
    }
    renderLiveKpis(state.liveCache ? { ...state.liveCache, is_stale: true } : { has_data: false });
    liveError = () => t("banner.liveFailed", { status: statusLabel(err), detail: err.detail });
    showBanner(liveError, { isError: true });
    return;
  }
  const live = liveRes.value;
  if (!live) return; // Aborted
  renderLiveKpis(live);
  if (liveError && bannerMessage === liveError) hideBanner();
  liveError = null;
}

function renderForecastPanel() {
  // ECharts needs a visible container; other tabs redraw it on return.
  if (state.activeTab !== "overview") return;
  const weather = state.metadata?.weather;
  const rows = renderForecast({
    rows: state.forecast.rows,
    failed: state.forecast.failed,
    configured: weather?.location_configured !== false,
    refreshMs: (weather?.poll_interval_s || 3600) * 1000,
  }, state.tz);
  charts.renderForecast(rows, { tz: state.tz });
}

async function refreshForecast({ force = false } = {}) {
  const interval = state.forecast.failed
    ? FORECAST_RETRY_MS
    : (state.metadata?.weather?.poll_interval_s || 3600) * 1000;
  if (!force && (state.paused || Date.now() - state.forecast.attemptMs < interval)) return;
  state.forecast.attemptMs = Date.now();
  try {
    const res = await api.getWeatherForecast({ tz: state.tz });
    if (!res) return; // Superseded
    state.forecast.rows = res.forecast;
    state.forecast.failed = false;
  } catch (err) {
    if (!(err instanceof ApiError)) throw err;
    state.forecast.failed = true; // Keep the last good outlook and say so.
  }
  renderForecastPanel();
}

// Temperatures and actuators do not depend on the compressor power model.
function withoutModelValues(live) {
  if (!live?.has_data) return live;
  const power = live.power_w && {
    ...live.power_w,
    total_w_vi: null,
    total_w_direct: null,
    comp_w_vi: null,
    comp_w_direct: null,
  };
  return { ...live, power_w: power, cop: null, selected_model: state.model };
}

async function pollLiveAndTail() {
  refreshForecast();
  await refreshLive();

  if (
    !state.paused &&
    document.visibilityState === "visible" &&
    (Date.now() - state.lastTodayEnergyWallMs >= TODAY_ENERGY_REFRESH_MS ||
      state.todayDate !== currentEnergyDay())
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
    state.telemetryCache.model !== state.model ||
    state.telemetryCacheKey !== buildTelemetryCacheKey(state.telemetryRes) ||
    elapsedSinceSync > TAIL_RESYNC_GAP_MS
  ) {
    try {
      await fetchFullOverview({ resetZoom: false });
      clearRequestBanner();
    } catch (err) {
      if (err instanceof ApiError) {
        showBanner(
          () => t("banner.resyncFailed", { status: statusLabel(err), detail: err.detail }),
          { isError: true }
        );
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
      showIndoorTemp: state.showIndoorTemp,
      auxHistory: state.auxHistoryCache,
      preserveZoom: true,
      tz: state.tz,
    });
    clearRequestBanner();
  } catch (err) {
    if (err instanceof ApiError && err.status === 422) {
      // Fallback to full preset fetch on 422
      try {
        await fetchFullOverview({ resetZoom: false });
        clearRequestBanner();
      } catch (fallbackErr) {
        if (fallbackErr instanceof ApiError) {
          showBanner(
            () => t("banner.refreshFailed", { detail: fallbackErr.detail }),
            { isError: true }
          );
        }
      }
    } else if (err instanceof ApiError) {
      showBanner(
        () => t("banner.tailFailed", { status: statusLabel(err), detail: err.detail }),
        { isError: true }
      );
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
    statusEl.textContent = t("energy.fitBadge", {
      slope: formatSignedNumber(fit.slope, 2),
      r2: formatNumber(fit.r2, 2),
    });
    statusEl.classList.add("badge-fit-ok");
  } else {
    statusEl.textContent = t("energy.baselineBadge", {
      count: completeCount,
      dayWord: pluralize(completeCount, PLURALS.fullDay),
      spread: formatNumber(spreadC, 1),
      req: formatNumber(4.0, 1),
    });
  }
}

function renderEnergyProfileCharts(profile) {
  state.energyProfileCache = profile;
  const bucketBadge = $("active-power-bucket-badge");
  if (bucketBadge) {
    bucketBadge.textContent = t("energy.activePowerBadge", {
      bucket: profile.bucket_size,
      count: profile.active_power.length,
    });
  }
  const activeNote = $("active-power-note");
  if (activeNote) {
    activeNote.textContent = t("energy.activePowerNote", { bucket: profile.bucket_size });
  }
  const dailyNote = $("daily-sig-note");
  if (dailyNote) {
    const expanded = Date.parse(profile.daily_start) < Date.parse(profile.start);
    dailyNote.textContent = expanded ? t("energy.dailySigNote30d") : t("energy.dailySigNote");
  }

  charts.renderActivePowerVsOutdoor(profile, { tz: state.tz });
  renderDailySignatureOnly();
}

function renderEnergySummaryAndChart(energy) {
  const useVi = energy.model === "vi";
  const tot = energy.totals;
  const totalKwh = useVi ? tot.total_kwh_vi : tot.total_kwh_direct;
  const compKwh = useVi ? tot.comp_kwh_vi : tot.comp_kwh_direct;
  const auxKwh = tot.fan_kwh + tot.pump_kwh;
  const heatStbyKwh =
    tot.chassis_heater_kwh + tot.crank_heater_kwh + tot.backup_heater_kwh + tot.standby_kwh;

  $("en-total").textContent = formatUnit(totalKwh, 2, "kWh");
  $("en-comp").textContent = `${formatUnit(compKwh, 2, "kWh")} (${energy.model.toUpperCase()})`;
  $("en-aux").textContent = formatUnit(auxKwh, 2, "kWh");
  $("en-heat-stby").textContent = formatUnit(heatStbyKwh, 2, "kWh");
  $("en-coverage").textContent = `${formatUnit(energy.coverage_pct, 1, "%")} (${formatUnit(energy.valid_hours, 1, "h")})`;
  $("en-run-gaps").textContent = `${formatUnit(energy.compressor_run_hours, 1, "h")} / ${energy.gap_capped_count} ${pluralize(energy.gap_capped_count, PLURALS.gap)}`;

  const heaterValEl = $("en-dhw-heater");
  const heaterSubEl = $("en-dhw-heater-sub");
  const combinedValEl = $("en-total-with-heater");
  const combinedSubEl = $("en-total-with-heater-sub");
  const hasHeater = energy.dhw_heater_kwh !== null && energy.dhw_heater_kwh !== undefined;
  if (hasHeater) {
    if (heaterValEl) heaterValEl.textContent = formatUnit(energy.dhw_heater_kwh, 2, "kWh");
    if (heaterSubEl) {
      const cycles = energy.dhw_heater_cycles ?? 0;
      heaterSubEl.textContent = t("energy.dhwHeaterSub", {
        hours: formatUnit(energy.dhw_heater_active_hours ?? 0, 2, "h"),
        cycles,
        cycleWord: pluralize(cycles, PLURALS.cycle),
        peak: formatUnit(energy.dhw_heater_peak_w ?? 0, 0, "W"),
      });
    }
    if (combinedValEl) {
      combinedValEl.textContent = formatUnit(energy.total_electric_with_heater_kwh, 2, "kWh");
    }
    if (combinedSubEl) {
      combinedSubEl.textContent = t("energy.totalWithHeaterSub", {
        hp: formatUnit(totalKwh, 2, "kWh"),
        heater: formatUnit(energy.dhw_heater_kwh, 2, "kWh"),
      });
    }
  } else {
    if (heaterValEl) heaterValEl.textContent = "—";
    if (heaterSubEl) heaterSubEl.textContent = t("energy.dhwHeaterNoData");
    if (combinedValEl) combinedValEl.textContent = "—";
    if (combinedSubEl) combinedSubEl.textContent = "—";
  }

  charts.renderEnergy(energy, { tz: state.tz });
}

function populateEnergyCalMonthSelect() {
  const sel = $("energy-cal-month-select");
  if (!sel) return;
  const current = state.energyCalMonth || new Date().getMonth() + 1;
  const fmt = new Intl.DateTimeFormat(getLocale(), { month: "long", timeZone: "UTC" });
  sel.replaceChildren();
  for (let m = 1; m <= 12; m += 1) {
    const raw = fmt.format(new Date(Date.UTC(2026, m - 1, 1)));
    const label = raw.charAt(0).toUpperCase() + raw.slice(1);
    const opt = document.createElement("option");
    opt.value = String(m);
    opt.textContent = label;
    if (m === current) opt.selected = true;
    sel.appendChild(opt);
  }
  sel.hidden = state.energyCalMode !== "month";
}

function populateEnergyCalYearSelect(availableYears) {
  const sel = $("energy-cal-year-select");
  if (!sel) return;
  const fallbackYear = state.energyCalYear || new Date().getFullYear();
  const years =
    Array.isArray(availableYears) && availableYears.length > 0
      ? availableYears
      : [fallbackYear];
  sel.replaceChildren();
  for (const y of years) {
    const opt = document.createElement("option");
    opt.value = String(y);
    opt.textContent = String(y);
    if (y === state.energyCalYear) opt.selected = true;
    sel.appendChild(opt);
  }
}

function syncEnergyCalControlsUi() {
  document.querySelectorAll("#energy-cal-mode-group [data-cal-mode]").forEach((btn) => {
    const active = btn.dataset.calMode === state.energyCalMode;
    btn.classList.toggle("is-active", active);
    btn.setAttribute("aria-pressed", String(active));
  });
  const monthSel = $("energy-cal-month-select");
  if (monthSel) monthSel.hidden = state.energyCalMode !== "month";
}

function renderEnergyCalendarFromCache() {
  const report = state.energyCalendarCache;
  syncEnergyCalControlsUi();
  populateEnergyCalMonthSelect();
  if (!report) return;
  populateEnergyCalYearSelect(report.available_years);

  const noteEl = $("energy-cal-note");
  if (noteEl) {
    let periodLabel = String(report.year);
    if (report.mode === "month" && report.month) {
      const fmt = new Intl.DateTimeFormat(getLocale(), { month: "long", timeZone: "UTC" });
      const mName = fmt.format(new Date(Date.UTC(report.year, report.month - 1, 1)));
      periodLabel = `${mName.charAt(0).toUpperCase() + mName.slice(1)} ${report.year}`;
    }
    noteEl.textContent = t("energy.calSummary", {
      period: periodLabel,
      total: formatUnit(report.total_kwh, 2, "kWh"),
      temp: formatUnit(report.avg_outdoor_temp_c, 1, "°C"),
    });
  }
  charts.renderEnergyCalendar(report, { tz: state.tz });
}

async function fetchEnergyCalendar() {
  const params = {
    mode: state.energyCalMode,
    model: state.model,
    tz: state.tz,
  };
  if (state.energyCalYear !== null) params.year = state.energyCalYear;
  if (state.energyCalMode === "month" && state.energyCalMonth !== null) {
    params.month = state.energyCalMonth;
  }
  try {
    const report = await api.getEnergyCalendar(params, "energy-calendar");
    if (!report) return;
    state.energyCalendarCache = report;
    state.energyCalYear = report.year;
    if (report.mode === "month" && report.month !== null) {
      state.energyCalMonth = report.month;
    }
    renderEnergyCalendarFromCache();
  } catch (err) {
    if (err instanceof ApiError) {
      showBanner(
        () => t("banner.requestFailed", { status: statusLabel(err), detail: err.detail }),
        { isError: true }
      );
    }
  }
}

async function fetchEnergyTab() {
  const winParams = buildWindowParams();
  const [energyRes, profileRes] = await Promise.allSettled([
    api.getEnergy({ ...winParams, bucket: state.energyBucket, model: state.model }),
    api.getEnergyTemperatureProfile({ ...winParams, model: state.model }),
    fetchEnergyCalendar(),
  ]);

  const energy = energyRes.status === "fulfilled" ? energyRes.value : null;
  if (energy) {
    state.energyCache = energy;
    renderEnergySummaryAndChart(energy);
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
  state.foulingCache = fouling;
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
    td.textContent = t("diag.noErrors");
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
      row.ok ? t("diag.statusRetried") : t("diag.statusFailed"),
      formatUnit(row.poll_latency_ms, 0, "ms"),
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

function formatDecodedValue(val, unit) {
  if (val === null || val === undefined) return "∅";
  if (typeof val === "boolean") {
    return val ? t("actuators.on") : t("actuators.off");
  }
  const formatted =
    typeof val === "number" ? formatAxisNumber(val, 3) : String(val);
  return unit ? `${formatted} ${unit}` : formatted;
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
    td.textContent = t("diag.noSnapshots");
    tr.appendChild(td);
    tbody.appendChild(tr);
    return;
  }

  for (const snap of items) {
    const tr = document.createElement("tr");
    const tdTime = document.createElement("td");
    tdTime.textContent = fmtTime.full(Date.parse(snap.ts));
    const tdReason = document.createElement("td");
    tdReason.textContent = translateSnapshotReason(snap.reason);
    const tdLat = document.createElement("td");
    tdLat.textContent = formatUnit(snap.poll_latency_ms, 0, "ms");

    const tdDiff = document.createElement("td");
    if (!snap.diff || snap.diff.length === 0) {
      tdDiff.textContent =
        snap.reason === "startup" ? t("diag.baselineCaptured") : t("diag.noChanges");
    } else {
      for (const d of snap.diff) {
        const chip = document.createElement("span");
        chip.className = "diff-chip";
        const localized = d.key
          ? translateRegisterLabel(d.key, { name: d.name, verified: d.verified }, d.name)
          : d.name;
        const label = localized;
        const oldTxt = formatDecodedValue(d.old_decoded, d.unit);
        const newTxt = formatDecodedValue(d.new_decoded, d.unit);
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
    td.textContent = t("diag.calUnavailable");
    tr.appendChild(td);
    tbody.appendChild(tr);
    return;
  }
  if (metaEl) {
    const updated = cal.updated_at ? fmtTime.full(Date.parse(cal.updated_at)) : "—";
    metaEl.textContent = t("diag.calMetaFmt", {
      name: cal.name,
      updated,
      notes: cal.notes ? ` · ${cal.notes}` : "",
    });
  }
  const pairs = [
    [t("cal.defaultModel"), cal.default_comp_model.toUpperCase(), t("cal.invEff"), formatNumber(cal.inverter_efficiency, 3)],
    [t("cal.motorPf"), formatNumber(cal.motor_pf, 3), t("cal.invOverhead"), formatUnit(cal.inverter_active_overhead_w, 1, "W")],
    [t("cal.fanIdleMax"), `${formatNumber(cal.fan_idle_w, 1)} / ${formatNumber(cal.fan_max_w, 1)} W`, t("cal.fanRefRpm"), formatUnit(cal.fan_ref_rpm, 0, "rpm")],
    [t("cal.pumpMinVar"), `${formatNumber(cal.pump_min_w, 1)} / ${formatNumber(cal.pump_var_w, 1)} W`, t("cal.standbyW"), formatUnit(cal.standby_w, 1, "W")],
    [t("cal.chassisW"), formatUnit(cal.chassis_heater_w, 1, "W"), t("cal.crankW"), formatUnit(cal.crank_heater_w, 1, "W")],
    [t("cal.backupW"), formatUnit(cal.backup_heater_w, 1, "W"), t("cal.profileName"), cal.name],
    [
      t("cal.field.estimated_flow_lpm"),
      formatUnit(cal.estimated_flow_lpm, 1, "L/min"),
      t("cal.field.glycol_heat_cap_wh_per_l_k"),
      formatUnit(cal.glycol_heat_cap_wh_per_l_k, 2, "Wh/(L·K)"),
    ],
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

function renderDiagnosticsSummaryAndChart(diag, fmtTime) {
  const f = diag.summary.fast;
  const s = diag.summary.slow;
  $("diag-bucket-badge").textContent = diag.bucket;
  $("diag-fast-ok").textContent =
    f.ok_rate_pct !== null
      ? `${formatUnit(f.ok_rate_pct, 1, "%")} (${f.ok_cycles}/${f.total_cycles})`
      : t("diag.noCycles");
  $("diag-fast-lat").textContent =
    f.p50_latency_ms !== null
      ? `${formatNumber(f.p50_latency_ms, 0)} / ${formatNumber(f.p95_latency_ms, 0)} / ${formatNumber(f.max_latency_ms, 0)} ms`
      : "—";
  $("diag-fast-err").textContent = `${f.total_recovered_retries} ${pluralize(f.total_recovered_retries, PLURALS.retry)} / ${f.total_errors} ${pluralize(f.total_errors, PLURALS.error)}`;
  $("diag-slow-ok").textContent =
    s.ok_rate_pct !== null
      ? `${formatUnit(s.ok_rate_pct, 1, "%")} (${s.ok_cycles}/${s.total_cycles})`
      : t("diag.noCycles");
  $("diag-slow-lat").textContent =
    s.p50_latency_ms !== null
      ? `${formatNumber(s.p50_latency_ms, 0)} / ${formatNumber(s.max_latency_ms, 0)} ms`
      : "—";

  charts.renderDiagnostics(diag, { tz: state.tz });
  renderErrorsTable(diag.recent_errors, fmtTime);
}

async function fetchDiagnosticsTab() {
  const fmtTime = createLocaleTimeFormatter(state.tz);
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
    state.diagnosticsCache = diag;
    renderDiagnosticsSummaryAndChart(diag, fmtTime);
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
    state.snapshotsCache = snaps;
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

async function fetchSettingsTab() {
  const [settingsRes, statusRes, cmdsRes, auditRes, calRes] = await Promise.allSettled([
    api.getSettings(),
    api.getControlStatus(),
    api.getControlCommands({ limit: 20 }),
    api.getControlAudit({ limit: 30 }),
    api.getCalibration(),
  ]);

  const settings = settingsRes.status === "fulfilled" ? settingsRes.value : null;
  const status = statusRes.status === "fulfilled" ? statusRes.value : null;
  const cmds = cmdsRes.status === "fulfilled" ? cmdsRes.value?.items || [] : null;
  const auditItems = auditRes.status === "fulfilled" ? auditRes.value?.items || [] : null;
  const cal = calRes.status === "fulfilled" && calRes.value ? calRes.value : state.calibration;

  if (settings && !settingsCtrl?.isEditMode()) {
    state.settingsCache = settings;
  }
  settingsCtrl?.setData({
    settings,
    status,
    statusFailed: statusRes.status === "rejected",
    commandList: cmds,
    auditList: auditItems,
  });
  if (cal) {
    if (!calibrationCtrl?.isEditMode()) {
      state.calibration = cal;
    }
    calibrationCtrl?.setData(cal);
  }

  if (settingsRes.status === "rejected" && settingsRes.reason instanceof ApiError) {
    throw settingsRes.reason;
  }
}

async function handleCalibrationSaved(updated) {
  state.calibration = updated;
  // Invalidate derived caches so updated COP/power constants propagate immediately
  state.energyCache = null;
  state.energyProfileCache = null;
  state.energyCalendarCache = null;
  state.foulingCache = null;
  state.telemetryCache = null;
  state.lastTelemetryTsMs = null;

  const fmtTime = createLocaleTimeFormatter(state.tz);
  renderCalibrationTable(updated, fmtTime);

  const [metaRes, settingsRes] = await Promise.allSettled([
    api.getMetadata(),
    api.getSettings(),
  ]);
  if (metaRes.status === "fulfilled" && metaRes.value) {
    state.metadata = metaRes.value;
    renderDeviceSubtitle();
    renderCopWidget();
  }
  if (settingsRes.status === "fulfilled" && settingsRes.value) {
    if (!settingsCtrl?.isEditMode()) {
      state.settingsCache = settingsRes.value;
    }
    settingsCtrl?.setSettings(settingsRes.value);
  }
  await refreshLive();
  fetchTodayEnergy();
}

/* ---------------- Cache-Only Re-Render (PL/EN Switch & Theme Change) ---------------- */

function rerenderActiveTabFromCache() {
  const fmtTime = createLocaleTimeFormatter(state.tz);
  renderForecastPanel();
  if (state.activeTab === "overview" && state.telemetryCache) {
    updateOverviewBadges(state.telemetryCache);
    charts.renderOverview(state.telemetryCache, state.metadata, {
      showRefrigerant: state.showRefrigerant,
      showStateBands: state.showStateBands,
      showIndoorTemp: state.showIndoorTemp,
      auxHistory: state.auxHistoryCache,
      preserveZoom: true,
      tz: state.tz,
    });
  } else if (state.activeTab === "energy") {
    if (state.energyCache) {
      renderEnergySummaryAndChart(state.energyCache);
    }
    if (state.energyProfileCache) {
      renderEnergyProfileCharts(state.energyProfileCache);
    }
    if (state.energyCalendarCache) {
      renderEnergyCalendarFromCache();
    } else {
      populateEnergyCalMonthSelect();
    }
  } else if (state.activeTab === "fouling" && state.foulingCache) {
    charts.renderFouling(state.foulingCache, { tz: state.tz });
  } else if (state.activeTab === "diagnostics") {
    if (state.diagnosticsCache) {
      renderDiagnosticsSummaryAndChart(state.diagnosticsCache, fmtTime);
    }
    if (state.relaysCache) {
      updateRelaysBadge(state.relaysCache);
      charts.renderRelays(state.relaysCache, state.metadata, {
        hideConstantBits: state.hideConstantBits,
        tz: state.tz,
      });
    }
    if (state.snapshotsCache) {
      renderSnapshotsTable(state.snapshotsCache.items, fmtTime);
    }
    if (state.calibration) {
      renderCalibrationTable(state.calibration, fmtTime);
    }
  } else if (state.activeTab === "settings") {
    settingsCtrl?.rerenderFromCache();
    calibrationCtrl?.rerenderFromCache();
  }
}

function setLanguage(lang, { rerender = true } = {}) {
  const activeLang = setLang(lang);
  updateLangSwitcherUi(activeLang);
  applyDomTranslations(document, activeLang);
  updatePauseButton();
  syncThemeUi(document.documentElement.dataset.theme === "light" ? "light" : "dark");
  updateStatusPillTitle();
  updateRangeDropdownLabel();
  renderDeviceSubtitle();
  renderTodayEnergy();
  renderLiveKpis(state.liveCache);
  renderAuxLive(state.auxLiveCache);
  if (bannerMessage) $("error-banner-text").textContent = bannerMessage();
  requestAnimationFrame(() => {
    syncNavIndicator();
    syncPresetIndicator();
  });
  if (rerender) {
    rerenderActiveTabFromCache();
    requestAnimationFrame(() => charts.resizeAll());
  }
}

/* ---------------- Active Tab Orchestration ---------------- */

async function loadActiveTab({ resetZoom = false } = {}) {
  api.abort("telemetry");
  api.abort("telemetry-tail");
  api.abort("aux-history");
  api.abort("diagnostics-relays");
  api.abort("energy");
  api.abort("energy-profile");
  api.abort("energy-calendar");
  api.abort("fouling");
  api.abort("diagnostics");
  api.abort("snapshots");
  api.abort("settings");
  api.abort("control-status");
  api.abort("control-commands");
  api.abort("control-audit");

  try {
    if (state.activeTab === "overview") {
      await fetchFullOverview({ resetZoom });
    } else if (state.activeTab === "energy") {
      await fetchEnergyTab();
    } else if (state.activeTab === "fouling") {
      await fetchFoulingTab();
    } else if (state.activeTab === "diagnostics") {
      await fetchDiagnosticsTab();
    } else if (state.activeTab === "settings") {
      await fetchSettingsTab();
    }
    clearRequestBanner();
  } catch (err) {
    if (err instanceof ApiError) {
      showBanner(
        () => t("banner.requestFailed", { status: statusLabel(err), detail: err.detail }),
        { isError: true }
      );
    }
  }
}

function setActiveTab(tab) {
  if (state.activeTab === "settings" && tab !== "settings") {
    settingsCtrl?.onTabLeave();
  }
  state.activeTab = tab;
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    const active = btn.dataset.tab === tab;
    btn.classList.toggle("is-active", active);
    btn.setAttribute("aria-selected", String(active));
    btn.setAttribute("tabindex", active ? "0" : "-1");
  });
  document.querySelectorAll(".tab-panel").forEach((panel) => {
    panel.hidden = panel.id !== `panel-${tab}`;
  });
  syncNavIndicator();
  renderForecastPanel();
  loadActiveTab({ resetZoom: false }).then(() => {
    requestAnimationFrame(() => {
      syncNavIndicator();
      charts.resizeAll();
    });
  });
}

function setModel(model) {
  if (model === state.model) return;
  state.model = model;
  state.todayScop = null;
  state.todayEnergyKwh = undefined;
  renderLiveKpis(withoutModelValues(state.liveCache));
  renderTodayEnergy();
  syncModelUi(model);
  // Refresh live KPIs + Today kWh + active tab so VI/Direct never mix
  refreshLive();
  fetchTodayEnergy();
  loadActiveTab({ resetZoom: false });
}

function setPreset(preset) {
  $("range-btn")?.classList.remove("is-active");
  $("range-dropdown-btn")?.classList.remove("is-active");
  closeRangePopover();
  state.preset = preset;
  state.customStart = null;
  state.customEnd = null;
  $("custom-start").value = "";
  $("custom-end").value = "";
  document.querySelectorAll("[data-preset]").forEach((btn) => {
    btn.classList.toggle("is-active", btn.dataset.preset === preset);
  });
  updateRangeDropdownLabel();
  requestAnimationFrame(() => syncPresetIndicator());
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

  // Collapsible desktop sidebar
  const sidebarEl = $("sidebar");
  $("sidebar-toggle")?.addEventListener("click", () => {
    setSidebarExpanded(!isSidebarExpanded());
  });
  sidebarEl?.addEventListener("transitionend", (e) => {
    if (e.propertyName === "width") {
      syncNavIndicator();
      charts.resizeAll();
    }
  });

  // Keep --topbar-h synced with actual sticky header height
  const topbarEl = $("topbar");
  if (topbarEl && typeof ResizeObserver !== "undefined") {
    const updateTopbarH = () => {
      document.documentElement.style.setProperty("--topbar-h", `${Math.round(topbarEl.getBoundingClientRect().height)}px`);
    };
    updateTopbarH();
    new ResizeObserver(updateTopbarH).observe(topbarEl);
  }

  // Time-range popover (desktop calendar trigger + mobile dropdown trigger)
  const popover = $("range-popover");
  if (popover && supportsNativePopover) {
    popover.hidden = false;
    popover.addEventListener("toggle", (e) => {
      const open = e.newState === "open";
      setRangeTriggersExpanded(open);
      if (open && !CSS.supports("position-area", "block-end")) {
        positionRangePopoverFallback(lastRangeTrigger || $("range-dropdown-btn") || $("range-btn"));
      }
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && popover.matches(":popover-open")) {
        closeRangePopover();
      }
    });
  } else {
    document.addEventListener("click", (e) => {
      if (!popover || popover.hidden) return;
      if (
        popover.contains(e.target) ||
        $("range-btn")?.contains(e.target) ||
        $("range-dropdown-btn")?.contains(e.target)
      ) {
        return;
      }
      closeRangePopover();
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && popover && !popover.hidden) {
        closeRangePopover();
      }
    });
  }

  $("range-btn")?.addEventListener("click", (e) => {
    e.stopPropagation();
    toggleRangePopover(e.currentTarget);
  });
  $("range-dropdown-btn")?.addEventListener("click", (e) => {
    e.stopPropagation();
    toggleRangePopover(e.currentTarget);
  });

  document.querySelectorAll("#lang-group, #settings-lang-group").forEach((grp) => {
    grp.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-lang]");
      if (!btn || btn.dataset.lang === getLang()) return;
      setLanguage(btn.dataset.lang, { rerender: true });
    });
  });

  document.querySelectorAll("#preset-group, #popover-preset-group").forEach((grp) => {
    grp.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-preset]");
      if (!btn) return;
      setPreset(btn.dataset.preset);
    });
  });

  document.querySelectorAll("#model-group, #settings-model-group").forEach((grp) => {
    grp.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-model]");
      if (!btn) return;
      setModel(btn.dataset.model);
    });
  });

  $("custom-range-form")?.addEventListener("submit", (e) => {
    e.preventDefault();
    const startVal = $("custom-start").value;
    const endVal = $("custom-end").value;
    if (!startVal) {
      showBanner(() => t("banner.customStartRequired"));
      return;
    }
    state.customStart = startVal;
    state.customEnd = endVal || null;
    $("range-btn")?.classList.add("is-active");
    $("range-dropdown-btn")?.classList.add("is-active");
    document.querySelectorAll("[data-preset]").forEach((btn) => {
      btn.classList.remove("is-active");
    });
    updateRangeDropdownLabel();
    syncPresetIndicator();
    closeRangePopover();
    loadActiveTab({ resetZoom: true });
  });

  $("pause-btn")?.addEventListener("click", () => {
    state.paused = !state.paused;
    updatePauseButton();
    renderSchematic(state.liveCache, true);
    if (!state.paused) {
      pollLiveAndTail();
    }
  });

  $("refresh-btn")?.addEventListener("click", (e) => {
    const btn = e.currentTarget;
    btn.classList.remove("is-spinning");
    void btn.offsetWidth;
    btn.classList.add("is-spinning");
    refreshLive();
    refreshForecast({ force: true });
    fetchTodayEnergy();
    loadActiveTab({ resetZoom: false });
  });

  const tabBtns = Array.from(document.querySelectorAll(".tab-btn"));
  tabBtns.forEach((btn, idx) => {
    btn.addEventListener("click", () => setActiveTab(btn.dataset.tab));
    btn.addEventListener("keydown", (e) => {
      let targetIdx = null;
      if (e.key === "ArrowRight" || e.key === "ArrowDown") {
        targetIdx = (idx + 1) % tabBtns.length;
      } else if (e.key === "ArrowLeft" || e.key === "ArrowUp") {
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

  window.addEventListener("resize", () => {
    syncNavIndicator();
    syncPresetIndicator();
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
        showIndoorTemp: state.showIndoorTemp,
        auxHistory: state.auxHistoryCache,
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
        showIndoorTemp: state.showIndoorTemp,
        auxHistory: state.auxHistoryCache,
        preserveZoom: true,
        tz: state.tz,
      });
    }
  });

  $("toggle-indoor-temp")?.addEventListener("change", (e) => {
    state.showIndoorTemp = e.target.checked;
    if (state.telemetryCache) {
      charts.renderOverview(state.telemetryCache, state.metadata, {
        showRefrigerant: state.showRefrigerant,
        showStateBands: state.showStateBands,
        showIndoorTemp: state.showIndoorTemp,
        auxHistory: state.auxHistoryCache,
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

  $("energy-cal-mode-group")?.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-cal-mode]");
    if (!btn) return;
    const nextMode = btn.dataset.calMode;
    if (!nextMode || nextMode === state.energyCalMode) return;
    state.energyCalMode = nextMode;
    syncEnergyCalControlsUi();
    fetchEnergyCalendar();
  });

  $("energy-cal-month-select")?.addEventListener("change", (e) => {
    const m = Number(e.target.value);
    if (!Number.isInteger(m) || m < 1 || m > 12) return;
    state.energyCalMonth = m;
    fetchEnergyCalendar();
  });

  $("energy-cal-year-select")?.addEventListener("change", (e) => {
    const y = Number(e.target.value);
    if (!Number.isInteger(y) || y < 2020 || y > 2100) return;
    state.energyCalYear = y;
    fetchEnergyCalendar();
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

  const root = document.documentElement;
  syncThemeUi(root.dataset.theme === "light" ? "light" : "dark");
  $("theme-btn")?.addEventListener("click", () => {
    setTheme(root.dataset.theme === "light" ? "dark" : "light");
  });
  $("settings-theme-group")?.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-theme-choice]");
    if (!btn) return;
    setTheme(btn.dataset.themeChoice);
  });
}

async function bootstrap() {
  initWidgetDetails();
  settingsCtrl = createSettingsController({
    api,
    charts,
    getTz: () => state.tz,
    onSettingsRefreshed: (s) => {
      state.settingsCache = s;
    },
  });
  calibrationCtrl = createCalibrationController({
    api,
    getTz: () => state.tz,
    onCalibrationSaved: handleCalibrationSaved,
  });
  setLanguage(getLang(), { rerender: false });
  bindEvents();

  let calWarning = false;
  const [metaResult, calResult] = await Promise.allSettled([
    api.getMetadata(),
    api.getCalibration(),
  ]);

  if (metaResult.status === "fulfilled" && metaResult.value) {
    const m = metaResult.value;
    state.metadata = m;
    state.tz = m.display_timezone || "Europe/Warsaw";
    state.fastIntervalMs = Math.max(5_000, Math.round((m.fast_interval_s || 25) * 1000));
    renderDeviceSubtitle();
    updateStatusPillTitle();
  } else {
    showBanner(() => t("banner.metaFailed"), { isError: true });
  }

  if (calResult.status === "fulfilled" && calResult.value) {
    state.calibration = calResult.value;
    state.model = calResult.value.default_comp_model || "vi";
  } else {
    state.model = "vi";
    calWarning = true;
  }

  syncModelUi(state.model);
  updateRangeDropdownLabel();
  requestAnimationFrame(() => {
    syncNavIndicator();
    syncPresetIndicator();
  });

  if (calWarning) {
    showBanner(() => t("banner.calFallback"));
  }

  renderCopWidget();
  renderForecastPanel();
  refreshForecast({ force: true });
  await refreshLive();

  fetchTodayEnergy();
  await loadActiveTab({ resetZoom: true });
  startPollingTimer();
}

bootstrap();
