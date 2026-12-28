/**
 * Safe DOM renderer for the read-only Settings ("Ustawienia") tab.
 * Renders `/api/v1/settings` using textContent only (no untrusted innerHTML).
 * All wire enums remain English; display strings route through `/static/i18n.js`.
 */

import {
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

const ENUM_TRANSLATIONS = {
  work_mode: {
    pl: {
      1: "Grzanie",
      4: "Auto / Przełączanie temp. zewn.",
    },
    en: {
      1: "Heating",
      4: "Auto / AmbTemp Switch",
    },
  },
  pump_work_mode: {
    pl: {
      0: "Normalny",
      1: "Interwał / Żądanie [?]",
    },
    en: {
      0: "Normal",
      1: "Interval / Demand [?]",
    },
  },
  fan_mode: {
    pl: {
      2: "EcoMode",
    },
    en: {
      2: "EcoMode",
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
  glycol_heat_capacity: {
    pl: { name: "Pojemność cieplna roztworu (glikol)", notes: "Roztwór glikolu w obiegu CO i górnej wężownicy CWU." },
    en: { name: "Working Fluid Heat Capacity (Glycol)", notes: "Glycol-water solution across CO loop and upper DHW coil." },
  },
  hydraulic_topology: {
    pl: { name: "Topologia obiegu hydraulicznego", value: "Szeregowy (bez zaworu 3D)", notes: "B2 → Pompa → górna wężownica CWU 300 l → CO → B1; solar na dolnej wężownicy." },
    en: { name: "Hydraulic Loop Topology", value: "Series (no 3-way valve)", notes: "B2 → Pump -> DHW 300 L upper coil -> CO -> B1; solar thermal on lower coil." },
  },
};

function clearEl(el) {
  if (el) el.innerHTML = "";
}

function verificationBadge(status) {
  const span = document.createElement("span");
  const key = `settings.badge.${status}`;
  span.className = `verify-badge verify-${status}`;
  span.textContent = t(key);
  return span;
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

function formatAddr(item) {
  if (!item) return "";
  const fc = `FC${String(item.fc).padStart(2, "0")}`;
  if (item.register_count > 1) {
    return `${fc}@${item.address}..${item.address + item.register_count - 1}`;
  }
  return `${fc}@${item.address}`;
}

function renderParamTable(tableId, items) {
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

    const tdName = document.createElement("td");
    const labelSpan = document.createElement("span");
    labelSpan.className = "setting-name";
    labelSpan.textContent = translateRegisterLabel(item.key, { name: item.name, verified: true }, item.name);
    tdName.appendChild(labelSpan);
    if (item.screen && item.screen !== "—") {
      const scr = document.createElement("span");
      scr.className = "setting-screen";
      scr.textContent = item.screen;
      tdName.appendChild(scr);
    }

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
}

function renderCurveSummaryTable(tableId, curves) {
  const tbody = document.getElementById(tableId)?.querySelector("tbody");
  if (!tbody) return;
  clearEl(tbody);

  const rows = [
    { key: "settings.curveHeat", points: curves?.heat || [] },
    { key: "settings.curveCool", points: curves?.cool || [] },
    { key: "settings.curveDhw", points: curves?.hot_water || [] },
  ];

  for (const row of rows) {
    const tr = document.createElement("tr");
    const tdLabel = document.createElement("td");
    tdLabel.textContent = t(row.key);
    tr.appendChild(tdLabel);

    for (let i = 0; i < 4; i += 1) {
      const pt = row.points[i];
      const td = document.createElement("td");
      td.className = "setting-val";
      if (!pt || pt.x_c === null || pt.x_c === undefined || pt.y_c === null || pt.y_c === undefined) {
        td.textContent = "—";
      } else {
        td.textContent = `${formatNumber(pt.x_c, 1)}° → ${formatNumber(pt.y_c, 1)}°`;
      }
      tr.appendChild(td);
    }
    tbody.appendChild(tr);
  }
}

function renderTimersTable(tableId, timer1, timer2) {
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
    tdT1On.className = "setting-val";
    tdT1On.textContent = t1?.on_time || "—";

    const tdT1Off = document.createElement("td");
    tdT1Off.className = "setting-val";
    tdT1Off.textContent = t1?.off_time || "—";

    const tdT2On = document.createElement("td");
    tdT2On.className = "setting-val";
    tdT2On.textContent = t2?.on_time || "—";

    const tdT2Off = document.createElement("td");
    tdT2Off.className = "setting-val";
    tdT2Off.textContent = t2?.off_time || "—";

    const tdStatus = document.createElement("td");
    if (t1) {
      tdStatus.appendChild(verificationBadge(t1.verification_status));
    }

    tr.append(tdDay, tdT1On, tdT1Off, tdT2On, tdT2Off, tdStatus);
    tbody.appendChild(tr);
  }
}

function renderTimezonesTable(tableId, timezones) {
  const tbody = document.getElementById(tableId)?.querySelector("tbody");
  if (!tbody) return;
  clearEl(tbody);

  for (const tz of timezones || []) {
    const tr = document.createElement("tr");
    const tdName = document.createElement("td");
    tdName.textContent = `${t("settings.tzLabel", { n: tz.index })} (${tz.screen})`;

    const tdCool = document.createElement("td");
    tdCool.className = "setting-val";
    tdCool.textContent = formatParamValue(tz.cooling_temp);

    const tdHeat = document.createElement("td");
    tdHeat.className = "setting-val";
    tdHeat.textContent = formatParamValue(tz.heating_temp);

    const tdTank = document.createElement("td");
    tdTank.className = "setting-val";
    tdTank.textContent = formatParamValue(tz.tank_temp);

    const tdBadge = document.createElement("td");
    tdBadge.appendChild(verificationBadge(tz.heating_temp.verification_status));

    tr.append(tdName, tdCool, tdHeat, tdTank, tdBadge);
    tbody.appendChild(tr);
  }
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

  renderParamTable("table-settings-power", g.power_mode);
  renderParamTable("table-settings-setpoints", curves.params);
  renderCurveSummaryTable("table-settings-curves", curves);
  renderParamTable("table-settings-pid", g.hysteresis_pid);
  renderParamTable("table-settings-pump", g.pump_hydraulics);
  renderParamTable("table-settings-defrost", g.defrost_heaters);

  const clk = g.clock_schedule || {};
  if (rtcText) {
    rtcText.textContent = clk.rtc?.formatted || "—";
  }
  renderParamTable("table-settings-schedule-enables", clk.enables);
  renderTimersTable("table-settings-timers", clk.timer1, clk.timer2);
  renderTimezonesTable("table-settings-timezones", clk.timezones);
  renderManualHardwareTable("table-settings-manual", data.manual_hardware);
}
