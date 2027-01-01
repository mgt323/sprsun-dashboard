/**
 * Client-side PL/EN localization module for the Sprsun Heat Pump Dashboard.
 * Zero external dependencies, plain ES module, strict read-only frontend layer.
 *
 * API enum values (heating, defrost, standby, shutdown, startup, changed, audit,
 * vi, direct) and JSON keys remain language-neutral English on the wire.
 */

const STORAGE_KEY = "sprsun_lang";
const DEFAULT_LANG = "pl";
const SUPPORTED_LANGS = new Set(["pl", "en"]);

function readInitialLang() {
  try {
    const saved = window.localStorage.getItem(STORAGE_KEY);
    if (saved && SUPPORTED_LANGS.has(saved)) {
      return saved;
    }
  } catch {
    // Ignore storage access errors (private browsing, restricted iframe, etc.)
  }
  return DEFAULT_LANG;
}

let currentLang = readInitialLang();

/** @type {Map<string, Intl.NumberFormat>} */
const numberFmtCache = new Map();
/** @type {Map<string, Intl.DateTimeFormat>} */
const dateFmtCache = new Map();
/** @type {Map<string, Intl.PluralRules>} */
const pluralRulesCache = new Map();

export function getLang() {
  return currentLang;
}

export function getLocale(lang = currentLang) {
  return lang === "pl" ? "pl-PL" : "en-GB";
}

export function setLang(lang) {
  if (!SUPPORTED_LANGS.has(lang)) {
    return currentLang;
  }
  currentLang = lang;
  try {
    window.localStorage.setItem(STORAGE_KEY, lang);
  } catch {
    // Ignore storage write errors
  }
  if (typeof document !== "undefined" && document.documentElement) {
    document.documentElement.lang = currentLang;
  }
  return currentLang;
}

function getNumberFormatter(decimals, minDecimals = decimals, lang = currentLang) {
  const locale = getLocale(lang);
  const key = `${locale}|${minDecimals}|${decimals}`;
  let fmt = numberFmtCache.get(key);
  if (!fmt) {
    fmt = new Intl.NumberFormat(locale, {
      minimumFractionDigits: minDecimals,
      maximumFractionDigits: decimals,
      useGrouping: false,
    });
    numberFmtCache.set(key, fmt);
  }
  return fmt;
}

function getDateFormatter(kind, tz, lang = currentLang) {
  const locale = kind === "ymd" ? "en-CA" : getLocale(lang);
  const key = `${kind}|${locale}|${tz}`;
  let fmt = dateFmtCache.get(key);
  if (!fmt) {
    if (kind === "short") {
      fmt = new Intl.DateTimeFormat(locale, {
        timeZone: tz,
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
        hour12: false,
      });
    } else if (kind === "full") {
      fmt = new Intl.DateTimeFormat(locale, {
        timeZone: tz,
        year: "numeric",
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
        hour12: false,
      });
    } else if (kind === "time") {
      fmt = new Intl.DateTimeFormat(locale, {
        timeZone: tz,
        hour: "2-digit",
        minute: "2-digit",
        hour12: false,
      });
    } else {
      // "day" and "ymd"
      fmt = new Intl.DateTimeFormat(locale, {
        timeZone: tz,
        year: "numeric",
        month: "2-digit",
        day: "2-digit",
      });
    }
    dateFmtCache.set(key, fmt);
  }
  return fmt;
}

function getPluralRules(lang = currentLang) {
  const locale = lang === "pl" ? "pl" : "en";
  let pr = pluralRulesCache.get(locale);
  if (!pr) {
    pr = new Intl.PluralRules(locale);
    pluralRulesCache.set(locale, pr);
  }
  return pr;
}

export function formatNumber(value, decimals = 1, lang = currentLang) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return "—";
  }
  let num = Number(value);
  if (!Number.isFinite(num)) {
    return "—";
  }
  if (Number(num.toFixed(decimals)) === 0) {
    num = 0;
  }
  return getNumberFormatter(decimals, decimals, lang).format(num);
}

export function formatUnit(value, decimals = 1, unit = "", lang = currentLang) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return "—";
  }
  const formatted = formatNumber(value, decimals, lang);
  if (formatted === "—") return "—";
  return unit ? `${formatted} ${unit}` : formatted;
}

export function formatSignedNumber(value, decimals = 2, lang = currentLang) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return "—";
  }
  let num = Number(value);
  if (!Number.isFinite(num)) {
    return "—";
  }
  const rounded = Number(num.toFixed(decimals));
  if (rounded === 0) {
    num = 0;
  }
  const formatted = getNumberFormatter(decimals, decimals, lang).format(num);
  return rounded > 0 ? `+${formatted}` : formatted;
}

export function formatAxisNumber(value, maxDecimals = 2, lang = currentLang) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return "";
  }
  let num = Number(value);
  if (!Number.isFinite(num)) {
    return "";
  }
  if (Number(num.toFixed(maxDecimals)) === 0) {
    num = 0;
  }
  return getNumberFormatter(maxDecimals, 0, lang).format(num);
}

function toDate(msOrDate) {
  if (msOrDate instanceof Date) return msOrDate;
  return new Date(msOrDate);
}

export function formatDateTime(msOrDate, tz = "Europe/Warsaw", lang = currentLang) {
  return getDateFormatter("full", tz, lang).format(toDate(msOrDate));
}

export function formatShortDateTime(msOrDate, tz = "Europe/Warsaw", lang = currentLang) {
  return getDateFormatter("short", tz, lang).format(toDate(msOrDate));
}

export function formatTime(msOrDate, tz = "Europe/Warsaw", lang = currentLang) {
  return getDateFormatter("time", tz, lang).format(toDate(msOrDate));
}

export function formatDate(msOrDate, tz = "Europe/Warsaw", lang = currentLang) {
  return getDateFormatter("day", tz, lang).format(toDate(msOrDate));
}

/** ISO-style YYYY-MM-DD in target timezone for backend query parameters. */
export function formatYmd(msOrDate, tz = "Europe/Warsaw") {
  return getDateFormatter("ymd", tz, "en").format(toDate(msOrDate));
}

export function createLocaleTimeFormatter(tz = "Europe/Warsaw", lang = currentLang) {
  const shortFmt = getDateFormatter("short", tz, lang);
  const fullFmt = getDateFormatter("full", tz, lang);
  const dayFmt = getDateFormatter("day", tz, lang);
  const timeFmt = getDateFormatter("time", tz, lang);
  const ymdFmt = getDateFormatter("ymd", tz, "en");
  return {
    short: (ms) => shortFmt.format(new Date(ms)),
    full: (ms) => fullFmt.format(new Date(ms)),
    day: (ms) => dayFmt.format(new Date(ms)),
    time: (ms) => timeFmt.format(new Date(ms)),
    ymd: (ms) => ymdFmt.format(new Date(ms)),
  };
}

export const PLURALS = {
  fullDay: {
    pl: {
      one: "pełna doba",
      few: "pełne doby",
      many: "pełnych dób",
      other: "pełnej doby",
    },
    en: {
      one: "complete day",
      other: "complete days",
    },
  },
  sample: {
    pl: {
      one: "próbka",
      few: "próbki",
      many: "próbek",
      other: "próbki",
    },
    en: {
      one: "sample",
      other: "samples",
    },
  },
  defrost: {
    pl: {
      one: "defrost",
      few: "defrosty",
      many: "defrostów",
      other: "defrostu",
    },
    en: {
      one: "defrost",
      other: "defrosts",
    },
  },
  gap: {
    pl: {
      one: "luka",
      few: "luki",
      many: "luk",
      other: "luki",
    },
    en: {
      one: "gap",
      other: "gaps",
    },
  },
  retry: {
    pl: {
      one: "ponowienie",
      few: "ponowienia",
      many: "ponowień",
      other: "ponowienia",
    },
    en: {
      one: "retry",
      other: "retries",
    },
  },
  error: {
    pl: {
      one: "błąd",
      few: "błędy",
      many: "błędów",
      other: "błędu",
    },
    en: {
      one: "error",
      other: "errors",
    },
  },
  step: {
    pl: {
      one: "krok",
      few: "kroki",
      many: "kroków",
      other: "kroku",
    },
    en: {
      one: "step",
      other: "steps",
    },
  },
  cycle: {
    pl: {
      one: "cykl",
      few: "cykle",
      many: "cykli",
      other: "cyklu",
    },
    en: {
      one: "cycle",
      other: "cycles",
    },
  },
};

export function pluralize(count, keyOrForms, lang = currentLang) {
  const n = Math.abs(Number(count) || 0);
  const entry = typeof keyOrForms === "string" ? PLURALS[keyOrForms] : keyOrForms;
  if (!entry) return "";
  const forms = entry[lang] || entry.en || entry.pl || entry;
  const cat = getPluralRules(lang).select(n);
  return forms[cat] ?? forms.other ?? forms.many ?? forms.one ?? "";
}

export function formatAge(ageS, lang = currentLang) {
  if (ageS === null || ageS === undefined || Number.isNaN(Number(ageS))) {
    return lang === "pl" ? "brak danych" : "no data";
  }
  const n = Number(ageS);
  if (n < 60) {
    return lang === "pl" ? `${Math.round(n)} s temu` : `${Math.round(n)}s ago`;
  }
  if (n < 3600) {
    return lang === "pl" ? `${Math.round(n / 60)} min temu` : `${Math.round(n / 60)}m ago`;
  }
  const hours = formatNumber(n / 3600, 1, lang);
  return lang === "pl" ? `${hours} h temu` : `${hours}h ago`;
}

const OPERATING_STATE_LABELS = {
  pl: {
    heating: "Grzanie",
    defrost: "Defrost", // Intentionally kept untranslated in Polish
    standby: "Czuwanie",
    shutdown: "Wyłączona",
    offline: "Offline",
  },
  en: {
    heating: "Heating",
    defrost: "Defrost",
    standby: "Standby",
    shutdown: "Shutdown",
    offline: "Offline",
  },
};

export function translateOperatingState(state, lang = currentLang) {
  const dict = OPERATING_STATE_LABELS[lang] || OPERATING_STATE_LABELS.pl;
  if (state && dict[state]) return dict[state];
  return dict.offline;
}

const SNAPSHOT_REASON_LABELS = {
  pl: {
    startup: "start",
    changed: "zmiana",
    audit: "audyt",
  },
  en: {
    startup: "startup",
    changed: "changed",
    audit: "audit",
  },
};

export function translateSnapshotReason(reason, lang = currentLang) {
  const dict = SNAPSHOT_REASON_LABELS[lang] || SNAPSHOT_REASON_LABELS.pl;
  return (reason && dict[reason]) || reason || "—";
}

const FOULING_BAND_NAMES = {
  pl: {
    low: "Niskie",
    mid: "Średnie",
    high: "Wysokie",
  },
  en: {
    low: "Low",
    mid: "Mid",
    high: "High",
  },
};

export function formatFoulingBandLabel(band, lang = currentLang) {
  if (!band) return "—";
  const names = FOULING_BAND_NAMES[lang] || FOULING_BAND_NAMES.pl;
  const bandName = names[band.id] || band.label || band.id;
  if (
    band.low_kw !== undefined &&
    band.low_kw !== null &&
    band.high_kw !== undefined &&
    band.high_kw !== null
  ) {
    const lowStr = formatNumber(band.low_kw, 1, lang);
    const highStr = formatNumber(band.high_kw, 1, lang);
    return `${bandName} (${lowStr}–${highStr} kW)`;
  }
  return bandName;
}

const REGISTER_LABELS = {
  pl: {
    outlet_temp_c: "Zasilanie",
    outlet_temp: "Zasilanie",
    inlet_temp_c: "Powrót",
    inlet_temp: "Powrót",
    hot_water_temp_c: "Zasobnik CWU",
    hot_water_temp: "Zasobnik CWU",
    outdoor_temp_c: "Zewnętrzna",
    outdoor_temp: "Zewnętrzna",
    coil_temp_c: "Parownik",
    coil_temp: "Parownik",
    discharge_gas_temp_c: "Gaz tłoczny",
    discharge_gas_temp: "Gaz tłoczny",
    suction_gas_temp_c: "Gaz ssawny",
    suction_gas_temp: "Gaz ssawny",
    evaporation_temp_c: "Parowanie",
    evaporation_temp: "Parowanie",
    discharge_pressure_bar: "Ciśnienie tłoczenia",
    discharge_pressure: "Ciśnienie tłoczenia",
    suction_pressure_bar: "Ciśnienie ssania",
    suction_pressure: "Ciśnienie ssania",
    suction_superheat_k: "Przegrzanie ssania",
    suction_superheat: "Przegrzanie ssania",
    drive_temp_candidate: "Przegrzanie tłoczenia",
    discharge_superheat: "Przegrzanie tłoczenia",
    unknown_eev_or_ctrl_207: "Zawór EEV główny",
    unknown_eev_or_ctrl_309: "Zawór EEV wtryskowy",
    unit_status_candidate: "Status jednostki",
    comp_act_speed_rps: "Obroty sprężarki (rps)",
    compressor_actual_speed_rps: "Obroty sprężarki (rps)",
    fan_output_pct: "Wyjście wentylatora",
    pump_output_pct: "Wyjście pompy",
    motor_power_kw: "Moc falownika",
    motor_voltage_v: "Napięcie silnika",
    motor_current_a: "Prąd silnika",
    unit_power_on: "Zasilanie jednostki",
    auto_start_enable: "Auto-start po zaniku zasilania",
    amb_temp_switch_enable: "Przełączanie trybu temp. zewn.",
    work_mode: "Tryb pracy",
    amb_temp_switch_setpoint: "Próg przełączania temp. zewn.",
    amb_temp_switch_diff: "Histereza przełączania temp. zewn.",
    heating_setpoint: "Nastawa grzania",
    cooling_setpoint: "Nastawa chłodzenia",
    hot_water_setpoint: "Nastawa CWU",
    active_target_temp_candidate: "Zadana z krzywej",
    hot_water_temp_diff: "Histereza CWU",
    cool_heat_temp_diff: "Histereza chłodzenie / grzanie",
    cool_heat_stop_temp_diff: "Histereza stopu",
    pid_kp: "PID Kp",
    pid_integral_s: "PID całkowanie (I)",
    pid_differential_s: "PID różniczkowanie (D)",
    pump_auto_enable: "Pompa auto",
    pump_work_mode: "Tryb pracy pompy",
    pump_delta_temp_setpoint: "Nastawa ΔT pompy",
    fan_mode: "Tryb wentylatora",
    chassis_crank_heater_enable: "Grzałka tacy / karteru",
    aux_heater_comp_delay_min: "Opóźnienie grzałki po sprężarce",
    aux_heater_ext_temp_setpoint: "Próg temp. zewn. dla grzałki",
    antilegionella_enable: "AntiLegionella",
    antilegionella_temp_setpoint: "Temperatura AntiLegionella",
    antilegionella_weekday: "Dzień AntiLegionella",
    antilegionella_start_hour: "Godzina startu AntiLegionella",
    antilegionella_end_hour: "Godzina końca AntiLegionella",
    timezone_onoff_enable: "Harmonogram ON/OFF (strefy)",
    timezone_setpoint_enable: "Harmonogram nastaw (strefy)",
    eco_heat_x1_temp: "Krzywa grzania P1 (zewn.)",
    eco_heat_x2_temp: "Krzywa grzania P2 (zewn.)",
    eco_heat_x3_temp: "Krzywa grzania P3 (zewn.)",
    eco_heat_x4_temp: "Krzywa grzania P4 (zewn.)",
    eco_heat_y1_temp: "Krzywa grzania P1 (zadana)",
    eco_heat_y2_temp: "Krzywa grzania P2 (zadana)",
    eco_heat_y3_temp: "Krzywa grzania P3 (zadana)",
    eco_heat_y4_temp: "Krzywa grzania P4 (zadana)",
    eco_hot_water_y4_temp: "Krzywa CWU P4 (zadana)",
    timer1_tue_on_hour: "TIMER1 Wt ON (godz.)",
    timer2_mon_on_hour: "TIMER2 Pn ON (godz.)",
    timer2_fri_on_hour: "TIMER2 Pt ON (godz.)",
    timer2_mon_off_hour: "TIMER2 Pn OFF (godz.)",
    tz1_cooling_temp: "Strefa 1 chłodzenie",
    tz1_heating_temp: "Strefa 1 grzanie",
    tz1_tank_temp: "Strefa 1 CWU",
    tz2_cooling_temp: "Strefa 2 chłodzenie",
    tz2_heating_temp: "Strefa 2 grzanie",
    tz2_tank_temp: "Strefa 2 CWU",
  },
  en: {
    outlet_temp_c: "Supply",
    outlet_temp: "Supply",
    inlet_temp_c: "Return",
    inlet_temp: "Return",
    hot_water_temp_c: "DHW Tank",
    hot_water_temp: "DHW Tank",
    outdoor_temp_c: "Outdoor",
    outdoor_temp: "Outdoor",
    coil_temp_c: "Outdoor Coil",
    coil_temp: "Outdoor Coil",
    discharge_gas_temp_c: "Discharge Gas",
    discharge_gas_temp: "Discharge Gas",
    suction_gas_temp_c: "Suction Gas",
    suction_gas_temp: "Suction Gas",
    evaporation_temp_c: "Evaporation Temp",
    evaporation_temp: "Evaporation Temp",
    discharge_pressure_bar: "Discharge Pressure",
    discharge_pressure: "Discharge Pressure",
    suction_pressure_bar: "Suction Pressure",
    suction_pressure: "Suction Pressure",
    suction_superheat_k: "Suction Superheat",
    suction_superheat: "Suction Superheat",
    drive_temp_candidate: "Discharge Superheat",
    discharge_superheat: "Discharge Superheat",
    unknown_eev_or_ctrl_207: "Main EEV",
    unknown_eev_or_ctrl_309: "Secondary EEV",
    unit_status_candidate: "Unit Status",
    comp_act_speed_rps: "Comp Speed (rps)",
    compressor_actual_speed_rps: "Comp Speed (rps)",
    fan_output_pct: "Fan Output",
    pump_output_pct: "Circulation Pump Output",
    motor_power_kw: "Inverter Motor Power",
    motor_voltage_v: "Motor Voltage",
    motor_current_a: "Motor Current",
    unit_power_on: "Unit Power ON/OFF",
    auto_start_enable: "Auto Start",
    amb_temp_switch_enable: "Ambient Temp Mode Switch",
    work_mode: "Work Mode",
    amb_temp_switch_setpoint: "Ambient Switch Setpoint",
    amb_temp_switch_diff: "Ambient Switch Diff",
    heating_setpoint: "Heating Setpoint",
    cooling_setpoint: "Cooling Setpoint",
    hot_water_setpoint: "Hot Water Setpoint",
    active_target_temp_candidate: "Active Target",
    hot_water_temp_diff: "Hot Water Diff",
    cool_heat_temp_diff: "Cool/Heat Diff",
    cool_heat_stop_temp_diff: "Cool/Heat Stop Diff",
    pid_kp: "PID Kp",
    pid_integral_s: "PID Integral",
    pid_differential_s: "PID Differential",
    pump_auto_enable: "Pump Auto Mode",
    pump_work_mode: "Pump Work Mode",
    pump_delta_temp_setpoint: "Pump ΔT Setpoint",
    fan_mode: "Fan Mode",
    chassis_crank_heater_enable: "Chassis / Crankcase Heater",
    aux_heater_comp_delay_min: "Aux Heater Comp Delay",
    aux_heater_ext_temp_setpoint: "Aux Heater Ext Temp",
    antilegionella_enable: "AntiLegionella Enable",
    antilegionella_temp_setpoint: "AntiLegionella Temp Setpoint",
    antilegionella_weekday: "AntiLegionella Weekday",
    antilegionella_start_hour: "AntiLegionella Start Hour",
    antilegionella_end_hour: "AntiLegionella End Hour",
    timezone_onoff_enable: "Timezone ON/OFF Schedule",
    timezone_setpoint_enable: "Timezone Setpoint Schedule",
    eco_heat_x1_temp: "Eco Heat Curve P1 (outdoor)",
    eco_heat_x2_temp: "Eco Heat Curve P2 (outdoor)",
    eco_heat_x3_temp: "Eco Heat Curve P3 (outdoor)",
    eco_heat_x4_temp: "Eco Heat Curve P4 (outdoor)",
    eco_heat_y1_temp: "Eco Heat Curve P1 (target)",
    eco_heat_y2_temp: "Eco Heat Curve P2 (target)",
    eco_heat_y3_temp: "Eco Heat Curve P3 (target)",
    eco_heat_y4_temp: "Eco Heat Curve P4 (target)",
    eco_hot_water_y4_temp: "Eco DHW Curve P4 (target)",
    timer1_tue_on_hour: "TIMER1 Tue ON (hour)",
    timer2_mon_on_hour: "TIMER2 Mon ON (hour)",
    timer2_fri_on_hour: "TIMER2 Fri ON (hour)",
    timer2_mon_off_hour: "TIMER2 Mon OFF (hour)",
    tz1_cooling_temp: "Zone 1 Cooling",
    tz1_heating_temp: "Zone 1 Heating",
    tz1_tank_temp: "Zone 1 DHW",
    tz2_cooling_temp: "Zone 2 Cooling",
    tz2_heating_temp: "Zone 2 Heating",
    tz2_tank_temp: "Zone 2 DHW",
  },
};

const TIMER_DAY_LABELS = {
  pl: { mon: "Pn", tue: "Wt", wed: "Śr", thu: "Cz", fri: "Pt", sat: "So", sun: "Nd" },
  en: { mon: "Mon", tue: "Tue", wed: "Wed", thu: "Thu", fri: "Fri", sat: "Sat", sun: "Sun" },
};

const TIMER_KEY_RE = /^(timer[12])_(mon|tue|wed|thu|fri|sat|sun)_(on|off)_(hour|min)$/;

export function translateRegisterLabel(key, meta = null, fallback = "", lang = currentLang) {
  const dict = REGISTER_LABELS[lang] || REGISTER_LABELS.pl;
  let base = key && dict[key];
  if (!base && key) {
    const match = TIMER_KEY_RE.exec(key);
    if (match) {
      const [, timer, day, edge, unit] = match;
      const dayLabel = (TIMER_DAY_LABELS[lang] || TIMER_DAY_LABELS.pl)[day] || day;
      const unitLabel = unit === "hour" ? (lang === "pl" ? "godz." : "hour") : "min";
      base = `${timer.toUpperCase()} ${dayLabel} ${edge.toUpperCase()} (${unitLabel})`;
    }
  }
  base = base || meta?.name || fallback || key || "—";
  if (meta && meta.verified === false && !String(base).includes("[?]")) {
    return `${base} [?]`;
  }
  return base;
}

const FC02_BIT_LABELS = {
  pl: {
    di1_flow_switch_candidate: "Zasilanie WŁ.",
    di2_linkage_switch_candidate: "Przepływ NC / pompa WYŁ.",
    di3_ac_linkage_switch_candidate: "Styk AC",
    di4_cooling_linkage_candidate: "Styk chłodzenia",
    di5_phase_switch_or_inverted_candidate: "Czujnik fazy",
    do2_fan_low_speed: "Wentylator niski",
    do3_four_way_valve_candidate: "Zawór 4D / Defrost",
    do4_pump_candidate: "Pompa obiegu",
    do5_chassis_heater_candidate: "Grzałka tacy",
    do6_crank_heater: "Grzałka karteru",
    do7_three_way_valve_candidate: "Zawór 3D",
    di_status_178_pump_mirror_candidate: "Kopia pompy",
    di_status_179_run_candidate: "Praca sprężarki",
    di_status_180_run_candidate: "Wentylator / grzanie",
    di_status_183_power_on_mirror_candidate: "Kopia zasilania",
  },
  en: {
    di1_flow_switch_candidate: "Power-ON",
    di2_linkage_switch_candidate: "Flow Switch NC",
    di3_ac_linkage_switch_candidate: "AC Linkage",
    di4_cooling_linkage_candidate: "Cooling Linkage",
    di5_phase_switch_or_inverted_candidate: "Phase Switch",
    do2_fan_low_speed: "Fan Low Speed",
    do3_four_way_valve_candidate: "4-Way / Defrost",
    do4_pump_candidate: "Pump Relay",
    do5_chassis_heater_candidate: "Chassis Heater",
    do6_crank_heater: "Crankcase Heater",
    do7_three_way_valve_candidate: "3-Way Valve",
    di_status_178_pump_mirror_candidate: "Pump Mirror",
    di_status_179_run_candidate: "Compressor Run",
    di_status_180_run_candidate: "Fan / Heat Run",
    di_status_183_power_on_mirror_candidate: "Power-ON Mirror",
  },
};

export function translateFc02Label(bit, lang = currentLang) {
  if (!bit) return "—";
  const dict = FC02_BIT_LABELS[lang] || FC02_BIT_LABELS.pl;
  const base = dict[bit.key] || bit.label || bit.key || "—";
  return bit.verified === false && !String(base).includes("[?]") ? `${base} [?]` : base;
}

const MESSAGES = {
  pl: {
    "doc.title": "Monitor pompy ciepła Sprsun",
    "controls.lightTheme": "Jasny motyw",
    "controls.darkTheme": "Ciemny motyw",
    "controls.themeLabel": "Motyw",
    "controls.themeDark": "Ciemny",
    "controls.themeLight": "Jasny",
    "controls.resumeTitle": "Wznów automatyczne odświeżanie co 25 s",
    "controls.customShort": "Własny",
    "controls.rangeMenuAria": "Wybierz zakres czasu",
    "controls.sidebarExpand": "Rozwiń pasek boczny",
    "controls.sidebarCollapse": "Zwiń pasek boczny",
    "controls.sidebarAria": "Nawigacja główna",
    "status.ageTitleWithTz": "Wiek ostatniej próbki telemetrii · Strefa: {tz}",
    "settings.groupInterface": "Wygląd i interfejs",
    "settings.groupInterfaceNote": "Język, motyw, domyślny model mocy w sesji oraz strefa czasowa wyświetlania",
    "settings.tzDisplayLabel": "Strefa czasowa",
    "cop.title": "Sprawność",
    "cop.estimate": "szac.",
    "cop.system": "COP układu",
    "cop.thermal": "Moc cieplna",
    "cop.today": "SCOP dziś",
    "cop.more": "Carnot i założenia",
    "cop.compressor": "COP sprężarki",
    "cop.carnot": "COP Carnota",
    "cop.limit": "Teoretyczna granica COP niezależna od założonego przepływu. Wskaźnik COP / Carnot wykorzystuje szacowany COP układu.",
    "cop.ratio": "COP / Carnot",
    "cop.assumptions": "Założenia: {flow} · glikol {capacity}",
    "charts.tempsAria": "Wykres temperatur w czasie",
    "charts.deltaTAria": "Wykres ΔT hydraulicznego w czasie",
    "charts.powerAria": "Wykres mocy i obrotów sprężarki",
    "charts.energyAria": "Wykres zużycia energii w okresach",
    "charts.energyCalendarAria": "Wykres zużycia energii i średniej temperatury zewnętrznej",
    "charts.activePowerAria": "Wykres mocy względem temperatury zewnętrznej",
    "charts.dailySigAria": "Wykres energii dobowej względem temperatury zewnętrznej",
    "charts.foulingAria": "Wykres trendu ΔT wymiennika",
    "charts.diagnosticsAria": "Wykres jakości połączenia",
    "charts.relaysAria": "Wykres stanów wejść i przekaźników",
    "wx.title": "Pogoda",
    "wx.probe": "Czujnik pompy",
    "wx.frost": "Ryzyko szronu",
    "wx.more": "Warunki i prognoza",
    "wx.humidity": "Wilgotność",
    "wx.dew": "Punkt rosy",
    "wx.wind": "Wiatr",
    "wx.solar": "Promieniowanie",
    "wx.none": "Brak",
    "wx.low": "Niskie",
    "wx.moderate": "Umiarkowane",
    "wx.high": "Wysokie",
    "wx.stale": "Nieaktualne dane pogodowe",
    "wx.missing": "Brak danych pogodowych",
    "wx.forecast": "Prognoza 48 h",
    "wx.forecastAria": "Wykres temperatury zewnętrznej i ryzyka szronu w kolejnych godzinach",
    "wx.outlook": "Najbliższe {hours} h: od {min} do {max}",
    "wx.frostPeak": "Ryzyko szronu: {level}, od {time}",
    "wx.frostNone": "Bez ryzyka szronu",
    "wx.forecastLoading": "Wczytywanie prognozy…",
    "wx.forecastEmpty": "Brak danych prognozy",
    "wx.forecastFailed": "Nie udało się pobrać prognozy",
    "wx.forecastKept": "Nie udało się odświeżyć. Prognoza z {time}",
    "wx.forecastOld": "Prognoza nieaktualna, z {time}",
    "wx.forecastPartial": "Prognoza niepełna: {hours} h",
    "wx.unconfigured": "Nie skonfigurowano lokalizacji",
    "loop.title": "Obieg grzewczy",
    "loop.description": "Obieg glikolu: zasilanie, pompa 93 W, górna wężownica CWU, ogrzewanie domu, powrót. Strzałki i impulsy odwracają się podczas defrostu. Dolna wężownica solarna i grzałka mają niezależne sterowanie.",
    "loop.unitAir": "Zewn. {outdoor} · Par. {coil}",
    "loop.supply": "Zasilanie {value}",
    "loop.inlet": "Powrót {value}",
    "loop.fan": "Wentylator · {value}",
    "loop.defrostIcon": "Defrost",
    "loop.crankIcon": "Grzałka karteru",
    "loop.pump": "Pompa · III",
    "loop.tank": "CWU · 300 l",
    "loop.solar": "Promieniowanie",
    "loop.heater": "Grzałka · 2 kW",
    "loop.house": "Dom",
    "loop.compressor": "Sprężarka",
    "loop.electrical": "Pobór mocy",
    "loop.thermal": "Ciepło · szac.",
    "loop.cop": "COP · szac.",
    "loop.heating": "Ciepło: monoblok → CWU → CO",
    "loop.defrost": "Defrost · ciepło: CO → monoblok",
    "loop.bleed": "Ciepło: CWU → CO",
    "loop.standby": "Cyrkulacja · bez sprężarki",
    "loop.stopped": "Brak przepływu",
    "loop.frozen": "Podgląd wstrzymany",
    "loop.loading": "Oczekiwanie na dane…",
    "loop.noData": "Brak telemetrii",
    "loop.stale": "Dane nieaktualne",
    "brand.subtitleLoading": "Ładowanie metadanych…",
    "brand.subtitleFmt": "{controller} · FW {fw}",
    "status.stateTitle": "Bieżący stan pracy pompy ciepła",
    "status.ageTitle": "Wiek ostatniej próbki telemetrii",
    "status.tzTitle": "Strefa czasowa wyświetlania",
    "status.connecting": "Łączenie…",
    "status.noTelemetry": "Brak telemetrii",
    "status.live": "Na żywo · {age}",
    "status.stale": "Nieaktualne · {age}",

    "controls.toolbarAria": "Sterowanie panelem",
    "controls.presetsAria": "Zakresy czasu",
    "controls.season": "Sezon",
    "controls.customRangeAria": "Własny zakres czasu",
    "controls.startLabel": "Czas początkowy",
    "controls.endLabel": "Czas końcowy",
    "controls.startTitle": "Początek zakresu (czas lokalny)",
    "controls.endTitle": "Koniec zakresu (czas lokalny)",
    "controls.apply": "Zastosuj",
    "controls.modelAria": "Model mocy sprężarki",
    "controls.viTitle": "Model 3-fazowy VI (U·I·cos φ)",
    "controls.directTitle": "Model bezpośredni Direct (krok 0,1 kW)",
    "controls.pause": "Pauza",
    "controls.resume": "Wznów",
    "controls.pauseTitle": "Wstrzymaj automatyczne odświeżanie co 25 s",
    "controls.refresh": "Odśwież",
    "controls.refreshTitle": "Odśwież bieżący widok",
    "controls.langGroup": "Język interfejsu",
    "controls.dismissAria": "Zamknij komunikat",

    "kpi.sectionAria": "Aktualny stan pompy ciepła",
    "kpi.hydraulicsLabel": "Zasilanie / Powrót i ΔT",
    "kpi.setpointLabel": "Zadana",
    "kpi.setpointTitle": "Aktualna temperatura zadana obliczona przez sterownik (tylko do odczytu)",
    "kpi.dhwLabel": "Zasobnik CWU",
    "kpi.dhwDiff": "CWU − Zasilanie: {value}",
    "kpi.outdoorLabel": "Temperatura zewnętrzna",
    "kpi.powerTitle": "Moc chwilowa i dziś",
    "kpi.today": "Dziś: {value}",
    "kpi.coilSub": "Parownik: {value}",
    "kpi.defrostSoak": "Defrost · nagrzewanie czujnika",
    "kpi.bleedNote": " · Oddawanie ciepła do domu",
    "kpi.pumpOffNote": " · Pompa wył.",

    "tabs.aria": "Sekcje panelu",
    "tabs.overview": "Przegląd",
    "tabs.energy": "Energia",
    "tabs.fouling": "Zapychanie ΔT",
    "tabs.diagnostics": "Diagnostyka",
    "tabs.settings": "Ustawienia",

    "actuators.aria": "Stany urządzeń wykonawczych i grzałek",
    "actuators.off": "WYŁ.",
    "actuators.on": "WŁ.",
    "actuators.onDefrost": "WŁ. (Defrost)",
    "actuators.comp": "Sprężarka: {value}",
    "actuators.pump": "Pompa: {value}",
    "actuators.pumpOn": "Pompa ({value})",
    "actuators.fan": "Wentylator: {value}",
    "actuators.d03": "Zawór 4D / Defrost: {value}",
    "actuators.d06": "Grzałka karteru: {value}",
    "actuators.d05": "Grzałka tacy: {value}",

    "drawer.summary": "Parametry chłodnicze i sterownika",
    "drawer.b4": "Gaz tłoczny",
    "drawer.b5": "Gaz ssawny",
    "drawer.b6": "Ciśnienie tłoczenia",
    "drawer.b7": "Ciśnienie ssania",
    "drawer.b9": "Parownik",
    "drawer.evap": "Parowanie",
    "drawer.shSuction": "Przegrzanie ssania",
    "drawer.shDischarge": "Przegrzanie tłoczenia",
    "drawer.eevMain": "Zawór EEV główny",
    "drawer.eevEvi": "Zawór EEV wtryskowy",
    "drawer.unitStatus": "Status jednostki",
    "drawer.targetTemp": "Zadana z krzywej",
    "drawer.powerBreakdown": "Rozbicie mocy chwilowej",
    "drawer.powerBreakdownFmt":
      "Sprężarka {comp} · Wentylator {fan} · Pompa {pump} · Grzałki {heaters} · Elektronika {standby}",

    "overview.tempsTitle": "Temperatury (°C)",
    "overview.tempsNote":
      "Zasilanie, powrót, CWU i zewnętrzna · Pasma: Grzanie, Defrost, Wyłączona",
    "overview.resLabel": "Rozdz.",
    "overview.resAria": "Rozdzielczość telemetrii",
    "overview.resAuto": "Auto",
    "overview.resRaw": "Surowe",
    "overview.stateBands": "Pasma Grzanie / Defrost",
    "overview.stateBandsTitle":
      "Cieniuj Grzanie (pomarańczowy) i Defrost (niebieski); Czuwanie bez tła",
    "overview.refrigToggle": "Parownik i układ chłodniczy",
    "overview.deltaTTitle": "ΔT hydrauliczne (K)",
    "overview.deltaTNote":
      "Zasilanie minus powrót z linią 0 K i pasmami pracy · różnica CWU w legendzie",
    "overview.powerTitle": "Moc i modulacja",
    "overview.powerNote":
      "Warstwowa moc wirtualna (W) i obroty sprężarki (rps)",
    "overview.candidateBadge": "Status jednostki [?]",
    "overview.resPts": "{res} ({count} pkt)",

    "energy.total": "Energia całkowita",
    "energy.comp": "Sprężarka",
    "energy.aux": "Wentylator + Pompa CO",
    "energy.heatStby": "Grzałki + Elektronika",
    "energy.coverage": "Pokrycie",
    "energy.runGaps": "Praca sprężarki / luki",
    "energy.chartTitle": "Struktura zużycia energii (kWh)",
    "energy.chartNote":
      "Całkowanie trapezowe na podstawie aktywnej kalibracji; doby (1d) wyrównane do lokalnej strefy czasowej",
    "energy.bucketLabel": "Agregacja",
    "energy.bucketAria": "Okres agregacji energii",
    "energy.bucketAuto": "Auto",
    "energy.activePowerTitle": "Moc grzania a temp. zewnętrzna",
    "energy.calTitle": "Zużycie energii i temp. zewnętrzna",
    "energy.calNote": "Suma dobowa (miesiąc) lub miesięczna (rok) względem średniej temperatury zewnętrznej",
    "energy.calSummary": "{period} · Razem: {total} · Śr. zewn.: {temp}",
    "energy.calModeAria": "Tryb wykresu kalendarzowego",
    "energy.calModeMonth": "Miesiąc",
    "energy.calModeYear": "Rok",
    "energy.calMonthAria": "Wybierz miesiąc",
    "energy.calYearAria": "Wybierz rok",
    "energy.calEmpty": "Brak danych energii dla wybranego okresu",
    "series.totalEnergy": "Energia całkowita",
    "series.tempSourceOm": "Open-Meteo",
    "series.tempSourceB3": "Czujnik B3",
    "energy.activePowerNote":
      "Aktywne grzanie (okna {bucket}, bez defrostu + 3 min) · Kolor: Powrót (°C)",
    "energy.activePowerBadge": "{bucket} ({count} pkt)",
    "energy.dailySigTitle": "Sygnatura energetyczna (dobowa)",
    "energy.dailySigNote": "Energia dobowa a średnia temperatura zewnętrzna (°C)",
    "energy.dailySigNote30d": "Energia dobowa a średnia temperatura zewnętrzna (°C) · ostatnie 30 dób",
    "energy.metricAria": "Metryka sygnatury dobowej",
    "energy.metricTotal": "Energia całkowita",
    "energy.metricComp": "Sprężarka",
    "energy.fitBadge": "Nachylenie: {slope} kWh/°C · R² {r2}",
    "energy.baselineBadge":
      "Baza: {count} {dayWord} / 5 · rozpiętość {spread}/{req} °C",

    "fouling.title": "Trend ΔT (zapychanie wymiennika)",
    "fouling.note":
      "Ustalone grzanie (bez defrostu i oddawania CWU) dla stałego biegu 3 pompy obiegu",
    "fouling.minSamples": "Min. próbek",

    "diag.fastOk": "Skuteczność (fast)",
    "diag.fastLat": "Opóźnienie p50 / p95 / maks. (fast)",
    "diag.fastErr": "Ponowienia / błędy (fast)",
    "diag.slowOk": "Skuteczność (slow)",
    "diag.slowLat": "Opóźnienie p50 / maks. (slow)",
    "diag.noCycles": "Brak cykli",
    "diag.chartTitle": "Jakość połączenia (EW11 / Poller)",
    "diag.chartNote": "Opóźnienia i ponowienia cykli odczytu (RTT w ms)",
    "diag.relaysTitle": "Wejścia i przekaźniki",
    "diag.relaysNote":
      "Przebiegi schodkowe 0/1 dla 6h/24h; % aktywnych próbek dla 7d+",
    "diag.modeStepped": "schodkowy 0/1",
    "diag.modeDuty": "% aktywnych",
    "diag.hideConstant": "Ukryj stałe bity",
    "diag.errorsTitle": "Ostatnie błędy",
    "diag.errorsNote": "Najnowsze cykle fast/slow z błędami lub udanymi ponowieniami",
    "diag.colTime": "Czas",
    "diag.colTier": "Warstwa",
    "diag.colStatus": "Status",
    "diag.colLatency": "Opóźnienie",
    "diag.colRetries": "Ponowienia",
    "diag.colErrors": "Błędy",
    "diag.statusRetried": "OK (ponowiono)",
    "diag.statusFailed": "BŁĄD",
    "diag.noErrors": "Brak błędów ani ponowień w wybranym oknie czasu",

    "diag.snapshotsTitle": "Zmiany konfiguracji",
    "diag.snapshotsNote": "Zrzuty przy starcie, zmianach parametrów i audytach co 24 h",
    "diag.reasonLabel": "Powód",
    "diag.reasonAria": "Filtruj powód zrzutu",
    "diag.reasonAll": "Wszystkie",
    "diag.reasonChanged": "Zmiana",
    "diag.reasonStartup": "Start",
    "diag.reasonAudit": "Audyt",
    "diag.colReason": "Powód",
    "diag.colChanges": "Zmiany (Stara → Nowa)",
    "diag.noSnapshots": "Brak zrzutów konfiguracji w bazie",
    "diag.baselineCaptured": "Zapisano stan bazowy",
    "diag.noChanges": "Brak zmian",

    "diag.calTitle": "Aktywna kalibracja mocy (tylko do odczytu)",
    "diag.calNote": "Stałe modelu wirtualnej mocy",
    "diag.calMetaFmt": 'Aktywny wiersz „{name}” · aktualizacja {updated}{notes}',
    "diag.calUnavailable": "Kalibracja niedostępna",
    "diag.colParam": "Parametr",
    "diag.colValue": "Wartość",
    "cal.defaultModel": "Domyślny model",
    "cal.invEff": "Sprawność falownika",
    "cal.motorPf": "Współczynnik mocy cos φ",
    "cal.invOverhead": "Straty własne falownika",
    "cal.fanIdleMax": "Wentylator jałowo / maks.",
    "cal.fanRefRpm": "Obroty odniesienia wentylatora",
    "cal.pumpMinVar": "Pompa min. / zmienna",
    "cal.standbyW": "Elektronika (postój)",
    "cal.chassisW": "Grzałka tacy",
    "cal.crankW": "Grzałka karteru",
    "cal.backupW": "Grzałka wspomagająca",
    "cal.profileName": "Nazwa profilu",
    "cal.editorTitle": "Kalibracja mocy i stałych COP (baza danych)",
    "cal.editorNote": "Niezależna od blokady Modbus · zmiany stosują się natychmiast do obliczeń historycznych i bieżących",
    "cal.editorMeta": 'Aktywny profil „{name}” · aktualizacja {updated}',
    "cal.groupInverter": "Falownik i elektryka",
    "cal.groupFans": "Wentylatory",
    "cal.groupPumpHeaters": "Pompa i grzałki",
    "cal.groupCopThermal": "Stałe termiczne COP (glikol)",
    "cal.groupNotes": "Notatki",
    "cal.field.fan_idle_w": "Wentylator (bieg jałowy)",
    "cal.field.fan_max_w": "Wentylator (maks.)",
    "cal.field.pump_min_w": "Pompa CO (moc stała / min.)",
    "cal.field.pump_var_w": "Pompa CO (moc zmienna)",
    "cal.field.estimated_flow_lpm": "Szacowany przepływ",
    "cal.field.glycol_heat_cap_wh_per_l_k": "Pojemność cieplna glikolu",
    "cal.clearNotes": "Wyczyść",
    "cal.emptyNotes": "∅ (brak)",
    "cal.errNotesLen": "Maksymalnie {max} znaków",
    "cal.errGt": "Wartość musi być > {min}",
    "cal.errGe": "Wartość musi być ≥ {min}",
    "cal.errLe": "Wartość musi być ≤ {max}",
    "cal.modalTitle": "Potwierdzenie zmian kalibracji",
    "cal.modalSubtitle": "Zmodyfikowane pola: {count}",
    "cal.modalRetroactiveNote": "Zapis do tabeli power_calibration (nie wymaga restartu kontenerów ani SPRSUN_CONTROL_ENABLED).",
    "cal.colField": "Pole",
    "cal.colCurrent": "Obecna",
    "cal.colProposed": "Nowa",
    "cal.confirmSave": "Zapisz kalibrację",
    "cal.saving": "Zapisywanie…",
    "cal.conflictMsg": "Kalibracja została zmieniona przez inne żądanie (409 Conflict). Przeładuj dane przed zapisem.",
    "cal.reloadBtn": "Przeładuj kalibrację",

    "series.deltaT": "ΔT (Zasilanie − Powrót)",
    "series.b8MinusB2": "CWU − Zasilanie",
    "series.compressor": "Sprężarka ({model})",
    "series.fan": "Wentylator",
    "series.pump": "Pompa",
    "series.heaters": "Grzałki",
    "series.standby": "Elektronika (postój)",
    "series.coverage": "Pokrycie",
    "series.avgOutdoor": "Śr. zewnętrzna",
    "series.total": "Razem",
    "series.gaps": "Luki (gap_capped)",
    "series.avgLatency": "Śr. opóźnienie",
    "series.maxLatency": "Maks. opóźnienie",
    "series.retries": "Ponowienia",
    "series.failedCycles": "Błędne cykle",
    "series.countAxis": "liczba",
    "series.rpsStatusAxis": "rps / status",
    "series.dutyAxis": "% aktywnych",
    "series.covAxis": "Pokrycie %",
    "series.medianDeltaTAxis": "Mediana ΔT (°C)",
    "series.outdoorAxis": "Zewnętrzna (°C)",
    "series.cleanB3Axis": "Temperatura zewnętrzna (°C)",
    "series.cleanDailyB3Axis": "Średnia dobowa temp. zewn. (°C)",
    "series.activePowerAxis": "Moc chwilowa (kW)",
    "series.dailyTotalAxis": "Energia (kWh / dobę)",
    "series.dailyCompAxis": "Sprężarka (kWh / dobę)",
    "series.visualMapWarm": "Powrót ciepły",
    "series.visualMapCold": "chłodny",
    "series.activeHeating": "Aktywne grzanie",
    "series.defrost0": "0 defrostów",
    "series.defrost12": "1–2 defrosty",
    "series.defrost35": "3–5 defrostów",
    "series.defrost6p": "6+ defrostów",
    "series.partialDay": "Niepełna doba (<80%)",
    "series.linearFit": "Regresja liniowa",
    "series.emptyRelaysConst": "Wszystkie przekaźniki były stałe w wybranym oknie",
    "series.emptyRelays": "Brak próbek przekaźników w wybranym oknie",
    "series.emptyEnergy": "Brak danych energii w wybranym oknie czasu",
    "series.emptyActivePower": "Brak stabilnych okresów grzania w wybranym oknie",
    "series.emptyDailySig": "Brak dobowych rekordów energii i temperatury zewnętrznej",
    "series.emptyFouling": "Brak dni stabilnego grzania spełniających filtr w tym oknie",
    "series.emptyDiag": "Brak rekordów diagnostycznych w tym oknie czasu",
    "series.onVal": "WŁ. (1)",
    "series.offVal": "WYŁ. (0)",
    "series.pctValidSamples": "{pct}% aktywnych próbek",
    "series.anyActiveBadge": " · aktywny: TAK",
    "series.maskedMin": "ukryto (< min.)",
    "series.ttTotalPower": "Moc całkowita",
    "series.ttCompressor": "Sprężarka",
    "series.ttCleanB3": "Zewnętrzna",
    "series.ttReturnB1": "Powrót",
    "series.ttCompSpeed": "Obroty sprężarki",
    "series.ttSamples": "Próbki",
    "series.ttRuntime": "Czas pracy sprężarki",
    "series.ttDefrosts": "Defrosty",
    "series.ttCoverage": "Pokrycie",

    "banner.liveFailed": "Błąd odświeżania stanu ({status}): {detail}",
    "banner.resyncFailed": "Błąd synchronizacji telemetrii ({status}): {detail}",
    "banner.tailFailed": "Błąd pobierania nowych próbek ({status}): {detail}",
    "banner.refreshFailed": "Błąd odświeżania telemetrii: {detail}",
    "banner.requestFailed": "Błąd żądania ({status}): {detail}",
    "banner.customStartRequired": "Wybierz datę i godzinę początkową dla własnego zakresu",
    "banner.metaFailed": "Nie udało się pobrać /api/v1/metadata — etykiety mogą być niepełne",
    "banner.calFallback":
      "Kalibracja mocy niedostępna (baza startuje lub jest nieosiągalna); używam modelu VI",
    "banner.network": "sieć",

    "settings.readonlyBadge": "Tylko do odczytu",
    "settings.loading": "Wczytywanie konfiguracji…",
    "settings.noSnapshot": "Brak zrzutu konfiguracji w bazie",
    "settings.snapshotMeta": "Ostatni zrzut: {time}",
    "settings.partialLegacy": "Starszy częściowy zrzut — brak {count} bloków (uzupełni się po kolejnym cyklu slow).",
    "settings.noData": "Brak danych w tym zrzucie",
    "settings.targetShort": "Zadana",
    "settings.enumUnknown": "Kod {code} [?]",
    "settings.colParam": "Parametr",
    "settings.colValue": "Wartość",
    "settings.colAddr": "Rejestr",
    "settings.colStatus": "Status",
    "settings.colNotes": "Uwagi",
    "settings.colCurve": "Krzywa",
    "settings.colDay": "Dzień",
    "settings.colTimezone": "Strefa",
    "settings.colCool": "Chłodzenie",
    "settings.colHeat": "Grzanie",
    "settings.colTank": "CWU",
    "settings.tzLabel": "Strefa {n}",
    "settings.rtcLabel": "RTC (C101)",
    "settings.groupPower": "Zasilanie i tryb pracy",
    "settings.groupPowerNote": "U00, U09, U10 i włącznik główny",
    "settings.groupPid": "Histereza i regulator PID",
    "settings.groupPidNote": "U02, U03 i U04",
    "settings.groupCurves": "Krzywa grzewcza Eco i nastawy bazowe",
    "settings.groupCurvesNote": "U01 oraz U11–U13 · punkt bieżący wg czujnika pompy B3",
    "settings.groupPump": "Pompa i hydraulika",
    "settings.groupPumpNote": "U05, U06 i U08",
    "settings.groupDefrost": "Defrost, grzałki i AntiLegionella",
    "settings.groupDefrostNote": "U06, U07 i U14",
    "settings.groupSchedule": "Zegar i harmonogramy tygodniowe",
    "settings.groupScheduleNote": "C101 (bufor RTC), C102, TIMER1 (C103), TIMER2 (C104) i strefy C105–C108",
    "settings.groupManual": "Ustawienia ręczne w kotłowni",
    "settings.groupManualNote": "Parametry fizyczne i hydrauliczne poza magistralą Modbus Carel",
    "settings.curveAria": "Wykres krzywej grzewczej Eco U12",
    "settings.curveEmpty": "Brak punktów krzywej Eco w tym zrzucie",
    "settings.curveHeat": "Grzanie (U12)",
    "settings.curveCool": "Chłodzenie (U11)",
    "settings.curveDhw": "CWU (U13)",
    "settings.curveLivePoint": "Punkt bieżący",
    "settings.curveB3Source": "Czujnik pompy B3",
    "settings.curveXAxis": "Temp. zewn. — Czujnik pompy B3 (°C)",
    "settings.curveYAxis": "Zadana (°C)",
    "settings.curveModeAria": "Tryb krzywej Eco",
    "settings.curvePointsTitle": "Punkty krzywej (P1–P4)",
    "settings.curveOutdoorShort": "Zewn. (B3)",
    "settings.curveTargetShort": "Zadana",
    "settings.curveDragHint": "Przeciągnij punkty na wykresie lub wpisz wartości",
    "settings.curvePartialHint": "Częściowa edycja · przeciągnij odblokowane punkty",
    "settings.curveReadOnlyMode": "Tylko do odczytu",
    "settings.curvePointReadOnly": "Rejestr tylko do odczytu",
    "settings.curvePointVerticalOnly": "Edycja tylko osi Y (zadana)",
    "settings.curvePointLabel": "Punkt {n}",
    "settings.badge.ab_verified": "Zweryfikowany A/B",
    "settings.badge.panel_matched": "Z panelu",
    "settings.badge.stride_inferred": "Wywnioskowany",
    "settings.badge.telemetry_correlated": "Korelacja",
    "settings.badge.manual_hardware": "Kotłownia",
    "settings.day.mon": "Pn",
    "settings.day.tue": "Wt",
    "settings.day.wed": "Śr",
    "settings.day.thu": "Cz",
    "settings.day.fri": "Pt",
    "settings.day.sat": "So",
    "settings.day.sun": "Nd",

    "ctrl.editMode": "Tryb edycji",
    "ctrl.editModeBadge": "Tryb edycji",
    "ctrl.cancel": "Anuluj",
    "ctrl.saveChanges": "Zapisz zmiany ({count})",
    "ctrl.enabled": "Sterowanie aktywne",
    "ctrl.disabled": "Zapisy wyłączone (tylko Dry Run)",
    "ctrl.statusUnavailable": "Status sterowania niedostępny",
    "ctrl.pollerOk": "Poller OK",
    "ctrl.pollerOffline": "Poller offline",
    "ctrl.pollerAgeTitle": "Wiek ostatniej próbki fast: {age}",
    "ctrl.pending": "W kolejce: {count}",
    "ctrl.liveBudget": "Zapisy: {used}/{max}/h",
    "ctrl.dryBudget": "Dry Run: {used}/{max}/h",
    "ctrl.boundsHint": "Zakres: {min}–{max} (krok {step})",
    "ctrl.errInvalidNum": "Podaj prawidłową liczbę",
    "ctrl.errRange": "Zakres: {min}–{max}",
    "ctrl.errStep": "Krok musi wynosić {step}",
    "ctrl.errInt": "Wymagana liczba całkowita",
    "ctrl.modalTitle": "Podgląd i potwierdzenie zmian Modbus",
    "ctrl.modalSubtitlePreview": "Sprawdzanie aktualnych wartości i polityki bezpieczeństwa (tylko odczyt)…",
    "ctrl.modalSubtitleReady": "Zmodyfikowane parametry: {count}",
    "ctrl.modalSubtitleExec": "Wykonywanie sekwencyjne: {current}/{total}",
    "ctrl.modalSubtitleDone": "Wykonano: {ok}/{total}",
    "ctrl.close": "Zamknij",
    "ctrl.colParam": "Parametr",
    "ctrl.colReg": "Polecenie",
    "ctrl.colDiff": "Obecna → Nowa",
    "ctrl.colStatus": "Status",
    "ctrl.previewing": "Pobieranie podglądu…",
    "ctrl.previewError": "Błąd podglądu",
    "ctrl.noopBadge": "Bez zmian (no-op)",
    "ctrl.readyBadge": "Gotowe",
    "ctrl.blockedBadge": "Zablokowane",
    "ctrl.haltedBadge": "Wstrzymane",
    "ctrl.enqueuingBadge": "Kolejkowanie…",
    "ctrl.errorBadge": "Błąd",
    "ctrl.dryRunLabel": "Tryb testowy (Dry Run — bez zapisu EEPROM)",
    "ctrl.dryRunLockedNote": "SPRSUN_CONTROL_ENABLED=false — dozwolony wyłącznie tryb Dry Run.",
    "ctrl.reasonLabel": "Powód zmiany (opcjonalnie, zapisywany w audycie)",
    "ctrl.reasonPlaceholder": "np. Korekta krzywej po ochłodzeniu",
    "ctrl.execute": "Wykonaj ({count})",
    "ctrl.executeDryRun": "Wykonaj Dry Run ({count})",
    "ctrl.refreshAndRepreview": "Odśwież i ponów podgląd",
    "ctrl.budgetExceededLive": "Liczba zapisów ({need}) przekracza pozostały limit godzinowy ({rem}).",
    "ctrl.budgetExceededDry": "Liczba poleceń Dry Run ({need}) przekracza pozostały limit godzinowy ({rem}).",
    "ctrl.execAllDone": "Wszystkie polecenia zakończyły się pomyślnie. Konfiguracja została odświeżona.",
    "ctrl.execPartialFail": "Przerwano sekwencję po błędzie lub anulowaniu. Niewykonane zmiany pozostały jako szkice.",
    "ctrl.execConflictHint": "Wykryto zmianę wartości (409 / stale state). Kliknij „Odśwież i ponów podgląd”, aby zaktualizować bazę.",
    "ctrl.status.queued": "W kolejce",
    "ctrl.status.executing": "Wykonywanie",
    "ctrl.status.succeeded": "Zapisano",
    "ctrl.status.dry_run_ok": "Dry Run OK",
    "ctrl.status.skipped_noop": "Pominięto (no-op)",
    "ctrl.status.cancelled": "Anulowano",
    "ctrl.status.expired": "Wygasło",
    "ctrl.status.rejected_disabled": "Zablokowane (kill-switch)",
    "ctrl.status.rejected_rate_limit": "Limit godzinowy",
    "ctrl.status.failed_stale_state": "Zmiana w tle (stale)",
    "ctrl.status.failed_validation": "Błąd walidacji",
    "ctrl.status.failed_modbus": "Błąd Modbus",
    "ctrl.status.failed_verify_mismatch": "Niezgodność odczytu",
    "ctrl.status.failed_ambiguous": "Niepewny wynik (timeout)",
    "ctrl.status.failed_interrupted": "Przerwano (restart)",
    "ctrl.status.enqueued": "Dodano do kolejki",
    "ctrl.status.claimed": "Podjęto",

    "audit.title": "Kolejka poleceń i rejestr audytu",
    "audit.tabsAria": "Widok kolejki i audytu",
    "audit.tabCommands": "Polecenia",
    "audit.tabAudit": "Audyt",
    "audit.colTime": "Czas",
    "audit.colParam": "Parametr",
    "audit.colChange": "Zmiana",
    "audit.colMode": "Tryb",
    "audit.colStatus": "Status",
    "audit.colActions": "Akcje",
    "audit.colEvent": "Zdarzenie",
    "audit.colRawTriple": "Surowe (przed → cel → po)",
    "audit.colDetails": "Źródło / Szczegóły",
    "audit.modeLive": "Na żywo",
    "audit.modeDry": "Dry Run",
    "audit.timeline": "Oś czasu",
    "audit.hideTimeline": "Ukryj",
    "audit.cancel": "Anuluj",
    "audit.emptyCommands": "Brak poleceń sterujących",
    "audit.emptyAudit": "Brak wpisów w rejestrze audytu",
    "audit.loadingTimeline": "Wczytywanie zdarzeń…",
    "audit.timelineError": "Nie udało się pobrać zdarzeń",

    "aux.sectionAria": "Pomocnicze urządzenia LAN",
    "aux.indoorLabel": "Temp. wewnętrzna (T_wewn)",
    "aux.setpoint": "Nastawa: {value}",
    "aux.dhwHeaterLabel": "Grzałka CWU",
    "aux.heating": "Grzeje",
    "aux.idle": "Czuwanie",
    "aux.noData": "Brak danych",
    "aux.live": "OK · {age}",
    "aux.stale": "Nieaktualne · {age}",
    "aux.plugMeta": "Napięcie: {voltage} · Prąd: {current}",
    "overview.indoorToggle": "Temp. wewn. (T_wewn)",
    "overview.indoorToggleTitle": "Pokaż lub ukryj serię temperatury wewnętrznej z termostatu",
    "series.indoorTemp": "T_wewn (termostat)",
    "energy.dhwHeater": "Grzałka CWU",
    "energy.dhwHeaterSub": "{hours} · {cycles} {cycleWord} · szczyt {peak}",
    "energy.dhwHeaterNoData": "Brak danych z gniazdka grzałki",
    "energy.totalWithHeater": "Pompa + Grzałka CWU",
    "energy.totalWithHeaterSub": "Pompa ({hp}) + grzałka CWU ({heater}) · COP pompy bez zmian",
  },
  en: {
    "doc.title": "Sprsun Heat Pump Monitor",
    "controls.lightTheme": "Light theme",
    "controls.darkTheme": "Dark theme",
    "controls.themeLabel": "Theme",
    "controls.themeDark": "Dark",
    "controls.themeLight": "Light",
    "controls.resumeTitle": "Resume 25s auto-refresh",
    "controls.customShort": "Custom",
    "controls.rangeMenuAria": "Select time range",
    "controls.sidebarExpand": "Expand sidebar",
    "controls.sidebarCollapse": "Collapse sidebar",
    "controls.sidebarAria": "Primary navigation",
    "status.ageTitleWithTz": "Latest telemetry sample age · Timezone: {tz}",
    "settings.groupInterface": "Appearance & Interface",
    "settings.groupInterfaceNote": "Language, theme, active session power model, and display timezone",
    "settings.tzDisplayLabel": "Timezone",
    "cop.title": "Efficiency",
    "cop.estimate": "est.",
    "cop.system": "System COP",
    "cop.thermal": "Heat output",
    "cop.today": "SCOP today",
    "cop.more": "Carnot and assumptions",
    "cop.compressor": "Compressor COP",
    "cop.carnot": "Carnot COP",
    "cop.limit": "Theoretical COP limit independent of assumed flow. The COP / Carnot ratio uses the estimated system COP.",
    "cop.ratio": "COP / Carnot",
    "cop.assumptions": "Assumptions: {flow} · glycol {capacity}",
    "charts.tempsAria": "Chart of temperatures over time",
    "charts.deltaTAria": "Chart of hydraulic ΔT over time",
    "charts.powerAria": "Chart of power and compressor speed",
    "charts.energyAria": "Chart of energy use per period",
    "charts.energyCalendarAria": "Chart of energy consumption and average outdoor temperature",
    "charts.activePowerAria": "Chart of power against outdoor temperature",
    "charts.dailySigAria": "Chart of daily energy against outdoor temperature",
    "charts.foulingAria": "Chart of the heat exchanger ΔT trend",
    "charts.diagnosticsAria": "Chart of connection quality",
    "charts.relaysAria": "Chart of input and relay states",
    "wx.title": "Weather",
    "wx.probe": "Unit sensor",
    "wx.frost": "Frost risk",
    "wx.more": "Conditions and forecast",
    "wx.humidity": "Humidity",
    "wx.dew": "Dew point",
    "wx.wind": "Wind",
    "wx.solar": "Irradiance",
    "wx.none": "None",
    "wx.low": "Low",
    "wx.moderate": "Moderate",
    "wx.high": "High",
    "wx.stale": "Weather data is out of date",
    "wx.missing": "Weather data unavailable",
    "wx.forecast": "48 h forecast",
    "wx.forecastAria": "Chart of outdoor temperature and frost risk over the coming hours",
    "wx.outlook": "Next {hours} h: {min} to {max}",
    "wx.frostPeak": "Frost risk: {level}, from {time}",
    "wx.frostNone": "No frost risk",
    "wx.forecastLoading": "Loading forecast…",
    "wx.forecastEmpty": "No forecast data",
    "wx.forecastFailed": "Could not load the forecast",
    "wx.forecastKept": "Refresh failed. Forecast from {time}",
    "wx.forecastOld": "Forecast is out of date, from {time}",
    "wx.forecastPartial": "Partial forecast: {hours} h",
    "wx.unconfigured": "Location is not configured",
    "loop.title": "Heating circuit",
    "loop.description": "Glycol circuit: supply, 93 W pump, upper DHW coil, house heating, return. Arrows and pulses reverse during defrost. The lower solar coil and immersion heater are independent.",
    "loop.unitAir": "Out {outdoor} · Coil {coil}",
    "loop.supply": "Supply {value}",
    "loop.inlet": "Return {value}",
    "loop.fan": "Fan · {value}",
    "loop.defrostIcon": "Defrost",
    "loop.crankIcon": "Crankcase heater",
    "loop.pump": "Pump · III",
    "loop.tank": "DHW · 300 L",
    "loop.solar": "Irradiance",
    "loop.heater": "Heater · 2 kW",
    "loop.house": "House",
    "loop.compressor": "Compressor",
    "loop.electrical": "Power input",
    "loop.thermal": "Est. heat output",
    "loop.cop": "Est. COP",
    "loop.heating": "Heat: monoblock → DHW → house",
    "loop.defrost": "Defrost · heat: house → monoblock",
    "loop.bleed": "Heat: DHW → house",
    "loop.standby": "Circulating · compressor off",
    "loop.stopped": "No circulation",
    "loop.frozen": "Preview paused",
    "loop.loading": "Waiting for data…",
    "loop.noData": "No telemetry",
    "loop.stale": "Data is out of date",
    "brand.subtitleLoading": "Loading metadata…",
    "brand.subtitleFmt": "{controller} · FW {fw}",
    "status.stateTitle": "Current heat pump operating state",
    "status.ageTitle": "Latest telemetry sample age",
    "status.tzTitle": "Display timezone",
    "status.connecting": "Connecting…",
    "status.noTelemetry": "No telemetry yet",
    "status.live": "Live · {age}",
    "status.stale": "Stale · {age}",

    "controls.toolbarAria": "Dashboard controls",
    "controls.presetsAria": "Time window presets",
    "controls.season": "Season",
    "controls.customRangeAria": "Custom time range",
    "controls.startLabel": "Start time",
    "controls.endLabel": "End time",
    "controls.startTitle": "Custom start (local display TZ)",
    "controls.endTitle": "Custom end (local display TZ)",
    "controls.apply": "Apply",
    "controls.modelAria": "Compressor power model",
    "controls.viTitle": "3-phase VI (V×I×PF) model",
    "controls.directTitle": "Direct inverter model (0.1 kW step)",
    "controls.pause": "Pause",
    "controls.resume": "Resume",
    "controls.pauseTitle": "Pause 25s auto-refresh",
    "controls.refresh": "Refresh",
    "controls.refreshTitle": "Refresh active view",
    "controls.langGroup": "Interface language",
    "controls.dismissAria": "Dismiss message",

    "kpi.sectionAria": "Live heat pump snapshot",
    "kpi.hydraulicsLabel": "Supply / Return & ΔT",
    "kpi.setpointLabel": "Setpoint",
    "kpi.setpointTitle": "Current active setpoint calculated by the controller (read-only)",
    "kpi.dhwLabel": "DHW Tank",
    "kpi.dhwDiff": "DHW − Supply: {value}",
    "kpi.outdoorLabel": "Outdoor temp",
    "kpi.powerTitle": "Power & Today",
    "kpi.today": "Today: {value}",
    "kpi.coilSub": "Outdoor coil: {value}",
    "kpi.defrostSoak": "Defrost · sensor soak",
    "kpi.bleedNote": " · Tank bleed to house",
    "kpi.pumpOffNote": " · Pump OFF",

    "tabs.aria": "Dashboard sections",
    "tabs.overview": "Overview",
    "tabs.energy": "Energy",
    "tabs.fouling": "Fouling ΔT",
    "tabs.diagnostics": "Diagnostics",
    "tabs.settings": "Settings",

    "actuators.aria": "Live actuator and heater states",
    "actuators.off": "OFF",
    "actuators.on": "ON",
    "actuators.onDefrost": "ON (Defrost)",
    "actuators.comp": "Compressor: {value}",
    "actuators.pump": "Pump: {value}",
    "actuators.pumpOn": "Pump ({value})",
    "actuators.fan": "Outdoor Fan: {value}",
    "actuators.d03": "4-Way / Defrost: {value}",
    "actuators.d06": "Crankcase: {value}",
    "actuators.d05": "Chassis: {value}",

    "drawer.summary": "Technical readouts — refrigerant, superheat, EEV & power breakdown",
    "drawer.b4": "Discharge Gas",
    "drawer.b5": "Suction Gas",
    "drawer.b6": "Discharge Pressure",
    "drawer.b7": "Suction Pressure",
    "drawer.b9": "Outdoor Coil",
    "drawer.evap": "Evaporation Temp",
    "drawer.shSuction": "Suction Superheat",
    "drawer.shDischarge": "Discharge Superheat",
    "drawer.eevMain": "Main EEV",
    "drawer.eevEvi": "Secondary EEV",
    "drawer.unitStatus": "Unit Status",
    "drawer.targetTemp": "Active target",
    "drawer.powerBreakdown": "Power Breakdown",
    "drawer.powerBreakdownFmt":
      "Comp {comp} · Fan {fan} · Pump {pump} · Heaters {heaters} · Standby {standby}",

    "overview.tempsTitle": "Temperatures (°C)",
    "overview.tempsNote":
      "Supply, return, DHW and outdoor · Bands: Heating, Defrost, Shutdown",
    "overview.resLabel": "Res",
    "overview.resAria": "Telemetry resolution",
    "overview.resAuto": "Auto",
    "overview.resRaw": "Raw",
    "overview.stateBands": "Heating / Defrost bands",
    "overview.stateBandsTitle":
      "Shade Heating (orange) and Defrost (blue); Standby stays unshaded",
    "overview.refrigToggle": "Coil & Refrigerant",
    "overview.deltaTTitle": "Hydraulic ΔT (K)",
    "overview.deltaTNote":
      "Supply minus return with 0 K baseline and state bands · DHW diff in legend",
    "overview.powerTitle": "Power & Modulation",
    "overview.powerNote":
      "Stacked virtual component power (W) with compressor speed (rps)",
    "overview.candidateBadge": "Unit status [?]",
    "overview.resPts": "{res} ({count} pts)",

    "energy.total": "Total Energy",
    "energy.comp": "Compressor",
    "energy.aux": "Fan + Pump",
    "energy.heatStby": "Heaters + Standby",
    "energy.coverage": "Coverage",
    "energy.runGaps": "Comp Run / Gaps",
    "energy.chartTitle": "Electrical Energy Breakdown (kWh)",
    "energy.chartNote":
      "Pre-integrated trapezoidal basis columns evaluated against active calibration; 1d buckets aligned to local display timezone",
    "energy.bucketLabel": "Bucket",
    "energy.bucketAria": "Energy aggregation bucket",
    "energy.bucketAuto": "Auto",
    "energy.activePowerTitle": "Active Heating Power vs. Outdoor Temp",
    "energy.calTitle": "Energy Consumption & Outdoor Temp",
    "energy.calNote": "Daily (month) or monthly (year) total energy against average outdoor temperature",
    "energy.calSummary": "{period} · Total: {total} · Avg outdoor: {temp}",
    "energy.calModeAria": "Calendar chart mode",
    "energy.calModeMonth": "Month",
    "energy.calModeYear": "Year",
    "energy.calMonthAria": "Select month",
    "energy.calYearAria": "Select year",
    "energy.calEmpty": "No energy data for the selected period",
    "series.totalEnergy": "Total Energy",
    "series.tempSourceOm": "Open-Meteo",
    "series.tempSourceB3": "Unit sensor B3",
    "energy.activePowerNote":
      "Active heating buckets ({bucket}, defrost + 3 min soak excluded) · Color: Return (°C)",
    "energy.activePowerBadge": "{bucket} ({count} pts)",
    "energy.dailySigTitle": "Daily Energy Signature (1d)",
    "energy.dailySigNote": "Local-day kWh vs. average outdoor temp (°C)",
    "energy.dailySigNote30d": "Local-day kWh vs. average outdoor temp (°C) · last 30d window",
    "energy.metricAria": "Daily signature metric",
    "energy.metricTotal": "Total kWh",
    "energy.metricComp": "Compressor kWh",
    "energy.fitBadge": "Slope: {slope} kWh/°C · R² {r2}",
    "energy.baselineBadge":
      "Baseline: {count} {dayWord} / 5 · {spread}/{req} °C spread",

    "fouling.title": "Seasonal Plate Heat Exchanger Fouling Watchpoint (Daily Median ΔT)",
    "fouling.note":
      "Steady-state heating (excluding defrost and DHW bleed) at constant Speed 3 flow, segmented by calibrated AC kW bands",
    "fouling.minSamples": "Min samples",

    "diag.fastOk": "Fast OK Rate",
    "diag.fastLat": "Fast p50 / p95 / Max",
    "diag.fastErr": "Fast Retries / Errors",
    "diag.slowOk": "Slow OK Rate",
    "diag.slowLat": "Slow p50 / Max",
    "diag.noCycles": "No cycles",
    "diag.chartTitle": "Elfin-EW11 Poll Latency & Retries (Fast Tier)",
    "diag.chartNote": "Average and max cycle RTT (ms) with recovered retries and failed cycles",
    "diag.relaysTitle": "Discrete Inputs & Relays",
    "diag.relaysNote":
      "Stepped 0/1 timelines on 6h/24h; per-bucket duty cycle (%) with any-active indicators on 7d+",
    "diag.modeStepped": "stepped 0/1",
    "diag.modeDuty": "duty cycle %",
    "diag.hideConstant": "Hide constant bits",
    "diag.errorsTitle": "Recent Poll Errors & Retries",
    "diag.errorsNote":
      "Latest fast/slow cycles with failures, errors, or recovered retries in the selected window",
    "diag.colTime": "Time",
    "diag.colTier": "Tier",
    "diag.colStatus": "Status",
    "diag.colLatency": "Latency",
    "diag.colRetries": "Retries",
    "diag.colErrors": "Errors",
    "diag.statusRetried": "OK (retried)",
    "diag.statusFailed": "FAILED",
    "diag.noErrors": "No poll errors or retries recorded in this window",

    "diag.snapshotsTitle": "Configuration Snapshots",
    "diag.snapshotsNote":
      "Startup, diff-triggered change, and 24 h audit snapshots enriched from config/registers.yaml",
    "diag.reasonLabel": "Reason",
    "diag.reasonAria": "Filter snapshot reason",
    "diag.reasonAll": "All",
    "diag.reasonChanged": "Changed",
    "diag.reasonStartup": "Startup",
    "diag.reasonAudit": "Audit",
    "diag.colReason": "Reason",
    "diag.colChanges": "Changes (Old → New)",
    "diag.noSnapshots": "No slow-tier config snapshots recorded yet",
    "diag.baselineCaptured": "Baseline captured",
    "diag.noChanges": "No changes",

    "diag.calTitle": "Active Power Calibration (Read-Only)",
    "diag.calNote": "Retroactive virtual power constants",
    "diag.calMetaFmt": 'Active row "{name}" · updated {updated}{notes}',
    "diag.calUnavailable": "Calibration unavailable",
    "diag.colParam": "Parameter",
    "diag.colValue": "Value",
    "cal.defaultModel": "Default Model",
    "cal.invEff": "Inverter Efficiency",
    "cal.motorPf": "Motor Power Factor",
    "cal.invOverhead": "Inverter Overhead",
    "cal.fanIdleMax": "Fan Idle / Max",
    "cal.fanRefRpm": "Fan Reference RPM",
    "cal.pumpMinVar": "Pump Min / Var",
    "cal.standbyW": "Standby Electronics",
    "cal.chassisW": "Chassis Heater",
    "cal.crankW": "Crankcase Heater",
    "cal.backupW": "Backup Heater",
    "cal.profileName": "Profile Name",
    "cal.editorTitle": "Power & COP Calibration (Database)",
    "cal.editorNote": "Independent of Modbus lock · changes apply retroactively to live and historical metrics",
    "cal.editorMeta": 'Active profile "{name}" · updated {updated}',
    "cal.groupInverter": "Inverter & Electrical",
    "cal.groupFans": "Fans",
    "cal.groupPumpHeaters": "Pump & Heaters",
    "cal.groupCopThermal": "COP Thermal Constants (Glycol)",
    "cal.groupNotes": "Notes",
    "cal.field.fan_idle_w": "Fan Idle Power",
    "cal.field.fan_max_w": "Fan Max Power",
    "cal.field.pump_min_w": "Pump Min / Fixed Power",
    "cal.field.pump_var_w": "Pump Variable Power",
    "cal.field.estimated_flow_lpm": "Estimated Flow",
    "cal.field.glycol_heat_cap_wh_per_l_k": "Glycol Heat Capacity",
    "cal.clearNotes": "Clear",
    "cal.emptyNotes": "∅ (empty)",
    "cal.errNotesLen": "Maximum {max} characters",
    "cal.errGt": "Value must be > {min}",
    "cal.errGe": "Value must be ≥ {min}",
    "cal.errLe": "Value must be ≤ {max}",
    "cal.modalTitle": "Confirm Calibration Changes",
    "cal.modalSubtitle": "Modified fields: {count}",
    "cal.modalRetroactiveNote": "Writes to PostgreSQL power_calibration (no container restart or SPRSUN_CONTROL_ENABLED required).",
    "cal.colField": "Field",
    "cal.colCurrent": "Current",
    "cal.colProposed": "Proposed",
    "cal.confirmSave": "Save Calibration",
    "cal.saving": "Saving…",
    "cal.conflictMsg": "Calibration was modified by another request (409 Conflict). Reload before saving.",
    "cal.reloadBtn": "Reload calibration",

    "series.deltaT": "ΔT (Supply − Return)",
    "series.b8MinusB2": "DHW − Supply",
    "series.compressor": "Compressor ({model})",
    "series.fan": "Fan",
    "series.pump": "Pump",
    "series.heaters": "Heaters",
    "series.standby": "Standby",
    "series.coverage": "Coverage",
    "series.avgOutdoor": "Avg Outdoor",
    "series.total": "Total",
    "series.gaps": "Gaps (gap_capped)",
    "series.avgLatency": "Avg Latency",
    "series.maxLatency": "Max Latency",
    "series.retries": "Retries",
    "series.failedCycles": "Failed Cycles",
    "series.countAxis": "count",
    "series.rpsStatusAxis": "rps / status",
    "series.dutyAxis": "% valid",
    "series.covAxis": "Cov %",
    "series.medianDeltaTAxis": "Median ΔT (°C)",
    "series.outdoorAxis": "Outdoor (°C)",
    "series.cleanB3Axis": "Outdoor Temp (°C)",
    "series.cleanDailyB3Axis": "Daily Avg Outdoor Temp (°C)",
    "series.activePowerAxis": "Active Power (kW)",
    "series.dailyTotalAxis": "Total kWh / 1d",
    "series.dailyCompAxis": "Comp kWh / 1d",
    "series.visualMapWarm": "Warm return",
    "series.visualMapCold": "cool",
    "series.activeHeating": "Active Heating",
    "series.defrost0": "0 defrosts",
    "series.defrost12": "1–2 defrosts",
    "series.defrost35": "3–5 defrosts",
    "series.defrost6p": "6+ defrosts",
    "series.partialDay": "Partial (<80% cov)",
    "series.linearFit": "Linear fit",
    "series.emptyRelaysConst": "All relay bits were constant across this window",
    "series.emptyRelays": "No relay samples available in this window",
    "series.emptyEnergy": "No energy buckets available for this time window",
    "series.emptyActivePower": "No steady active-heating buckets in this time window",
    "series.emptyDailySig": "No daily energy & outdoor temp records available yet",
    "series.emptyFouling": "No steady-state heating days matched the fouling filter in this window",
    "series.emptyDiag": "No poller diagnostic records in this window",
    "series.onVal": "ON (1)",
    "series.offVal": "OFF (0)",
    "series.pctValidSamples": "{pct}% of valid samples",
    "series.anyActiveBadge": " · any_active: YES",
    "series.maskedMin": "masked (< min)",
    "series.ttTotalPower": "Total Power",
    "series.ttCompressor": "Compressor",
    "series.ttCleanB3": "Outdoor",
    "series.ttReturnB1": "Return",
    "series.ttCompSpeed": "Comp Speed",
    "series.ttSamples": "Samples",
    "series.ttRuntime": "Comp Runtime",
    "series.ttDefrosts": "Defrosts",
    "series.ttCoverage": "Coverage",

    "banner.liveFailed": "Live update failed ({status}): {detail}",
    "banner.resyncFailed": "Telemetry resync failed ({status}): {detail}",
    "banner.tailFailed": "Tail poll failed ({status}): {detail}",
    "banner.refreshFailed": "Telemetry refresh failed: {detail}",
    "banner.requestFailed": "Request failed ({status}): {detail}",
    "banner.customStartRequired": "Select a start date/time for a custom range",
    "banner.metaFailed": "Failed to load /api/v1/metadata — dashboard labels may be incomplete",
    "banner.calFallback":
      "Active power calibration unavailable (DB starting or unreachable); defaulting to VI model",
    "banner.network": "network",

    "settings.readonlyBadge": "Read-only",
    "settings.loading": "Loading configuration…",
    "settings.noSnapshot": "No configuration snapshot recorded yet",
    "settings.snapshotMeta": "Latest snapshot: {time}",
    "settings.partialLegacy": "Legacy partial snapshot — missing {count} block(s); will populate after the next slow poll.",
    "settings.noData": "No data in this snapshot",
    "settings.targetShort": "Target",
    "settings.enumUnknown": "Code {code} [?]",
    "settings.colParam": "Parameter",
    "settings.colValue": "Value",
    "settings.colAddr": "Register",
    "settings.colStatus": "Status",
    "settings.colNotes": "Notes",
    "settings.colCurve": "Curve",
    "settings.colDay": "Day",
    "settings.colTimezone": "Zone",
    "settings.colCool": "Cooling",
    "settings.colHeat": "Heating",
    "settings.colTank": "DHW",
    "settings.tzLabel": "Zone {n}",
    "settings.rtcLabel": "RTC (C101)",
    "settings.groupPower": "Power & Mode",
    "settings.groupPowerNote": "U00, U09, U10 and main switch",
    "settings.groupPid": "Hysteresis & PID",
    "settings.groupPidNote": "U02, U03 and U04",
    "settings.groupCurves": "Eco Heating Curve & Base Setpoints",
    "settings.groupCurvesNote": "U01 and U11–U13 · live point uses controller sensor B3",
    "settings.groupPump": "Pump & Hydraulics",
    "settings.groupPumpNote": "U05, U06 and U08",
    "settings.groupDefrost": "Defrost, Heaters & AntiLegionella",
    "settings.groupDefrostNote": "U06, U07 and U14",
    "settings.groupSchedule": "Clock & Weekly Schedules",
    "settings.groupScheduleNote": "C101 (RTC buffer), C102, TIMER1 (C103), TIMER2 (C104) and Timezones C105–C108",
    "settings.groupManual": "Manual Boiler-Room Settings",
    "settings.groupManualNote": "Physical and hydraulic settings outside Carel Modbus",
    "settings.curveAria": "Eco U12 heating curve chart",
    "settings.curveEmpty": "No Eco curve points in this snapshot",
    "settings.curveHeat": "Heating (U12)",
    "settings.curveCool": "Cooling (U11)",
    "settings.curveDhw": "DHW (U13)",
    "settings.curveLivePoint": "Live operating point",
    "settings.curveB3Source": "Controller sensor B3",
    "settings.curveXAxis": "Outdoor — Controller sensor B3 (°C)",
    "settings.curveYAxis": "Target (°C)",
    "settings.curveModeAria": "Eco curve mode",
    "settings.curvePointsTitle": "Curve points (P1–P4)",
    "settings.curveOutdoorShort": "Outdoor (B3)",
    "settings.curveTargetShort": "Target",
    "settings.curveDragHint": "Drag points on the chart or edit values",
    "settings.curvePartialHint": "Partial edit · drag unlocked points",
    "settings.curveReadOnlyMode": "Read-only",
    "settings.curvePointReadOnly": "Read-only register",
    "settings.curvePointVerticalOnly": "Y-axis (target) editable only",
    "settings.curvePointLabel": "Point {n}",
    "settings.badge.ab_verified": "A/B Verified",
    "settings.badge.panel_matched": "Panel-matched",
    "settings.badge.stride_inferred": "Inferred",
    "settings.badge.telemetry_correlated": "Correlated",
    "settings.badge.manual_hardware": "Boiler room",
    "settings.day.mon": "Mon",
    "settings.day.tue": "Tue",
    "settings.day.wed": "Wed",
    "settings.day.thu": "Thu",
    "settings.day.fri": "Fri",
    "settings.day.sat": "Sat",
    "settings.day.sun": "Sun",

    "ctrl.editMode": "Edit Mode",
    "ctrl.editModeBadge": "Edit Mode",
    "ctrl.cancel": "Cancel",
    "ctrl.saveChanges": "Save Changes ({count})",
    "ctrl.enabled": "Control enabled",
    "ctrl.disabled": "Writes locked (Dry Run only)",
    "ctrl.statusUnavailable": "Control status unavailable",
    "ctrl.pollerOk": "Poller OK",
    "ctrl.pollerOffline": "Poller offline",
    "ctrl.pollerAgeTitle": "Latest fast sample age: {age}",
    "ctrl.pending": "Pending: {count}",
    "ctrl.liveBudget": "Writes: {used}/{max}/h",
    "ctrl.dryBudget": "Dry runs: {used}/{max}/h",
    "ctrl.boundsHint": "Range: {min}–{max} (step {step})",
    "ctrl.errInvalidNum": "Enter a valid number",
    "ctrl.errRange": "Range: {min}–{max}",
    "ctrl.errStep": "Step must be {step}",
    "ctrl.errInt": "Integer required",
    "ctrl.modalTitle": "Modbus Preview & Confirm",
    "ctrl.modalSubtitlePreview": "Checking current snapshot values and safety policy (read-only)…",
    "ctrl.modalSubtitleReady": "Modified parameters: {count}",
    "ctrl.modalSubtitleExec": "Executing sequentially: {current}/{total}",
    "ctrl.modalSubtitleDone": "Completed: {ok}/{total}",
    "ctrl.close": "Close",
    "ctrl.colParam": "Parameter",
    "ctrl.colReg": "Command",
    "ctrl.colDiff": "Current → Target",
    "ctrl.colStatus": "Status",
    "ctrl.previewing": "Loading preview…",
    "ctrl.previewError": "Preview error",
    "ctrl.noopBadge": "No-op",
    "ctrl.readyBadge": "Ready",
    "ctrl.blockedBadge": "Blocked",
    "ctrl.haltedBadge": "Halted",
    "ctrl.enqueuingBadge": "Enqueuing…",
    "ctrl.errorBadge": "Error",
    "ctrl.dryRunLabel": "Dry run (no EEPROM write)",
    "ctrl.dryRunLockedNote": "SPRSUN_CONTROL_ENABLED=false — only Dry Run is permitted.",
    "ctrl.reasonLabel": "Reason (optional, recorded in audit log)",
    "ctrl.reasonPlaceholder": "e.g. Adjust curve after cold snap",
    "ctrl.execute": "Execute ({count})",
    "ctrl.executeDryRun": "Execute Dry Run ({count})",
    "ctrl.refreshAndRepreview": "Refresh & Re-preview",
    "ctrl.budgetExceededLive": "Batch writes ({need}) exceed remaining hourly budget ({rem}).",
    "ctrl.budgetExceededDry": "Batch dry runs ({need}) exceed remaining hourly budget ({rem}).",
    "ctrl.execAllDone": "All commands completed successfully. Configuration has been refreshed.",
    "ctrl.execPartialFail": "Sequence halted after an error or cancellation. Unapplied changes remain as drafts.",
    "ctrl.execConflictHint": "State changed (409 / stale state). Click \"Refresh & Re-preview\" to reload baseline values.",
    "ctrl.status.queued": "Queued",
    "ctrl.status.executing": "Executing",
    "ctrl.status.succeeded": "Succeeded",
    "ctrl.status.dry_run_ok": "Dry Run OK",
    "ctrl.status.skipped_noop": "Skipped (no-op)",
    "ctrl.status.cancelled": "Cancelled",
    "ctrl.status.expired": "Expired",
    "ctrl.status.rejected_disabled": "Blocked (kill-switch)",
    "ctrl.status.rejected_rate_limit": "Rate limited",
    "ctrl.status.failed_stale_state": "Stale state",
    "ctrl.status.failed_validation": "Validation error",
    "ctrl.status.failed_modbus": "Modbus error",
    "ctrl.status.failed_verify_mismatch": "Verify mismatch",
    "ctrl.status.failed_ambiguous": "Ambiguous (timeout)",
    "ctrl.status.failed_interrupted": "Interrupted (restart)",
    "ctrl.status.enqueued": "Enqueued",
    "ctrl.status.claimed": "Claimed",

    "audit.title": "Control Queue & Audit",
    "audit.tabsAria": "Queue and audit view",
    "audit.tabCommands": "Commands",
    "audit.tabAudit": "Audit",
    "audit.colTime": "Time",
    "audit.colParam": "Parameter",
    "audit.colChange": "Change",
    "audit.colMode": "Mode",
    "audit.colStatus": "Status",
    "audit.colActions": "Actions",
    "audit.colEvent": "Event",
    "audit.colRawTriple": "Raw (before → target → after)",
    "audit.colDetails": "Source / Details",
    "audit.modeLive": "Live",
    "audit.modeDry": "Dry Run",
    "audit.timeline": "Timeline",
    "audit.hideTimeline": "Hide",
    "audit.cancel": "Cancel",
    "audit.emptyCommands": "No control commands yet",
    "audit.emptyAudit": "No audit log entries yet",
    "audit.loadingTimeline": "Loading events…",
    "audit.timelineError": "Failed to load events",

    "aux.sectionAria": "Auxiliary LAN devices",
    "aux.indoorLabel": "Indoor Temp (T_wewn)",
    "aux.setpoint": "Setpoint: {value}",
    "aux.dhwHeaterLabel": "DHW Immersion Heater",
    "aux.heating": "Heating",
    "aux.idle": "Standby",
    "aux.noData": "No data",
    "aux.live": "OK · {age}",
    "aux.stale": "Stale · {age}",
    "aux.plugMeta": "Voltage: {voltage} · Current: {current}",
    "overview.indoorToggle": "Indoor (T_wewn)",
    "overview.indoorToggleTitle": "Show or hide indoor thermostat temperature series",
    "series.indoorTemp": "Indoor (thermostat)",
    "energy.dhwHeater": "DHW Immersion Heater",
    "energy.dhwHeaterSub": "{hours} · {cycles} {cycleWord} · peak {peak}",
    "energy.dhwHeaterNoData": "No heater plug data yet",
    "energy.totalWithHeater": "Heat Pump + DHW Heater",
    "energy.totalWithHeaterSub": "Heat pump ({hp}) + DHW heater ({heater}) · HP COP unchanged",
  },
};

export function t(key, vars = null, lang = currentLang) {
  const dict = MESSAGES[lang] || MESSAGES.pl;
  let template = dict[key] ?? MESSAGES.en[key] ?? key;
  if (vars && typeof vars === "object") {
    for (const [k, v] of Object.entries(vars)) {
      template = template.replaceAll(`{${k}}`, String(v));
    }
  }
  return template;
}

export function applyDomTranslations(root = document, lang = currentLang) {
  if (typeof document !== "undefined") {
    if (document.documentElement) {
      document.documentElement.lang = lang;
    }
    document.title = t("doc.title", null, lang);
  }
  if (!root || typeof root.querySelectorAll !== "function") return;

  root.querySelectorAll("[data-i18n]").forEach((el) => {
    const key = el.getAttribute("data-i18n");
    if (key) {
      el.textContent = t(key, null, lang);
    }
  });
  root.querySelectorAll("[data-i18n-title]").forEach((el) => {
    const key = el.getAttribute("data-i18n-title");
    if (key) {
      el.setAttribute("title", t(key, null, lang));
    }
  });
  root.querySelectorAll("[data-i18n-aria-label]").forEach((el) => {
    const key = el.getAttribute("data-i18n-aria-label");
    if (key) {
      el.setAttribute("aria-label", t(key, null, lang));
    }
  });
}
