/**
 * Settings ("Ustawienia") tab renderer and Phase 4c Modbus control controller.
 * - Default strictly read-only view (zero active inputs).
 * - Allowlist-gated Edit Mode unlocking only `write_candidate && write_policy?.enabled`
 *   (the 21 verified FC05/FC06 registers).
 * - Consolidated batch preview -> confirm modal with sequential 1/N..N/N execution,
 *   live polling, inline queued Cancel, and 409 refresh/re-preview handling.
 * - Compact Control Queue & Audit drawer with expandable per-command timelines.
 * - Builds DOM exclusively with createElement/textContent (zero untrusted innerHTML).
 */

import { ApiError } from "/static/api.js";
import { bindModal } from "/static/modal.js";
import {
  formatAge,
  formatAxisNumber,
  formatDateTime,
  formatNumber,
  formatUnit,
  getLang,
  t,
  translateRegisterLabel,
  translateSnapshotReason,
} from "/static/i18n.js";

const DAY_KEYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
const POLL_INTERVAL_MS = 650;
const TERMINAL_SUCCESS = new Set(["succeeded", "dry_run_ok", "skipped_noop"]);
const NON_TERMINAL = new Set(["queued", "executing"]);

const ENUM_TRANSLATIONS = {
  work_mode: {
    pl: {
      0: "Chłodzenie",
      1: "Grzanie",
      2: "CWU",
      3: "CWU + Chłodzenie",
      4: "CWU + Grzanie",
    },
    en: {
      0: "Cooling",
      1: "Heating",
      2: "Hot Water",
      3: "Hot Water + Cool",
      4: "Hot Water + Heat",
    },
  },
  pump_work_mode: {
    pl: {
      0: "Normalny",
      1: "Na żądanie",
      2: "Interwałowy",
    },
    en: {
      0: "Normal",
      1: "Demand",
      2: "Interval",
    },
  },
  fan_mode: {
    pl: {
      0: "Dzienny",
      1: "Nocny",
      2: "EcoMode",
      3: "Ciśnieniowy",
    },
    en: {
      0: "Daytime",
      1: "Night",
      2: "EcoMode",
      3: "Pressure",
    },
  },
};

const MANUAL_HW_TRANSLATIONS = {
  circulation_pump_speed: {
    pl: { name: "Bieg pompy obiegowej", notes: "Stała 3-biegowa pompa AC na biegu 3 (93 W); bieg 1 = 46 W." },
    en: { name: "Circulation Pump Speed", notes: "Fixed 3-speed AC pump set to Speed 3 (93 W); Speed 1 = 46 W." },
  },
  dhw_immersion_heater: {
    pl: { name: "Grzałka CWU (gniazdko z timerem)", notes: "Niezależny timer gniazdkowy (maks. ~2,33 kWh/dobę); poza Modbus Carel." },
    en: { name: "DHW Immersion Heater (Standalone Timer)", notes: "Independent socket plug timer (~2.33 kWh/day max); not wired to Carel Modbus." },
  },
  estimated_flow_lpm: {
    pl: { name: "Szacowany przepływ hydrauliczny", notes: "Używany do szacowania COP hydraulicznego na biegu 3." },
    en: { name: "Estimated Hydraulic Flow", notes: "Used for hydraulic COP estimation at Speed 3." },
  },
  glycol_heat_cap_wh_per_l_k: {
    pl: { name: "Pojemność cieplna roztworu (glikol)", notes: "Roztwór glikolu w obiegu CO i górnej wężownicy CWU." },
    en: { name: "Working Fluid Heat Capacity (Glycol)", notes: "Glycol-water solution across CO loop and upper DHW coil." },
  },
  hydraulic_topology: {
    pl: { name: "Topologia obiegu hydraulicznego", value: "Szeregowy (bez zaworu 3D)", notes: "B2 → Pompa → górna wężownica CWU 300 l → CO → B1; solar na dolnej wężownicy." },
    en: { name: "Hydraulic Loop Topology", value: "Series (no 3-way valve)", notes: "B2 → Pump → DHW 300 L upper coil → CO → B1; solar thermal on lower coil." },
  },
};

function clearEl(el) {
  if (el) el.replaceChildren();
}

function isEditableParam(param) {
  if (!param || param.write_candidate !== true || !param.write_policy || param.write_policy.enabled !== true) {
    return false;
  }
  if (param.value === null || param.value === undefined) {
    return false;
  }
  if (param.data_type === "bool" || param.data_type === "int16" || param.data_type === "uint16") {
    return true;
  }
  if (
    param.data_type === "enum" &&
    Array.isArray(param.write_policy.allowed_values) &&
    param.write_policy.allowed_values.length > 0
  ) {
    return true;
  }
  return false;
}

function formatEnumOption(param, code) {
  const lang = getLang();
  const numCode = Number(code);
  const localMap = ENUM_TRANSLATIONS[param?.key]?.[lang];
  if (localMap && localMap[numCode]) {
    return `${localMap[numCode]} (${numCode})`;
  }
  const serverLabel = param?.enum_values?.[numCode] ?? param?.enum_values?.[String(numCode)];
  if (serverLabel) {
    return `${serverLabel} (${numCode})`;
  }
  return t("settings.enumUnknown", { code: numCode });
}

function verificationBadge(status) {
  const span = document.createElement("span");
  const key = `settings.badge.${status}`;
  span.className = `verify-badge verify-${status}`;
  span.textContent = t(key);
  return span;
}

function commandStatusLabel(status) {
  if (!status) return "—";
  const key = `ctrl.status.${status}`;
  const translated = t(key);
  return translated === key ? String(status) : translated;
}

function commandStatusBadge(status) {
  const span = document.createElement("span");
  span.className = `cmd-badge cmd-status-${status || "unknown"}`;
  span.textContent = commandStatusLabel(status);
  return span;
}

function stepDecimals(step) {
  if (step === null || step === undefined) return 0;
  const s = String(step);
  const idx = s.indexOf(".");
  return idx === -1 ? 0 : s.length - idx - 1;
}

function formatParamValue(item) {
  if (item === null || item === undefined || item.value === null || item.value === undefined) {
    return "—";
  }
  const lang = getLang();
  if (item.data_type === "bool" || typeof item.value === "boolean") {
    return item.value ? t("actuators.on") : t("actuators.off");
  }
  if (item.data_type === "enum") {
    const code = Number(item.value);
    const localMap = ENUM_TRANSLATIONS[item.key]?.[lang];
    if (localMap && localMap[code]) {
      return `${localMap[code]} (${code})`;
    }
    if (item.enum_label) {
      return `${item.enum_label} (${code})`;
    }
    return t("settings.enumUnknown", { code });
  }
  if (typeof item.value === "number") {
    const formatted = formatAxisNumber(item.value, item.data_type === "float32" ? 2 : 1, lang);
    return item.unit ? `${formatted} ${item.unit}` : formatted;
  }
  return item.unit ? `${item.value} ${item.unit}` : String(item.value);
}

function formatPreviewValue(val, unit, dataType = null, param = null) {
  if (val === null || val === undefined) return "—";
  if (dataType === "bool" || typeof val === "boolean") {
    return val ? t("actuators.on") : t("actuators.off");
  }
  if (dataType === "enum") {
    return formatEnumOption(param, Number(val));
  }
  if (typeof val === "number") {
    const formatted = formatAxisNumber(val, 2, getLang());
    return unit ? `${formatted} ${unit}` : formatted;
  }
  return unit ? `${val} ${unit}` : String(val);
}

function formatRaw(val) {
  if (val === null || val === undefined) return "∅";
  if (typeof val === "boolean") return val ? "true" : "false";
  return String(val);
}

function formatAddr(item) {
  if (!item) return "";
  const fc = `FC${String(item.fc).padStart(2, "0")}`;
  if (item.register_count > 1) {
    return `${fc}@${item.address}..${item.address + item.register_count - 1}`;
  }
  return `${fc}@${item.address}`;
}

function formatWriteCmd(fc, address) {
  const writeFc = Number(fc) === 1 ? "FC05" : "FC06";
  return `${writeFc} @ ${address}`;
}

function paramDisplayName(key, fallbackName = "") {
  return translateRegisterLabel(key, { name: fallbackName || key, verified: true }, fallbackName || key);
}

function validateParamDraft(param, rawText, badInput = false) {
  if (param.data_type === "bool") {
    return { valid: true, value: Boolean(rawText), errorKey: null, errorVars: null };
  }
  const wp = param.write_policy || {};
  const minVal = wp.min_value;
  const maxVal = wp.max_value;
  const stepVal = wp.step ?? 1;
  const decimals = stepDecimals(stepVal);

  const trimmed = String(rawText ?? "").trim().replace(",", ".");
  if (badInput || trimmed === "") {
    return { valid: false, value: null, errorKey: "ctrl.errInvalidNum", errorVars: null };
  }
  const num = Number(trimmed);
  if (!Number.isFinite(num)) {
    return { valid: false, value: null, errorKey: "ctrl.errInvalidNum", errorVars: null };
  }
  if (minVal !== null && minVal !== undefined && num < minVal - 1e-9) {
    return {
      valid: false,
      value: null,
      errorKey: "ctrl.errRange",
      errorVars: { min: formatAxisNumber(minVal, decimals), max: formatAxisNumber(maxVal, decimals) },
    };
  }
  if (maxVal !== null && maxVal !== undefined && num > maxVal + 1e-9) {
    return {
      valid: false,
      value: null,
      errorKey: "ctrl.errRange",
      errorVars: { min: formatAxisNumber(minVal, decimals), max: formatAxisNumber(maxVal, decimals) },
    };
  }
  if (stepVal === 1 && Math.abs(num - Math.round(num)) > 1e-6) {
    return { valid: false, value: null, errorKey: "ctrl.errInt", errorVars: null };
  }
  if (stepVal > 0 && minVal !== null && minVal !== undefined) {
    const steps = (num - minVal) / stepVal;
    if (Math.abs(steps - Math.round(steps)) > 1e-5) {
      return {
        valid: false,
        value: null,
        errorKey: "ctrl.errStep",
        errorVars: { step: formatAxisNumber(stepVal, decimals) },
      };
    }
  }
  const normalized = stepVal === 1 ? Math.round(num) : Number(num.toFixed(decimals));
  return { valid: true, value: normalized, errorKey: null, errorVars: null };
}

function valuesEqual(a, b) {
  if (typeof a === "boolean" || typeof b === "boolean") {
    return typeof a === typeof b && a === b;
  }
  return Math.abs(Number(a) - Number(b)) <= 1e-9;
}

function abortableSleep(ms, signal) {
  return new Promise((resolve) => {
    if (signal?.aborted) {
      resolve(false);
      return;
    }
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve(true);
    }, ms);
    function onAbort() {
      clearTimeout(timer);
      resolve(false);
    }
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

/**
 * Create a control-aware Settings tab renderer & modal orchestration controller.
 */
export function createSettingsController({ api, charts, getTz, onSettingsRefreshed = null }) {
  let settingsData = null;
  let pendingSettingsData = null;
  let controlStatus = null;
  let controlStatusError = false;
  let commands = [];
  let audit = [];
  let auditTab = "commands";
  let expandedCommandIds = new Set();
  let commandDetailsCache = new Map();

  let activeCurveMode = "heat";
  let editMode = false;
  /** @type {Map<string, { param: any, value: boolean | number }>} */
  const baselines = new Map();
  /** @type {Map<string, { rawText: string, value: boolean | number | null, valid: boolean, errorKey: string | null, errorVars: object | null }>} */
  const drafts = new Map();

  let modalState = null;

  const modalEl = document.getElementById("control-modal");
  const modal = bindModal(modalEl, {
    onBeforeClose: () => {
      abortModalPending();
    },
    onAfterClose: () => {
      modalState = null;
    },
  });

  // Prevent scroll-wheel accidental increments on focused number inputs inside Settings
  const settingsPanel = document.getElementById("panel-settings");
  if (settingsPanel) {
    settingsPanel.addEventListener(
      "wheel",
      (e) => {
        const target = e.target;
        if (target && target.tagName === "INPUT" && target.type === "number" && document.activeElement === target) {
          e.preventDefault();
        }
      },
      { passive: false }
    );
  }

  function abortModalPending() {
    if (!modalState) return;
    if (modalState.previewController) {
      modalState.previewController.abort();
      modalState.previewController = null;
    }
    if (modalState.runController) {
      modalState.runController.abort();
      modalState.runController = null;
    }
  }

  function collectEditableParams(data) {
    const out = [];
    if (!data?.groups) return out;
    const g = data.groups;
    const pushIf = (p) => {
      if (isEditableParam(p)) out.push(p);
    };
    (g.power_mode || []).forEach(pushIf);
    (g.hysteresis_pid || []).forEach(pushIf);
    (g.curves_setpoints?.params || []).forEach(pushIf);
    for (const curve of [g.curves_setpoints?.heat, g.curves_setpoints?.cool, g.curves_setpoints?.hot_water]) {
      for (const pt of curve || []) {
        pushIf(pt?.x_param);
        pushIf(pt?.y_param);
      }
    }
    (g.pump_hydraulics || []).forEach(pushIf);
    (g.defrost_heaters || []).forEach(pushIf);
    (g.clock_schedule?.enables || []).forEach(pushIf);
    for (const day of g.clock_schedule?.timer1 || []) {
      pushIf(day?.on_hour_param);
      pushIf(day?.on_min_param);
      pushIf(day?.off_hour_param);
      pushIf(day?.off_min_param);
    }
    for (const day of g.clock_schedule?.timer2 || []) {
      pushIf(day?.on_hour_param);
      pushIf(day?.on_min_param);
      pushIf(day?.off_hour_param);
      pushIf(day?.off_min_param);
    }
    for (const tz of g.clock_schedule?.timezones || []) {
      pushIf(tz?.cooling_temp);
      pushIf(tz?.heating_temp);
      pushIf(tz?.tank_temp);
    }
    return out;
  }

  function syncBaselinesFromSettings(data, { pruneMatchingDrafts = false } = {}) {
    baselines.clear();
    for (const param of collectEditableParams(data)) {
      baselines.set(param.key, { param, value: param.value });
      if (pruneMatchingDrafts && drafts.has(param.key)) {
        const d = drafts.get(param.key);
        if (d.valid && valuesEqual(d.value, param.value)) {
          drafts.delete(param.key);
        }
      }
    }
  }

  function getDraftCounts() {
    let dirty = 0;
    let invalid = 0;
    for (const [key, d] of drafts.entries()) {
      if (!baselines.has(key)) continue;
      if (!d.valid) {
        invalid += 1;
        dirty += 1;
      } else if (!valuesEqual(d.value, baselines.get(key).value)) {
        dirty += 1;
      }
    }
    return { dirty, invalid };
  }

  function getOrderedDirtyEntries() {
    const items = [];
    for (const [key, base] of baselines.entries()) {
      const d = drafts.get(key);
      if (!d || !d.valid) continue;
      if (!valuesEqual(d.value, base.value)) {
        items.push({ key, param: base.param, baselineValue: base.value, targetValue: d.value });
      }
    }
    return items;
  }

  function updateHeaderAndActions() {
    const modePill = document.getElementById("settings-mode-pill");
    const modeText = document.getElementById("settings-mode-text");
    const lockIcon = document.getElementById("settings-icon-lock");
    const editIcon = document.getElementById("settings-icon-edit");
    if (lockIcon) lockIcon.toggleAttribute("hidden", editMode);
    if (editIcon) editIcon.toggleAttribute("hidden", !editMode);
    if (modePill && modeText) {
      modePill.className = `pill settings-lock-pill ${editMode ? "pill-accent" : "pill-muted"}`;
      modeText.textContent = editMode ? t("ctrl.editModeBadge") : t("settings.readonlyBadge");
    }

    const actionsEl = document.getElementById("settings-actions");
    if (!actionsEl) return;
    clearEl(actionsEl);

    if (!editMode) {
      const editBtn = document.createElement("button");
      editBtn.type = "button";
      editBtn.className = "btn-primary";
      editBtn.id = "btn-modbus-edit";
      editBtn.textContent = t("ctrl.editMode");
      editBtn.disabled = !settingsData?.has_snapshot;
      editBtn.addEventListener("click", (e) => {
        if (!settingsData?.has_snapshot) return;
        editMode = true;
        drafts.clear();
        syncBaselinesFromSettings(settingsData);
        renderAllSettings();
        // Focus first edit action or control cleanly
        document.getElementById("btn-modbus-cancel")?.focus();
        e.currentTarget?.blur?.();
      });
      actionsEl.appendChild(editBtn);
    } else {
      const { dirty, invalid } = getDraftCounts();
      const cancelBtn = document.createElement("button");
      cancelBtn.type = "button";
      cancelBtn.className = "btn-outline";
      cancelBtn.id = "btn-modbus-cancel";
      cancelBtn.textContent = t("ctrl.cancel");
      cancelBtn.addEventListener("click", () => {
        editMode = false;
        drafts.clear();
        if (pendingSettingsData) {
          settingsData = pendingSettingsData;
          pendingSettingsData = null;
          onSettingsRefreshed?.(settingsData);
        }
        renderAllSettings();
      });

      const saveBtn = document.createElement("button");
      saveBtn.type = "button";
      saveBtn.className = "btn-primary";
      saveBtn.id = "btn-modbus-save";
      saveBtn.textContent = t("ctrl.saveChanges", { count: dirty });
      saveBtn.disabled = dirty === 0 || invalid > 0;
      saveBtn.addEventListener("click", (e) => openControlModal(e.currentTarget));

      actionsEl.append(cancelBtn, saveBtn);
    }
  }

  function updateSaveButtonOnly() {
    const saveBtn = document.getElementById("btn-modbus-save");
    if (!saveBtn) return;
    const { dirty, invalid } = getDraftCounts();
    saveBtn.textContent = t("ctrl.saveChanges", { count: dirty });
    saveBtn.disabled = dirty === 0 || invalid > 0;
  }

  function renderControlStatusStrip() {
    const strip = document.getElementById("settings-control-strip");
    if (!strip) return;
    clearEl(strip);

    if (!controlStatus) {
      if (controlStatusError) {
        const note = document.createElement("span");
        note.className = "ctrl-strip-note";
        note.textContent = t("ctrl.statusUnavailable");
        strip.appendChild(note);
      }
      return;
    }

    const ksPill = document.createElement("span");
    ksPill.className = `pill ${controlStatus.control_enabled ? "pill-ok" : "pill-warn"}`;
    ksPill.textContent = controlStatus.control_enabled ? t("ctrl.enabled") : t("ctrl.disabled");

    const pollerPill = document.createElement("span");
    pollerPill.className = `pill ${controlStatus.poller_alive ? "pill-ok" : "pill-err"}`;
    pollerPill.textContent = controlStatus.poller_alive ? t("ctrl.pollerOk") : t("ctrl.pollerOffline");
    if (controlStatus.latest_fast_age_s !== null && controlStatus.latest_fast_age_s !== undefined) {
      pollerPill.title = t("ctrl.pollerAgeTitle", { age: formatAge(controlStatus.latest_fast_age_s) });
    }

    const pendingBadge = document.createElement("span");
    pendingBadge.className = `badge ${controlStatus.pending_count > 0 ? "badge-warn" : ""}`;
    pendingBadge.textContent = t("ctrl.pending", { count: controlStatus.pending_count });

    const liveBudget = document.createElement("span");
    const liveExhausted = controlStatus.writes_last_hour >= controlStatus.max_writes_per_hour;
    liveBudget.className = `badge ${liveExhausted ? "badge-warn" : ""}`;
    liveBudget.textContent = t("ctrl.liveBudget", {
      used: controlStatus.writes_last_hour,
      max: controlStatus.max_writes_per_hour,
    });

    const dryBudget = document.createElement("span");
    const dryExhausted = controlStatus.dry_runs_last_hour >= controlStatus.max_dry_runs_per_hour;
    dryBudget.className = `badge ${dryExhausted ? "badge-warn" : ""}`;
    dryBudget.textContent = t("ctrl.dryBudget", {
      used: controlStatus.dry_runs_last_hour,
      max: controlStatus.max_dry_runs_per_hour,
    });

    strip.append(ksPill, pollerPill, pendingBadge, liveBudget, dryBudget);
  }

  function applyFieldVisualState(containerEl, key, inputEl, errEl, cellKeys = null) {
    const keysToCheck = cellKeys && cellKeys.length > 0 ? cellKeys : [key];
    let anyInvalid = false;
    let anyDirty = false;
    for (const k of keysToCheck) {
      const b = baselines.get(k);
      const dk = drafts.get(k);
      if (dk && !dk.valid) anyInvalid = true;
      else if (dk && dk.valid && b && !valuesEqual(dk.value, b.value)) anyDirty = true;
    }
    containerEl.classList.toggle("is-dirty", anyDirty && !anyInvalid);
    containerEl.classList.toggle("is-invalid", anyInvalid);

    const d = drafts.get(key);
    const selfInvalid = Boolean(d && !d.valid);
    if (inputEl) {
      inputEl.setAttribute("aria-invalid", selfInvalid ? "true" : "false");
    }
    if (errEl) {
      if (selfInvalid && d?.errorKey) {
        errEl.textContent = t(d.errorKey, d.errorVars);
        errEl.hidden = false;
      } else {
        errEl.textContent = "";
        errEl.hidden = true;
      }
    }
  }

  function buildControlWidget(param, containerEl, { compact = false, showUnit = true, cellKeys = null, onValidChange = null } = {}) {
    const base = baselines.get(param.key);
    const existingDraft = drafts.get(param.key);

    if (param.data_type === "enum") {
      const select = document.createElement("select");
      select.className = "ctrl-select";
      select.dataset.regKey = param.key;
      select.setAttribute("aria-label", paramDisplayName(param.key, param.name));
      const allowed = Array.isArray(param.write_policy?.allowed_values)
        ? param.write_policy.allowed_values.map((v) => Number(v))
        : [];
      const currentVal = Number(base?.value ?? param.value);
      if (Number.isFinite(currentVal) && !allowed.includes(currentVal)) {
        const optCur = document.createElement("option");
        optCur.value = String(currentVal);
        optCur.textContent = formatEnumOption(param, currentVal);
        optCur.disabled = true;
        select.appendChild(optCur);
      }
      for (const code of allowed) {
        const opt = document.createElement("option");
        opt.value = String(code);
        opt.textContent = formatEnumOption(param, code);
        select.appendChild(opt);
      }
      const selectedVal = existingDraft ? Number(existingDraft.value) : currentVal;
      select.value = String(selectedVal);
      select.addEventListener("change", () => {
        const nextVal = Number(select.value);
        if (base && valuesEqual(nextVal, base.value)) {
          drafts.delete(param.key);
        } else {
          drafts.set(param.key, {
            rawText: String(nextVal),
            value: nextVal,
            valid: true,
            errorKey: null,
            errorVars: null,
          });
        }
        applyFieldVisualState(containerEl, param.key, select, null, cellKeys);
        updateSaveButtonOnly();
      });
      applyFieldVisualState(containerEl, param.key, select, null, cellKeys);
      return select;
    }

    if (param.data_type === "bool") {
      const label = document.createElement("label");
      label.className = "switch-control";

      const input = document.createElement("input");
      input.type = "checkbox";
      input.setAttribute("role", "switch");
      input.className = "ctrl-switch";
      input.dataset.regKey = param.key;
      const checkedVal = existingDraft ? Boolean(existingDraft.value) : Boolean(base?.value ?? param.value);
      input.checked = checkedVal;
      input.setAttribute("aria-label", paramDisplayName(param.key, param.name));

      const track = document.createElement("span");
      track.className = "switch-track";
      track.setAttribute("aria-hidden", "true");

      const text = document.createElement("span");
      text.className = "switch-text";
      text.textContent = checkedVal ? t("actuators.on") : t("actuators.off");

      input.addEventListener("change", () => {
        const nextVal = Boolean(input.checked);
        text.textContent = nextVal ? t("actuators.on") : t("actuators.off");
        if (base && valuesEqual(nextVal, base.value)) {
          drafts.delete(param.key);
        } else {
          drafts.set(param.key, {
            rawText: String(nextVal),
            value: nextVal,
            valid: true,
            errorKey: null,
            errorVars: null,
          });
        }
        applyFieldVisualState(containerEl, param.key, input, null, cellKeys);
        updateSaveButtonOnly();
      });

      label.append(input, track, text);
      applyFieldVisualState(containerEl, param.key, input, null, cellKeys);
      return label;
    }

    const wp = param.write_policy || {};
    const stepVal = wp.step ?? 1;
    const decimals = stepDecimals(stepVal);

    const wrap = document.createElement("div");
    const rowWrap = document.createElement("div");
    rowWrap.className = "num-input-wrap";

    const input = document.createElement("input");
    input.type = "number";
    input.className = compact ? "ctrl-num ctrl-num-compact" : "ctrl-num";
    input.dataset.regKey = param.key;
    if (wp.min_value !== null && wp.min_value !== undefined) input.min = String(wp.min_value);
    if (wp.max_value !== null && wp.max_value !== undefined) input.max = String(wp.max_value);
    if (wp.step !== null && wp.step !== undefined) input.step = String(wp.step);
    input.setAttribute("aria-label", paramDisplayName(param.key, param.name));
    if (wp.min_value !== null && wp.max_value !== null) {
      input.title = t("ctrl.boundsHint", {
        min: formatAxisNumber(wp.min_value, decimals),
        max: formatAxisNumber(wp.max_value, decimals),
        step: formatAxisNumber(stepVal, decimals),
      });
    }

    const initText = existingDraft
      ? existingDraft.rawText
      : String(base ? base.value : param.value);
    input.value = initText;

    const errEl = document.createElement("div");
    errEl.className = "field-err";
    errEl.hidden = true;

    input.addEventListener("input", () => {
      const result = validateParamDraft(param, input.value, input.validity?.badInput);
      if (result.valid && base && valuesEqual(result.value, base.value)) {
        drafts.delete(param.key);
      } else {
        drafts.set(param.key, {
          rawText: input.value,
          value: result.value,
          valid: result.valid,
          errorKey: result.errorKey,
          errorVars: result.errorVars,
        });
      }
      applyFieldVisualState(containerEl, param.key, input, errEl, cellKeys);
      updateSaveButtonOnly();
      if (result.valid) {
        onValidChange?.(param.key, result.value);
      }
    });

    rowWrap.appendChild(input);
    if (showUnit && param.unit) {
      const unitSpan = document.createElement("span");
      unitSpan.className = "ctrl-unit";
      unitSpan.textContent = param.unit;
      rowWrap.appendChild(unitSpan);
    }

    wrap.append(rowWrap, errEl);
    applyFieldVisualState(containerEl, param.key, input, errEl, cellKeys);
    return wrap;
  }

  function renderParamTableInteractive(tableId, items) {
    const tbody = document.getElementById(tableId)?.querySelector("tbody");
    if (!tbody) return;
    clearEl(tbody);

    if (!items || items.length === 0) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 4;
      td.className = "empty-cell";
      td.textContent = t("settings.noData");
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }

    for (const item of items) {
      const tr = document.createElement("tr");
      const editable = editMode && isEditableParam(item) && baselines.has(item.key);
      if (editMode && !editable) {
        tr.classList.add("is-ro-muted");
      }

      const tdName = document.createElement("td");
      const labelSpan = document.createElement("span");
      labelSpan.className = "setting-name";
      labelSpan.textContent = paramDisplayName(item.key, item.name);
      tdName.appendChild(labelSpan);
      if (item.screen && item.screen !== "—") {
        const scr = document.createElement("span");
        scr.className = "setting-screen";
        scr.textContent = item.screen;
        tdName.appendChild(scr);
      }

      const tdVal = document.createElement("td");
      tdVal.className = "setting-val";
      if (editable) {
        tdVal.appendChild(buildControlWidget(item, tr));
      } else {
        tdVal.textContent = formatParamValue(item);
      }

      const tdAddr = document.createElement("td");
      tdAddr.className = "setting-addr";
      tdAddr.textContent = formatAddr(item);

      const tdBadge = document.createElement("td");
      tdBadge.appendChild(verificationBadge(item.verification_status));

      tr.append(tdName, tdVal, tdAddr, tdBadge);
      tbody.appendChild(tr);
    }
  }

  function getCurveModePoints(mode) {
    const rawPts = settingsData?.groups?.curves_setpoints?.[mode] || [];
    const out = [];
    for (let i = 0; i < 4; i += 1) {
      const pt = rawPts[i] || {};
      const xParam = pt.x_param || null;
      const yParam = pt.y_param || null;
      const canEditX = editMode && isEditableParam(xParam) && baselines.has(xParam.key);
      const canEditY = editMode && isEditableParam(yParam) && baselines.has(yParam.key);
      const xDraft = xParam ? drafts.get(xParam.key) : null;
      const yDraft = yParam ? drafts.get(yParam.key) : null;
      const xVal = xDraft && xDraft.valid ? Number(xDraft.value) : pt.x_c;
      const yVal = yDraft && yDraft.valid ? Number(yDraft.value) : pt.y_c;
      const wpX = xParam?.write_policy || {};
      const wpY = yParam?.write_policy || {};
      out.push({
        index: i + 1,
        x: xVal !== null && xVal !== undefined ? Number(xVal) : null,
        y: yVal !== null && yVal !== undefined ? Number(yVal) : null,
        xParam,
        yParam,
        canEditX,
        canEditY,
        xMin: wpX.min_value ?? -30,
        xMax: wpX.max_value ?? 45,
        xStep: wpX.step ?? 0.1,
        yMin: wpY.min_value ?? 5,
        yMax: wpY.max_value ?? 60,
        yStep: wpY.step ?? 0.1,
        verificationStatus: xParam?.verification_status || yParam?.verification_status || "panel_matched",
      });
    }
    return out;
  }

  function shouldShowLivePointForMode(mode) {
    const wm = (settingsData?.groups?.power_mode || []).find((p) => p.key === "work_mode");
    const code = wm && wm.value !== null && wm.value !== undefined ? Number(wm.value) : null;
    if (code === 0 || code === 3) return mode === "cool";
    if (code === 2) return mode === "hot_water";
    return mode === "heat";
  }

  function handleCurveDragHighlight(pointIdx) {
    document.querySelectorAll("#eco-curve-points-list .curve-point-row").forEach((row) => {
      const idx = Number(row.dataset.pointIdx);
      row.classList.toggle("is-dragging", pointIdx !== null && idx === pointIdx);
    });
  }

  function applyCurveDraftFromDrag(param, nextVal, rowEl, cellKeys) {
    if (!param) return;
    const base = baselines.get(param.key);
    const stepVal = param.write_policy?.step ?? 0.1;
    const decimals = stepDecimals(stepVal);
    const normalized = stepVal === 1 ? Math.round(nextVal) : Number(Number(nextVal).toFixed(decimals));
    const rawText = String(normalized);

    if (base && valuesEqual(normalized, base.value)) {
      drafts.delete(param.key);
    } else {
      drafts.set(param.key, {
        rawText,
        value: normalized,
        valid: true,
        errorKey: null,
        errorVars: null,
      });
    }

    const inputEl = rowEl?.querySelector(`input[data-reg-key="${param.key}"]`);
    if (inputEl && inputEl.value !== rawText) {
      inputEl.value = rawText;
    }
    const errEl = inputEl?.closest("div")?.parentElement?.querySelector(".field-err") || null;
    if (rowEl) {
      applyFieldVisualState(rowEl, param.key, inputEl, errEl, cellKeys);
    }
  }

  function handleCurvePointDrag(pointIdx, nextX, nextY) {
    const rawPts = settingsData?.groups?.curves_setpoints?.[activeCurveMode] || [];
    const pt = rawPts[pointIdx];
    if (!pt) return;
    const xParam = pt.x_param;
    const yParam = pt.y_param;
    const canEditX = editMode && isEditableParam(xParam) && baselines.has(xParam.key);
    const canEditY = editMode && isEditableParam(yParam) && baselines.has(yParam.key);
    const cellKeys = [
      canEditX ? xParam.key : null,
      canEditY ? yParam.key : null,
    ].filter(Boolean);
    const rowEl = document.querySelector(
      `#eco-curve-points-list .curve-point-row[data-point-idx="${pointIdx}"]`
    );

    if (canEditX) applyCurveDraftFromDrag(xParam, nextX, rowEl, cellKeys);
    if (canEditY) applyCurveDraftFromDrag(yParam, nextY, rowEl, cellKeys);
    updateSaveButtonOnly();
  }

  function renderActiveCurveChart({ preserveBounds = false } = {}) {
    const curves = settingsData?.groups?.curves_setpoints;
    const points = getCurveModePoints(activeCurveMode);

    const statusEl = document.getElementById("eco-curve-status");
    const modeBadge = document.getElementById("eco-curve-mode-badge");
    const editableAxes = points.reduce(
      (sum, p) => sum + (p.canEditX ? 1 : 0) + (p.canEditY ? 1 : 0),
      0
    );

    if (statusEl) {
      if (!editMode || !settingsData?.has_snapshot) {
        statusEl.hidden = true;
        statusEl.textContent = "";
        statusEl.className = "curve-chart-status";
      } else if (editableAxes === 0) {
        statusEl.hidden = false;
        statusEl.className = "curve-chart-status is-readonly";
        statusEl.textContent = t("settings.curveReadOnlyMode");
      } else if (editableAxes < 8) {
        statusEl.hidden = false;
        statusEl.className = "curve-chart-status is-partial";
        statusEl.textContent = t("settings.curvePartialHint");
      } else {
        statusEl.hidden = false;
        statusEl.className = "curve-chart-status is-editable";
        statusEl.textContent = t("settings.curveDragHint");
      }
    }

    if (modeBadge) {
      if (!editMode) {
        modeBadge.hidden = true;
      } else if (editableAxes === 0) {
        modeBadge.hidden = false;
        modeBadge.className = "badge badge-warn";
        modeBadge.textContent = t("settings.curveReadOnlyMode");
      } else {
        modeBadge.hidden = true;
      }
    }

    charts?.renderEcoCurve(curves, {
      tz: getTz(),
      mode: activeCurveMode,
      points,
      editMode,
      showLivePoint: shouldShowLivePointForMode(activeCurveMode),
      preserveBounds,
      onPointDrag: handleCurvePointDrag,
      onDragStateChange: handleCurveDragHighlight,
    });
  }

  function renderCurvePointsList() {
    const panel = document.getElementById("eco-curve-points-panel");
    const list = document.getElementById("eco-curve-points-list");
    if (panel) panel.dataset.curveMode = activeCurveMode;

    document.querySelectorAll("#eco-curve-mode-group [data-curve-mode]").forEach((btn) => {
      const active = btn.dataset.curveMode === activeCurveMode;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-pressed", String(active));
    });

    if (!list) return;
    clearEl(list);

    const points = getCurveModePoints(activeCurveMode);
    for (let i = 0; i < points.length; i += 1) {
      const pt = points[i];
      const row = document.createElement("div");
      row.className = "curve-point-row";
      row.dataset.pointIdx = String(i);

      const cellKeys = [
        pt.canEditX ? pt.xParam.key : null,
        pt.canEditY ? pt.yParam.key : null,
      ].filter(Boolean);

      if (editMode && !pt.canEditX && !pt.canEditY) {
        row.classList.add("is-ro-muted");
      }

      const badge = document.createElement("span");
      badge.className = "curve-point-badge";
      badge.textContent = `P${pt.index}`;
      badge.title = t("settings.curvePointLabel", { n: pt.index });

      const fields = document.createElement("div");
      fields.className = "curve-point-fields";

      // X field (Outdoor temp B3)
      const xGroup = document.createElement("div");
      xGroup.className = "curve-field-group";
      const xLbl = document.createElement("span");
      xLbl.className = "curve-field-label";
      xLbl.textContent = t("settings.curveOutdoorShort");
      if (pt.canEditX) {
        xGroup.append(
          xLbl,
          buildControlWidget(pt.xParam, row, {
            compact: true,
            showUnit: true,
            cellKeys,
            onValidChange: () => renderActiveCurveChart({ preserveBounds: false }),
          })
        );
      } else {
        const xVal = document.createElement("span");
        xVal.className = "curve-field-value";
        xVal.textContent = pt.x !== null ? formatUnit(pt.x, 1, "°C") : "—";
        xGroup.append(xLbl, xVal);
      }

      const arrow = document.createElement("span");
      arrow.className = "curve-field-arrow";
      arrow.setAttribute("aria-hidden", "true");
      arrow.textContent = "→";

      // Y field (Target temp)
      const yGroup = document.createElement("div");
      yGroup.className = "curve-field-group";
      const yLbl = document.createElement("span");
      yLbl.className = "curve-field-label";
      yLbl.textContent = t("settings.curveTargetShort");
      if (pt.canEditY) {
        yGroup.append(
          yLbl,
          buildControlWidget(pt.yParam, row, {
            compact: true,
            showUnit: true,
            cellKeys,
            onValidChange: () => renderActiveCurveChart({ preserveBounds: false }),
          })
        );
      } else {
        const yVal = document.createElement("span");
        yVal.className = "curve-field-value";
        yVal.textContent = pt.y !== null ? formatUnit(pt.y, 1, "°C") : "—";
        yGroup.append(yLbl, yVal);
      }

      fields.append(xGroup, arrow, yGroup);
      row.append(badge, fields);

      if (editMode) {
        if (!pt.canEditX && !pt.canEditY) {
          const roIcon = document.createElement("span");
          roIcon.className = "curve-ro-pill";
          roIcon.title = t("settings.curvePointReadOnly");
          roIcon.textContent = "RO";
          row.appendChild(roIcon);
        } else if (!pt.canEditX && pt.canEditY) {
          const yIcon = document.createElement("span");
          yIcon.className = "curve-ro-pill is-partial";
          yIcon.title = t("settings.curvePointVerticalOnly");
          yIcon.textContent = "Y↕";
          row.appendChild(yIcon);
        }
      }

      list.appendChild(row);
    }
  }

  function renderTimerCell(td, dayObj, hourParamKey, minParamKey, timeText, hourVal, minVal) {
    const hourParam = dayObj?.[hourParamKey];
    const minParam = dayObj?.[minParamKey];
    const canEditH = editMode && isEditableParam(hourParam) && baselines.has(hourParam.key);
    const canEditM = editMode && isEditableParam(minParam) && baselines.has(minParam.key);
    td.className = "setting-val";
    if (!canEditH && !canEditM) {
      td.textContent = timeText || "—";
      return false;
    }
    const cellKeys = [
      canEditH ? hourParam.key : null,
      canEditM ? minParam.key : null,
    ].filter(Boolean);
    const wrap = document.createElement("div");
    wrap.className = "inline-timer-edit";
    const hStr = hourVal !== null && hourVal !== undefined ? String(hourVal).padStart(2, "0") : "--";
    const mStr = minVal !== null && minVal !== undefined ? String(minVal).padStart(2, "0") : "00";
    const hPart = canEditH
      ? buildControlWidget(hourParam, td, { compact: true, showUnit: false, cellKeys })
      : Object.assign(document.createElement("span"), { className: "ctrl-unit", textContent: hStr });
    const sep = document.createElement("span");
    sep.className = "ctrl-unit";
    sep.textContent = ":";
    const mPart = canEditM
      ? buildControlWidget(minParam, td, { compact: true, showUnit: false, cellKeys })
      : Object.assign(document.createElement("span"), { className: "ctrl-unit", textContent: mStr });
    wrap.append(hPart, sep, mPart);
    td.appendChild(wrap);
    return true;
  }

  function renderTimersTableInteractive(tableId, timer1, timer2) {
    const tbody = document.getElementById(tableId)?.querySelector("tbody");
    if (!tbody) return;
    clearEl(tbody);

    for (let i = 0; i < DAY_KEYS.length; i += 1) {
      const dayKey = DAY_KEYS[i];
      const t1 = timer1?.[i];
      const t2 = timer2?.[i];

      const tr = document.createElement("tr");
      const tdDay = document.createElement("td");
      tdDay.textContent = t(`settings.day.${dayKey}`);

      const tdT1On = document.createElement("td");
      const tdT1Off = document.createElement("td");
      const tdT2On = document.createElement("td");
      const tdT2Off = document.createElement("td");

      const e1 = renderTimerCell(tdT1On, t1, "on_hour_param", "on_min_param", t1?.on_time, t1?.on_hour, t1?.on_min);
      const e2 = renderTimerCell(tdT1Off, t1, "off_hour_param", "off_min_param", t1?.off_time, t1?.off_hour, t1?.off_min);
      const e3 = renderTimerCell(tdT2On, t2, "on_hour_param", "on_min_param", t2?.on_time, t2?.on_hour, t2?.on_min);
      const e4 = renderTimerCell(tdT2Off, t2, "off_hour_param", "off_min_param", t2?.off_time, t2?.off_hour, t2?.off_min);

      if (editMode && !(e1 || e2 || e3 || e4)) {
        tr.classList.add("is-ro-muted");
      }

      const tdStatus = document.createElement("td");
      if (t1) {
        tdStatus.appendChild(verificationBadge(t1.verification_status));
      }

      tr.append(tdDay, tdT1On, tdT1Off, tdT2On, tdT2Off, tdStatus);
      tbody.appendChild(tr);
    }
  }

  function renderTimezonesTableInteractive(tableId, timezones) {
    const tbody = document.getElementById(tableId)?.querySelector("tbody");
    if (!tbody) return;
    clearEl(tbody);

    for (const tz of timezones || []) {
      const tr = document.createElement("tr");
      const tdName = document.createElement("td");
      tdName.textContent = `${t("settings.tzLabel", { n: tz.index })} (${tz.screen})`;

      let anyEdit = false;
      const makeCell = (param) => {
        const td = document.createElement("td");
        td.className = "setting-val";
        if (editMode && isEditableParam(param) && baselines.has(param.key)) {
          anyEdit = true;
          td.appendChild(buildControlWidget(param, td, { compact: true, showUnit: true }));
        } else {
          td.textContent = formatParamValue(param);
        }
        return td;
      };

      const tdCool = makeCell(tz.cooling_temp);
      const tdHeat = makeCell(tz.heating_temp);
      const tdTank = makeCell(tz.tank_temp);

      if (editMode && !anyEdit) {
        tr.classList.add("is-ro-muted");
      }

      const tdBadge = document.createElement("td");
      tdBadge.appendChild(verificationBadge(tz.heating_temp.verification_status));

      tr.append(tdName, tdCool, tdHeat, tdTank, tdBadge);
      tbody.appendChild(tr);
    }
  }

  function renderAllSettings() {
    updateHeaderAndActions();
    renderControlStatusStrip();

    const snapMeta = document.getElementById("settings-snapshot-meta");
    const fwBadge = document.getElementById("settings-fw-badge");
    const reasonBadge = document.getElementById("settings-reason-badge");
    const legacyNotice = document.getElementById("settings-legacy-notice");
    const rtcText = document.getElementById("settings-rtc-value");
    const targetBadge = document.getElementById("settings-target-badge");

    if (!settingsData || !settingsData.has_snapshot) {
      if (snapMeta) snapMeta.textContent = t("settings.noSnapshot");
      if (fwBadge) fwBadge.textContent = "FW —";
      if (reasonBadge) reasonBadge.hidden = true;
      if (legacyNotice) legacyNotice.hidden = true;
      if (rtcText) rtcText.textContent = "—";
      if (targetBadge) targetBadge.textContent = `${t("settings.targetShort")}: —`;
      renderAuditDrawer();
      return;
    }

    if (snapMeta) {
      snapMeta.textContent = t("settings.snapshotMeta", {
        time: formatDateTime(Date.parse(settingsData.snapshot_ts), getTz()),
      });
    }
    if (fwBadge) {
      fwBadge.textContent = `FW ${settingsData.firmware_version || "?"}`;
    }
    if (reasonBadge) {
      reasonBadge.hidden = !settingsData.reason;
      reasonBadge.textContent = translateSnapshotReason(settingsData.reason);
    }
    if (legacyNotice) {
      legacyNotice.hidden = !settingsData.is_partial_legacy;
      if (settingsData.is_partial_legacy) {
        legacyNotice.textContent = t("settings.partialLegacy", {
          count: settingsData.missing_blocks?.length || 0,
        });
      }
    }

    const g = settingsData.groups || {};
    const curves = g.curves_setpoints || {};
    if (targetBadge) {
      const val = curves.active_target_temp_c;
      targetBadge.textContent = `${t("settings.targetShort")}: ${formatUnit(val, 1, "°C")}`;
    }

    renderParamTableInteractive("table-settings-power", g.power_mode);
    renderParamTableInteractive("table-settings-setpoints", curves.params);
    renderCurvePointsList();
    renderActiveCurveChart({ preserveBounds: false });
    renderParamTableInteractive("table-settings-pid", g.hysteresis_pid);
    renderParamTableInteractive("table-settings-pump", g.pump_hydraulics);
    renderParamTableInteractive("table-settings-defrost", g.defrost_heaters);

    const clk = g.clock_schedule || {};
    if (rtcText) {
      rtcText.textContent = clk.rtc?.formatted || "—";
    }
    renderParamTableInteractive("table-settings-schedule-enables", clk.enables);
    renderTimersTableInteractive("table-settings-timers", clk.timer1, clk.timer2);
    renderTimezonesTableInteractive("table-settings-timezones", clk.timezones);
    renderManualHardwareTable("table-settings-manual", settingsData.manual_hardware);
    renderAuditDrawer();
  }

  /* ---------------- Consolidated Preview -> Confirm Modal ---------------- */

  function openControlModal(triggerEl) {
    const dirty = getOrderedDirtyEntries();
    if (dirty.length === 0) return;

    const controlEnabled = controlStatus?.control_enabled === true;
    modalState = {
      phase: "previewing",
      dryRun: !controlEnabled,
      reason: "",
      items: dirty.map((entry) => ({
        ...entry,
        preview: null,
        previewError: null,
        commandId: null,
        execStatus: null,
        preReadRaw: null,
        postReadRaw: null,
        errorMessage: null,
        errorStatus: null,
      })),
      previewController: null,
      runController: null,
      currentIndex: 0,
      budgetError: false,
      budgetWarning: null,
      showRefreshBtn: false,
      summaryKey: null,
      summaryTone: "",
    };

    renderControlModal();
    modal.open(triggerEl);
    runBatchPreview();
  }

  async function runBatchPreview() {
    if (!modalState) return;
    if (modalState.previewController) {
      modalState.previewController.abort();
    }
    const controller = new AbortController();
    modalState.previewController = controller;
    modalState.phase = "previewing";
    modalState.budgetError = false;
    modalState.budgetWarning = null;
    modalState.showRefreshBtn = false;
    modalState.summaryKey = null;
    renderControlModal();

    const currentDryRun = modalState.dryRun;
    const results = await Promise.all(
      modalState.items.map(async (item) => {
        item.preview = null;
        item.previewError = null;
        try {
          const resp = await api.previewControl(
            {
              register_key: item.key,
              value: item.targetValue,
              dry_run: currentDryRun,
            },
            { signal: controller.signal }
          );
          return { item, resp, err: null };
        } catch (err) {
          return { item, resp: null, err };
        }
      })
    );

    if (controller.signal.aborted || !modalState) return;

    for (const { item, resp, err } of results) {
      if (err) {
        item.previewError = err.detail || String(err);
        if (err instanceof ApiError && err.status === 409) {
          modalState.showRefreshBtn = true;
        }
      } else if (resp) {
        item.preview = resp;
      }
    }

    // Check aggregate batch budget against latest controlStatus
    if (controlStatus) {
      if (!modalState.dryRun) {
        const needed = modalState.items.filter(
          (it) => it.preview && !it.preview.is_noop
        ).length;
        const remaining = Math.max(
          0,
          controlStatus.max_writes_per_hour - controlStatus.writes_last_hour
        );
        if (needed > remaining) {
          modalState.budgetError = true;
          modalState.budgetWarning = t("ctrl.budgetExceededLive", {
            need: needed,
            rem: remaining,
          });
        }
      } else {
        const needed = modalState.items.length;
        const remaining = Math.max(
          0,
          controlStatus.max_dry_runs_per_hour - controlStatus.dry_runs_last_hour
        );
        if (needed > remaining) {
          modalState.budgetError = true;
          modalState.budgetWarning = t("ctrl.budgetExceededDry", {
            need: needed,
            rem: remaining,
          });
        }
      }
    }

    modalState.phase = "ready";
    renderControlModal();
  }

  function canExecuteBatch() {
    if (!modalState || modalState.phase !== "ready") return false;
    if (modalState.budgetError) return false;
    if (modalState.items.some((it) => it.previewError || !it.preview)) return false;
    const controlEnabled = controlStatus?.control_enabled === true;
    if (!modalState.dryRun && !controlEnabled) return false;
    const anyExecutable = modalState.items.some((it) => it.preview.can_execute);
    const allOkOrNoop = modalState.items.every(
      (it) => it.preview.can_execute || (!modalState.dryRun && it.preview.is_noop)
    );
    return anyExecutable && allOkOrNoop;
  }

  function aggregatedWarnings() {
    if (!modalState) return [];
    const seen = new Set();
    const out = [];
    const pushUnique = (msg) => {
      if (msg && !seen.has(msg)) {
        seen.add(msg);
        out.push(msg);
      }
    };
    if (modalState.budgetWarning) {
      pushUnique(modalState.budgetWarning);
    }
    for (const item of modalState.items) {
      const label = paramDisplayName(item.key, item.param?.name);
      for (const w of item.preview?.warnings || []) {
        const isGeneric =
          w.startsWith("Live write will persist") ||
          w.startsWith("Config snapshot is") ||
          w.startsWith("Latest successful slow config poll") ||
          w.startsWith("Poller fast telemetry") ||
          w.startsWith("Control writes are currently disabled") ||
          w.startsWith("Hourly ");
        pushUnique(isGeneric ? w : `${label}: ${w}`);
      }
    }
    return out;
  }

  async function refreshAfterExecution() {
    const [settingsRes, statusRes, cmdsRes, auditRes] = await Promise.allSettled([
      api.getSettings(),
      api.getControlStatus(),
      api.getControlCommands({ limit: 20 }),
      api.getControlAudit({ limit: 30 }),
    ]);

    if (statusRes.status === "fulfilled" && statusRes.value) {
      controlStatus = statusRes.value;
      controlStatusError = false;
    }
    if (cmdsRes.status === "fulfilled" && cmdsRes.value) {
      commands = cmdsRes.value.items || [];
    }
    if (auditRes.status === "fulfilled" && auditRes.value) {
      audit = auditRes.value.items || [];
    }
    if (settingsRes.status === "fulfilled" && settingsRes.value) {
      settingsData = settingsRes.value;
      pendingSettingsData = null;
      onSettingsRefreshed?.(settingsData);
    }
  }

  async function handleModalRefreshAndRepreview() {
    if (!modalState) return;
    await refreshAfterExecution();
    syncBaselinesFromSettings(settingsData, { pruneMatchingDrafts: true });
    const remaining = getOrderedDirtyEntries();
    if (remaining.length === 0) {
      editMode = false;
      drafts.clear();
      modal.close();
      renderAllSettings();
      return;
    }
    modalState.items = remaining.map((entry) => ({
      ...entry,
      preview: null,
      previewError: null,
      commandId: null,
      execStatus: null,
      preReadRaw: null,
      postReadRaw: null,
      errorMessage: null,
      errorStatus: null,
    }));
    await runBatchPreview();
  }

  async function runBatchExecution() {
    if (!modalState || !canExecuteBatch()) return;
    const controller = new AbortController();
    modalState.runController = controller;
    modalState.phase = "executing";
    modalState.currentIndex = 0;
    modalState.showRefreshBtn = false;
    modalState.summaryKey = null;
    renderControlModal();

    const dryRun = modalState.dryRun;
    const reasonTrimmed = modalState.reason.trim() || null;

    let allSucceeded = true;

    for (let i = 0; i < modalState.items.length; i += 1) {
      if (controller.signal.aborted || !modalState) {
        allSucceeded = false;
        break;
      }
      const item = modalState.items[i];
      modalState.currentIndex = i;

      if (!dryRun && item.preview?.is_noop) {
        item.execStatus = "skipped_noop";
        drafts.delete(item.key);
        renderControlModal();
        continue;
      }

      item.execStatus = "enqueuing";
      renderControlModal();

      let cmd = null;
      try {
        cmd = await api.enqueueControlCommand(
          {
            register_key: item.key,
            value: item.targetValue,
            expected_current_raw: item.preview.expected_current_raw,
            confirm: true,
            dry_run: dryRun,
            source: "ui",
            reason: reasonTrimmed,
          },
          { signal: controller.signal }
        );
      } catch (err) {
        allSucceeded = false;
        item.execStatus = "error";
        item.errorStatus = err instanceof ApiError ? err.status : 0;
        item.errorMessage = err?.detail || String(err);
        if (item.errorStatus === 409) {
          modalState.showRefreshBtn = true;
        }
        for (let j = i + 1; j < modalState.items.length; j += 1) {
          modalState.items[j].execStatus = "halted";
        }
        renderControlModal();
        break;
      }

      if (!cmd || controller.signal.aborted || !modalState) {
        allSucceeded = false;
        break;
      }

      item.commandId = cmd.id;
      item.execStatus = cmd.status;
      renderControlModal();

      // Poll until terminal state
      while (NON_TERMINAL.has(item.execStatus) && !controller.signal.aborted && modalState) {
        const slept = await abortableSleep(POLL_INTERVAL_MS, controller.signal);
        if (!slept || !modalState) break;
        try {
          const detail = await api.getControlCommand(cmd.id, { signal: controller.signal });
          if (!detail || controller.signal.aborted || !modalState) break;
          commandDetailsCache.set(cmd.id, detail);
          item.execStatus = detail.command.status;
          item.preReadRaw = detail.command.pre_read_raw;
          item.postReadRaw = detail.command.post_read_raw;
          item.errorMessage = detail.command.error_message;
          renderControlModal();
        } catch (err) {
          item.errorMessage = err?.detail || String(err);
          renderControlModal();
        }
      }

      if (!modalState || controller.signal.aborted) {
        allSucceeded = false;
        break;
      }

      if (TERMINAL_SUCCESS.has(item.execStatus)) {
        drafts.delete(item.key);
      } else {
        allSucceeded = false;
        if (item.execStatus === "failed_stale_state") {
          modalState.showRefreshBtn = true;
        }
        for (let j = i + 1; j < modalState.items.length; j += 1) {
          modalState.items[j].execStatus = "halted";
        }
        renderControlModal();
        break;
      }
    }

    if (!modalState || controller.signal.aborted) return;

    modalState.phase = "done";
    modalState.summaryKey = allSucceeded ? "ctrl.execAllDone" : "ctrl.execPartialFail";
    modalState.summaryTone = allSucceeded ? "is-ok" : "is-warn";

    await refreshAfterExecution();
    if (allSucceeded) {
      editMode = false;
      drafts.clear();
    } else if (settingsData) {
      syncBaselinesFromSettings(settingsData);
    }
    renderAllSettings();
    renderControlModal();
  }

  function renderControlModal() {
    if (!modalEl || !modalState) return;
    const subEl = document.getElementById("ctrl-modal-subtitle");
    const bodyEl = document.getElementById("ctrl-modal-body");
    const footerEl = document.getElementById("ctrl-modal-footer");
    if (!bodyEl || !footerEl) return;

    clearEl(bodyEl);
    clearEl(footerEl);

    const total = modalState.items.length;
    if (subEl) {
      if (modalState.phase === "previewing") {
        subEl.textContent = t("ctrl.modalSubtitlePreview");
      } else if (modalState.phase === "ready") {
        subEl.textContent = t("ctrl.modalSubtitleReady", { count: total });
      } else if (modalState.phase === "executing") {
        subEl.textContent = t("ctrl.modalSubtitleExec", {
          current: Math.min(modalState.currentIndex + 1, total),
          total,
        });
      } else {
        const okCount = modalState.items.filter((it) => TERMINAL_SUCCESS.has(it.execStatus)).length;
        subEl.textContent = t("ctrl.modalSubtitleDone", { ok: okCount, total });
      }
    }

    if (modalState.summaryKey) {
      const banner = document.createElement("div");
      banner.className = `modal-summary-banner ${modalState.summaryTone}`;
      banner.textContent = t(modalState.summaryKey);
      bodyEl.appendChild(banner);
    }
    if (modalState.showRefreshBtn && modalState.phase === "done") {
      const conflictHint = document.createElement("div");
      conflictHint.className = "modal-summary-banner is-err";
      conflictHint.textContent = t("ctrl.execConflictHint");
      bodyEl.appendChild(conflictHint);
    }

    // Diff Table
    const tableWrap = document.createElement("div");
    tableWrap.className = "table-wrap";
    const table = document.createElement("table");
    table.className = "data-table settings-table";
    const thead = document.createElement("thead");
    const headRow = document.createElement("tr");
    for (const key of ["ctrl.colParam", "ctrl.colReg", "ctrl.colDiff", "ctrl.colStatus"]) {
      const th = document.createElement("th");
      th.textContent = t(key);
      headRow.appendChild(th);
    }
    thead.appendChild(headRow);
    const tbody = document.createElement("tbody");

    for (const item of modalState.items) {
      const tr = document.createElement("tr");

      const tdParam = document.createElement("td");
      const nameDiv = document.createElement("div");
      nameDiv.className = "setting-name";
      nameDiv.textContent = paramDisplayName(item.key, item.param?.name);
      const keyDiv = document.createElement("span");
      keyDiv.className = "modal-raw-hint";
      keyDiv.textContent = item.key;
      tdParam.append(nameDiv, keyDiv);

      const tdReg = document.createElement("td");
      tdReg.className = "setting-addr";
      tdReg.textContent = formatWriteCmd(item.param?.fc, item.param?.address);

      const tdDiff = document.createElement("td");
      tdDiff.className = "setting-val";
      if (item.preview) {
        const curTxt = formatPreviewValue(item.preview.current_value, item.preview.unit, item.param?.data_type, item.param);
        const tgtTxt = formatPreviewValue(item.preview.target_value, item.preview.unit, item.param?.data_type, item.param);
        const mainLine = document.createElement("div");
        mainLine.textContent = `${curTxt} → ${tgtTxt}`;
        const rawLine = document.createElement("span");
        rawLine.className = "modal-raw-hint";
        rawLine.textContent = `raw: ${formatRaw(item.preview.current_raw)} → ${formatRaw(item.preview.target_raw)}`;
        tdDiff.append(mainLine, rawLine);
      } else {
        const curTxt = formatPreviewValue(item.baselineValue, item.param?.unit, item.param?.data_type, item.param);
        const tgtTxt = formatPreviewValue(item.targetValue, item.param?.unit, item.param?.data_type, item.param);
        tdDiff.textContent = `${curTxt} → ${tgtTxt}`;
      }

      const tdStatus = document.createElement("td");
      if (modalState.phase === "previewing") {
        const sp = document.createElement("span");
        sp.className = "cmd-badge";
        sp.textContent = t("ctrl.previewing");
        tdStatus.appendChild(sp);
      } else if (item.execStatus) {
        tdStatus.appendChild(commandStatusBadge(item.execStatus));
        if (item.execStatus === "queued" && item.commandId !== null) {
          const cancelCmdBtn = document.createElement("button");
          cancelCmdBtn.type = "button";
          cancelCmdBtn.className = "btn-outline btn-sm btn-danger-outline";
          cancelCmdBtn.textContent = t("audit.cancel");
          cancelCmdBtn.style.marginLeft = "6px";
          cancelCmdBtn.addEventListener("click", async () => {
            cancelCmdBtn.disabled = true;
            try {
              const updated = await api.cancelControlCommand(item.commandId);
              if (updated && modalState) {
                item.execStatus = updated.status;
                renderControlModal();
              }
            } catch {
              // Ignore 409 race; next poll reflects authoritative poller state
            }
          });
          tdStatus.appendChild(cancelCmdBtn);
        }
        if (item.errorMessage) {
          const errLine = document.createElement("span");
          errLine.className = "modal-err-detail";
          errLine.textContent = item.errorStatus
            ? `HTTP ${item.errorStatus}: ${item.errorMessage}`
            : item.errorMessage;
          tdStatus.appendChild(errLine);
        }
      } else if (item.previewError) {
        const sp = document.createElement("span");
        sp.className = "cmd-badge cmd-status-error";
        sp.textContent = t("ctrl.previewError");
        const errLine = document.createElement("span");
        errLine.className = "modal-err-detail";
        errLine.textContent = item.previewError;
        tdStatus.append(sp, errLine);
      } else if (item.preview?.is_noop) {
        const sp = document.createElement("span");
        sp.className = "cmd-badge cmd-status-skipped_noop";
        sp.textContent = t("ctrl.noopBadge");
        tdStatus.appendChild(sp);
      } else if (item.preview?.can_execute) {
        const sp = document.createElement("span");
        sp.className = "cmd-badge cmd-status-succeeded";
        sp.textContent = t("ctrl.readyBadge");
        tdStatus.appendChild(sp);
      } else {
        const sp = document.createElement("span");
        sp.className = "cmd-badge cmd-status-error";
        sp.textContent = t("ctrl.blockedBadge");
        tdStatus.appendChild(sp);
      }

      tr.append(tdParam, tdReg, tdDiff, tdStatus);
      tbody.appendChild(tr);
    }

    table.append(thead, tbody);
    tableWrap.appendChild(table);
    bodyEl.appendChild(tableWrap);

    // Aggregated warnings
    const warnings = aggregatedWarnings();
    if (warnings.length > 0 && (modalState.phase === "ready" || modalState.phase === "previewing")) {
      const ul = document.createElement("ul");
      ul.className = "modal-warnings";
      for (const w of warnings) {
        const li = document.createElement("li");
        li.textContent = w;
        ul.appendChild(li);
      }
      bodyEl.appendChild(ul);
    }

    // Dry-run & reason controls
    if (modalState.phase === "previewing" || modalState.phase === "ready") {
      const optsBox = document.createElement("div");
      optsBox.className = "modal-options";

      const dryRow = document.createElement("div");
      dryRow.className = "modal-dryrun-row";

      const dryLabel = document.createElement("label");
      dryLabel.className = "switch-control";
      const dryInput = document.createElement("input");
      dryInput.type = "checkbox";
      dryInput.id = "ctrl-modal-dryrun";
      dryInput.setAttribute("role", "switch");
      dryInput.className = "ctrl-switch";
      dryInput.checked = modalState.dryRun;
      dryInput.addEventListener("change", () => {
        if (!modalState) return;
        modalState.dryRun = Boolean(dryInput.checked);
        runBatchPreview();
      });
      const dryTrack = document.createElement("span");
      dryTrack.className = "switch-track";
      dryTrack.setAttribute("aria-hidden", "true");
      const dryText = document.createElement("span");
      dryText.textContent = t("ctrl.dryRunLabel");
      dryLabel.append(dryInput, dryTrack, dryText);
      dryRow.appendChild(dryLabel);

      if (controlStatus?.control_enabled !== true) {
        const lockNote = document.createElement("span");
        lockNote.className = "ctrl-strip-note";
        lockNote.textContent = t("ctrl.dryRunLockedNote");
        dryRow.appendChild(lockNote);
      }

      const reasonLabel = document.createElement("label");
      reasonLabel.className = "modal-reason-label";
      reasonLabel.textContent = t("ctrl.reasonLabel");
      const reasonInput = document.createElement("input");
      reasonInput.type = "text";
      reasonInput.id = "ctrl-modal-reason";
      reasonInput.className = "modal-reason-input";
      reasonInput.maxLength = 500;
      reasonInput.placeholder = t("ctrl.reasonPlaceholder");
      reasonInput.value = modalState.reason;
      reasonInput.addEventListener("input", () => {
        if (modalState) modalState.reason = reasonInput.value;
      });
      reasonLabel.appendChild(reasonInput);

      optsBox.append(dryRow, reasonLabel);
      bodyEl.appendChild(optsBox);
    }

    // Footer buttons
    if (modalState.showRefreshBtn && (modalState.phase === "ready" || modalState.phase === "done")) {
      const refreshBtn = document.createElement("button");
      refreshBtn.type = "button";
      refreshBtn.className = "btn-outline";
      refreshBtn.id = "ctrl-modal-refresh";
      refreshBtn.textContent = t("ctrl.refreshAndRepreview");
      refreshBtn.addEventListener("click", handleModalRefreshAndRepreview);
      footerEl.appendChild(refreshBtn);
    }

    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "btn-outline";
    closeBtn.setAttribute("data-modal-close", "");
    closeBtn.textContent = modalState.phase === "done" ? t("ctrl.close") : t("ctrl.cancel");
    footerEl.appendChild(closeBtn);

    if (modalState.phase === "previewing" || modalState.phase === "ready") {
      const execBtn = document.createElement("button");
      execBtn.type = "button";
      execBtn.className = "btn-primary";
      execBtn.id = "ctrl-modal-execute";
      execBtn.textContent = modalState.dryRun
        ? t("ctrl.executeDryRun", { count: total })
        : t("ctrl.execute", { count: total });
      execBtn.disabled = !canExecuteBatch();
      execBtn.addEventListener("click", runBatchExecution);
      footerEl.appendChild(execBtn);
    }
  }

  /* ---------------- Queue & Audit Drawer ---------------- */

  function renderAuditDrawer() {
    const summaryBadge = document.getElementById("audit-summary-badge");
    if (summaryBadge) {
      const pending = controlStatus?.pending_count ?? 0;
      summaryBadge.textContent = pending > 0 ? t("ctrl.pending", { count: pending }) : String(commands.length);
      summaryBadge.classList.toggle("badge-warn", pending > 0);
    }

    const cmdWrap = document.getElementById("audit-commands-wrap");
    const audWrap = document.getElementById("audit-events-wrap");
    if (cmdWrap) cmdWrap.hidden = auditTab !== "commands";
    if (audWrap) audWrap.hidden = auditTab !== "audit";

    document.querySelectorAll("#audit-tab-group .btn-seg").forEach((btn) => {
      btn.classList.toggle("is-active", btn.dataset.auditTab === auditTab);
    });

    const tz = getTz();

    // Commands table
    const cmdBody = document.getElementById("table-control-commands")?.querySelector("tbody");
    if (cmdBody) {
      clearEl(cmdBody);
      if (!commands || commands.length === 0) {
        const tr = document.createElement("tr");
        const td = document.createElement("td");
        td.colSpan = 7;
        td.className = "empty-cell";
        td.textContent = t("audit.emptyCommands");
        tr.appendChild(td);
        cmdBody.appendChild(tr);
      } else {
        for (const cmd of commands) {
          const tr = document.createElement("tr");

          const tdId = document.createElement("td");
          tdId.className = "setting-addr";
          tdId.textContent = `#${cmd.id}`;

          const tdTime = document.createElement("td");
          tdTime.className = "setting-addr";
          tdTime.textContent = formatDateTime(Date.parse(cmd.created_at), tz);

          const tdParam = document.createElement("td");
          tdParam.textContent = paramDisplayName(cmd.register_key, cmd.register_key);

          const tdChange = document.createElement("td");
          tdChange.className = "setting-val";
          tdChange.textContent = `${formatRaw(cmd.expected_current_raw)} → ${formatRaw(cmd.target_raw)}`;

          const tdMode = document.createElement("td");
          const modeSpan = document.createElement("span");
          modeSpan.className = `badge ${cmd.dry_run ? "" : "badge-warn"}`;
          modeSpan.textContent = cmd.dry_run ? t("audit.modeDry") : t("audit.modeLive");
          tdMode.appendChild(modeSpan);

          const tdStatus = document.createElement("td");
          tdStatus.appendChild(commandStatusBadge(cmd.status));

          const tdActions = document.createElement("td");
          const actWrap = document.createElement("div");
          actWrap.className = "audit-actions-cell";

          const isExpanded = expandedCommandIds.has(cmd.id);
          const tlBtn = document.createElement("button");
          tlBtn.type = "button";
          tlBtn.className = "btn-outline btn-sm";
          tlBtn.textContent = isExpanded ? t("audit.hideTimeline") : t("audit.timeline");
          tlBtn.addEventListener("click", () => toggleCommandTimeline(cmd.id));
          actWrap.appendChild(tlBtn);

          if (cmd.status === "queued") {
            const cancelBtn = document.createElement("button");
            cancelBtn.type = "button";
            cancelBtn.className = "btn-outline btn-sm btn-danger-outline";
            cancelBtn.textContent = t("audit.cancel");
            cancelBtn.addEventListener("click", async () => {
              cancelBtn.disabled = true;
              try {
                await api.cancelControlCommand(cmd.id);
              } catch {
                // Reload reflects latest state even on 409 race
              }
              commandDetailsCache.delete(cmd.id);
              await refreshQueueAndAudit();
            });
            actWrap.appendChild(cancelBtn);
          }

          tdActions.appendChild(actWrap);
          tr.append(tdId, tdTime, tdParam, tdChange, tdMode, tdStatus, tdActions);
          cmdBody.appendChild(tr);

          if (isExpanded) {
            const tlRow = document.createElement("tr");
            tlRow.className = "cmd-timeline-row";
            const tlCell = document.createElement("td");
            tlCell.colSpan = 7;
            const detail = commandDetailsCache.get(cmd.id);
            if (!detail) {
              tlCell.textContent = t("audit.loadingTimeline");
            } else if (detail === "error") {
              tlCell.textContent = t("audit.timelineError");
            } else {
              const list = document.createElement("ul");
              list.className = "cmd-timeline-list";
              for (const ev of detail.events || []) {
                const li = document.createElement("li");
                li.className = "cmd-timeline-item";
                const evTime = document.createElement("span");
                evTime.className = "cmd-timeline-meta";
                evTime.textContent = formatDateTime(Date.parse(ev.ts), tz);
                const badge = commandStatusBadge(ev.event_type);
                const rawTriple = document.createElement("span");
                rawTriple.textContent = `${formatRaw(ev.before_raw)} → ${formatRaw(ev.target_raw)} → ${formatRaw(ev.after_raw)}`;
                li.append(evTime, badge, rawTriple);
                const notes = [];
                if (ev.details?.reason) notes.push(ev.details.reason);
                if (ev.details?.error_message) notes.push(ev.details.error_message);
                if (ev.details?.write_latency_ms !== null && ev.details?.write_latency_ms !== undefined) {
                  notes.push(`w:${Math.round(ev.details.write_latency_ms)}ms`);
                }
                if (ev.details?.verify_latency_ms !== null && ev.details?.verify_latency_ms !== undefined) {
                  notes.push(`v:${Math.round(ev.details.verify_latency_ms)}ms`);
                }
                if (notes.length > 0) {
                  const meta = document.createElement("span");
                  meta.className = "cmd-timeline-meta";
                  meta.textContent = `· ${notes.join(" · ")}`;
                  li.appendChild(meta);
                }
                list.appendChild(li);
              }
              tlCell.appendChild(list);
            }
            tlRow.appendChild(tlCell);
            cmdBody.appendChild(tlRow);
          }
        }
      }
    }

    // Audit table
    const audBody = document.getElementById("table-control-audit")?.querySelector("tbody");
    if (audBody) {
      clearEl(audBody);
      if (!audit || audit.length === 0) {
        const tr = document.createElement("tr");
        const td = document.createElement("td");
        td.colSpan = 7;
        td.className = "empty-cell";
        td.textContent = t("audit.emptyAudit");
        tr.appendChild(td);
        audBody.appendChild(tr);
      } else {
        for (const ev of audit) {
          const tr = document.createElement("tr");
          const tdTime = document.createElement("td");
          tdTime.className = "setting-addr";
          tdTime.textContent = formatDateTime(Date.parse(ev.ts), tz);

          const tdCmd = document.createElement("td");
          tdCmd.className = "setting-addr";
          tdCmd.textContent = `#${ev.command_id}`;

          const tdEv = document.createElement("td");
          tdEv.appendChild(commandStatusBadge(ev.event_type));

          const tdParam = document.createElement("td");
          tdParam.textContent = paramDisplayName(ev.register_key, ev.register_key);

          const tdMode = document.createElement("td");
          const modeSpan = document.createElement("span");
          modeSpan.className = `badge ${ev.dry_run ? "" : "badge-warn"}`;
          modeSpan.textContent = ev.dry_run ? t("audit.modeDry") : t("audit.modeLive");
          tdMode.appendChild(modeSpan);

          const tdRaw = document.createElement("td");
          tdRaw.className = "setting-val";
          tdRaw.textContent = `${formatRaw(ev.before_raw)} → ${formatRaw(ev.target_raw)} → ${formatRaw(ev.after_raw)}`;

          const tdDetails = document.createElement("td");
          tdDetails.className = "setting-note-cell";
          const parts = [ev.source];
          if (ev.details?.reason) parts.push(ev.details.reason);
          if (ev.details?.error_message) parts.push(ev.details.error_message);
          tdDetails.textContent = parts.join(" · ");

          tr.append(tdTime, tdCmd, tdEv, tdParam, tdMode, tdRaw, tdDetails);
          audBody.appendChild(tr);
        }
      }
    }
  }

  async function toggleCommandTimeline(commandId) {
    if (expandedCommandIds.has(commandId)) {
      expandedCommandIds.delete(commandId);
      renderAuditDrawer();
      return;
    }
    expandedCommandIds.add(commandId);
    renderAuditDrawer();
    if (commandDetailsCache.has(commandId) && commandDetailsCache.get(commandId) !== "error") {
      return;
    }
    try {
      const detail = await api.getControlCommand(commandId);
      if (detail) {
        commandDetailsCache.set(commandId, detail);
      }
    } catch {
      commandDetailsCache.set(commandId, "error");
    }
    renderAuditDrawer();
  }

  async function refreshQueueAndAudit() {
    const [statusRes, cmdsRes, auditRes] = await Promise.allSettled([
      api.getControlStatus(),
      api.getControlCommands({ limit: 20 }),
      api.getControlAudit({ limit: 30 }),
    ]);
    if (statusRes.status === "fulfilled" && statusRes.value) {
      controlStatus = statusRes.value;
      controlStatusError = false;
    }
    if (cmdsRes.status === "fulfilled" && cmdsRes.value) {
      commands = cmdsRes.value.items || [];
    }
    if (auditRes.status === "fulfilled" && auditRes.value) {
      audit = auditRes.value.items || [];
    }
    renderControlStatusStrip();
    renderAuditDrawer();
  }

  // Bind audit drawer static controls once (and auto-refresh when opened)
  const auditDrawer = document.getElementById("settings-audit-drawer");
  auditDrawer?.addEventListener("toggle", () => {
    if (auditDrawer.open) {
      refreshQueueAndAudit();
    }
  });
  document.getElementById("audit-tab-group")?.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-audit-tab]");
    if (!btn) return;
    auditTab = btn.dataset.auditTab;
    renderAuditDrawer();
  });
  document.getElementById("btn-audit-refresh")?.addEventListener("click", () => {
    refreshQueueAndAudit();
  });
  document.getElementById("eco-curve-mode-group")?.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-curve-mode]");
    if (!btn) return;
    const nextMode = btn.dataset.curveMode;
    if (!nextMode || nextMode === activeCurveMode) return;
    activeCurveMode = nextMode;
    renderCurvePointsList();
    renderActiveCurveChart({ preserveBounds: false });
  });

  return {
    setData({ settings, status, statusFailed = false, commandList, auditList }) {
      if (settings !== undefined && settings !== null) {
        if (editMode) {
          // Defer DOM overwrites while user is editing so drafts are never clobbered.
          pendingSettingsData = settings;
        } else {
          settingsData = settings;
          pendingSettingsData = null;
        }
      }
      if (status !== undefined) {
        controlStatus = status;
        controlStatusError = Boolean(statusFailed);
      }
      if (commandList !== undefined && commandList !== null) {
        commands = commandList;
      }
      if (auditList !== undefined && auditList !== null) {
        audit = auditList;
      }
      if (editMode) {
        // Only update live status strip & queue/audit drawer; leave edit inputs untouched.
        renderControlStatusStrip();
        renderAuditDrawer();
      } else {
        renderAllSettings();
      }
    },
    setSettings(settings) {
      if (!settings) return;
      if (editMode) {
        pendingSettingsData = settings;
      } else {
        settingsData = settings;
        renderAllSettings();
      }
    },
    rerenderFromCache() {
      renderAllSettings();
      if (modal.isOpen() && modalState) {
        renderControlModal();
      }
    },
    onTabLeave() {
      abortModalPending();
      if (modal.isOpen()) {
        modal.close();
      }
    },
    isEditMode() {
      return editMode;
    },
  };
}

function renderManualHardwareTable(tableId, items) {
  const tbody = document.getElementById(tableId)?.querySelector("tbody");
  if (!tbody) return;
  clearEl(tbody);

  const lang = getLang();
  for (const item of items || []) {
    const loc = MANUAL_HW_TRANSLATIONS[item.key]?.[lang];
    const tr = document.createElement("tr");

    const tdName = document.createElement("td");
    const nameEl = document.createElement("span");
    nameEl.className = "setting-name";
    nameEl.textContent = loc?.name || item.name;
    tdName.appendChild(nameEl);

    const tdVal = document.createElement("td");
    tdVal.className = "setting-val";
    if (loc?.value) {
      tdVal.textContent = loc.value;
    } else if (typeof item.value === "number") {
      tdVal.textContent = formatUnit(item.value, item.key === "glycol_heat_capacity" ? 2 : 1, item.unit || "", lang);
    } else {
      tdVal.textContent = item.unit ? `${item.value} ${item.unit}` : String(item.value);
    }

    const tdNotes = document.createElement("td");
    tdNotes.className = "setting-note-cell";
    tdNotes.textContent = loc?.notes || item.notes || "—";

    const tdBadge = document.createElement("td");
    const badge = document.createElement("span");
    badge.className = "verify-badge verify-manual_hardware";
    badge.textContent = t("settings.badge.manual_hardware");
    tdBadge.appendChild(badge);

    tr.append(tdName, tdVal, tdNotes, tdBadge);
    tbody.appendChild(tr);
  }
}

/**
 * Legacy stateless read-only renderer export (kept for compatibility).
 */
export function renderSettings(data, { tz = "Europe/Warsaw" } = {}) {
  const snapMeta = document.getElementById("settings-snapshot-meta");
  const fwBadge = document.getElementById("settings-fw-badge");
  const reasonBadge = document.getElementById("settings-reason-badge");
  const legacyNotice = document.getElementById("settings-legacy-notice");
  const rtcText = document.getElementById("settings-rtc-value");
  const targetBadge = document.getElementById("settings-target-badge");

  if (!data || !data.has_snapshot) {
    if (snapMeta) snapMeta.textContent = t("settings.noSnapshot");
    if (fwBadge) fwBadge.textContent = "FW —";
    if (reasonBadge) reasonBadge.hidden = true;
    if (legacyNotice) legacyNotice.hidden = true;
    if (rtcText) rtcText.textContent = "—";
    if (targetBadge) targetBadge.textContent = `${t("settings.targetShort")}: —`;
    return;
  }

  if (snapMeta) {
    snapMeta.textContent = t("settings.snapshotMeta", {
      time: formatDateTime(Date.parse(data.snapshot_ts), tz),
    });
  }
  if (fwBadge) {
    fwBadge.textContent = `FW ${data.firmware_version || "?"}`;
  }
  if (reasonBadge) {
    reasonBadge.hidden = !data.reason;
    reasonBadge.textContent = translateSnapshotReason(data.reason);
  }
  if (legacyNotice) {
    legacyNotice.hidden = !data.is_partial_legacy;
    if (data.is_partial_legacy) {
      legacyNotice.textContent = t("settings.partialLegacy", {
        count: data.missing_blocks?.length || 0,
      });
    }
  }

  const g = data.groups || {};
  const curves = g.curves_setpoints || {};
  if (targetBadge) {
    const val = curves.active_target_temp_c;
    targetBadge.textContent = `${t("settings.targetShort")}: ${formatUnit(val, 1, "°C")}`;
  }

  const fillSimple = (tableId, items) => {
    const tbody = document.getElementById(tableId)?.querySelector("tbody");
    if (!tbody) return;
    clearEl(tbody);
    for (const item of items || []) {
      const tr = document.createElement("tr");
      const tdName = document.createElement("td");
      tdName.textContent = paramDisplayName(item.key, item.name);
      const tdVal = document.createElement("td");
      tdVal.className = "setting-val";
      tdVal.textContent = formatParamValue(item);
      const tdAddr = document.createElement("td");
      tdAddr.className = "setting-addr";
      tdAddr.textContent = formatAddr(item);
      const tdBadge = document.createElement("td");
      tdBadge.appendChild(verificationBadge(item.verification_status));
      tr.append(tdName, tdVal, tdAddr, tdBadge);
      tbody.appendChild(tr);
    }
  };

  fillSimple("table-settings-power", g.power_mode);
  fillSimple("table-settings-setpoints", curves.params);
  fillSimple("table-settings-pid", g.hysteresis_pid);
  fillSimple("table-settings-pump", g.pump_hydraulics);
  fillSimple("table-settings-defrost", g.defrost_heaters);
  fillSimple("table-settings-schedule-enables", g.clock_schedule?.enables);
  if (rtcText) rtcText.textContent = g.clock_schedule?.rtc?.formatted || "—";
  renderManualHardwareTable("table-settings-manual", data.manual_hardware);
}
