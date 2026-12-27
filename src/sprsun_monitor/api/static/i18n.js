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
    outlet_temp_c: "Zasilanie (B2)",
    outlet_temp: "Zasilanie (B2)",
    inlet_temp_c: "Powrót (B1)",
    inlet_temp: "Powrót (B1)",
    hot_water_temp_c: "Zasobnik CWU (B8)",
    hot_water_temp: "Zasobnik CWU (B8)",
    outdoor_temp_c: "Zewnętrzna (B3)",
    outdoor_temp: "Zewnętrzna (B3)",
    coil_temp_c: "Parownik (B9)",
    coil_temp: "Parownik (B9)",
    discharge_gas_temp_c: "Gaz tłoczny (B4)",
    discharge_gas_temp: "Gaz tłoczny (B4)",
    suction_gas_temp_c: "Gaz ssawny (B5)",
    suction_gas_temp: "Gaz ssawny (B5)",
    evaporation_temp_c: "Parowanie",
    evaporation_temp: "Parowanie",
    discharge_pressure_bar: "Ciśnienie tłoczenia (B6)",
    discharge_pressure: "Ciśnienie tłoczenia (B6)",
    suction_pressure_bar: "Ciśnienie ssania (B7)",
    suction_pressure: "Ciśnienie ssania (B7)",
    suction_superheat_k: "Przegrzanie ssania",
    suction_superheat: "Przegrzanie ssania",
    drive_temp_candidate: "Przegrzanie tłoczenia",
    discharge_superheat: "Przegrzanie tłoczenia",
    unknown_eev_or_ctrl_207: "Zawór EEV główny (207)",
    unknown_eev_or_ctrl_309: "Zawór EEV EVI (309)",
    unit_status_candidate: "Status jednostki (217)",
    comp_act_speed_rps: "Obroty sprężarki (rps)",
    compressor_actual_speed_rps: "Obroty sprężarki (rps)",
    fan_output_pct: "Wyjście wentylatora (Y1)",
    pump_output_pct: "Wyjście pompy CO (Y3)",
    motor_power_kw: "Moc falownika (333)",
    motor_voltage_v: "Napięcie silnika (334)",
    motor_current_a: "Prąd silnika (335)",
  },
  en: {
    outlet_temp_c: "Supply (B2)",
    outlet_temp: "Supply (B2)",
    inlet_temp_c: "Return (B1)",
    inlet_temp: "Return (B1)",
    hot_water_temp_c: "DHW Tank (B8)",
    hot_water_temp: "DHW Tank (B8)",
    outdoor_temp_c: "Outdoor (B3)",
    outdoor_temp: "Outdoor (B3)",
    coil_temp_c: "Outdoor Coil (B9)",
    coil_temp: "Outdoor Coil (B9)",
    discharge_gas_temp_c: "Discharge Gas (B4)",
    discharge_gas_temp: "Discharge Gas (B4)",
    suction_gas_temp_c: "Suction Gas (B5)",
    suction_gas_temp: "Suction Gas (B5)",
    evaporation_temp_c: "Evaporation Temp",
    evaporation_temp: "Evaporation Temp",
    discharge_pressure_bar: "Discharge Pressure (B6)",
    discharge_pressure: "Discharge Pressure (B6)",
    suction_pressure_bar: "Suction Pressure (B7)",
    suction_pressure: "Suction Pressure (B7)",
    suction_superheat_k: "Suction Superheat",
    suction_superheat: "Suction Superheat",
    drive_temp_candidate: "Discharge Superheat (FC03@208)",
    discharge_superheat: "Discharge Superheat (FC03@208)",
    unknown_eev_or_ctrl_207: "Main EEV (FC03@207)",
    unknown_eev_or_ctrl_309: "Secondary / EVI EEV (FC03@309)",
    unit_status_candidate: "Unit Status (217)",
    comp_act_speed_rps: "Comp Speed (rps)",
    compressor_actual_speed_rps: "Comp Speed (rps)",
    fan_output_pct: "Fan Output (Y1)",
    pump_output_pct: "Circulation Pump Output (Y3)",
    motor_power_kw: "Power+ Motor Power (333)",
    motor_voltage_v: "Power+ Motor Voltage (334)",
    motor_current_a: "Power+ Motor Current (335)",
  },
};

export function translateRegisterLabel(key, meta = null, fallback = "", lang = currentLang) {
  const dict = REGISTER_LABELS[lang] || REGISTER_LABELS.pl;
  const base = (key && dict[key]) || meta?.name || fallback || key || "—";
  if (meta && meta.verified === false && !String(base).includes("[?]")) {
    return `${base} [?]`;
  }
  return base;
}

const FC02_BIT_LABELS = {
  pl: {
    di1_flow_switch_candidate: "Zasilanie WŁ. (0)",
    di2_linkage_switch_candidate: "Przepływ NC / pompa WYŁ. (1)",
    di3_ac_linkage_switch_candidate: "Styk AC (Id3)",
    di4_cooling_linkage_candidate: "Styk chłodzenia (Id4)",
    di5_phase_switch_or_inverted_candidate: "Czujnik fazy / odw. (Id5)",
    do2_fan_low_speed: "Wentylator niski (D02)",
    do3_four_way_valve_candidate: "Zawór 4D / Defrost (D03)",
    do4_pump_candidate: "Pompa CO (D04)",
    do5_chassis_heater_candidate: "Grzałka tacy (D05)",
    do6_crank_heater: "Grzałka karteru (D06)",
    do7_three_way_valve_candidate: "Zawór 3D (D07)",
    di_status_178_pump_mirror_candidate: "Kopia pompy CO (178)",
    di_status_179_run_candidate: "Praca sprężarki (179)",
    di_status_180_run_candidate: "Wentylator / grzanie (180)",
    di_status_183_power_on_mirror_candidate: "Kopia zasilania (183)",
  },
  en: {
    di1_flow_switch_candidate: "Power-ON (0)",
    di2_linkage_switch_candidate: "Flow Switch NC (1)",
    di3_ac_linkage_switch_candidate: "AC Linkage (Id3)",
    di4_cooling_linkage_candidate: "Cooling Linkage (Id4)",
    di5_phase_switch_or_inverted_candidate: "Phase Switch (Id5)",
    do2_fan_low_speed: "Fan Low Speed (D02)",
    do3_four_way_valve_candidate: "4-Way / Defrost (D03)",
    do4_pump_candidate: "Pump CO Relay (D04)",
    do5_chassis_heater_candidate: "Chassis Heater (D05)",
    do6_crank_heater: "Crankcase Heater (D06)",
    do7_three_way_valve_candidate: "3-Way Valve (D07)",
    di_status_178_pump_mirror_candidate: "Pump Mirror (178)",
    di_status_179_run_candidate: "Compressor Run (179)",
    di_status_180_run_candidate: "Fan / Heat Run (180)",
    di_status_183_power_on_mirror_candidate: "Power-ON Mirror (183)",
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
    "charts.activePowerAria": "Wykres mocy względem temperatury zewnętrznej",
    "charts.dailySigAria": "Wykres energii dobowej względem temperatury zewnętrznej",
    "charts.foulingAria": "Wykres trendu ΔT wymiennika",
    "charts.diagnosticsAria": "Wykres jakości połączenia",
    "charts.relaysAria": "Wykres stanów wejść i przekaźników",
    "wx.title": "Pogoda",
    "wx.probe": "Czujnik B3",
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
    "loop.key": "Strzałki: kierunek glikolu · Impulsy: przepływ ciepła",
    "loop.description": "Glikol: B2, pompa 93 W, górna wężownica CWU, CO, B1. Strzałki oznaczają kierunek obiegu, impulsy przenoszenie ciepła. Dolna wężownica solarna i grzałka mają niezależne sterowanie. Promieniowanie i harmonogram nie potwierdzają ich pracy.",
    "loop.pump": "Pompa · III",
    "loop.tank": "CWU · 300 l",
    "loop.solar": "Promieniowanie",
    "loop.heater": "Grzałka · 2 kW",
    "loop.schedule": "Plan 19:50–21:00",
    "loop.house": "Dom · CO",
    "loop.emitters": "Grzejniki + podłogówka",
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
    "brand.subtitleFmt": "{controller} • FW {fw} • Lokalny panel tylko do odczytu",
    "status.stateTitle": "Bieżący stan pracy pompy ciepła",
    "status.ageTitle": "Wiek ostatniej próbki telemetrii",
    "status.tzTitle": "Strefa czasowa wyświetlania",
    "status.connecting": "Łączenie…",
    "status.noTelemetry": "Brak telemetrii",
    "status.live": "Na żywo • {age}",
    "status.stale": "Nieaktualne • {age}",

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
    "controls.directTitle": "Model bezpośredni Direct (FC03@333, krok 0,1 kW)",
    "controls.pause": "Pauza",
    "controls.resume": "Wznów",
    "controls.pauseTitle": "Wstrzymaj automatyczne odświeżanie co 25 s",
    "controls.refresh": "Odśwież",
    "controls.refreshTitle": "Odśwież bieżący widok",
    "controls.langGroup": "Język interfejsu",
    "controls.dismissAria": "Zamknij komunikat",

    "kpi.sectionAria": "Aktualny stan pompy ciepła",
    "kpi.hydraulicsLabel": "Zasilanie / Powrót i ΔT",
    "kpi.dhwLabel": "Zasobnik CWU (B8)",
    "kpi.outdoorLabel": "Zewnętrzna (B3)",
    "kpi.powerTitle": "Moc chwilowa i dziś",
    "kpi.today": "Dziś: {value}",
    "kpi.coilSub": "Parownik (B9): {value}",
    "kpi.defrostSoak": "Defrost · nagrzewanie B3",
    "kpi.bleedNote": " • Oddawanie ciepła do CO",
    "kpi.pumpOffNote": " • Pompa wył.",

    "tabs.aria": "Sekcje panelu",
    "tabs.overview": "Przegląd",
    "tabs.energy": "Energia",
    "tabs.fouling": "Zapychanie ΔT",
    "tabs.diagnostics": "Diagnostyka",

    "actuators.aria": "Stany urządzeń wykonawczych i grzałek",
    "actuators.off": "WYŁ.",
    "actuators.on": "WŁ.",
    "actuators.onDefrost": "WŁ. (Defrost)",
    "actuators.comp": "Sprężarka: {value}",
    "actuators.pump": "Pompa CO: {value}",
    "actuators.pumpOn": "Pompa CO ({value})",
    "actuators.fan": "Wentylator: {value}",
    "actuators.d03": "Zawór 4D / Defrost (D03): {value}",
    "actuators.d06": "Grzałka karteru (D06): {value}",
    "actuators.d05": "Grzałka tacy (D05): {value}",

    "drawer.summary": "Parametry chłodnicze i sterownika",
    "drawer.b4": "Gaz tłoczny (B4)",
    "drawer.b5": "Gaz ssawny (B5)",
    "drawer.b6": "Ciśnienie tłoczenia (B6)",
    "drawer.b7": "Ciśnienie ssania (B7)",
    "drawer.b9": "Parownik (B9)",
    "drawer.evap": "Parowanie",
    "drawer.shSuction": "Przegrzanie ssania (FC03@211)",
    "drawer.shDischarge": "Przegrzanie tłoczenia (FC03@208)",
    "drawer.eevMain": "Zawór EEV główny (207)",
    "drawer.eevEvi": "Zawór EEV EVI (309)",
    "drawer.unitStatus": "Status jednostki (217)",
    "drawer.powerBreakdown": "Rozbicie mocy chwilowej",
    "drawer.powerBreakdownFmt":
      "Sprężarka {comp} • Wentylator {fan} • Pompa CO {pump} • Grzałki {heaters} • Elektronika {standby}",

    "overview.tempsTitle": "Temperatury (°C)",
    "overview.tempsNote":
      "B2, B1, B8 i B3 na wspólnej osi °C • Pasma: Grzanie (pomarańczowy), Defrost (niebieski), Wyłączona (szary), Czuwanie (brak)",
    "overview.resLabel": "Rozdz.",
    "overview.resAria": "Rozdzielczość telemetrii",
    "overview.resAuto": "Auto",
    "overview.resRaw": "Surowe",
    "overview.stateBands": "Pasma Grzanie / Defrost",
    "overview.stateBandsTitle":
      "Cieniuj Grzanie (pomarańczowy) i Defrost (niebieski); Czuwanie bez tła",
    "overview.refrigToggle": "B9 i układ chłodniczy",
    "overview.deltaTTitle": "ΔT hydrauliczne (K)",
    "overview.deltaTNote":
      "Zasilanie minus powrót (B2 − B1) z linią odniesienia 0 K i pasmami pracy; B8 − B2 w legendzie",
    "overview.powerTitle": "Moc i modulacja",
    "overview.powerNote":
      "Warstwowa moc wirtualna (W) i obroty sprężarki (rps); Status jednostki (217) domyślnie ukryty",
    "overview.candidateBadge": "Status jednostki (217) [?]",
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
    "energy.activePowerNote":
      "Aktywne grzanie (okna {bucket}, bez defrostu + 3 min) • Kolor = Powrót B1 (°C)",
    "energy.activePowerBadge": "{bucket} ({count} pkt)",
    "energy.dailySigTitle": "Sygnatura energetyczna (dobowa)",
    "energy.dailySigNote": "Energia dobowa a czysta śr. dobowa B3 (°C)",
    "energy.dailySigNote30d": "Energia dobowa a czysta śr. dobowa B3 (°C) (ostatnie 30 dób)",
    "energy.metricAria": "Metryka sygnatury dobowej",
    "energy.metricTotal": "Energia całkowita",
    "energy.metricComp": "Sprężarka",
    "energy.fitBadge": "Nachylenie: {slope} kWh/°C • R² {r2}",
    "energy.baselineBadge":
      "Zbieranie bazy: {count} {dayWord} / 5 • rozpiętość {spread}/{req} °C",

    "fouling.title": "Trend ΔT (zapychanie wymiennika)",
    "fouling.note":
      "Ustalone grzanie (sprężarka > 0, U > 0, pompa > 0, wentylator > 0, B2 > B1, B2 ≥ B8 − 0,5 °C, bez defrostu + 3 min po defroście) dla stałego biegu 3 pompy CO",
    "fouling.minSamples": "Min. próbek",

    "diag.fastOk": "Skuteczność (fast)",
    "diag.fastLat": "Opóźnienie p50 / p95 / maks. (fast)",
    "diag.fastErr": "Ponowienia / błędy (fast)",
    "diag.slowOk": "Skuteczność (slow)",
    "diag.slowLat": "Opóźnienie p50 / maks. (slow)",
    "diag.noCycles": "Brak cykli",
    "diag.chartTitle": "Jakość połączenia (EW11 / Poller)",
    "diag.chartNote": "Opóźnienia i ponowienia cykli odczytu (RTT w ms)",
    "diag.relaysTitle": "Wejścia i przekaźniki FC02",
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
    "diag.noErrors": "Brak błędów ani ponowień w wybranym oknie czasu.",

    "diag.snapshotsTitle": "Zmiany konfiguracji (config_snapshots)",
    "diag.snapshotsNote": "Zrzuty przy starcie, zmianach parametrów i audytach co 24 h",
    "diag.reasonLabel": "Powód",
    "diag.reasonAria": "Filtruj powód zrzutu",
    "diag.reasonAll": "Wszystkie",
    "diag.reasonChanged": "Zmiana",
    "diag.reasonStartup": "Start",
    "diag.reasonAudit": "Audyt",
    "diag.colReason": "Powód",
    "diag.colChanges": "Zmiany (Stara → Nowa)",
    "diag.noSnapshots": "Brak zrzutów konfiguracji w bazie.",
    "diag.baselineCaptured": "Zapisano stan bazowy",
    "diag.noChanges": "Brak zmian",

    "diag.calTitle": "Aktywna kalibracja mocy (tylko do odczytu)",
    "diag.calNote": "Stałe modelu wirtualnej mocy z tabeli power_calibration",
    "diag.calMetaFmt": 'Aktywny wiersz „{name}” • aktualizacja {updated}{notes}',
    "diag.calUnavailable": "Kalibracja niedostępna.",
    "diag.colParam": "Parametr",
    "diag.colValue": "Wartość",
    "cal.defaultModel": "Domyślny model",
    "cal.invEff": "Sprawność falownika",
    "cal.motorPf": "Współczynnik mocy cos φ",
    "cal.invOverhead": "Straty własne falownika",
    "cal.fanIdleMax": "Wentylator jałowo / maks.",
    "cal.fanRefRpm": "Obroty odniesienia wentylatora",
    "cal.pumpMinVar": "Pompa CO min. / zmienna",
    "cal.standbyW": "Elektronika (postój)",
    "cal.chassisW": "Grzałka tacy (D05)",
    "cal.crankW": "Grzałka karteru (D06)",
    "cal.backupW": "Grzałka wspomagająca (D09)",
    "cal.profileName": "Nazwa profilu",

    "series.deltaT": "ΔT (B2 − B1)",
    "series.b8MinusB2": "B8 − B2",
    "series.compressor": "Sprężarka ({model})",
    "series.fan": "Wentylator",
    "series.pump": "Pompa CO",
    "series.heaters": "Grzałki (karter D06 / inne)",
    "series.standby": "Elektronika (postój)",
    "series.coverage": "Pokrycie",
    "series.avgOutdoor": "Śr. zewnętrzna (B3)",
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
    "series.cleanB3Axis": "Czysta temp. zewn. B3 (°C)",
    "series.cleanDailyB3Axis": "Czysta śr. dobowa B3 (°C)",
    "series.activePowerAxis": "Moc chwilowa (kW)",
    "series.dailyTotalAxis": "Energia (kWh / dobę)",
    "series.dailyCompAxis": "Sprężarka (kWh / dobę)",
    "series.visualMapWarm": "B1 °C ciepła",
    "series.visualMapCold": "zimna",
    "series.activeHeating": "Aktywne grzanie",
    "series.defrost0": "0 defrostów",
    "series.defrost12": "1–2 defrosty",
    "series.defrost35": "3–5 defrostów",
    "series.defrost6p": "6+ defrostów",
    "series.partialDay": "Niepełna doba (<80%)",
    "series.linearFit": "Regresja liniowa",
    "series.emptyRelaysConst": "Wszystkie bity FC02 były stałe w wybranym oknie.",
    "series.emptyRelays": "Brak próbek przekaźników FC02 w wybranym oknie.",
    "series.emptyEnergy": "Brak danych energii w wybranym oknie czasu.",
    "series.emptyActivePower": "Brak stabilnych okresów grzania w wybranym oknie.",
    "series.emptyDailySig": "Brak dobowych rekordów energii i czystej temp. B3.",
    "series.emptyFouling": "Brak dni stabilnego grzania spełniających filtr w tym oknie.",
    "series.emptyDiag": "Brak rekordów diagnostycznych w tym oknie czasu.",
    "series.onVal": "WŁ. (1)",
    "series.offVal": "WYŁ. (0)",
    "series.pctValidSamples": "{pct}% aktywnych próbek",
    "series.anyActiveBadge": " • aktywny: TAK",
    "series.maskedMin": "ukryto (< min.)",
    "series.ttTotalPower": "Moc całkowita",
    "series.ttCompressor": "Sprężarka",
    "series.ttCleanB3": "Czysta B3",
    "series.ttReturnB1": "Powrót B1",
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
    "banner.customStartRequired": "Wybierz datę i godzinę początkową dla własnego zakresu.",
    "banner.metaFailed": "Nie udało się pobrać /api/v1/metadata — etykiety mogą być niepełne.",
    "banner.calFallback":
      "Kalibracja mocy niedostępna (baza startuje lub jest nieosiągalna); używam modelu VI.",
    "banner.network": "sieć",
  },
  en: {
    "doc.title": "Sprsun Heat Pump Monitor",
    "controls.lightTheme": "Light theme",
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
    "charts.activePowerAria": "Chart of power against outdoor temperature",
    "charts.dailySigAria": "Chart of daily energy against outdoor temperature",
    "charts.foulingAria": "Chart of the heat exchanger ΔT trend",
    "charts.diagnosticsAria": "Chart of connection quality",
    "charts.relaysAria": "Chart of input and relay states",
    "wx.title": "Weather",
    "wx.probe": "Sensor B3",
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
    "loop.key": "Arrows: glycol direction · Pulses: heat transfer",
    "loop.description": "Glycol: B2, 93 W pump, upper DHW coil, space heating, B1. Arrows show circulation direction, pulses show heat transfer. The lower solar coil and immersion heater are independent. Irradiance and schedule do not confirm operation.",
    "loop.pump": "Pump · III",
    "loop.tank": "DHW · 300 L",
    "loop.solar": "Irradiance",
    "loop.heater": "Heater · 2 kW",
    "loop.schedule": "Timer 19:50–21:00",
    "loop.house": "House",
    "loop.emitters": "Radiators + underfloor",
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
    "brand.subtitleFmt": "{controller} • FW {fw} • Read-Only Local Dashboard",
    "status.stateTitle": "Current heat pump operating state",
    "status.ageTitle": "Latest telemetry sample age",
    "status.tzTitle": "Display timezone",
    "status.connecting": "Connecting…",
    "status.noTelemetry": "No telemetry yet",
    "status.live": "Live • {age}",
    "status.stale": "Stale • {age}",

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
    "controls.directTitle": "Direct inverter model (FC03@333, 0.1 kW step)",
    "controls.pause": "Pause",
    "controls.resume": "Resume",
    "controls.pauseTitle": "Pause 25s auto-refresh",
    "controls.refresh": "Refresh",
    "controls.refreshTitle": "Refresh active view",
    "controls.langGroup": "Interface language",
    "controls.dismissAria": "Dismiss message",

    "kpi.sectionAria": "Live heat pump snapshot",
    "kpi.hydraulicsLabel": "Supply / Return & ΔT",
    "kpi.dhwLabel": "DHW Tank (B8)",
    "kpi.outdoorLabel": "Outdoor (B3)",
    "kpi.powerTitle": "Power & Today",
    "kpi.today": "Today: {value}",
    "kpi.coilSub": "Coil B9: {value}",
    "kpi.defrostSoak": "defrost soak",
    "kpi.bleedNote": " • Tank bleed into CO",
    "kpi.pumpOffNote": " • Pump OFF",

    "tabs.aria": "Dashboard sections",
    "tabs.overview": "Overview",
    "tabs.energy": "Energy",
    "tabs.fouling": "Fouling ΔT",
    "tabs.diagnostics": "Diagnostics",

    "actuators.aria": "Live actuator and heater states",
    "actuators.off": "OFF",
    "actuators.on": "ON",
    "actuators.onDefrost": "ON (Defrost)",
    "actuators.comp": "Compressor: {value}",
    "actuators.pump": "Pump CO: {value}",
    "actuators.pumpOn": "Pump CO ({value})",
    "actuators.fan": "Outdoor Fan: {value}",
    "actuators.d03": "4-Way Valve (D03): {value}",
    "actuators.d06": "Crankcase (D06): {value}",
    "actuators.d05": "Chassis (D05): {value}",

    "drawer.summary": "Technical readouts — refrigerant, superheat, EEV & power breakdown",
    "drawer.b4": "Discharge Gas (B4)",
    "drawer.b5": "Suction Gas (B5)",
    "drawer.b6": "Discharge Pressure (B6)",
    "drawer.b7": "Suction Pressure (B7)",
    "drawer.b9": "Outdoor Coil (B9)",
    "drawer.evap": "Evaporation Temp",
    "drawer.shSuction": "Suction Superheat (FC03@211)",
    "drawer.shDischarge": "Discharge Superheat (FC03@208)",
    "drawer.eevMain": "Main EEV (FC03@207)",
    "drawer.eevEvi": "Secondary / EVI EEV (FC03@309)",
    "drawer.unitStatus": "Unit Status (FC03@217)",
    "drawer.powerBreakdown": "Power Breakdown",
    "drawer.powerBreakdownFmt":
      "Comp {comp} • Fan {fan} • Pump {pump} • Heaters {heaters} • Standby {standby}",

    "overview.tempsTitle": "Temperatures (°C)",
    "overview.tempsNote":
      "B2, B1, B8, and B3 on a single °C axis • Bands: Heating (orange), Defrost (blue), Shutdown (gray), Standby (none)",
    "overview.resLabel": "Res",
    "overview.resAria": "Telemetry resolution",
    "overview.resAuto": "Auto",
    "overview.resRaw": "Raw",
    "overview.stateBands": "Heating / Defrost bands",
    "overview.stateBandsTitle":
      "Shade Heating (orange) and Defrost (blue); Standby stays unshaded",
    "overview.refrigToggle": "B9 & Refrigerant",
    "overview.deltaTTitle": "Hydraulic ΔT (K)",
    "overview.deltaTNote":
      "Supply minus return (B2 − B1) with 0 K reference line and state bands; toggle B8 − B2 in legend",
    "overview.powerTitle": "Power & Modulation",
    "overview.powerNote":
      "Stacked virtual component power (W) with compressor speed (rps); FC03@217 hidden by default",
    "overview.candidateBadge": "FC03@217 candidate",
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
    "energy.activePowerNote":
      "Active heating buckets ({bucket}, defrost + 3 min soak excluded) • Color = Return B1 (°C)",
    "energy.activePowerBadge": "{bucket} ({count} pts)",
    "energy.dailySigTitle": "Daily Energy Signature (1d)",
    "energy.dailySigNote": "Local-day kWh vs. clean daily avg B3",
    "energy.dailySigNote30d": "Local-day kWh vs. clean daily avg B3 (last 30d window)",
    "energy.metricAria": "Daily signature metric",
    "energy.metricTotal": "Total kWh",
    "energy.metricComp": "Compressor kWh",
    "energy.fitBadge": "Slope: {slope} kWh/°C • R² {r2}",
    "energy.baselineBadge":
      "Collecting baseline: {count} {dayWord} / 5 • {spread}/{req} °C spread",

    "fouling.title": "Seasonal Plate Heat Exchanger Fouling Watchpoint (Daily Median ΔT)",
    "fouling.note":
      "Steady-state heating filter (comp > 0, V > 0, pump > 0, outdoor fan > 0, B2 > B1, B2 ≥ B8 − 0.5 °C, excluding defrost + 3 min post-defrost soak tail) at constant Speed 3 flow, segmented by calibrated AC kW bands",
    "fouling.minSamples": "Min samples",

    "diag.fastOk": "Fast OK Rate",
    "diag.fastLat": "Fast p50 / p95 / Max",
    "diag.fastErr": "Fast Retries / Errors",
    "diag.slowOk": "Slow OK Rate",
    "diag.slowLat": "Slow p50 / Max",
    "diag.noCycles": "No cycles",
    "diag.chartTitle": "Elfin-EW11 Poll Latency & Retries (Fast Tier)",
    "diag.chartNote": "Average and max cycle RTT (ms) with recovered retries and failed cycles",
    "diag.relaysTitle": "FC02 Discrete Inputs & Relays",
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
    "diag.noErrors": "No poll errors or retries recorded in this window.",

    "diag.snapshotsTitle": "Slow-Tier Configuration Snapshots",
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
    "diag.noSnapshots": "No slow-tier config snapshots recorded yet.",
    "diag.baselineCaptured": "Baseline captured",
    "diag.noChanges": "No changes",

    "diag.calTitle": "Active Power Calibration (Read-Only)",
    "diag.calNote": "Retroactive virtual power constants from power_calibration",
    "diag.calMetaFmt": 'Active row "{name}" • updated {updated}{notes}',
    "diag.calUnavailable": "Calibration unavailable.",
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
    "cal.chassisW": "Chassis Heater (D05)",
    "cal.crankW": "Crankcase Heater (D06)",
    "cal.backupW": "Backup Heater (D09)",
    "cal.profileName": "Profile Name",

    "series.deltaT": "ΔT (B2 − B1)",
    "series.b8MinusB2": "B8 − B2",
    "series.compressor": "Compressor ({model})",
    "series.fan": "Fan",
    "series.pump": "Pump",
    "series.heaters": "Heaters (D06 / other)",
    "series.standby": "Standby",
    "series.coverage": "Coverage",
    "series.avgOutdoor": "Avg Outdoor (B3)",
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
    "series.cleanB3Axis": "Clean Outdoor B3 (°C)",
    "series.cleanDailyB3Axis": "Clean Daily Avg B3 (°C)",
    "series.activePowerAxis": "Active Power (kW)",
    "series.dailyTotalAxis": "Total kWh / 1d",
    "series.dailyCompAxis": "Comp kWh / 1d",
    "series.visualMapWarm": "B1 °C warm",
    "series.visualMapCold": "cold",
    "series.activeHeating": "Active Heating",
    "series.defrost0": "0 defrosts",
    "series.defrost12": "1–2 defrosts",
    "series.defrost35": "3–5 defrosts",
    "series.defrost6p": "6+ defrosts",
    "series.partialDay": "Partial (<80% cov)",
    "series.linearFit": "Linear fit",
    "series.emptyRelaysConst": "All FC02 bits were constant across this window.",
    "series.emptyRelays": "No FC02 relay samples available in this window.",
    "series.emptyEnergy": "No energy buckets available for this time window.",
    "series.emptyActivePower": "No steady active-heating buckets in this time window.",
    "series.emptyDailySig": "No daily energy & clean B3 records available yet.",
    "series.emptyFouling": "No steady-state heating days matched the fouling filter in this window.",
    "series.emptyDiag": "No poller diagnostic records in this window.",
    "series.onVal": "ON (1)",
    "series.offVal": "OFF (0)",
    "series.pctValidSamples": "{pct}% of valid samples",
    "series.anyActiveBadge": " • any_active: YES",
    "series.maskedMin": "masked (< min)",
    "series.ttTotalPower": "Total Power",
    "series.ttCompressor": "Compressor",
    "series.ttCleanB3": "Clean B3",
    "series.ttReturnB1": "Return B1",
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
    "banner.customStartRequired": "Select a start date/time for a custom range.",
    "banner.metaFailed": "Failed to load /api/v1/metadata — dashboard labels may be incomplete.",
    "banner.calFallback":
      "Active power calibration unavailable (DB starting or unreachable); defaulting to VI model.",
    "banner.network": "network",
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
