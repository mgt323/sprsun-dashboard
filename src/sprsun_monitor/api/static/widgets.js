import { formatNumber, formatShortDateTime, formatUnit, t } from "/static/i18n.js";

const set = (id, text) => { document.getElementById(id).textContent = text; };
const frostLevels = ["none", "low", "moderate", "high"];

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
  fill.style.width = `${Math.max(0, Math.min(1, ratio ?? 0)) * 100}%`;
  set("cop-assumptions", t("cop.assumptions", {
    flow: formatUnit(estimation?.estimated_flow_lpm, 1, "l/min"),
    capacity: formatUnit(estimation?.glycol_heat_cap_wh_per_l_k, 2, "Wh/(l·K)"),
  }));
}

export function renderWeather(weather, b3, { model, loading = false } = {}) {
  const status = document.getElementById("weather-status");
  status.hidden = loading || Boolean(weather && !weather.is_stale);
  status.textContent = status.hidden ? "" : t(weather ? "wx.stale" : "wx.missing");
  set("weather-source", weather?.model ?? model ?? "");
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

// Step 2 supplies /weather.forecast rows; there is no separate timer or fetch here.
export function renderForecast(rows = [], tz = "Europe/Warsaw") {
  const preview = document.getElementById("forecast-preview");
  preview.hidden = !rows.length;
  preview.replaceChildren();
  if (!rows.length) return;
  const label = document.createElement("span");
  label.textContent = t("wx.forecast");
  preview.append(label);
  for (const row of rows) {
    const point = document.createElement("span");
    point.dataset.level = row.frost_risk;
    const time = formatShortDateTime(Date.parse(row.ts), tz);
    point.title = `${time} · ${formatUnit(row.temperature_2m, 1, "°C")} · ${t(`wx.${row.frost_risk}`)}`;
    preview.append(point);
  }
}
