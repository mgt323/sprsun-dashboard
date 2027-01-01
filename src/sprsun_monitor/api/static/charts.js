/**
 * Apache ECharts 5.6.0 panel builders, synchronized overview group,
 * gap_capped time-axis break injection, and ResizeObserver management.
 * Localized via `/static/i18n.js` (PL default / EN switcher).
 */

/* global echarts */

import {
  PLURALS,
  createLocaleTimeFormatter,
  formatAxisNumber,
  formatFoulingBandLabel,
  formatNumber,
  formatUnit,
  getLocale,
  pluralize,
  t,
  translateFc02Label,
  translateOperatingState,
  translateRegisterLabel,
} from "/static/i18n.js";

const OVERVIEW_GROUP = "telemetry-group";

/** Shared plot edges keep the connected time axes aligned; phones get tighter ones. */
function overviewGrid(chart, top) {
  const narrow = chart.getWidth() < 480;
  return { left: narrow ? 40 : 54, right: narrow ? 40 : 56, top, bottom: 44 };
}

const PALETTE = {
  get outlet() { return cssVar("--hot"); },
  get inlet() { return cssVar("--cold"); },
  get outdoor() { return cssVar("--accent"); },
  get dhw() { return cssVar("--series-dhw"); },
  get coil() { return cssVar("--series-coil"); },
  get indoor() { return cssVar("--series-indoor"); },
  get deltaT() { return cssVar("--series-delta-t"); },
  get bleed() { return cssVar("--series-bleed"); },
  get dischargeGas() { return cssVar("--series-rps"); },
  get suctionGas() { return cssVar("--series-fan"); },
  get evap() { return cssVar("--series-status"); },
  get superheat() { return cssVar("--series-delta-t"); },
  get dischP() { return cssVar("--hot"); },
  get suctP() { return cssVar("--series-standby"); },
  get comp() { return cssVar("--series-comp"); },
  get fan() { return cssVar("--series-fan"); },
  get pump() { return cssVar("--series-pump"); },
  get heaters() { return cssVar("--series-heaters"); },
  get standby() { return cssVar("--series-standby"); },
  get rps() { return cssVar("--series-rps"); },
  get status() { return cssVar("--series-status"); },
  get coverage() { return cssVar("--series-pump"); },
  get latencyAvg() { return cssVar("--series-comp"); },
  get latencyMax() { return cssVar("--series-rps"); },
  get retries() { return cssVar("--series-heaters"); },
  get failed() { return cssVar("--err"); },
  get bands() {
    return [
      cssVar("--series-comp"),
      cssVar("--series-pump"),
      cssVar("--series-heaters"),
      cssVar("--series-rps"),
      cssVar("--series-status"),
    ];
  },
};

function isDarkMode() {
  return document.documentElement.dataset.theme !== "light";
}

function cssVar(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}

function themeColors() {
  return {
    text: cssVar("--text"),
    muted: cssVar("--text-muted"),
    gridLine: cssVar("--chart-grid") || cssVar("--border"),
    axisLine: cssVar("--border-strong") || cssVar("--border"),
    tooltipBg: cssVar("--surface-alt"),
    tooltipBorder: cssVar("--border-strong") || cssVar("--border"),
    mono: cssVar("--font-mono") || "ui-monospace, monospace",
  };
}

/** Theme the parts ECharts would otherwise draw with its light defaults. */
function applyChartChrome(option) {
  const theme = themeColors();
  const inactive = cssVar("--chart-inactive");
  option.backgroundColor = "transparent";
  option.textStyle = { fontFamily: getComputedStyle(document.body).fontFamily };
  if (option.tooltip) option.tooltip.confine = true;
  if (option.legend) {
    Object.assign(option.legend, {
      inactiveColor: inactive,
      pageIconColor: theme.text,
      pageIconInactiveColor: inactive,
      pageTextStyle: { color: theme.muted },
    });
  }
  for (const axis of [option.xAxis, option.yAxis].flat()) {
    if (!axis) continue;
    axis.axisLine = { ...axis.axisLine, lineStyle: { color: theme.axisLine } };
    if (axis.axisLabel) {
      axis.axisLabel = { fontFamily: theme.mono, fontSize: 11, ...axis.axisLabel };
    }
  }
  for (const zoom of option.dataZoom || []) {
    if (zoom.type !== "slider") continue;
    Object.assign(zoom, {
      brushSelect: false,
      borderColor: theme.axisLine,
      fillerColor: isDarkMode() ? "rgba(237, 237, 237, 0.08)" : "rgba(23, 23, 23, 0.07)",
      textStyle: { color: theme.muted, fontFamily: theme.mono, fontSize: 10 },
      handleStyle: { color: cssVar("--surface"), borderColor: theme.muted },
      moveHandleStyle: { color: theme.muted, opacity: 0.4 },
      dataBackground: { lineStyle: { color: theme.muted, opacity: 0.5 }, areaStyle: { color: theme.gridLine } },
      selectedDataBackground: {
        lineStyle: { color: cssVar("--accent") },
        areaStyle: { color: cssVar("--accent-soft") },
      },
    });
  }
}

export function createTimeFormatter(tz) {
  return createLocaleTimeFormatter(tz);
}

/**
 * Build `[ts_ms, value]` tuples for a time axis.
 * When `gapCapped[i] === true` and `i > 0`, insert a synthetic `[ts_ms - 1, null]`
 * break immediately BEFORE index `i` without overwriting sample `i`'s actual value.
 */
export function buildTimeSeriesData(tsMs, values, gapCapped = null) {
  if (!Array.isArray(tsMs) || !Array.isArray(values)) {
    return [];
  }
  const out = [];
  for (let i = 0; i < tsMs.length; i += 1) {
    const tMs = tsMs[i];
    if (gapCapped && gapCapped[i] === true && i > 0) {
      out.push([tMs - 1, null]);
    }
    const v = values[i];
    out.push([tMs, v === undefined ? null : v]);
  }
  return out;
}

function stateBandColors(dark) {
  return {
    heating: dark ? "rgba(232, 139, 80, 0.08)" : "rgba(194, 87, 26, 0.06)",
    defrost: dark ? "rgba(102, 166, 230, 0.14)" : "rgba(29, 107, 181, 0.10)",
    shutdown: dark ? "rgba(237, 237, 237, 0.05)" : "rgba(23, 23, 23, 0.05)",
  };
}

/**
 * Build ECharts `markArea` intervals from columnar `series.operating_state`.
 * Always shades `shutdown` (neutral gray); when `showActiveStates` is true,
 * also shades `heating` (warm orange) and `defrost` (cool blue). `standby`
 * stays unshaded. Breaks runs on `gapCapped[i] === true` so outages are never bridged.
 */
export function buildOperatingStateMarkArea(
  tsMs,
  states,
  gapCapped = null,
  { showActiveStates = true, dark = false } = {}
) {
  if (!Array.isArray(tsMs) || !Array.isArray(states) || tsMs.length === 0) {
    return [];
  }
  const colors = stateBandColors(dark);
  const areas = [];
  let activeState = null;
  let runStartIdx = -1;

  const isShaded = (raw) => {
    if (raw === "shutdown") return raw;
    if (showActiveStates && (raw === "heating" || raw === "defrost")) return raw;
    return null;
  };

  const flush = (endIdx) => {
    if (!activeState || runStartIdx < 0 || endIdx < runStartIdx) return;
    const color = colors[activeState];
    if (!color) return;
    const startMs = tsMs[runStartIdx];
    const hasNext =
      endIdx + 1 < tsMs.length && !(gapCapped && gapCapped[endIdx + 1] === true);
    const endMs = hasNext
      ? endIdx === runStartIdx
        ? Math.min(tsMs[endIdx] + 25_000, tsMs[endIdx + 1])
        : tsMs[endIdx + 1]
      : endIdx === runStartIdx
        ? tsMs[endIdx] + 25_000
        : tsMs[endIdx];
    areas.push([
      { xAxis: startMs, itemStyle: { color } },
      { xAxis: endMs },
    ]);
  };

  for (let i = 0; i < tsMs.length; i += 1) {
    const st = isShaded(states[i]);
    const hasGap = Boolean(gapCapped && gapCapped[i] === true && i > 0);
    if (hasGap && activeState !== null) {
      flush(i - 1);
      activeState = null;
      runStartIdx = -1;
    }
    if (st !== activeState) {
      if (activeState !== null) {
        flush(i - 1);
      }
      activeState = st;
      runStartIdx = st !== null ? i : -1;
    }
  }
  if (activeState !== null) {
    flush(tsMs.length - 1);
  }
  return areas;
}

export function computeLinearFit(points, { minPoints = 5, minSpread = 4.0 } = {}) {
  if (!Array.isArray(points) || points.length < minPoints) {
    return null;
  }
  let minX = Infinity;
  let maxX = -Infinity;
  let sumX = 0;
  let sumY = 0;
  for (const [x, y] of points) {
    if (x < minX) minX = x;
    if (x > maxX) maxX = x;
    sumX += x;
    sumY += y;
  }
  if (maxX - minX < minSpread) {
    return null;
  }
  const n = points.length;
  const meanX = sumX / n;
  const meanY = sumY / n;
  let numer = 0;
  let denom = 0;
  for (const [x, y] of points) {
    const dx = x - meanX;
    numer += dx * (y - meanY);
    denom += dx * dx;
  }
  if (denom <= 0) {
    return null;
  }
  const slope = numer / denom;
  const intercept = meanY - slope * meanX;
  let ssRes = 0;
  let ssTot = 0;
  for (const [x, y] of points) {
    const pred = slope * x + intercept;
    ssRes += (y - pred) ** 2;
    ssTot += (y - meanY) ** 2;
  }
  const r2 = ssTot > 0 ? Math.max(0, Math.min(1, 1 - ssRes / ssTot)) : 0;
  return { slope, intercept, r2, minX, maxX };
}

function findNearestPoint(sortedPts, targetMs, maxDistMs) {
  if (!sortedPts.length) return null;
  let lo = 0;
  let hi = sortedPts.length - 1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (sortedPts[mid][0] < targetMs) lo = mid + 1;
    else hi = mid - 1;
  }
  let best = null;
  let bestDist = maxDistMs;
  for (const idx of [hi, lo]) {
    if (idx < 0 || idx >= sortedPts.length) continue;
    const dist = Math.abs(sortedPts[idx][0] - targetMs);
    if (dist <= bestDist) {
      bestDist = dist;
      best = sortedPts[idx];
    }
  }
  return best;
}

function escapeHtml(str) {
  return String(str)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function labelForSeries(metaBySeriesKey, seriesKey, fallback) {
  const item = metaBySeriesKey.get(seriesKey) || null;
  return translateRegisterLabel(seriesKey, item, fallback);
}

export class DashboardCharts {
  constructor() {
    /** @type {Record<string, any>} */
    this.instances = {};
    this._pendingResize = new Set();
    this._resizeRaf = 0;
    this._ro = new ResizeObserver((entries) => {
      for (const entry of entries) {
        this._pendingResize.add(entry.target);
      }
      if (!this._resizeRaf) {
        this._resizeRaf = requestAnimationFrame(() => {
          this._resizeRaf = 0;
          for (const target of this._pendingResize) {
            const inst = echarts.getInstanceByDom(target);
            if (inst) {
              inst.resize();
              if (inst === this.instances.ecoCurve) {
                this._syncEcoCurveGraphics();
              }
            }
          }
          this._pendingResize.clear();
        });
      }
    });
    this._overviewConnected = false;
    // { startValue, endValue } in the past, or { span } while following the latest sample.
    this._userZoom = null;
    this._lastMaxTs = null;
    this._legendChoices = new WeakMap(); // chart -> Map(series id -> selected)
    this._seriesIds = new WeakMap(); // chart -> Map(series name -> series id)
    this._relaysSource = null;
    this._ecoCurveState = null;
  }

  /**
   * Full redraw that keeps the legend entries the user toggled. Choices are
   * stored by series id, so they also survive translated series names.
   */
  _setOption(chart, option) {
    const choices = this._legendChoices.get(chart);
    const selected = { ...option.legend?.selected };
    const ids = new Map();
    (option.series || []).forEach((series, i) => {
      series.id ??= `series-${i}`;
      ids.set(series.name, series.id);
      if (choices?.has(series.id)) selected[series.name] = choices.get(series.id);
    });
    this._seriesIds.set(chart, ids);
    if (option.legend) option.legend.selected = selected;
    applyChartChrome(option);
    chart.setOption(option, { notMerge: true });
  }

  _ensure(key, domId, { overview = false } = {}) {
    if (this.instances[key]) {
      return this.instances[key];
    }
    const el = document.getElementById(domId);
    if (!el) {
      return null;
    }
    const chart = echarts.init(el, null, { renderer: "canvas" });
    this._ro.observe(el);
    chart.on("legendselectchanged", ({ name, selected }) => {
      const id = this._seriesIds.get(chart)?.get(name);
      if (id === undefined) return;
      const choices = this._legendChoices.get(chart) || new Map();
      this._legendChoices.set(chart, choices.set(id, selected[name]));
    });
    if (overview) {
      chart.group = OVERVIEW_GROUP;
      chart.on("datazoom", () => this._captureOverviewZoom(chart));
    }
    this.instances[key] = chart;
    if (
      overview &&
      !this._overviewConnected &&
      this.instances.temps &&
      this.instances.deltaT &&
      this.instances.power
    ) {
      echarts.connect(OVERVIEW_GROUP);
      this._overviewConnected = true;
    }
    return chart;
  }

  _captureOverviewZoom(chart) {
    const opt = chart.getOption();
    const dz = opt && Array.isArray(opt.dataZoom) ? opt.dataZoom[0] : null;
    if (!dz || this._lastMaxTs === null) {
      return;
    }
    const startVal = typeof dz.startValue === "number" ? dz.startValue : null;
    const endVal = typeof dz.endValue === "number" ? dz.endValue : null;
    const atRightEdge =
      (typeof dz.end === "number" && dz.end >= 99.5) ||
      (endVal !== null && endVal >= this._lastMaxTs - 60_000);
    const atLeftEdge = typeof dz.start === "number" && dz.start <= 0.5;

    if (startVal === null || endVal === null || (atLeftEdge && atRightEdge)) {
      this._userZoom = null;
    } else if (atRightEdge) {
      this._userZoom = { span: this._lastMaxTs - startVal };
    } else {
      this._userZoom = { startValue: startVal, endValue: endVal };
    }
  }

  resetZoom() {
    this._userZoom = null;
  }

  resizeAll() {
    for (const inst of Object.values(this.instances)) {
      if (inst) {
        inst.resize();
      }
    }
    this._syncEcoCurveGraphics();
  }

  _buildOverviewDataZoom(preserveZoom, fmt) {
    const baseInside = {
      type: "inside",
      xAxisIndex: 0,
      filterMode: "none",
    };
    const baseSlider = {
      type: "slider",
      xAxisIndex: 0,
      height: 18,
      bottom: 6,
      filterMode: "none",
      labelFormatter: (value) => fmt.short(value),
    };
    if (preserveZoom && this._userZoom) {
      const { span } = this._userZoom;
      const range = span === undefined
        ? this._userZoom
        : { startValue: this._lastMaxTs - span, endValue: this._lastMaxTs };
      Object.assign(baseInside, range);
      Object.assign(baseSlider, range);
    }
    return [baseInside, baseSlider];
  }

  renderOverview(telemetry, metadata, options) {
    const {
      showRefrigerant = false,
      showStateBands = true,
      showIndoorTemp = true,
      auxHistory = null,
      preserveZoom = false,
      tz = "UTC",
    } = options;
    const fmt = createLocaleTimeFormatter(tz);
    const theme = themeColors();
    const tsMs = (telemetry.ts || []).map((ts) => Date.parse(ts));
    if (tsMs.length > 0) {
      this._lastMaxTs = tsMs[tsMs.length - 1];
    }

    const metaBySeriesKey = new Map();
    for (const reg of metadata?.registers || []) {
      if (reg.series_key) {
        metaBySeriesKey.set(reg.series_key, reg);
      }
    }

    const states =
      telemetry.resolution === "raw" && Array.isArray(telemetry.series?.operating_state)
        ? telemetry.series.operating_state
        : null;
    const gc = telemetry.resolution === "raw" ? telemetry.gap_capped : null;
    const stateByTs = new Map();
    if (states) {
      for (let i = 0; i < tsMs.length; i += 1) {
        stateByTs.set(tsMs[i], states[i]);
      }
    }
    const markAreaData = states
      ? buildOperatingStateMarkArea(tsMs, states, gc, {
          showActiveStates: showStateBands,
          dark: isDarkMode(),
        })
      : [];

    const dataZoom = this._buildOverviewDataZoom(preserveZoom, fmt);
    const tempsChart = this._ensure("temps", "chart-temps", { overview: true });
    const deltaTChart = this._ensure("deltaT", "chart-delta-t", { overview: true });
    const powerChart = this._ensure("power", "chart-power", { overview: true });

    if (tempsChart) {
      this._renderTempsChart(tempsChart, telemetry, tsMs, metaBySeriesKey, {
        showRefrigerant,
        showIndoorTemp,
        auxHistory,
        dataZoom,
        fmt,
        theme,
        markAreaData,
        stateByTs,
      });
    }
    if (deltaTChart) {
      this._renderDeltaTChart(deltaTChart, telemetry, tsMs, {
        dataZoom,
        fmt,
        theme,
        markAreaData,
        stateByTs,
      });
    }
    if (powerChart) {
      this._renderPowerChart(powerChart, telemetry, tsMs, metaBySeriesKey, {
        dataZoom,
        fmt,
        theme,
      });
    }
  }

  /** Hourly temperature line above a frost-risk strip. */
  renderForecast(rows, { tz = "UTC" } = {}) {
    const el = document.getElementById("chart-forecast");
    el.hidden = !rows.length;
    if (!rows.length) return;
    const chart = this._ensure("forecast", "chart-forecast");
    const fmt = createLocaleTimeFormatter(tz);
    const theme = themeColors();
    const tsMs = rows.map((row) => Date.parse(row.ts));
    const gaps = tsMs.map((ms, i) => i > 0 && ms - tsMs[i - 1] > 1.5 * 3_600_000);
    const riskColor = {
      none: cssVar("--ok"),
      low: cssVar("--cold"),
      moderate: cssVar("--warn"),
      high: cssVar("--err"),
    };
    this._setOption(chart, {
        backgroundColor: "transparent",
        animation: false,
        grid: { left: 34, right: 10, top: 10, bottom: 36 },
        tooltip: {
          trigger: "axis",
          confine: true,
          backgroundColor: theme.tooltipBg,
          borderColor: theme.tooltipBorder,
          textStyle: { color: theme.text, fontSize: 12 },
          formatter: (items) => {
            const i = tsMs.indexOf(items[0]?.value?.[0]);
            if (i < 0) return "";
            const row = rows[i];
            return [
              `<b>${fmt.short(tsMs[i])}</b>`,
              formatUnit(row.temperature_2m, 1, "°C"),
              `${t("wx.humidity")}: ${formatUnit(row.relative_humidity_2m, 0, "%")}`,
              `${t("wx.dew")}: ${formatUnit(row.dew_point_2m, 1, "°C")}`,
              `${t("wx.frost")}: ${t(`wx.${row.frost_risk}`)}`,
            ].join("<br>");
          },
        },
        xAxis: {
          type: "time",
          min: tsMs[0],
          max: tsMs[tsMs.length - 1] + 3_600_000,
          axisLabel: {
            color: theme.muted,
            fontSize: 10,
            margin: 16,
            hideOverlap: true,
            formatter: (ms) => (fmt.time(ms).startsWith("00:00") ? fmt.day(ms) : fmt.time(ms)),
          },
          axisLine: { lineStyle: { color: theme.gridLine } },
          splitLine: { show: false },
        },
        yAxis: [
          {
            type: "value",
            scale: true,
            splitNumber: 3,
            axisLabel: { color: theme.muted, fontSize: 10, formatter: (v) => `${formatAxisNumber(v)}°` },
            splitLine: { lineStyle: { color: theme.gridLine } },
          },
          { type: "value", show: false },
        ],
        series: [
          {
            type: "line",
            showSymbol: false,
            color: cssVar("--accent"),
            data: buildTimeSeriesData(tsMs, rows.map((row) => row.temperature_2m), gaps),
          },
          {
            type: "custom",
            yAxisIndex: 1,
            encode: { x: [0, 1], y: 2 },
            data: tsMs.map((ms, i) => [ms, ms + 3_600_000, 0, i]),
            renderItem: (params, api) => {
              const x0 = api.coord([api.value(0), 0])[0];
              const x1 = api.coord([api.value(1), 0])[0];
              return {
                type: "rect",
                shape: {
                  x: x0,
                  y: params.coordSys.y + params.coordSys.height + 4,
                  width: Math.max(1, x1 - x0 - 1),
                  height: 8,
                },
                style: { fill: riskColor[rows[api.value(3)].frost_risk] ?? theme.muted },
              };
            },
          },
        ],
      });
  }

  renderRelays(telemetry, metadata, { hideConstantBits = false, tz = "UTC" } = {}) {
    const relaysChart = this._ensure("relays", "chart-relays");
    if (!relaysChart || !telemetry) return;
    const fmt = createLocaleTimeFormatter(tz);
    const theme = themeColors();
    const tsMs = (telemetry.ts || []).map((ts) => Date.parse(ts));
    const independentZoom = [
      { type: "inside", xAxisIndex: 0, filterMode: "none" },
      {
        type: "slider",
        xAxisIndex: 0,
        height: 18,
        bottom: 6,
        filterMode: "none",
        labelFormatter: (value) => fmt.short(value),
      },
    ];
    // Redrawing the same data (theme, language, bit filter) keeps the reader's zoom.
    const zoom = this._relaysSource === telemetry && relaysChart.getOption()?.dataZoom?.[0];
    if (zoom) {
      for (const item of independentZoom) Object.assign(item, { start: zoom.start, end: zoom.end });
    }
    this._relaysSource = telemetry;
    this._renderRelaysChart(relaysChart, telemetry, tsMs, metadata, {
      hideConstantBits,
      dataZoom: independentZoom,
      fmt,
      theme,
    });
  }

  _renderTempsChart(chart, telemetry, tsMs, metaBySeriesKey, ctx) {
    const { showRefrigerant, showIndoorTemp, auxHistory, dataZoom, fmt, theme, markAreaData, stateByTs } = ctx;
    const s = telemetry.series;
    const gc = telemetry.resolution === "raw" ? telemetry.gap_capped : null;

    const firstSeries = {
      id: "outlet_temp_c",
      name: labelForSeries(metaBySeriesKey, "outlet_temp_c", "Supply"),
      type: "line",
      showSymbol: false,
      lineStyle: { width: 2 },
      itemStyle: { color: PALETTE.outlet },
      data: buildTimeSeriesData(tsMs, s.outlet_temp_c, gc),
    };
    if (markAreaData.length > 0) {
      firstSeries.markArea = {
        silent: true,
        label: { show: false },
        data: markAreaData,
      };
    }

    const series = [
      firstSeries,
      {
        id: "inlet_temp_c",
        name: labelForSeries(metaBySeriesKey, "inlet_temp_c", "Return"),
        type: "line",
        showSymbol: false,
        lineStyle: { width: 2 },
        itemStyle: { color: PALETTE.inlet },
        data: buildTimeSeriesData(tsMs, s.inlet_temp_c, gc),
      },
      {
        id: "hot_water_temp_c",
        name: labelForSeries(metaBySeriesKey, "hot_water_temp_c", "DHW Tank"),
        type: "line",
        showSymbol: false,
        lineStyle: { width: 1.8 },
        itemStyle: { color: PALETTE.dhw },
        data: buildTimeSeriesData(tsMs, s.hot_water_temp_c, gc),
      },
      {
        id: "outdoor_temp_c",
        name: labelForSeries(metaBySeriesKey, "outdoor_temp_c", "Outdoor"),
        type: "line",
        showSymbol: false,
        lineStyle: { width: 1.5 },
        itemStyle: { color: PALETTE.outdoor },
        data: buildTimeSeriesData(tsMs, s.outdoor_temp_c, gc),
      },
    ];

    const indoorRawPts = [];
    const indoorGapMs = Math.max(5, (auxHistory?.bucket_minutes || 1) * 3) * 60_000;
    if (showIndoorTemp && Array.isArray(auxHistory?.points) && auxHistory.points.length > 0) {
      const indoorPts = [];
      let prevMs = null;
      for (const pt of auxHistory.points) {
        if (pt.indoor_temp_c === null || pt.indoor_temp_c === undefined) continue;
        const pMs = Date.parse(pt.ts);
        if (Number.isNaN(pMs)) continue;
        if (prevMs !== null && pMs - prevMs > indoorGapMs) {
          indoorPts.push([pMs - 1, null]);
        }
        indoorPts.push([pMs, pt.indoor_temp_c]);
        indoorRawPts.push([pMs, pt.indoor_temp_c]);
        prevMs = pMs;
      }
      if (indoorPts.length > 0) {
        const telSpanMs = tsMs.length >= 2 ? tsMs[tsMs.length - 1] - tsMs[0] : 0;
        const indoorSpanMs =
          indoorRawPts.length >= 2 ? indoorRawPts[indoorRawPts.length - 1][0] - indoorRawPts[0][0] : 0;
        const showIndoorSymbols =
          indoorRawPts.length <= 5 || (telSpanMs > 0 && indoorSpanMs < telSpanMs * 0.03);
        series.push({
          id: "aux_indoor_temp_c",
          name: t("series.indoorTemp"),
          type: "line",
          showSymbol: showIndoorSymbols,
          symbol: "circle",
          symbolSize: 6,
          lineStyle: { width: 2 },
          itemStyle: { color: PALETTE.indoor },
          data: indoorPts,
        });
      }
    }

    if (showRefrigerant) {
      series.push(
        {
          id: "coil_temp_c",
          name: labelForSeries(metaBySeriesKey, "coil_temp_c", "Outdoor Coil"),
          type: "line",
          showSymbol: false,
          lineStyle: { width: 1.3, type: "dashed" },
          itemStyle: { color: PALETTE.coil },
          data: buildTimeSeriesData(tsMs, s.coil_temp_c, gc),
        },
        {
          id: "discharge_gas_temp_c",
          name: labelForSeries(metaBySeriesKey, "discharge_gas_temp_c", "Discharge Gas"),
          type: "line",
          showSymbol: false,
          lineStyle: { width: 1.3 },
          itemStyle: { color: PALETTE.dischargeGas },
          data: buildTimeSeriesData(tsMs, s.discharge_gas_temp_c, gc),
        },
        {
          id: "suction_gas_temp_c",
          name: labelForSeries(metaBySeriesKey, "suction_gas_temp_c", "Suction Gas"),
          type: "line",
          showSymbol: false,
          lineStyle: { width: 1.3 },
          itemStyle: { color: PALETTE.suctionGas },
          data: buildTimeSeriesData(tsMs, s.suction_gas_temp_c, gc),
        },
        {
          id: "evaporation_temp_c",
          name: labelForSeries(metaBySeriesKey, "evaporation_temp_c", "Evaporation Temp"),
          type: "line",
          showSymbol: false,
          lineStyle: { width: 1.2, type: "dashed" },
          itemStyle: { color: PALETTE.evap },
          data: buildTimeSeriesData(tsMs, s.evaporation_temp_c, gc),
        }
      );
    }

    this._setOption(chart, {
        animation: false,
        tooltip: {
          trigger: "axis",
          backgroundColor: theme.tooltipBg,
          borderColor: theme.tooltipBorder,
          textStyle: { color: theme.text, fontSize: 12 },
          formatter: (params) => {
            if (!Array.isArray(params) || params.length === 0) return "";
            const tMs = params[0].value[0];
            const opState = stateByTs.get(tMs);
            const stateSuffix = opState ? ` · ${translateOperatingState(opState)}` : "";
            const lines = [`<strong>${escapeHtml(fmt.full(tMs))}${escapeHtml(stateSuffix)}</strong>`];
            let hasIndoor = false;
            for (const p of params) {
              const v = Array.isArray(p.value) ? p.value[1] : p.value;
              if (v === null || v === undefined) continue;
              if (p.seriesId === "aux_indoor_temp_c") hasIndoor = true;
              lines.push(`${p.marker}${escapeHtml(p.seriesName)}: <strong>${formatUnit(v, 1, "°C")}</strong>`);
            }
            if (!hasIndoor && showIndoorTemp && indoorRawPts.length > 0) {
              const choices = this._legendChoices.get(chart);
              if (choices?.get("aux_indoor_temp_c") !== false) {
                const nearest = findNearestPoint(indoorRawPts, tMs, indoorGapMs);
                if (nearest !== null) {
                  const dot = `<span style="display:inline-block;margin-right:4px;border-radius:10px;width:10px;height:10px;background-color:${PALETTE.indoor};"></span>`;
                  lines.push(
                    `${dot}${escapeHtml(t("series.indoorTemp"))}: <strong>${formatUnit(nearest[1], 1, "°C")}</strong>`
                  );
                }
              }
            }
            return lines.join("<br>");
          },
        },
        legend: {
          type: "scroll",
          top: 0,
          textStyle: { color: theme.muted, fontSize: 11 },
        },
        grid: overviewGrid(chart, 48),
        xAxis: {
          type: "time",
          axisLabel: { color: theme.muted, hideOverlap: true, formatter: (v) => fmt.short(v) },
          splitLine: { show: false },
        },
        yAxis: {
          type: "value",
          name: "°C",
          nameTextStyle: { color: theme.muted },
          axisLabel: { color: theme.muted, formatter: (v) => formatAxisNumber(v, 1) },
          splitLine: { lineStyle: { color: theme.gridLine } },
        },
        dataZoom,
        series,
      });
  }

  _renderDeltaTChart(chart, telemetry, tsMs, ctx) {
    const { dataZoom, fmt, theme, markAreaData, stateByTs } = ctx;
    const s = telemetry.series;
    const gc = telemetry.resolution === "raw" ? telemetry.gap_capped : null;

    const deltaTName = t("series.deltaT");
    const b8MinusB2Name = t("series.b8MinusB2");

    const dtSeries = {
      name: deltaTName,
      type: "line",
      showSymbol: false,
      lineStyle: { width: 1.8 },
      itemStyle: { color: PALETTE.deltaT },
      data: buildTimeSeriesData(tsMs, s.delta_t_c, gc),
      markLine: {
        silent: true,
        symbol: "none",
        lineStyle: { type: "dashed", color: theme.muted, width: 1 },
        label: { show: false },
        data: [{ yAxis: 0 }],
      },
    };
    if (markAreaData.length > 0) {
      dtSeries.markArea = {
        silent: true,
        label: { show: false },
        data: markAreaData,
      };
    }

    this._setOption(chart, {
        animation: false,
        tooltip: {
          trigger: "axis",
          backgroundColor: theme.tooltipBg,
          borderColor: theme.tooltipBorder,
          textStyle: { color: theme.text, fontSize: 12 },
          formatter: (params) => {
            if (!Array.isArray(params) || params.length === 0) return "";
            const tMs = params[0].value[0];
            const opState = stateByTs.get(tMs);
            const stateSuffix = opState ? ` · ${translateOperatingState(opState)}` : "";
            const lines = [`<strong>${escapeHtml(fmt.full(tMs))}${escapeHtml(stateSuffix)}</strong>`];
            for (const p of params) {
              const v = Array.isArray(p.value) ? p.value[1] : p.value;
              if (v === null || v === undefined) continue;
              lines.push(`${p.marker}${escapeHtml(p.seriesName)}: <strong>${formatUnit(v, 1, "K")}</strong>`);
            }
            return lines.join("<br>");
          },
        },
        legend: {
          type: "scroll",
          top: 0,
          selected: { [b8MinusB2Name]: false },
          textStyle: { color: theme.muted, fontSize: 11 },
        },
        grid: overviewGrid(chart, 40),
        xAxis: {
          type: "time",
          axisLabel: { color: theme.muted, hideOverlap: true, formatter: (v) => fmt.short(v) },
          splitLine: { show: false },
        },
        yAxis: {
          type: "value",
          name: "K",
          nameTextStyle: { color: theme.muted },
          axisLabel: { color: theme.muted, formatter: (v) => formatAxisNumber(v, 1) },
          splitLine: { lineStyle: { color: theme.gridLine } },
        },
        dataZoom,
        series: [
          dtSeries,
          {
            name: b8MinusB2Name,
            type: "line",
            showSymbol: false,
            lineStyle: { width: 1.3, type: "dotted" },
            itemStyle: { color: PALETTE.bleed },
            data: buildTimeSeriesData(tsMs, s.dhw_minus_outlet_c, gc),
          },
        ],
      });
  }

  _renderPowerChart(chart, telemetry, tsMs, metaBySeriesKey, ctx) {
    const { dataZoom, fmt, theme } = ctx;
    const s = telemetry.series;
    const gc = telemetry.resolution === "raw" ? telemetry.gap_capped : null;

    const series = [
      {
        name: t("series.compressor", { model: telemetry.model.toUpperCase() }),
        type: "line",
        stack: "power",
        showSymbol: false,
        lineStyle: { width: 1.5 },
        areaStyle: { opacity: 0.35 },
        itemStyle: { color: PALETTE.comp },
        data: buildTimeSeriesData(tsMs, s.power_comp_w, gc),
      },
      {
        name: t("series.fan"),
        type: "line",
        stack: "power",
        showSymbol: false,
        lineStyle: { width: 1 },
        areaStyle: { opacity: 0.35 },
        itemStyle: { color: PALETTE.fan },
        data: buildTimeSeriesData(tsMs, s.power_fan_w, gc),
      },
      {
        name: t("series.pump"),
        type: "line",
        stack: "power",
        showSymbol: false,
        lineStyle: { width: 1 },
        areaStyle: { opacity: 0.35 },
        itemStyle: { color: PALETTE.pump },
        data: buildTimeSeriesData(tsMs, s.power_pump_w, gc),
      },
      {
        name: t("series.heaters"),
        type: "line",
        stack: "power",
        showSymbol: false,
        lineStyle: { width: 1 },
        areaStyle: { opacity: 0.45 },
        itemStyle: { color: PALETTE.heaters },
        data: buildTimeSeriesData(tsMs, s.power_heaters_w, gc),
      },
      {
        name: t("series.standby"),
        type: "line",
        stack: "power",
        showSymbol: false,
        lineStyle: { width: 1 },
        areaStyle: { opacity: 0.3 },
        itemStyle: { color: PALETTE.standby },
        data: buildTimeSeriesData(tsMs, s.power_standby_w, gc),
      },
      {
        name: labelForSeries(metaBySeriesKey, "comp_act_speed_rps", "Comp Speed (rps)"),
        type: "line",
        yAxisIndex: 1,
        showSymbol: false,
        lineStyle: { width: 1.8 },
        itemStyle: { color: PALETTE.rps },
        data: buildTimeSeriesData(tsMs, s.comp_act_speed_rps, gc),
      },
    ];

    const legendSelected = {};
    if (telemetry.resolution === "raw" && Array.isArray(s.unit_status_candidate)) {
      const unitStatusName = labelForSeries(
        metaBySeriesKey,
        "unit_status_candidate",
        "Unit Status"
      );
      legendSelected[unitStatusName] = false;
      series.push({
        name: unitStatusName,
        type: "line",
        step: "end",
        yAxisIndex: 1,
        showSymbol: false,
        lineStyle: { width: 1.3, type: "dashed" },
        itemStyle: { color: PALETTE.status },
        data: buildTimeSeriesData(tsMs, s.unit_status_candidate, gc),
      });
    }

    this._setOption(chart, {
        animation: false,
        tooltip: {
          trigger: "axis",
          backgroundColor: theme.tooltipBg,
          borderColor: theme.tooltipBorder,
          textStyle: { color: theme.text, fontSize: 12 },
          formatter: (params) => {
            if (!Array.isArray(params) || params.length === 0) return "";
            const tMs = params[0].value[0];
            const lines = [`<strong>${escapeHtml(fmt.full(tMs))}</strong>`];
            let sumW = 0;
            let hasPower = false;
            for (const p of params) {
              const v = Array.isArray(p.value) ? p.value[1] : p.value;
              if (v === null || v === undefined) continue;
              const isPower = p.seriesIndex <= 4;
              if (isPower) {
                sumW += Number(v);
                hasPower = true;
              }
              const unit = isPower ? "W" : "";
              lines.push(
                `${p.marker}${escapeHtml(p.seriesName)}: <strong>${formatUnit(v, isPower ? 0 : 1, unit)}</strong>`
              );
            }
            if (hasPower) {
              lines.push(`<strong>${escapeHtml(t("series.total"))}: ${formatUnit(sumW, 0, "W")}</strong>`);
            }
            return lines.join("<br>");
          },
        },
        legend: {
          type: "scroll",
          top: 0,
          selected: legendSelected,
          textStyle: { color: theme.muted, fontSize: 11 },
        },
        grid: overviewGrid(chart, 52),
        xAxis: {
          type: "time",
          axisLabel: { color: theme.muted, hideOverlap: true, formatter: (v) => fmt.short(v) },
          splitLine: { show: false },
        },
        yAxis: [
          {
            type: "value",
            name: "W",
            min: 0,
            nameTextStyle: { color: theme.muted },
            axisLabel: { color: theme.muted, formatter: (v) => formatAxisNumber(v, 0) },
            splitLine: { lineStyle: { color: theme.gridLine } },
          },
          {
            type: "value",
            name: t("series.rpsStatusAxis"),
            min: 0,
            nameTextStyle: { color: theme.muted },
            axisLabel: { color: theme.muted, formatter: (v) => formatAxisNumber(v, 1) },
            splitLine: { show: false },
          },
        ],
        dataZoom,
        series,
      });
  }

  _renderRelaysChart(chart, telemetry, tsMs, metadata, ctx) {
    const { hideConstantBits, dataZoom, fmt, theme } = ctx;
    const relays = telemetry.relays || { mode: "stepped", bits: {} };
    const fc02Meta = metadata?.fc02_bits || [];
    const gc = telemetry.resolution === "raw" ? telemetry.gap_capped : null;

    // Filter bits dynamically from /api/v1/metadata
    const visibleBits = [];
    for (const bit of fc02Meta) {
      const entry = relays.bits?.[bit.key];
      if (!entry) continue;
      const arr = relays.mode === "stepped" ? entry.values : entry.duty_pct;
      if (!Array.isArray(arr) || arr.length === 0) continue;
      const nonNull = arr.filter((v) => v !== null && v !== undefined);
      if (nonNull.length === 0) continue;
      if (hideConstantBits) {
        const first = nonNull[0];
        const allSame = nonNull.every((v) => v === first);
        if (allSame) continue;
      }
      visibleBits.push({ bit, entry });
    }

    if (visibleBits.length === 0) {
      this._setOption(chart, {
          animation: false,
          title: {
            text: hideConstantBits ? t("series.emptyRelaysConst") : t("series.emptyRelays"),
            left: "center",
            top: "middle",
            textStyle: { color: theme.muted, fontSize: 13, fontWeight: "normal" },
          },
          xAxis: { type: "time", show: false },
          yAxis: { type: "value", show: false },
          series: [],
        });
      return;
    }

    if (relays.mode === "stepped") {
      // Stacked stepped 0/1 tracks separated vertically by 1.35 units per bit
      const trackStep = 1.35;
      const trackLabels = visibleBits.map(({ bit }) => translateFc02Label(bit));
      const series = visibleBits.map(({ bit, entry }, idx) => {
        const base = idx * trackStep;
        const shifted = entry.values.map((v) =>
          v === null || v === undefined ? null : base + (v ? 0.85 : 0.0)
        );
        return {
          id: bit.key,
          name: trackLabels[idx],
          type: "line",
          step: "end",
          showSymbol: false,
          lineStyle: { width: 1.8 },
          data: buildTimeSeriesData(tsMs, shifted, gc),
          _rawBase: base,
        };
      });

      this._setOption(chart, {
          animation: false,
          title: { show: false },
          tooltip: {
            trigger: "axis",
            backgroundColor: theme.tooltipBg,
            borderColor: theme.tooltipBorder,
            textStyle: { color: theme.text, fontSize: 12 },
            formatter: (params) => {
              if (!Array.isArray(params) || params.length === 0) return "";
              const tMs = params[0].value[0];
              const lines = [`<strong>${escapeHtml(fmt.full(tMs))}</strong>`];
              for (const p of params) {
                const v = Array.isArray(p.value) ? p.value[1] : p.value;
                if (v === null || v === undefined) continue;
                const base = p.seriesIndex * trackStep;
                const isOn = v - base > 0.4;
                lines.push(
                  `${p.marker}${escapeHtml(p.seriesName)}: <strong>${escapeHtml(
                    isOn ? t("series.onVal") : t("series.offVal")
                  )}</strong>`
                );
              }
              return lines.join("<br>");
            },
          },
          legend: { show: false },
          grid: { left: 12, right: 20, top: 14, bottom: 44, containLabel: true },
          xAxis: {
            type: "time",
            axisLabel: { color: theme.muted, hideOverlap: true, formatter: (v) => fmt.short(v) },
            splitLine: { show: false },
          },
          yAxis: {
            type: "value",
            min: -0.2,
            max: visibleBits.length * trackStep,
            interval: trackStep,
            axisLabel: {
              color: theme.muted,
              fontSize: 10,
              margin: 8,
              width: chart.getWidth() < 480 ? 115 : 190,
              overflow: "truncate",
              formatter: (val) => {
                const idx = Math.round(val / trackStep);
                return trackLabels[idx] || "";
              },
            },
            splitLine: { lineStyle: { color: theme.gridLine } },
          },
          dataZoom,
          series,
        });
      return;
    }

    // Duty-cycle % bar chart for 7d / 30d / 90d / Season
    const sampleCountsByTs = new Map();
    const bucketCounts = Array.isArray(telemetry.bucket_sample_counts)
      ? telemetry.bucket_sample_counts
      : [];
    for (let i = 0; i < tsMs.length; i += 1) {
      sampleCountsByTs.set(tsMs[i], bucketCounts[i] ?? null);
    }

    const anyActiveLookup = new Map();
    const series = visibleBits.map(({ bit, entry }) => {
      const displayName = translateFc02Label(bit);
      const mapByTs = new Map();
      const data = tsMs.map((ts, i) => {
        mapByTs.set(ts, Boolean(entry.any_active?.[i]));
        const pct = entry.duty_pct[i];
        return [ts, pct === undefined ? null : pct];
      });
      anyActiveLookup.set(displayName, mapByTs);
      return {
        id: bit.key,
        name: displayName,
        type: "bar",
        barMaxWidth: 18,
        data,
      };
    });

    this._setOption(chart, {
        animation: false,
        title: { show: false },
        tooltip: {
          trigger: "axis",
          axisPointer: { type: "shadow" },
          backgroundColor: theme.tooltipBg,
          borderColor: theme.tooltipBorder,
          textStyle: { color: theme.text, fontSize: 12 },
          formatter: (params) => {
            if (!Array.isArray(params) || params.length === 0) return "";
            const tMs = params[0].value[0];
            const nSamples = sampleCountsByTs.get(tMs);
            const sampleHeader =
              nSamples !== null && nSamples !== undefined
                ? ` <span style="opacity:0.75">(${escapeHtml(
                    `${nSamples} ${pluralize(nSamples, PLURALS.sample)}`
                  )})</span>`
                : "";
            const lines = [`<strong>${escapeHtml(fmt.full(tMs))}</strong>${sampleHeader}`];
            for (const p of params) {
              const v = Array.isArray(p.value) ? p.value[1] : p.value;
              if (v === null || v === undefined) continue;
              const anyAct = anyActiveLookup.get(p.seriesName)?.get(tMs) === true;
              const badge = anyAct ? t("series.anyActiveBadge") : "";
              lines.push(
                `${p.marker}${escapeHtml(p.seriesName)}: <strong>${escapeHtml(
                  t("series.pctValidSamples", { pct: formatNumber(v, 1) })
                )}</strong>${escapeHtml(badge)}`
              );
            }
            return lines.join("<br>");
          },
        },
        legend: {
          type: "scroll",
          top: 0,
          textStyle: { color: theme.muted, fontSize: 11 },
        },
        grid: { left: 50, right: 20, top: 52, bottom: 44 },
        xAxis: {
          type: "time",
          axisLabel: { color: theme.muted, hideOverlap: true, formatter: (v) => fmt.short(v) },
          splitLine: { show: false },
        },
        yAxis: {
          type: "value",
          name: t("series.dutyAxis"),
          min: 0,
          max: 100,
          nameTextStyle: { color: theme.muted },
          axisLabel: { color: theme.muted, formatter: (v) => formatAxisNumber(v, 0) },
          splitLine: { lineStyle: { color: theme.gridLine } },
        },
        dataZoom,
        series,
      });
  }

  renderEnergy(energy, { tz = "UTC" } = {}) {
    const chart = this._ensure("energy", "chart-energy");
    if (!chart) return;
    const fmt = createLocaleTimeFormatter(tz);
    const theme = themeColors();
    const buckets = energy.buckets || [];

    if (buckets.length === 0) {
      this._setOption(chart, {
          animation: false,
          title: {
            text: t("series.emptyEnergy"),
            left: "center",
            top: "middle",
            textStyle: { color: theme.muted, fontSize: 13, fontWeight: "normal" },
          },
          xAxis: { type: "category", show: false },
          yAxis: { type: "value", show: false },
          series: [],
        });
      return;
    }

    const isDaily = energy.bucket === "1d";
    const labels = buckets.map((b) =>
      isDaily ? fmt.day(Date.parse(b.bucket_start)) : fmt.short(Date.parse(b.bucket_start))
    );
    const useVi = energy.model === "vi";
    const comp = buckets.map((b) =>
      Number((useVi ? b.energy.comp_kwh_vi : b.energy.comp_kwh_direct).toFixed(3))
    );
    const fan = buckets.map((b) => Number(b.energy.fan_kwh.toFixed(3)));
    const pump = buckets.map((b) => Number(b.energy.pump_kwh.toFixed(3)));
    const heaters = buckets.map((b) =>
      Number(
        (
          b.energy.chassis_heater_kwh +
          b.energy.crank_heater_kwh +
          b.energy.backup_heater_kwh
        ).toFixed(3)
      )
    );
    const standby = buckets.map((b) => Number(b.energy.standby_kwh.toFixed(3)));
    const coverage = buckets.map((b) => Number(b.coverage_pct.toFixed(1)));

    const coverageSeriesName = `${t("series.coverage")} (%)`;

    this._setOption(chart, {
        animation: false,
        title: { show: false },
        tooltip: {
          trigger: "axis",
          axisPointer: { type: "shadow" },
          backgroundColor: theme.tooltipBg,
          borderColor: theme.tooltipBorder,
          textStyle: { color: theme.text, fontSize: 12 },
          formatter: (params) => {
            if (!Array.isArray(params) || params.length === 0) return "";
            const idx = params[0].dataIndex;
            const b = buckets[idx];
            const total = useVi ? b.energy.total_kwh_vi : b.energy.total_kwh_direct;
            const lines = [
              `<strong>${escapeHtml(labels[idx])}</strong>`,
              `${escapeHtml(t("series.total"))}: <strong>${formatUnit(total, 3, "kWh")}</strong>`,
              `${escapeHtml(t("series.coverage"))}: <strong>${formatUnit(b.coverage_pct, 1, "%")}</strong> (${formatUnit(b.valid_hours, 2, "h")})`,
              `${escapeHtml(t("series.gaps"))}: <strong>${b.gap_capped_count}</strong>`,
            ];
            for (const p of params) {
              if (p.seriesIndex === 5) continue;
              lines.push(
                `${p.marker}${escapeHtml(p.seriesName)}: <strong>${formatUnit(p.value, 3, "kWh")}</strong>`
              );
            }
            return lines.join("<br>");
          },
        },
        legend: {
          type: "scroll",
          top: 0,
          textStyle: { color: theme.muted, fontSize: 11 },
        },
        grid: { left: 52, right: 52, top: 52, bottom: 52 },
        xAxis: {
          type: "category",
          data: labels,
          axisLabel: { color: theme.muted, rotate: labels.length > 16 ? 30 : 0 },
        },
        yAxis: [
          {
            type: "value",
            name: "kWh",
            nameTextStyle: { color: theme.muted },
            axisLabel: { color: theme.muted, formatter: (v) => formatAxisNumber(v, 2) },
            splitLine: { lineStyle: { color: theme.gridLine } },
          },
          {
            type: "value",
            name: t("series.covAxis"),
            min: 0,
            max: 100,
            nameTextStyle: { color: theme.muted },
            axisLabel: { color: theme.muted, formatter: (v) => formatAxisNumber(v, 0) },
            splitLine: { show: false },
          },
        ],
        series: [
          {
            name: t("series.compressor", { model: energy.model.toUpperCase() }),
            type: "bar",
            stack: "kwh",
            itemStyle: { color: PALETTE.comp },
            data: comp,
          },
          { name: t("series.fan"), type: "bar", stack: "kwh", itemStyle: { color: PALETTE.fan }, data: fan },
          { name: t("series.pump"), type: "bar", stack: "kwh", itemStyle: { color: PALETTE.pump }, data: pump },
          { name: t("series.heaters"), type: "bar", stack: "kwh", itemStyle: { color: PALETTE.heaters }, data: heaters },
          { name: t("series.standby"), type: "bar", stack: "kwh", itemStyle: { color: PALETTE.standby }, data: standby },
          {
            name: coverageSeriesName,
            type: "line",
            yAxisIndex: 1,
            showSymbol: buckets.length <= 45,
            lineStyle: { width: 1.6, type: "dashed" },
            itemStyle: { color: PALETTE.coverage },
            data: coverage,
          },
        ],
      });
  }

  renderActivePowerVsOutdoor(profile, { tz = "UTC" } = {}) {
    const chart = this._ensure("activePower", "chart-active-power");
    if (!chart) return;
    const fmt = createLocaleTimeFormatter(tz);
    const theme = themeColors();
    const points = profile?.active_power || [];

    if (points.length === 0) {
      this._setOption(chart, {
          animation: false,
          title: {
            text: t("series.emptyActivePower"),
            left: "center",
            top: "middle",
            textStyle: { color: theme.muted, fontSize: 13, fontWeight: "normal" },
          },
          xAxis: { type: "value", show: false },
          yAxis: { type: "value", show: false },
          series: [],
        });
      return;
    }

    let minB1 = Infinity;
    let maxB1 = -Infinity;
    const data = points.map((p) => {
      const b1 =
        p.avg_inlet_temp_c !== null && p.avg_inlet_temp_c !== undefined
          ? Number(p.avg_inlet_temp_c)
          : null;
      if (b1 !== null) {
        if (b1 < minB1) minB1 = b1;
        if (b1 > maxB1) maxB1 = b1;
      }
      return {
        value: [
          Number(p.clean_outdoor_temp_c),
          Number(p.avg_total_kw),
          b1 !== null ? b1 : 25,
        ],
        meta: {
          label: fmt.short(Date.parse(p.bucket_start)),
          compKw: Number(p.avg_comp_kw),
          b1,
          rps: p.avg_comp_speed_rps,
          sampleCount: p.sample_count,
        },
      };
    });

    if (!Number.isFinite(minB1) || !Number.isFinite(maxB1)) {
      minB1 = 20;
      maxB1 = 32;
    } else if (maxB1 - minB1 < 2.0) {
      const mid = (minB1 + maxB1) / 2;
      minB1 = Math.floor(mid - 2);
      maxB1 = Math.ceil(mid + 2);
    } else {
      minB1 = Math.floor(minB1);
      maxB1 = Math.ceil(maxB1);
    }

    const modelLabel = (profile?.model || "vi").toUpperCase();
    this._setOption(chart, {
        animation: false,
        title: { show: false },
        visualMap: {
          type: "continuous",
          dimension: 2,
          min: minB1,
          max: maxB1,
          orient: "horizontal",
          left: "center",
          top: 0,
          itemWidth: 10,
          itemHeight: 110,
          text: [t("series.visualMapWarm"), t("series.visualMapCold")],
          textStyle: { color: theme.muted, fontSize: 10 },
          inRange: {
            color: [PALETTE.inlet, PALETTE.fan, PALETTE.heaters, PALETTE.outlet],
          },
          calculable: false,
        },
        tooltip: {
          trigger: "item",
          backgroundColor: theme.tooltipBg,
          borderColor: theme.tooltipBorder,
          textStyle: { color: theme.text, fontSize: 12 },
          formatter: (param) => {
            if (!param || !param.data || !param.data.meta) return "";
            const [b3, totalKw] = param.data.value;
            const m = param.data.meta;
            return [
              `<strong>${escapeHtml(m.label)}</strong>`,
              `${escapeHtml(t("series.ttTotalPower"))}: <strong>${formatUnit(totalKw, 2, "kW")}</strong> (${modelLabel})`,
              `${escapeHtml(t("series.ttCompressor"))}: <strong>${formatUnit(m.compKw, 2, "kW")}</strong>`,
              `${escapeHtml(t("series.ttCleanB3"))}: <strong>${formatUnit(b3, 1, "°C")}</strong> · ${escapeHtml(t("series.ttReturnB1"))}: <strong>${formatUnit(m.b1, 1, "°C")}</strong>`,
              `${escapeHtml(t("series.ttCompSpeed"))}: <strong>${formatUnit(m.rps, 1, "rps")}</strong> · ${escapeHtml(t("series.ttSamples"))}: <strong>${m.sampleCount} ${escapeHtml(pluralize(m.sampleCount, PLURALS.sample))}</strong>`,
            ].join("<br>");
          },
        },
        grid: { left: 54, right: 24, top: 48, bottom: 48 },
        xAxis: {
          type: "value",
          scale: true,
          name: t("series.cleanB3Axis"),
          nameLocation: "middle",
          nameGap: 28,
          nameTextStyle: { color: theme.muted },
          axisLabel: { color: theme.muted, formatter: (v) => formatAxisNumber(v, 1) },
          splitLine: { lineStyle: { color: theme.gridLine } },
        },
        yAxis: {
          type: "value",
          min: 0,
          name: t("series.activePowerAxis"),
          nameTextStyle: { color: theme.muted, align: "left", padding: [0, 0, 0, -28] },
          axisLabel: { color: theme.muted, formatter: (v) => formatAxisNumber(v, 2) },
          splitLine: { lineStyle: { color: theme.gridLine } },
        },
        series: [
          {
            name: t("series.activeHeating"),
            type: "scatter",
            symbolSize: 8,
            itemStyle: { opacity: 0.85 },
            data,
          },
        ],
      });
  }

  renderDailyEnergySignature(profile, { tz = "UTC", metric = "total" } = {}) {
    const chart = this._ensure("dailySignature", "chart-daily-signature");
    if (!chart) return { fit: null, completeCount: 0, spreadC: 0 };
    const fmt = createLocaleTimeFormatter(tz);
    const theme = themeColors();
    const days = (profile?.daily_signature || []).filter(
      (d) => d.clean_outdoor_temp_c !== null && d.clean_outdoor_temp_c !== undefined
    );

    if (days.length === 0) {
      this._setOption(chart, {
          animation: false,
          title: {
            text: t("series.emptyDailySig"),
            left: "center",
            top: "middle",
            textStyle: { color: theme.muted, fontSize: 13, fontWeight: "normal" },
          },
          xAxis: { type: "value", show: false },
          yAxis: { type: "value", show: false },
          series: [],
        });
      return { fit: null, completeCount: 0, spreadC: 0 };
    }

    const useComp = metric === "comp";
    const buckets = {
      d0: [],
      d12: [],
      d35: [],
      d6p: [],
      partial: [],
    };
    const completePairs = [];
    let minB3 = Infinity;
    let maxB3 = -Infinity;

    for (const d of days) {
      const b3 = Number(d.clean_outdoor_temp_c);
      const totalKwh = Number(d.total_kwh);
      const compKwh = Number(d.comp_kwh);
      const yVal = useComp ? compKwh : totalKwh;
      const item = {
        value: [b3, yVal],
        meta: {
          day: fmt.day(Date.parse(d.day_start)),
          totalKwh,
          compKwh,
          runH: Number(d.comp_run_hours || 0),
          defrostCount: Number(d.defrost_count || 0),
          defrostMin: Number(d.defrost_minutes || 0),
          covPct: Number(d.coverage_pct || 0),
        },
      };
      if (d.is_complete) {
        completePairs.push([b3, yVal]);
        if (b3 < minB3) minB3 = b3;
        if (b3 > maxB3) maxB3 = b3;
        if (d.defrost_count === 0) {
          buckets.d0.push(item);
        } else if (d.defrost_count <= 2) {
          buckets.d12.push(item);
        } else if (d.defrost_count <= 5) {
          buckets.d35.push(item);
        } else {
          buckets.d6p.push(item);
        }
      } else {
        buckets.partial.push(item);
      }
    }

    const completeCount = completePairs.length;
    const spreadC = completeCount >= 2 ? maxB3 - minB3 : 0;
    const fit = computeLinearFit(completePairs, { minPoints: 5, minSpread: 4.0 });

    const series = [
      {
        name: t("series.defrost0"),
        type: "scatter",
        symbolSize: 10,
        itemStyle: { color: PALETTE.comp, opacity: 0.9 },
        data: buckets.d0,
      },
      {
        name: t("series.defrost12"),
        type: "scatter",
        symbolSize: 10,
        itemStyle: { color: PALETTE.fan, opacity: 0.9 },
        data: buckets.d12,
      },
      {
        name: t("series.defrost35"),
        type: "scatter",
        symbolSize: 10,
        itemStyle: { color: PALETTE.heaters, opacity: 0.9 },
        data: buckets.d35,
      },
      {
        name: t("series.defrost6p"),
        type: "scatter",
        symbolSize: 10,
        itemStyle: { color: PALETTE.rps, opacity: 0.9 },
        data: buckets.d6p,
      },
      {
        name: t("series.partialDay"),
        type: "scatter",
        symbolSize: 8,
        itemStyle: {
          color: "transparent",
          borderColor: PALETTE.standby,
          borderWidth: 1.8,
        },
        data: buckets.partial,
      },
    ];

    if (fit) {
      series.push({
        name: t("series.linearFit"),
        type: "line",
        showSymbol: false,
        silent: true,
        lineStyle: { width: 1.8, type: "dashed", color: PALETTE.dischP },
        itemStyle: { color: PALETTE.dischP },
        data: [
          [fit.minX, Math.max(0, fit.slope * fit.minX + fit.intercept)],
          [fit.maxX, Math.max(0, fit.slope * fit.maxX + fit.intercept)],
        ],
      });
    }

    const modelLabel = (profile?.model || "vi").toUpperCase();
    this._setOption(chart, {
        animation: false,
        title: { show: false },
        tooltip: {
          trigger: "item",
          backgroundColor: theme.tooltipBg,
          borderColor: theme.tooltipBorder,
          textStyle: { color: theme.text, fontSize: 12 },
          formatter: (param) => {
            if (!param || !param.data || !param.data.meta) return "";
            const [b3] = param.data.value;
            const m = param.data.meta;
            return [
              `<strong>${escapeHtml(m.day)}</strong> (${modelLabel})`,
              `${escapeHtml(t("series.total"))}: <strong>${formatUnit(m.totalKwh, 2, "kWh")}</strong> · ${escapeHtml(t("series.ttCompressor"))}: <strong>${formatUnit(m.compKwh, 2, "kWh")}</strong>`,
              `${escapeHtml(t("series.ttCleanB3"))}: <strong>${formatUnit(b3, 1, "°C")}</strong>`,
              `${escapeHtml(t("series.ttRuntime"))}: <strong>${formatUnit(m.runH, 2, "h")}</strong>`,
              `${escapeHtml(t("series.ttDefrosts"))}: <strong>${m.defrostCount} ${escapeHtml(pluralize(m.defrostCount, PLURALS.defrost))}</strong> (${formatUnit(m.defrostMin, 1, "min")})`,
              `${escapeHtml(t("series.ttCoverage"))}: <strong>${formatUnit(m.covPct, 1, "%")}</strong>`,
            ].join("<br>");
          },
        },
        legend: {
          type: "scroll",
          top: 0,
          textStyle: { color: theme.muted, fontSize: 10 },
        },
        grid: { left: 54, right: 24, top: 54, bottom: 48 },
        xAxis: {
          type: "value",
          scale: true,
          name: t("series.cleanDailyB3Axis"),
          nameLocation: "middle",
          nameGap: 28,
          nameTextStyle: { color: theme.muted },
          axisLabel: { color: theme.muted, formatter: (v) => formatAxisNumber(v, 1) },
          splitLine: { lineStyle: { color: theme.gridLine } },
        },
        yAxis: {
          type: "value",
          min: 0,
          name: useComp ? t("series.dailyCompAxis") : t("series.dailyTotalAxis"),
          nameTextStyle: { color: theme.muted, align: "left", padding: [0, 0, 0, -28] },
          axisLabel: { color: theme.muted, formatter: (v) => formatAxisNumber(v, 1) },
          splitLine: { lineStyle: { color: theme.gridLine } },
        },
        series,
      });
    return { fit, completeCount, spreadC };
  }

  renderFouling(fouling, { tz = "UTC" } = {}) {
    const chart = this._ensure("fouling", "chart-fouling");
    if (!chart) return;
    const fmt = createLocaleTimeFormatter(tz);
    const theme = themeColors();
    const days = (fouling.days || []).map((d) => fmt.day(Date.parse(d)));

    if (days.length === 0) {
      this._setOption(chart, {
          animation: false,
          title: {
            text: t("series.emptyFouling"),
            left: "center",
            top: "middle",
            textStyle: { color: theme.muted, fontSize: 13, fontWeight: "normal" },
          },
          xAxis: { type: "category", show: false },
          yAxis: { type: "value", show: false },
          series: [],
        });
      return;
    }

    const bands = fouling.bands || [];
    const series = bands.map((band, idx) => {
      const bandData = fouling.series?.[band.id] || { median_delta_t_c: [], sample_count: [] };
      return {
        name: formatFoulingBandLabel(band),
        type: "line",
        connectNulls: false,
        symbolSize: 6,
        lineStyle: { width: 2 },
        itemStyle: { color: PALETTE.bands[idx % PALETTE.bands.length] },
        data: bandData.median_delta_t_c,
      };
    });

    series.push({
      name: t("series.avgOutdoor"),
      type: "line",
      yAxisIndex: 1,
      showSymbol: false,
      lineStyle: { width: 1.5, type: "dashed" },
      itemStyle: { color: PALETTE.outdoor },
      data: fouling.avg_outdoor_temp_c || [],
    });

    this._setOption(chart, {
        animation: false,
        title: { show: false },
        tooltip: {
          trigger: "axis",
          backgroundColor: theme.tooltipBg,
          borderColor: theme.tooltipBorder,
          textStyle: { color: theme.text, fontSize: 12 },
          formatter: (params) => {
            if (!Array.isArray(params) || params.length === 0) return "";
            const idx = params[0].dataIndex;
            const lines = [`<strong>${escapeHtml(days[idx])}</strong>`];
            for (const band of bands) {
              const bSeries = fouling.series?.[band.id];
              const med = bSeries?.median_delta_t_c?.[idx];
              const cnt = bSeries?.sample_count?.[idx] ?? 0;
              const medTxt =
                med !== null && med !== undefined
                  ? formatUnit(med, 2, "°C")
                  : t("series.maskedMin");
              lines.push(
                `${escapeHtml(formatFoulingBandLabel(band))}: <strong>${escapeHtml(medTxt)}</strong> (${cnt} ${escapeHtml(pluralize(cnt, PLURALS.sample))})`
              );
            }
            const outT = fouling.avg_outdoor_temp_c?.[idx];
            lines.push(`${escapeHtml(t("series.avgOutdoor"))}: <strong>${formatUnit(outT, 1, "°C")}</strong>`);
            return lines.join("<br>");
          },
        },
        legend: {
          type: "scroll",
          top: 0,
          textStyle: { color: theme.muted, fontSize: 11 },
        },
        grid: { left: 52, right: 52, top: 52, bottom: 48 },
        xAxis: {
          type: "category",
          data: days,
          axisLabel: { color: theme.muted, rotate: days.length > 16 ? 30 : 0 },
        },
        yAxis: [
          {
            type: "value",
            name: t("series.medianDeltaTAxis"),
            nameTextStyle: { color: theme.muted },
            axisLabel: { color: theme.muted, formatter: (v) => formatAxisNumber(v, 1) },
            splitLine: { lineStyle: { color: theme.gridLine } },
          },
          {
            type: "value",
            name: t("series.outdoorAxis"),
            nameTextStyle: { color: theme.muted },
            axisLabel: { color: theme.muted, formatter: (v) => formatAxisNumber(v, 1) },
            splitLine: { show: false },
          },
        ],
        series,
      });
  }

  renderDiagnostics(diag, { tz = "UTC" } = {}) {
    const chart = this._ensure("diagnostics", "chart-diagnostics");
    if (!chart) return;
    const fmt = createLocaleTimeFormatter(tz);
    const theme = themeColors();
    const rows = diag.series || [];

    if (rows.length === 0) {
      this._setOption(chart, {
          animation: false,
          title: {
            text: t("series.emptyDiag"),
            left: "center",
            top: "middle",
            textStyle: { color: theme.muted, fontSize: 13, fontWeight: "normal" },
          },
          xAxis: { type: "time", show: false },
          yAxis: { type: "value", show: false },
          series: [],
        });
      return;
    }

    const avgLat = rows.map((r) => [Date.parse(r.bucket_start), r.avg_latency_ms]);
    const maxLat = rows.map((r) => [Date.parse(r.bucket_start), r.max_latency_ms]);
    const retries = rows.map((r) => [Date.parse(r.bucket_start), r.recovered_retries]);
    const failed = rows.map((r) => [Date.parse(r.bucket_start), r.fast_failed]);

    this._setOption(chart, {
        animation: false,
        title: { show: false },
        tooltip: {
          trigger: "axis",
          backgroundColor: theme.tooltipBg,
          borderColor: theme.tooltipBorder,
          textStyle: { color: theme.text, fontSize: 12 },
          formatter: (params) => {
            if (!Array.isArray(params) || params.length === 0) return "";
            const tMs = params[0].value[0];
            const lines = [`<strong>${escapeHtml(fmt.full(tMs))}</strong>`];
            for (const p of params) {
              const v = Array.isArray(p.value) ? p.value[1] : p.value;
              const isMs = p.seriesIndex <= 1;
              lines.push(
                `${p.marker}${escapeHtml(p.seriesName)}: <strong>${formatUnit(v, 0, isMs ? "ms" : "")}</strong>`
              );
            }
            return lines.join("<br>");
          },
        },
        legend: {
          type: "scroll",
          top: 0,
          textStyle: { color: theme.muted, fontSize: 11 },
        },
        grid: { left: 56, right: 48, top: 52, bottom: 32 },
        xAxis: {
          type: "time",
          axisLabel: { color: theme.muted, hideOverlap: true, formatter: (v) => fmt.short(v) },
          splitLine: { show: false },
        },
        yAxis: [
          {
            type: "value",
            name: "ms",
            min: 0,
            nameTextStyle: { color: theme.muted },
            axisLabel: { color: theme.muted, formatter: (v) => formatAxisNumber(v, 0) },
            splitLine: { lineStyle: { color: theme.gridLine } },
          },
          {
            type: "value",
            name: t("series.countAxis"),
            min: 0,
            minInterval: 1,
            nameTextStyle: { color: theme.muted },
            axisLabel: { color: theme.muted, formatter: (v) => formatAxisNumber(v, 0) },
            splitLine: { show: false },
          },
        ],
        series: [
          { name: t("series.avgLatency"), type: "line", showSymbol: false, itemStyle: { color: PALETTE.latencyAvg }, data: avgLat },
          { name: t("series.maxLatency"), type: "line", showSymbol: false, lineStyle: { type: "dashed" }, itemStyle: { color: PALETTE.latencyMax }, data: maxLat },
          { name: t("series.retries"), type: "bar", yAxisIndex: 1, barMaxWidth: 14, itemStyle: { color: PALETTE.retries }, data: retries },
          { name: t("series.failedCycles"), type: "bar", yAxisIndex: 1, barMaxWidth: 14, itemStyle: { color: PALETTE.failed }, data: failed },
        ],
      });
  }

  _hideEcoDragTooltip() {
    const tip = document.getElementById("eco-curve-drag-tooltip");
    if (tip) tip.hidden = true;
  }

  _showEcoDragTooltip(px, py, idx, xVal, yVal) {
    const tip = document.getElementById("eco-curve-drag-tooltip");
    const chartEl = document.getElementById("chart-eco-curve");
    const wrapEl = document.getElementById("eco-curve-chart-wrap");
    if (!tip || !chartEl || !wrapEl) return;

    const xFmt = formatAxisNumber(xVal, 1);
    const yFmt = formatAxisNumber(yVal, 1);
    tip.textContent = `P${idx + 1} · ${xFmt} °C → ${yFmt} °C`;
    tip.hidden = false;

    const chartRect = chartEl.getBoundingClientRect();
    const wrapRect = wrapEl.getBoundingClientRect();
    const offsetX = chartRect.left - wrapRect.left + px;
    const offsetY = chartRect.top - wrapRect.top + py;
    const tipW = tip.offsetWidth || 160;
    const tipH = tip.offsetHeight || 28;
    const clampedLeft = Math.max(8, Math.min(wrapRect.width - tipW - 8, offsetX - tipW / 2));
    const top = Math.max(4, offsetY - tipH - 18);
    tip.style.transform = `translate3d(${Math.round(clampedLeft)}px, ${Math.round(top)}px, 0)`;
  }

  _snapEcoValue(val, step, anchor, minVal, maxVal) {
    const s = step > 0 ? step : 0.1;
    const decimals = String(s).includes(".") ? String(s).split(".")[1].length : 0;
    const base = Number.isFinite(anchor) ? anchor : 0;
    let snapped = base + Math.round((val - base) / s) * s;
    if (Number.isFinite(minVal)) snapped = Math.max(minVal, snapped);
    if (Number.isFinite(maxVal)) snapped = Math.min(maxVal, snapped);
    return Number(snapped.toFixed(decimals));
  }

  _syncEcoCurveGraphics() {
    const chart = this.instances.ecoCurve;
    const st = this._ecoCurveState;
    if (!chart || !st || st.isDragging) return;

    if (!st.editMode || !Array.isArray(st.points) || st.points.length === 0) {
      chart.setOption({ graphic: [] }, { replaceMerge: ["graphic"] });
      return;
    }

    const surfaceColor = cssVar("--surface");
    const color = st.color;
    const pts = st.points;
    const elements = [];

    for (let i = 0; i < pts.length; i += 1) {
      const p = pts[i];
      if (!p || p.x === null || p.y === null || (!p.canEditX && !p.canEditY)) continue;
      const pixel = chart.convertToPixel("grid", [p.x, p.y]);
      if (!Array.isArray(pixel) || !Number.isFinite(pixel[0]) || !Number.isFinite(pixel[1])) {
        continue;
      }
      const [px, py] = pixel;
      const cursor = p.canEditX && p.canEditY ? "grab" : p.canEditY ? "ns-resize" : "ew-resize";

      elements.push({
        id: `eco-handle-${i}`,
        type: "group",
        x: px,
        y: py,
        z: 100,
        draggable: true,
        cursor,
        children: [
          {
            id: `eco-hit-${i}`,
            type: "circle",
            shape: { r: 20 },
            style: { fill: "rgba(0, 0, 0, 0)" },
            cursor,
          },
          {
            id: `eco-ring-${i}`,
            type: "circle",
            shape: { r: 9 },
            style: {
              fill: color,
              stroke: surfaceColor,
              lineWidth: 2.5,
              shadowBlur: 10,
              shadowColor: color,
            },
            cursor,
          },
        ],
        onmouseover: () => {
          chart.setOption({
            graphic: [
              {
                id: `eco-ring-${i}`,
                scaleX: 1.28,
                scaleY: 1.28,
                style: { shadowBlur: 18, shadowColor: color },
              },
            ],
          });
        },
        onmouseout: () => {
          if (st.isDragging && st.draggingIdx === i) return;
          chart.setOption({
            graphic: [
              {
                id: `eco-ring-${i}`,
                scaleX: 1,
                scaleY: 1,
                style: { shadowBlur: 10, shadowColor: color },
              },
            ],
          });
        },
        ondrag: (e) => {
          if (!st.isDragging || st.draggingIdx !== i) {
            st.isDragging = true;
            st.draggingIdx = i;
            st.onDragStateChange?.(i);
          }
          const raw = chart.convertFromPixel("grid", [e.target.x, e.target.y]);
          if (!Array.isArray(raw) || !Number.isFinite(raw[0]) || !Number.isFinite(raw[1])) return;

          let nextX = p.canEditX ? raw[0] : p.x;
          let nextY = p.canEditY ? raw[1] : p.y;

          const xStep = p.xStep > 0 ? p.xStep : 0.1;
          const yStep = p.yStep > 0 ? p.yStep : 0.1;
          const xMin = Number.isFinite(p.xMin) ? p.xMin : -30;
          const xMax = Number.isFinite(p.xMax) ? p.xMax : 45;
          const yMin = Number.isFinite(p.yMin) ? p.yMin : 5;
          const yMax = Number.isFinite(p.yMax) ? p.yMax : 60;

          if (p.canEditX) {
            let lower = xMin;
            let upper = xMax;
            const preferredGap = Math.max(0.5, xStep);
            const prevX = i > 0 && pts[i - 1]?.x !== null ? pts[i - 1].x : null;
            const nextNbrX = i < pts.length - 1 && pts[i + 1]?.x !== null ? pts[i + 1].x : null;
            if (prevX !== null) lower = Math.max(lower, prevX + preferredGap);
            if (nextNbrX !== null) upper = Math.min(upper, nextNbrX - preferredGap);
            if (lower > upper) {
              lower = prevX !== null ? Math.max(xMin, prevX + xStep) : xMin;
              upper = nextNbrX !== null ? Math.min(xMax, nextNbrX - xStep) : xMax;
            }
            if (lower > upper) {
              nextX = p.x;
            } else {
              nextX = this._snapEcoValue(nextX, xStep, xMin, lower, upper);
            }
          }

          if (p.canEditY) {
            nextY = this._snapEcoValue(nextY, yStep, yMin, yMin, yMax);
          }

          p.x = nextX;
          p.y = nextY;

          const constrainedPx = chart.convertToPixel("grid", [nextX, nextY]);
          if (Array.isArray(constrainedPx)) {
            e.target.attr({ x: constrainedPx[0], y: constrainedPx[1], cursor: "grabbing" });
            this._showEcoDragTooltip(constrainedPx[0], constrainedPx[1], i, nextX, nextY);
          }

          chart.setOption({
            series: [
              {
                id: "eco-active-curve",
                data: pts
                  .filter((pt) => pt && pt.x !== null && pt.y !== null)
                  .map((pt) => ({ value: [pt.x, pt.y], pointIndex: pt.index - 1 })),
              },
            ],
          });

          st.onPointDrag?.(i, nextX, nextY, { dragging: true });
        },
        ondragend: () => {
          const finalX = p.x;
          const finalY = p.y;
          st.isDragging = false;
          st.draggingIdx = null;
          this._hideEcoDragTooltip();
          st.onDragStateChange?.(null);
          st.onPointDrag?.(i, finalX, finalY, { dragging: false });
          this._syncEcoCurveGraphics();
        },
      });
    }

    chart.setOption({ graphic: elements }, { replaceMerge: ["graphic"] });
  }

  renderEcoCurve(
    curvesSection,
    {
      tz = "UTC",
      mode = "heat",
      points = null,
      editMode = false,
      showLivePoint = true,
      preserveBounds = false,
      onPointDrag = null,
      onDragStateChange = null,
    } = {}
  ) {
    const chart = this._ensure("ecoCurve", "chart-eco-curve");
    if (!chart) return;
    const theme = themeColors();
    const fmt = createLocaleTimeFormatter(tz);

    const modeMeta = {
      heat: { labelKey: "settings.curveHeat", color: cssVar("--hot") || PALETTE.outdoor },
      cool: { labelKey: "settings.curveCool", color: cssVar("--cold") || PALETTE.inlet },
      hot_water: { labelKey: "settings.curveDhw", color: cssVar("--series-dhw") || PALETTE.dhw },
    }[mode] || { labelKey: "settings.curveHeat", color: cssVar("--hot") || PALETTE.outdoor };

    const normalizedPts = Array.isArray(points)
      ? points.map((p, idx) => ({
          index: p.index ?? idx + 1,
          x: p.x !== null && p.x !== undefined && Number.isFinite(Number(p.x)) ? Number(p.x) : null,
          y: p.y !== null && p.y !== undefined && Number.isFinite(Number(p.y)) ? Number(p.y) : null,
          canEditX: Boolean(p.canEditX),
          canEditY: Boolean(p.canEditY),
          xMin: p.xMin,
          xMax: p.xMax,
          xStep: p.xStep ?? 0.1,
          yMin: p.yMin,
          yMax: p.yMax,
          yStep: p.yStep ?? 0.1,
        }))
      : (curvesSection?.[mode] || []).map((p, idx) => ({
          index: p.index ?? idx + 1,
          x: p.x_c !== null && p.x_c !== undefined ? Number(p.x_c) : null,
          y: p.y_c !== null && p.y_c !== undefined ? Number(p.y_c) : null,
          canEditX: false,
          canEditY: false,
          xMin: -30,
          xMax: 45,
          xStep: 0.1,
          yMin: 5,
          yMax: 60,
          yStep: 0.1,
        }));

    const validPts = normalizedPts.filter((p) => p.x !== null && p.y !== null);

    if (validPts.length === 0) {
      this._ecoCurveState = null;
      this._hideEcoDragTooltip();
      this._setOption(chart, {
        animation: false,
        graphic: [],
        title: {
          text: t("settings.curveEmpty"),
          left: "center",
          top: "middle",
          textStyle: { color: theme.muted, fontSize: 13, fontWeight: "normal" },
        },
        xAxis: { type: "value", show: false },
        yAxis: { type: "value", show: false },
        series: [],
      });
      return;
    }

    const live = curvesSection?.live_operating_point || {};
    const hasLive =
      showLivePoint &&
      live.outdoor_temp_c !== null &&
      live.outdoor_temp_c !== undefined &&
      live.active_target_temp_c !== null &&
      live.active_target_temp_c !== undefined;

    const liveData = hasLive ? [[live.outdoor_temp_c, live.active_target_temp_c]] : [];
    const xs = [...validPts.map((p) => p.x), ...liveData.map((p) => p[0])];
    const ys = [...validPts.map((p) => p.y), ...liveData.map((p) => p[1])];

    let bounds;
    if (
      preserveBounds &&
      this._ecoCurveState &&
      this._ecoCurveState.mode === mode &&
      this._ecoCurveState.bounds
    ) {
      bounds = this._ecoCurveState.bounds;
    } else {
      const anyEditable = editMode && validPts.some((p) => p.canEditX || p.canEditY);
      const xSpan = Math.max(0, Math.max(...xs) - Math.min(...xs));
      const ySpan = Math.max(0, Math.max(...ys) - Math.min(...ys));
      const xPad = anyEditable ? Math.max(3, xSpan * 0.22) : Math.max(1.5, xSpan * 0.14);
      const yPad = anyEditable ? Math.max(2, ySpan * 0.25) : Math.max(0.8, ySpan * 0.2);
      bounds = {
        xMin: Math.floor(Math.min(...xs) - xPad),
        xMax: Math.ceil(Math.max(...xs) + xPad),
        yMin: Math.floor((Math.min(...ys) - yPad) * 2) / 2,
        yMax: Math.ceil((Math.max(...ys) + yPad) * 2) / 2,
      };
    }

    const curveName = t(modeMeta.labelKey);
    const series = [
      {
        id: "eco-active-curve",
        name: curveName,
        type: "line",
        smooth: false,
        symbol: "circle",
        symbolSize: editMode ? 10 : 8,
        lineStyle: { width: 2.5, color: modeMeta.color },
        itemStyle: { color: modeMeta.color },
        label: {
          show: true,
          position: "top",
          distance: editMode ? 12 : 8,
          color: theme.muted,
          fontSize: 10,
          fontFamily: theme.mono,
          formatter: (params) => `P${(params.data?.pointIndex ?? params.dataIndex) + 1}`,
        },
        data: validPts.map((pt) => ({ value: [pt.x, pt.y], pointIndex: pt.index - 1 })),
      },
    ];

    if (hasLive) {
      series.push({
        id: "eco-live-point",
        name: t("settings.curveLivePoint"),
        type: "scatter",
        symbol: "diamond",
        symbolSize: 13,
        itemStyle: {
          color: cssVar("--accent"),
          borderColor: cssVar("--surface"),
          borderWidth: 2,
        },
        z: 5,
        data: liveData,
      });
    }

    this._ecoCurveState = {
      mode,
      color: modeMeta.color,
      points: normalizedPts,
      editMode,
      bounds,
      isDragging: false,
      draggingIdx: null,
      onPointDrag,
      onDragStateChange,
    };

    this._setOption(chart, {
      animation: false,
      title: { show: false },
      tooltip: {
        trigger: "item",
        backgroundColor: theme.tooltipBg,
        borderColor: theme.tooltipBorder,
        textStyle: { color: theme.text, fontSize: 12 },
        formatter: (params) => {
          const [xVal, yVal] = Array.isArray(params.value) ? params.value : [null, null];
          if (params.seriesId === "eco-live-point") {
            const tsLine = live.ts ? `<br>${escapeHtml(fmt.full(Date.parse(live.ts)))}` : "";
            return (
              `<strong>${escapeHtml(t("settings.curveLivePoint"))}</strong>${tsLine}` +
              `<br>${escapeHtml(t("settings.curveB3Source"))}: <strong>${formatUnit(xVal, 1, "°C")}</strong>` +
              `<br>${escapeHtml(t("settings.targetShort"))}: <strong>${formatUnit(yVal, 1, "°C")}</strong>`
            );
          }
          const ptNum = (params.data?.pointIndex ?? params.dataIndex) + 1;
          return (
            `<strong>${escapeHtml(curveName)} · P${ptNum}</strong>` +
            `<br>${escapeHtml(t("settings.curveB3Source"))}: <strong>${formatUnit(xVal, 1, "°C")}</strong>` +
            `<br>${escapeHtml(t("settings.curveTargetShort"))}: <strong>${formatUnit(yVal, 1, "°C")}</strong>`
          );
        },
      },
      legend: {
        right: 10,
        top: 6,
        itemGap: 14,
        textStyle: { color: theme.muted, fontSize: 11 },
      },
      grid: { left: 56, right: 24, top: 56, bottom: 48 },
      xAxis: {
        type: "value",
        name: t("settings.curveXAxis"),
        nameLocation: "middle",
        nameGap: 28,
        min: bounds.xMin,
        max: bounds.xMax,
        nameTextStyle: { color: theme.muted, fontSize: 11 },
        axisLabel: { color: theme.muted, formatter: (v) => `${formatAxisNumber(v, 1)}°` },
        splitLine: { lineStyle: { color: theme.gridLine } },
      },
      yAxis: {
        type: "value",
        name: t("settings.curveYAxis"),
        nameGap: 16,
        min: bounds.yMin,
        max: bounds.yMax,
        axisLine: { onZero: false },
        nameTextStyle: {
          color: theme.muted,
          fontSize: 11,
          align: "left",
          padding: [0, 0, 0, -24],
        },
        axisLabel: { color: theme.muted, formatter: (v) => `${formatAxisNumber(v, 1)}°` },
        splitLine: { lineStyle: { color: theme.gridLine } },
      },
      series,
    });

    this._syncEcoCurveGraphics();
  }

  renderEnergyCalendar(report, { tz = "UTC" } = {}) {
    const chart = this._ensure("energyCalendar", "chart-energy-calendar");
    if (!chart) return;
    const theme = themeColors();
    const buckets = report?.buckets || [];
    const hasAny = buckets.some(
      (b) => b.total_kwh !== null || b.avg_outdoor_temp_c !== null
    );
    if (!report || buckets.length === 0 || !hasAny) {
      this._setOption(chart, {
        animation: false,
        title: {
          text: t("energy.calEmpty"),
          left: "center",
          top: "middle",
          textStyle: { color: theme.muted, fontSize: 13, fontWeight: "normal" },
        },
        xAxis: { type: "category", show: false, data: [] },
        yAxis: [{ type: "value", show: false }],
        series: [],
      });
      return;
    }

    const locale = getLocale();
    const isYear = report.mode === "year";
    const monthShortFmt = new Intl.DateTimeFormat(locale, { month: "short", timeZone: "UTC" });
    const monthLongFmt = new Intl.DateTimeFormat(locale, { month: "long", timeZone: "UTC" });
    const dayFmt = new Intl.DateTimeFormat(locale, {
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      timeZone: tz,
    });

    const labels = buckets.map((b) =>
      isYear
        ? monthShortFmt.format(new Date(Date.UTC(report.year, b.index - 1, 1)))
        : String(b.index)
    );
    const kwhData = buckets.map((b) => b.total_kwh);
    const tempData = buckets.map((b) => b.avg_outdoor_temp_c);
    const validTemps = tempData.filter((v) => v !== null && v !== undefined);
    const spansZero =
      validTemps.length > 0 && Math.min(...validTemps) < 0 && Math.max(...validTemps) > 0;
    const narrow = chart.getWidth() < 480;

    this._setOption(chart, {
      animation: false,
      title: { show: false },
      tooltip: {
        trigger: "axis",
        axisPointer: { type: "shadow" },
        backgroundColor: theme.tooltipBg,
        borderColor: theme.tooltipBorder,
        textStyle: { color: theme.text, fontSize: 12 },
        formatter: (params) => {
          if (!Array.isArray(params) || params.length === 0) return "";
          const idx = params[0].dataIndex;
          const b = buckets[idx];
          if (!b) return "";
          const heading = isYear
            ? `${monthLongFmt.format(new Date(Date.UTC(report.year, b.index - 1, 1)))} ${report.year}`
            : dayFmt.format(new Date(Date.parse(b.period_start)));
          const srcLabel =
            b.outdoor_temp_source === "open_meteo"
              ? t("series.tempSourceOm")
              : b.outdoor_temp_source === "b3_clean"
                ? t("series.tempSourceB3")
                : "";
          const lines = [`<strong>${escapeHtml(heading)}</strong>`];
          lines.push(
            `${params[0].marker}${escapeHtml(t("series.totalEnergy"))} (${report.model.toUpperCase()}): <strong>${formatUnit(b.total_kwh, 2, "kWh")}</strong>`
          );
          const tempMarker = params[1]?.marker || "";
          const srcSuffix = srcLabel ? ` <span style="opacity:0.75">(${escapeHtml(srcLabel)})</span>` : "";
          lines.push(
            `${tempMarker}${escapeHtml(t("series.avgOutdoor"))}: <strong>${formatUnit(b.avg_outdoor_temp_c, 1, "°C")}</strong>${srcSuffix}`
          );
          if (b.sample_count > 0) {
            lines.push(
              `${escapeHtml(t("series.ttCoverage"))}: <strong>${formatUnit(b.coverage_pct, 1, "%")}</strong>`
            );
          }
          return lines.join("<br>");
        },
      },
      legend: {
        right: 10,
        top: 2,
        textStyle: { color: theme.muted, fontSize: 11 },
      },
      grid: {
        left: narrow ? 42 : 54,
        right: narrow ? 42 : 54,
        top: narrow ? 56 : 48,
        bottom: 32,
      },
      xAxis: {
        type: "category",
        data: labels,
        axisLabel: {
          color: theme.muted,
          interval: isYear ? 0 : narrow ? 2 : 0,
        },
        splitLine: { show: false },
      },
      yAxis: [
        {
          type: "value",
          name: "kWh",
          min: 0,
          nameTextStyle: { color: theme.muted, fontSize: 11 },
          axisLabel: { color: theme.muted, formatter: (v) => formatAxisNumber(v, 1) },
          splitLine: { lineStyle: { color: theme.gridLine } },
        },
        {
          type: "value",
          name: "°C",
          nameTextStyle: { color: theme.muted, fontSize: 11 },
          axisLabel: { color: theme.muted, formatter: (v) => `${formatAxisNumber(v, 0)}°` },
          splitLine: { show: false },
        },
      ],
      series: [
        {
          id: "cal-total-kwh",
          name: t("series.totalEnergy"),
          type: "bar",
          barMaxWidth: isYear ? 34 : 20,
          itemStyle: { color: PALETTE.comp, borderRadius: [4, 4, 0, 0] },
          data: kwhData,
        },
        {
          id: "cal-avg-outdoor",
          name: t("series.avgOutdoor"),
          type: "line",
          yAxisIndex: 1,
          smooth: 0.25,
          connectNulls: false,
          symbol: "circle",
          symbolSize: isYear ? 7 : 5,
          lineStyle: { width: 2.5, color: PALETTE.outlet },
          itemStyle: { color: PALETTE.outlet },
          markLine: spansZero
            ? {
                silent: true,
                symbol: "none",
                lineStyle: { type: "dashed", color: theme.muted, opacity: 0.45 },
                label: { show: false },
                data: [{ yAxis: 0 }],
              }
            : undefined,
          data: tempData,
        },
      ],
    });
  }
}
