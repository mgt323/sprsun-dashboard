import { formatNumber, formatShortDateTime, formatUnit, t } from "/static/i18n.js";

const set = (id, text) => { document.getElementById(id).textContent = text; };
const frostLevels = ["none", "low", "moderate", "high"];

function formatWeatherModel(raw) {
  if (!raw) return "Open-Meteo";
  const key = String(raw).toLowerCase();
  if (key.startsWith("icon")) return "Open-Meteo · ICON";
  if (key.startsWith("ecmwf")) return "Open-Meteo · ECMWF";
  if (key.startsWith("gfs")) return "Open-Meteo · GFS";
  if (key.startsWith("best_match")) return "Open-Meteo";
  return `Open-Meteo · ${String(raw).replaceAll("_", " ")}`;
}

// Preserve the user's expanded sections on refresh and PL/EN changes.
export function initWidgetDetails() {
  const mobile = window.matchMedia("(max-width: 720px)");
  const applyLayout = () => {
    document.querySelectorAll(".widget-detail").forEach(detail => {
      detail.open = !mobile.matches;
    });
  };
  applyLayout();
  mobile.addEventListener("change", applyLayout);
}

export function renderEfficiency(cop, estimation, todayScop) {
  set("cop-system", formatNumber(cop?.est_cop_system, 2));
  set("cop-comp", formatNumber(cop?.est_cop_comp, 2));
  set("cop-thermal", formatUnit(cop?.est_thermal_kw, 2, "kW"));
  set("cop-today", formatNumber(todayScop, 2));
  set("cop-carnot", formatNumber(cop?.cop_carnot, 2));
  const ratio = cop?.carnot_efficiency_ratio;
  set("cop-ratio", ratio == null ? "—" : formatUnit(ratio * 100, 1, "%"));
  // Clamp the bar, not the numeric estimate: values above 100% are diagnostic.
  const fill = document.getElementById("ratio-fill");
  fill.parentElement.hidden = ratio == null;
  fill.style.transform = `scaleX(${Math.max(0, Math.min(1, ratio ?? 0))})`;
  set("cop-assumptions", t("cop.assumptions", {
    flow: formatUnit(estimation?.estimated_flow_lpm, 1, "l/min"),
    capacity: formatUnit(estimation?.glycol_heat_cap_wh_per_l_k, 2, "Wh/(l·K)"),
  }));
}

export function renderWeather(weather, b3, { model, loading = false } = {}) {
  const status = document.getElementById("weather-status");
  status.hidden = loading || Boolean(weather && !weather.is_stale);
  status.textContent = status.hidden ? "" : t(weather ? "wx.stale" : "wx.missing");
  set("weather-source", formatWeatherModel(weather?.model ?? model));
  set("weather-air", formatUnit(weather?.temperature_2m, 1, "°C"));
  set("weather-b3", formatUnit(b3, 1, "°C"));
  set("weather-rh", formatUnit(weather?.relative_humidity_2m, 0, "%"));
  set("weather-dew", formatUnit(weather?.dew_point_2m, 1, "°C"));
  set("weather-wind", formatUnit(weather?.wind_speed_10m, 1, "km/h"));
  set("weather-sun", formatUnit(weather?.shortwave_radiation, 0, "W/m²"));
  const risk = document.getElementById("weather-risk");
  const level = weather?.frost_risk;
  risk.dataset.level = frostLevels.includes(level) ? level : "";
  risk.textContent = risk.dataset.level ? t(`wx.${level}`) : "—";
}

const HOUR_MS = 3_600_000;

/** Text state of the 48 h outlook. Returns the upcoming rows worth drawing. */
export function renderForecast({ rows, failed, configured, refreshMs }, tz) {
  const upcoming = (rows ?? []).filter((row) => Date.parse(row.ts) > Date.now() - HOUR_MS);
  const fetchedMs = Math.max(0, ...upcoming.map((row) => Date.parse(row.fetched_at) || 0));
  const fetched = () => formatShortDateTime(fetchedMs, tz);

  let note = "";
  if (!upcoming.length) {
    if (!configured) note = t("wx.unconfigured");
    else if (failed) note = t("wx.forecastFailed");
    else note = t(rows ? "wx.forecastEmpty" : "wx.forecastLoading");
  } else if (failed) {
    note = t("wx.forecastKept", { time: fetched() });
  } else if (fetchedMs && Date.now() - fetchedMs > 3 * refreshMs) {
    note = t("wx.forecastOld", { time: fetched() });
  } else if (upcoming.length < 47) {
    note = t("wx.forecastPartial", { hours: upcoming.length });
  }
  const status = document.getElementById("forecast-status");
  status.hidden = !note;
  status.textContent = note;

  const summary = document.getElementById("forecast-summary");
  summary.hidden = !upcoming.length;
  if (!upcoming.length) return upcoming;
  const temps = upcoming.map((row) => row.temperature_2m).filter((value) => value != null);
  const peak = Math.max(...upcoming.map((row) => frostLevels.indexOf(row.frost_risk)));
  const first = upcoming.find((row) => frostLevels.indexOf(row.frost_risk) === peak);
  const outlook = t("wx.outlook", {
    hours: upcoming.length,
    min: formatUnit(temps.length ? Math.min(...temps) : null, 1, "°C"),
    max: formatUnit(temps.length ? Math.max(...temps) : null, 1, "°C"),
  });
  const frost = peak > 0
    ? t("wx.frostPeak", {
      level: t(`wx.${frostLevels[peak]}`),
      time: formatShortDateTime(Date.parse(first.ts), tz),
    })
    : t("wx.frostNone");
  summary.textContent = `${outlook} · ${frost}`;
  return upcoming;
}
