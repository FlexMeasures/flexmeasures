/**
 * Fast (canvas-based) chart rendering with Apache ECharts.
 *
 * This module offers an alternative to the Vega-Lite charts for users who want
 * snappier rendering and interaction on dense time series:
 * - canvas rendering (no per-mark DOM nodes)
 * - built-in LTTB downsampling per line series (`sampling: "lttb"`)
 * - mouse-wheel zoom, drag-to-pan and a range slider, synced across subplots
 *
 * It consumes the same rows as the Vega-Lite charts (the decompressed output
 * of the /chart_data endpoints): objects with `event_start` (ms epoch),
 * `event_value`, `belief_horizon` (ms), and nested `sensor` and `source`
 * objects. Layout, chart types and tooltips mirror the Vega-Lite charts:
 * - line/bar charts with centered subplot titles and "Sensor-type (unit)" y-axis titles
 * - histogram (binned values per source) and daily/weekly heatmaps
 *   (most prevalent source, diverging color scale centered at 0)
 * - compact per-point tooltips, with full belief provenance available on demand
 * - replay support (belief-time ruler), legends beside or below each subplot,
 *   and CSV/SVG/PNG export from the toolbox
 *
 * Dependencies: the global `echarts` object (loaded in base.html).
 */

import { convertToCSV } from "./data-utils.js";
import { drawingColor, themedOption } from "./chart-theme.js";
import { eventStartAfter } from "./daterange-utils.js";

// Global text style matching Vega-Lite: Poppins font, 16 px labels (Vega's FONT_SIZE = 16)
const CHART_FONT = "Poppins, sans-serif";
const FONT_SIZE = 16;

const GRID_HEIGHT = 150; // height of each subplot in px (matches the Vega-Lite subplot height)
const SIDE_GRID_GAP = 92; // vertical space between subplots (two-line x-axis labels + next title)
const TOP_OFFSET = 66; // room for the toolbox, the first subplot title and its y-axis title below it
const TITLE_RAISE = 60; // how far the centered subplot title sits above its grid (clears the y-axis title)
const TOOLBOX_TOP = TOP_OFFSET - 34; // toolbox (zoom/reset/save) row, above the first y-axis title (clear of the grid)

// Rounded stepped lines (issue: soften the 90° corners of interval sensors).
// Only applied when a series is sparse enough that its steps are actually visible;
// dense series keep sharp steps + LTTB (their corners are sub-pixel anyway).
const STEP_ROUND_MAX_POINTS = 600; // round only up to this many points per series
const STEP_ROUND_FRACTION = 0.4; // fallback cut (fraction of segment) before pixel geometry is known
const STEP_ROUND_RADIUS_PX = 6; // corner radius in *pixels*, so the arc stays circular at every zoom level

// Human-friendly time steps (ms) used to keep the x-axis grid lines equidistant
// while still getting finer as you zoom in (see refreshTimeTicks).
const TIME_STEPS_MS = [
  1e3, 2e3, 5e3, 10e3, 15e3, 30e3, // seconds
  60e3, 2 * 60e3, 5 * 60e3, 10 * 60e3, 15 * 60e3, 30 * 60e3, // minutes
  3600e3, 2 * 3600e3, 3 * 3600e3, 6 * 3600e3, 12 * 3600e3, // hours
  86400e3, 2 * 86400e3, 7 * 86400e3, 14 * 86400e3, 28 * 86400e3, // days/weeks
];

// Touch-primary devices get different pan/zoom gestures than desktop (see
// wireZoomInteractions): one-finger swipe scrolls the page, pinch zooms, double-tap
// resets. Use `(pointer: coarse)` — the PRIMARY pointer — not maxTouchPoints, so a
// desktop with a touchscreen or precision touchpad still counts as desktop (keeps
// the pre-selected marquee zoom and Ctrl+drag pan).
const IS_TOUCH =
  typeof window !== "undefined" &&
  typeof window.matchMedia === "function" &&
  window.matchMedia("(pointer: coarse)").matches;
const BOTTOM_OFFSET = 92; // room for the slider and the last two-line x-axis labels
const GRID_LEFT = 70; // room for the y-axis labels
const LEGEND_WIDTH = 220; // width of the legend column beside each subplot
// Legend geometry used to size image exports (see buildExportOption): the height
// of one entry row, the offset of a label from its column's left edge (symbol +
// gap), the gap between columns, and a cap on how wide a single label may get.
const LEGEND_ROW_HEIGHT = FONT_SIZE + 9;
const LEGEND_LABEL_OFFSET = 28;
const LEGEND_COLUMN_GAP = 20;
const LEGEND_PLOT_GAP = 12;
const MAX_EXPORT_LABEL_WIDTH = 400;

// Diverging color scale approximating Vega's "blueorange" scheme (centered at 0)
const BLUE_ORANGE = ["#2166ac", "#67a9cf", "#d1e5f0", "#f7f7f7", "#fee0b6", "#f1a340", "#b35806"];

// One chart instance per container element
const instances = {};

/* ============================== formatting ============================== */

// Width of a label in the chart font, used to size the legend column of an
// image export. Measured on a scratch canvas, since ECharts only exposes text
// metrics once a chart is rendered.
let measureContext = null;
function textWidth(text) {
  if (!measureContext) {
    measureContext = document.createElement("canvas").getContext("2d");
  }
  if (!measureContext) return 0;
  measureContext.font = FONT_SIZE + "px " + CHART_FONT;
  return measureContext.measureText(String(text == null ? "" : text)).width;
}

// Build a label for a single source. Mirrors the Vega-Lite "source_legend_label"
// transform: keep source.name visible, and only when sources share a name do we
// fall back (handled in computeSourceLabels). On its own this returns the name.
function sourceLabel(source) {
  return source.name || "source " + source.id;
}

// Compute legend labels for a set of sources, mirroring the Vega-Lite chart:
// show only source.name when names are unique, and append the shortest
// distinguishing detail (type / model / version, else the id) when they collide.
// Returns a Map keyed by source.id.
function computeSourceLabels(sources) {
  const byId = new Map();
  for (const s of sources) {
    if (s && s.id != null) byId.set(s.id, s);
  }
  const uniqueSources = Array.from(byId.values());

  const nameCount = new Map();
  for (const s of uniqueSources) {
    const name = s.name || "source " + s.id;
    nameCount.set(name, (nameCount.get(name) || 0) + 1);
  }

  const labels = new Map();
  for (const s of uniqueSources) {
    const name = s.name || "source " + s.id;
    if (nameCount.get(name) === 1) {
      labels.set(s.id, name); // unique name → just the name, as in Vega-Lite
      continue;
    }
    // Duplicate names: append the shortest available distinguishing detail.
    const detail =
      s.display_type || s.type || s.model || (s.version ? "v" + s.version : "");
    labels.set(s.id, detail ? name + " (" + detail + ")" : name + " (ID: " + s.id + ")");
  }
  return labels;
}

function capFirst(s) {
  return s ? s.charAt(0).toUpperCase() + s.slice(1) : s;
}

// "Source" key with little line samples (dotted/dashed/solid + label per type),
// mirroring the Vega-Lite charts' Source legend. Returns one ECharts graphic
// group laid out as a vertical column ("Source" title, then one row per source
// type) placed at the bottom-left, exactly as the Vega-Lite charts render it.
const SOURCE_KEY_ROW_HEIGHT = 20;
// Title row + one row per source type (forecaster, scheduler, other — see
// SOURCE_KEY_ROWS below); reserve this height at the bottom for the key.
const SOURCE_KEY_HEIGHT = 24 + 3 * SOURCE_KEY_ROW_HEIGHT;

function buildSourceKey(left, top) {
  const children = [
    {
      type: "text",
      left: 0,
      top: 0,
      style: { text: "Source", font: "bold 12px sans-serif", fill: "#222" },
    },
  ];
  let y = 24;
  for (const row of SOURCE_KEY_ROWS) {
    children.push({
      type: "line",
      shape: { x1: 0, y1: y + 6, x2: 30, y2: y + 6 },
      style: { stroke: "#555", lineWidth: 1.5, lineDash: row.dash || null },
    });
    children.push({
      type: "text",
      left: 38,
      top: y,
      style: { text: row.label, fontSize: 11, fill: "#222" },
    });
    y += SOURCE_KEY_ROW_HEIGHT;
  }
  return { type: "group", left: left, top: top, children: children };
}

function escapeHtml(s) {
  return String(s == null ? "" : s).replace(
    /[&<>"]/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c])
  );
}

// Quantity formatting as in the Vega-Lite charts: space as thousands separator
function formatQuantity(value, unit) {
  const formatted = (+value.toFixed(4))
    .toLocaleString("en-US", { maximumFractionDigits: 4 })
    .replace(/,/g, " ");
  return unit ? formatted + " " + unit : formatted;
}

// Same as the Vega-Lite charts' TIME_FORMAT: "%H:%M on %A %b %e, %Y"
const DAY_NAMES = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];
const MONTH_NAMES = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

function formatFullDate(ms) {
  const d = new Date(ms);
  const pad = (n) => String(n).padStart(2, "0");
  return (
    pad(d.getHours()) + ":" + pad(d.getMinutes()) +
    " on " + DAY_NAMES[d.getDay()] + " " + MONTH_NAMES[d.getMonth()] +
    " " + d.getDate() + ", " + d.getFullYear()
  );
}

function formatDate(ms) {
  const d = new Date(ms);
  return MONTH_NAMES[d.getMonth()] + " " + d.getDate() + ", " + d.getFullYear();
}

// Port of the timedeltaFormat used by the Vega-Lite tooltips (breakpoint 4)
function formatTimedelta(ms) {
  if (typeof ms !== "number" || isNaN(ms)) {
    return "";
  }
  const Y = 1000 * 60 * 60 * 24 * 365.2425;
  const D = 1000 * 60 * 60 * 24;
  const H = 1000 * 60 * 60;
  const M = 1000 * 60;
  const S = 1000;
  const abs = Math.abs(ms);
  return abs > 4 * Y ? Math.round(ms / Y) + " years"
    : abs > 4 * D ? Math.round(ms / D) + " days"
    : abs > 4 * H ? Math.round(ms / H) + " hours"
    : abs > 4 * M ? Math.round(ms / M) + " minutes"
    : abs > 4 * S ? Math.round(ms / S) + " seconds"
    : Math.round(ms) + " milliseconds";
}

function tooltipTable(rows) {
  return (
    '<table style="font-size:12px;line-height:1.6;">' +
    rows
      .map(
        (r) =>
          '<tr><td style="color:#888;text-align:right;padding-right:12px;white-space:nowrap;">' +
          escapeHtml(r[0]) +
          '</td><td style="max-width:280px;white-space:normal;">' +
          escapeHtml(r[1]) +
          "</td></tr>"
      )
      .join("") +
    "</table>"
  );
}

/* ============================== data grouping ============================== */

function numericRows(data) {
  return (data || []).filter((row) => typeof row.event_value === "number");
}

/**
 * Group chart data rows into subplots and series (one series per
 * sensor+source combination).
 *
 * When a group spec is given (the asset's sensors_to_show structure), the
 * subplots mirror the Vega-Lite chart: one subplot per spec entry, in order,
 * each with its title and sensors. Spec entries without data still get an
 * (empty) subplot, so no chart goes missing. Rows from sensors not covered
 * by the spec — and all rows when there is no spec — are grouped by unit.
 *
 * @param {Object[]} data - Decompressed chart data rows.
 * @param {Object[]} [groupSpec] - Optional subplot structure: [{ title, "sensor-ids", "sensor-type", "y-axis" }].
 * @returns {Object[]} - List of groups: { title, units, sensorType, multiSensor, series }.
 */
export function groupData(data, groupSpec) {
  const groups = [];
  // A sensor may be configured in several subplots (sensors_to_show rows), and
  // then its data must show in each of them, as in the Vega-Lite charts.
  const groupsBySensorId = new Map(); // sensor id -> [group, ...]
  const groupByUnit = new Map(); // fallback for rows not covered by the spec

  function newGroup(title, sensorType, yAxis) {
    const group = {
      title: title,
      sensorType: sensorType || "",
      yAxis: yAxis != null ? yAxis : null, // per-sub-chart y-axis mode (PR #2244)
      units: new Set(),
      sensorNames: new Set(),
      series: new Map(),
    };
    groups.push(group);
    return group;
  }

  if (Array.isArray(groupSpec)) {
    for (const entry of groupSpec) {
      const group = newGroup(entry.title || "", entry["sensor-type"] || "", entry["y-axis"]);
      for (const sensorId of entry["sensor-ids"] || []) {
        if (!groupsBySensorId.has(sensorId)) {
          groupsBySensorId.set(sensorId, []);
        }
        groupsBySensorId.get(sensorId).push(group);
      }
    }
  }

  for (const row of numericRows(data)) {
    const sensor = row.sensor || {};
    const source = row.source || {};
    const unit = sensor.unit || row.sensor_unit || "";
    let rowGroups = groupsBySensorId.get(sensor.id);
    if (!rowGroups) {
      rowGroups = [groupByUnit.get(unit) || groupByUnit.set(unit, newGroup("", "")).get(unit)];
    }
    for (const group of rowGroups) {
      group.units.add(unit);
      group.sensorNames.add(sensor.name || "sensor " + sensor.id);
      const seriesKey = sensor.id + "|" + source.id;
      if (!group.series.has(seriesKey)) {
        group.series.set(seriesKey, {
          sensorId: sensor.id,
          sensorName: sensor.name || "sensor " + sensor.id,
          sensorDescription: sensor.description || sensor.name || "",
          sourceLabel: sourceLabel(source),
          source: source,
          unit: unit,
          // The sensor's real event resolution in seconds (0 = instantaneous),
          // as sent by Sensor.as_dict; undefined for legacy data, in which case we
          // fall back to inferring it from the event spacing.
          eventResolutionSec:
            typeof sensor.event_resolution === "number" ? sensor.event_resolution : null,
          // Only for a sensor that records per calendar day, month or year, for which the above is an average.
          calendar: sensor.calendar || null,
          points: [],
          eventStarts: [], // kept for resolution inference (not sent to ECharts)
        });
      }
      const ser = group.series.get(seriesKey);
      // Third dimension carries the belief horizon (ms) for the tooltip;
      // LTTB sampling selects original points, so it survives downsampling.
      ser.points.push([row.event_start, row.event_value, row.belief_horizon]);
      ser.eventStarts.push(row.event_start);
    }
  }

  // Mirror the Vega-Lite legend encoding:
  // - multi-sensor (asset) charts: one legend entry per sensor, labeled
  //   "sensor (asset)", with sources distinguished by line style;
  // - single-sensor (sensor page) charts: one legend entry per source.
  const uniqueSensorKeys = new Set();
  for (const group of groups) {
    for (const s of group.series.values()) {
      uniqueSensorKeys.add(s.sensorDescription || s.sensorName);
    }
  }
  const nameBySensor = uniqueSensorKeys.size > 1;

  // Source legend labels, disambiguated only when names collide (as in Vega-Lite).
  const allSources = [];
  for (const group of groups) {
    for (const s of group.series.values()) allSources.push(s.source);
  }
  const sourceLabels = computeSourceLabels(allSources);

  return groups.map((group) => {
    const series = [];
    for (const s of group.series.values()) {
      s.points.sort((a, b) => a[0] - b[0]);
      // Series sharing a name (same sensor, several sources) toggle together
      // via their shared legend entry, as in the Vega-Lite charts.
      const srcLabel =
        (s.source && sourceLabels.get(s.source.id)) || s.sourceLabel;
      s.name = nameBySensor ? s.sensorDescription || s.sensorName : srcLabel;
      s.sensorType = group.sensorType || s.sensorName;
      series.push(s);
    }
    const sensorNames = Array.from(group.sensorNames);
    return {
      title: group.title || sensorNames.join(", "),
      units: Array.from(group.units),
      sensorType: group.sensorType,
      yAxis: group.yAxis, // per-sub-chart y-axis mode (PR #2244)
      multiSensor: group.sensorNames.size > 1,
      nameBySensor: nameBySensor,
      series: series,
    };
  });
}

// Colors per sensor, matching the Vega-Lite charts' category scheme
// Vega-Lite's default categorical color scheme (tableau10), so sensor colors match the old charts
const SENSOR_COLORS = [
  "#4c78a8", "#f58518", "#e45756", "#72b7b2", "#54a24b",
  "#eeca3b", "#b279a2", "#ff9da6", "#9d755d", "#bab0ac",
];

// Line styles per source type, as in the Vega-Lite charts' "Source" legend.
// The three rows of the source key below must list these same dash patterns.
const SOURCE_KEY_ROWS = [
  { label: "forecaster", dash: [2, 3] },
  { label: "scheduler", dash: [7, 4] },
  { label: "other", dash: null }, // solid
];

function lineTypeForSource(source) {
  const type = String(source.display_type || source.type || "").toLowerCase();
  if (type.includes("forecast")) {
    return "dotted";
  }
  if (type.includes("schedul")) {
    return "dashed";
  }
  return "solid";
}

// Keep only the rows of the source with the most data (as the Vega-Lite heatmaps do)
function mostPrevalentSourceRows(rows) {
  const counts = new Map();
  for (const row of rows) {
    const sid = row.source ? row.source.id : null;
    counts.set(sid, (counts.get(sid) || 0) + 1);
  }
  let bestSid = null;
  let bestCount = -1;
  for (const [sid, count] of counts) {
    if (count > bestCount) {
      bestSid = sid;
      bestCount = count;
    }
  }
  return rows.filter((row) => (row.source ? row.source.id : null) === bestSid);
}

// Smallest positive gap between consecutive event starts (the sensor resolution).
// Accepts either raw data rows (with .event_start) or a plain array of timestamps.
function inferResolutionMs(rowsOrTimestamps) {
  const starts = Array.from(
    new Set(
      rowsOrTimestamps.map((x) => (typeof x === "number" ? x : x.event_start))
    )
  ).sort((a, b) => a - b);
  let res = Infinity;
  for (let i = 1; i < starts.length; i++) {
    const gap = starts[i] - starts[i - 1];
    if (gap > 0 && gap < res) res = gap;
  }
  if (!isFinite(res)) res = 60 * 60 * 1000;
  return Math.max(res, 60 * 1000); // at least 1 minute, to bound the number of cells
}

// The time span one bar stands for: the sensor's own event resolution,
// falling back to the event spacing for legacy data that does not carry one.
// Instantaneous sensors (resolution 0) have no width of their own, so they fall back as well.
export function barIntervalMs(series) {
  const sec = series.eventResolutionSec;
  if (typeof sec === "number" && sec > 0) return sec * 1000;
  return inferResolutionMs(series.eventStarts || []);
}

// When the event that starts at `start` ends: on the calendar for a sensor that records per calendar day, month or year,
// as these do not all last equally long, and one bar interval later otherwise.
export function eventEnd(series, start) {
  return eventStartAfter(start, 1, barIntervalMs(series), series.calendar);
}

// Match Vega-Lite (`create_line_layer` in belief_charts.py): use linear interpolation if any of a row's real sensors is instantaneous (event_resolution 0),
// otherwise use step-after.
// Only real sensors determine interpolation; fixed-value sensors (negative sensorId) always have event_resolution=0 by construction,
// and must not force a mixed row to linear (#2253).
export function isGroupInstantaneous(group) {
  const realSeries = (group.series || []).filter(
    (s) => typeof s.sensorId !== "number" || s.sensorId >= 0
  );
  return realSeries.some((s) =>
    typeof s.eventResolutionSec === "number"
      ? s.eventResolutionSec === 0
      : inferResolutionMs(s.eventStarts || []) <= 60 * 1000
  );
}

// How wide (in pixels) a bar covering `intervalMs` must be drawn on a time axis spanning `spanMs` across `gridWidthPx` pixels.
//
// ECharts derives a bar's width from the spacing between data points, which leaves it guessing when a series holds a single point:
// the bar then covers most of the window, and the axis widens to fit it (issue #2454).
// Setting the width ourselves takes that guess out of the picture.
//
// ECharts widens a bar chart's axis to keep the outermost bars inside the grid, by the width of the widest bar:
// an axis configured to span S ends up spanning S + w, with w the bar width in domain units.
// Solving w / (S + w) = barWidth / gridWidthPx for the width that makes a bar cover exactly one interval on the widened axis gives the ratio below,
// and the axis then spans exactly `spanMs + intervalMs`.
//
// A bar therefore never widens the shown range by more than its own interval, at any zoom level,
// and zooming in below one interval is bounded by that same interval rather than blowing the axis up.
export function barWidthPx(intervalMs, spanMs, gridWidthPx) {
  if (!(intervalMs > 0) || !(spanMs > 0) || !(gridWidthPx > 0)) return null;
  return Math.max(1, (gridWidthPx * intervalMs) / (spanMs + intervalMs)); // at least a pixel, so a bar never vanishes
}

// Whether any of a series' events reaches past the edges of the shown window, [window.start, window.end).
// Such an event cannot be drawn as an ECharts bar:
// a bar is centred on its x value, so it is dropped by the zoom once its middle lies outside the window,
// and the axis is widened by the width of the widest bar, which for a yearly event is a year.
// The bars of such a series are drawn over their events instead (see intervalBarSeries).
export function barsReachPastWindow(points, intervalMs, window) {
  if (!window || !isFinite(window.start) || !isFinite(window.end) || !(intervalMs > 0)) return false;
  return points.some((p) => p[0] < window.start || p[0] + intervalMs > window.end);
}

// The x-dimension that holds the end of a line segment or of a bar's event, in the data of line and interval-bar series.
// The zoom filters weakly (filterMode "weakFilter"), dropping a data item only when all of its x-dimensions lie out of view on the same side,
// so an item that spans the view is kept, where a plain point would be dropped and take the stretch it starts with it.
const SEGMENT_END_DIM = 3;

// The x-dimension that holds the start of the line segment ending at a point, in the data of line series.
const SEGMENT_START_DIM = 4;

// A line's data, each point carrying the x values of the points after and before it (see SEGMENT_END_DIM and SEGMENT_START_DIM).
// That keeps both points of a stretch that only reaches into view,
// such as the start of a yearly event that began before the window, or the points just left and right of a zoomed-in view:
// ECharts draws a line between kept points only, so a stretch needs both its ends to be drawn.
// The belief horizon stays in the third slot (rounded step corners have none).
export function withSegmentEnds(data) {
  return data.map((p, k) => [
    p[0],
    p[1],
    p.length > 2 ? p[2] : null,
    k + 1 < data.length ? data[k + 1][0] : p[0],
    k > 0 ? data[k - 1][0] : p[0],
  ]);
}

// A bar series drawn as a custom series, each bar spanning exactly the event it stands for, [start, end).
// Used when an event reaches past the window (see barsReachPastWindow), and when not all events last equally long (see eventEnd).
// Each item keeps its x value in the middle of its event, where an ECharts bar would be centred,
// so the ruler snaps to it and the tooltip reads its event back the same way (see nearestRealPoint),
// and it carries its event's start and end as further x-dimensions, which keep it through the zoom (see SEGMENT_END_DIM).
function intervalBarSeries(entry, points, endOf) {
  return Object.assign(entry, {
    type: "custom",
    itemStyle: { opacity: 0.7 },
    clip: true,
    encode: { x: [0, SEGMENT_END_DIM, SEGMENT_END_DIM + 1], y: 1 },
    data: points.map((p) => {
      const end = endOf(p[0]);
      return [(p[0] + end) / 2, p[1], p[2], p[0], end];
    }),
    renderItem: (params, api) => {
      const value = api.value(1);
      if (typeof value !== "number" || !isFinite(value)) return null;
      const from = api.coord([api.value(SEGMENT_END_DIM), value]);
      const to = api.coord([api.value(SEGMENT_END_DIM + 1), 0]);
      const shape = echarts.graphic.clipRectByRect(
        { x: from[0], y: Math.min(from[1], to[1]), width: to[0] - from[0], height: Math.abs(to[1] - from[1]) },
        { x: params.coordSys.x, y: params.coordSys.y, width: params.coordSys.width, height: params.coordSys.height }
      );
      return shape ? { type: "rect", shape: shape, style: api.style() } : null;
    },
  });
}

/* ============================== chart parts ============================== */

function yAxisTitle(sensorType, units) {
  const unitLabel = units.join(", ");
  return sensorType
    ? capFirst(sensorType) + (unitLabel ? " (" + unitLabel + ")" : "")
    : unitLabel;
}

// Port of _setup_event_value_field's y-axis handling (PR #2244) to ECharts.
// A sub-chart's `y-axis` config (from sensors_to_show) chooses how the shared
// value axis domain is picked; ECharts' `scale` flag mirrors Vega-Lite's
// scale.zero (scale:false forces zero into the domain, scale:true fits the data):
//   - undefined / "zero" (default): include zero (scale:false).
//   - "data": fit the axis to the data (scale:true).
//   - [min, max] (list): a floor domain — cover at least this range and expand
//     to fit data beyond it (min/max callbacks, like Vega-Lite's unionWith).
//   - {min, max} (object): a strict domain — hard-bound the axis to this range
//     (data outside is clipped, approximating Vega-Lite's clamp-to-edge).
//   - unit "%" with no explicit config: floor domain of [0, 105], as in Vega-Lite.
function yAxisDomainOptions(group) {
  const y = group.yAxis;
  if (y === "data") {
    return { scale: true };
  }
  if (Array.isArray(y) && y.length === 2) {
    const [lo, hi] = y;
    // Floor domain: cover at least [lo, hi], expand to the data, then round the
    // bounds to nice numbers — otherwise the axis stops exactly at the raw data
    // extent (e.g. [-2.67827, 2.79385]) instead of a tidy [-3, 3] as the "zero"
    // and "data" modes do (Vega-Lite nices its unionWith domain the same way).
    return {
      min: (v) => niceAxisBound(Math.min(v.min, lo), Math.max(v.max, hi), false),
      max: (v) => niceAxisBound(Math.min(v.min, lo), Math.max(v.max, hi), true),
    };
  }
  if (y && typeof y === "object" && typeof y.min === "number" && typeof y.max === "number") {
    return { scale: true, min: y.min, max: y.max };
  }
  if ((!y || y === "zero") && (group.units || []).includes("%")) {
    return { min: (v) => Math.min(v.min, 0), max: (v) => Math.max(v.max, 105) };
  }
  return {}; // default ("zero"): ECharts value axes include zero (scale:false)
}

// Round one end of an axis domain [lo, hi] to a nice number (down for the min, up
// for the max), aiming for ~10 intervals as Vega-Lite's default `nice` does.
function niceAxisBound(lo, hi, isMax) {
  if (!(hi > lo)) return isMax ? hi : lo; // degenerate range: leave it be
  const step = niceBinWidth(hi - lo, 10);
  return isMax ? Math.ceil(hi / step) * step : Math.floor(lo / step) * step;
}

// Turn a series' points into a step-after polyline with its right-angle corners
// cut, so a subsequent `smooth` arcs them into rounded corners. For each interior
// vertex V we drop V and insert two points a `frac` of the way along each adjacent
// segment; the straight runs between corners stay collinear (hence straight after
// smoothing), only the corners round. Values keep their [x, y] pair (the belief
// horizon in the 3rd slot is dropped — these points are visual only and the tooltip
// snaps back to the real data points).
function roundedStepData(points, frac) {
  // Build the step-after vertex list: hold each y until the next x, then jump.
  const v = [];
  for (let i = 0; i < points.length; i++) {
    if (i > 0) v.push([points[i][0], points[i - 1][1]]); // corner at the next x, old y
    v.push([points[i][0], points[i][1]]);
  }
  if (v.length <= 2) return v;
  const out = [v[0]];
  for (let k = 1; k < v.length - 1; k++) {
    const [px, py] = v[k - 1];
    const [cx, cy] = v[k];
    const [nx, ny] = v[k + 1];
    out.push([cx + frac * (px - cx), cy + frac * (py - cy)]); // cut toward previous vertex
    out.push([cx + frac * (nx - cx), cy + frac * (ny - cy)]); // cut toward next vertex
  }
  out.push(v[v.length - 1]);
  return out;
}

// One cut point next to a step corner `cur`, moved `rx`/`ry` data-units toward the
// neighbour `other` (a step segment is axis-aligned, so only its x or its y moves),
// clamped to half the segment so adjacent cuts never cross.
function stepCutPoint(cur, other, rx, ry) {
  const dx = other[0] - cur[0];
  const dy = other[1] - cur[1];
  if (Math.abs(dx) >= Math.abs(dy)) {
    const off = Math.sign(dx) * Math.min(rx, Math.abs(dx) / 2);
    return [cur[0] + off, cur[1]];
  }
  const off = Math.sign(dy) * Math.min(ry, Math.abs(dy) / 2);
  return [cur[0], cur[1] + off];
}

// Like roundedStepData, but cuts each corner a fixed number of *pixels* deep (rx/ry
// are the data-units that equal `radiusPx` along x and y at the current zoom), so
// the smoothed arcs read as circular and don't stretch horizontally when zoomed in.
function roundedStepDataPx(points, rx, ry) {
  const v = [];
  for (let i = 0; i < points.length; i++) {
    if (i > 0) v.push([points[i][0], points[i - 1][1]]);
    v.push([points[i][0], points[i][1]]);
  }
  if (v.length <= 2) return v;
  const out = [v[0]];
  for (let k = 1; k < v.length - 1; k++) {
    out.push(stepCutPoint(v[k], v[k - 1], rx, ry));
    out.push(stepCutPoint(v[k], v[k + 1], rx, ry));
  }
  out.push(v[v.length - 1]);
  return out;
}

// Recompute every rounded series' data so its corners are cut STEP_ROUND_RADIUS_PX
// pixels deep at the current zoom, then merge it back in. Called after each render
// and on every dataZoom, so the arcs stay circular as the user zooms/pans.
function refreshRoundedSteps(instance) {
  const chart = instance.chart;
  const list = instance._roundedSeries;
  if (!chart || chart.isDisposed() || !Array.isArray(list) || list.length === 0) return;
  const perPixelByGrid = new Map();
  for (const r of list) {
    if (!perPixelByGrid.has(r.gridIndex)) perPixelByGrid.set(r.gridIndex, roundedStepScale(chart, r.gridIndex));
  }
  // Remembered, so the next render can cut its corners up front (see preRoundSteps).
  instance._roundedScale = perPixelByGrid;

  const dataByIndex = new Map();
  let maxIdx = -1;
  for (const r of list) {
    const pp = perPixelByGrid.get(r.gridIndex);
    if (!pp) continue;
    dataByIndex.set(
      r.seriesIndex,
      withSegmentEnds(roundedStepDataPx(r.points, STEP_ROUND_RADIUS_PX * pp.rx, STEP_ROUND_RADIUS_PX * pp.ry))
    );
    if (r.seriesIndex > maxIdx) maxIdx = r.seriesIndex;
  }
  if (maxIdx < 0) return;
  const patch = [];
  for (let i = 0; i <= maxIdx; i++) patch.push(dataByIndex.has(i) ? { data: dataByIndex.get(i) } : {});
  chart.setOption(themedOption({ series: patch }));
}

// The data per pixel along a subplot's axes, as the chart currently lays them out, or null if they can't be told.
function roundedStepScale(chart, gridIndex) {
  try {
    const xa = (px) => chart.convertFromPixel({ xAxisIndex: gridIndex }, px);
    const ya = (px) => chart.convertFromPixel({ yAxisIndex: gridIndex }, px);
    const rx = Math.abs(xa(200) - xa(100)) / 100;
    const ry = Math.abs(ya(200) - ya(100)) / 100;
    if (isFinite(rx) && isFinite(ry) && rx > 0 && ry > 0) return { rx: rx, ry: ry };
  } catch (e) {
    // the axes are not laid out
  }
  return null;
}

// Cut the corners of the rounded series in a new option at the scale the previous render ended up with,
// so they need no second pass when the new render keeps that scale (see roundedStepsNeedRefresh),
// as during a replay, where the data changes but the axes mostly do not.
function preRoundSteps(instance, option) {
  const scale = instance._roundedScale;
  if (!scale) return;
  const series = [].concat(option.series || []);
  for (const r of instance._roundedSeries || []) {
    const pp = scale.get(r.gridIndex);
    if (!pp || !series[r.seriesIndex]) continue;
    series[r.seriesIndex].data = withSegmentEnds(roundedStepDataPx(r.points, STEP_ROUND_RADIUS_PX * pp.rx, STEP_ROUND_RADIUS_PX * pp.ry));
  }
}

// Whether the rounded series' corners have to be cut again, because they were cut at another scale than the chart now has.
function roundedStepsNeedRefresh(instance) {
  const scale = instance._roundedScale;
  if (!scale) return true;
  const same = (a, b) => Math.abs(a - b) <= 1e-9 * Math.max(Math.abs(a), Math.abs(b));
  for (const r of instance._roundedSeries || []) {
    const before = scale.get(r.gridIndex);
    const now = roundedStepScale(instance.chart, r.gridIndex);
    if (!before || !now || !same(before.rx, now.rx) || !same(before.ry, now.ry)) return true;
  }
  return false;
}

// Recompute every bar series' width so each bar still covers exactly one event resolution at the current zoom,
// then merge it back in.
// Called after each render and on every dataZoom, because a width in pixels does not scale with the axis by itself.
//
// The axis on screen is already one bar width wider than the span it was configured with (see barWidthPx),
// so that padding is taken back out before the new width is derived from it.
function refreshBarWidths(instance) {
  const chart = instance.chart;
  const list = instance._barSeries;
  const gridWidth = instance._gridWidth;
  if (!chart || chart.isDisposed() || !Array.isArray(list) || list.length === 0 || !(gridWidth > 0)) return;
  // The widest bar of a subplot is the one whose width ECharts padded that subplot's axis with.
  const paddingByGrid = new Map();
  for (const b of list) {
    const previous = chart.getModel().getSeriesByIndex(b.seriesIndex);
    const width = previous ? previous.get("barWidth") : 0;
    if (typeof width === "number" && width > (paddingByGrid.get(b.gridIndex) || 0)) paddingByGrid.set(b.gridIndex, width);
  }
  const spanByGrid = new Map();
  const configuredSpan = (gridIndex) => {
    if (spanByGrid.has(gridIndex)) return spanByGrid.get(gridIndex);
    let span = null;
    try {
      const xa = (px) => chart.convertFromPixel({ xAxisIndex: gridIndex }, px);
      const msPerPx = Math.abs(xa(200) - xa(100)) / 100;
      const padding = paddingByGrid.get(gridIndex) || 0;
      if (isFinite(msPerPx) && msPerPx > 0) span = msPerPx * (gridWidth - padding);
    } catch (e) {
      span = null;
    }
    spanByGrid.set(gridIndex, span);
    return span;
  };

  const widthByIndex = new Map();
  let maxIdx = -1;
  for (const b of list) {
    const width = barWidthPx(b.intervalMs, configuredSpan(b.gridIndex), gridWidth);
    if (!width) continue;
    widthByIndex.set(b.seriesIndex, width);
    if (b.seriesIndex > maxIdx) maxIdx = b.seriesIndex;
  }
  if (maxIdx < 0) return;
  const patch = [];
  for (let i = 0; i <= maxIdx; i++) patch.push(widthByIndex.has(i) ? { barWidth: widthByIndex.get(i) } : {});
  chart.setOption(themedOption({ series: patch }));
}

// Nearest human-friendly time step (ms) giving about `target` gridlines for `span`.
function niceTimeStep(span, target) {
  const raw = span / Math.max(target, 1);
  for (const s of TIME_STEPS_MS) if (s >= raw) return s;
  return TIME_STEPS_MS[TIME_STEPS_MS.length - 1];
}

// Give the time axis an intermediate tick level instead of jumping straight from the
// day level (only midnights) to 4h. ECharts honors maxInterval (a CAP) but not
// minInterval (a floor), so cap the interval to ~span/4 — enough to guarantee several
// gridlines: a 2-day view then shows 12h lines rather than only midnights, while a
// 1-day view keeps its 4h (4h is already below the 6h cap). Recomputed on zoom.
function refreshTimeTicks(instance) {
  const chart = instance.chart;
  if (!chart || chart.isDisposed() || !(instance._xDomainSpan > 0)) return;
  const maxInterval = timeTickInterval(instance._xDomainSpan, (chart.getOption().dataZoom || [])[0]);
  const xAxis = chart.getOption().xAxis || [];
  const patch = xAxis.map((ax) => (ax && ax.type === "time" ? { maxInterval: maxInterval } : {}));
  chart.setOption({ xAxis: patch });
}

// The cap on the time between major gridlines, for a time axis spanning the given time, zoomed into by the given dataZoom (if any).
function timeTickInterval(domainSpan, dz) {
  const start = dz && typeof dz.start === "number" ? dz.start : 0;
  const end = dz && typeof dz.end === "number" ? dz.end : 100;
  return niceTimeStep((domainSpan * (end - start)) / 100, 4); // ~4+ major gridlines across the visible span
}

// Set the gridline cap of refreshTimeTicks in a new option up front, rather than in a second pass after rendering it.
function presetTimeTicks(instance, option) {
  if (!(instance._xDomainSpan > 0)) return;
  const maxInterval = timeTickInterval(instance._xDomainSpan, [].concat(option.dataZoom || [])[0]);
  [].concat(option.xAxis || []).forEach((ax) => {
    if (ax && ax.type === "time") ax.maxInterval = maxInterval;
  });
}

// Wire the zoom-driven refreshes for line/bar charts: keep the rounded step corners
// pixel-accurate (refreshRoundedSteps), the bars one event resolution wide (refreshBarWidths),
// and the x-axis gridlines equidistant (refreshTimeTicks), both initially and on every dataZoom.
function wireZoomRefresh(instance) {
  const chart = instance.chart;
  if (instance.onZoomRefresh) {
    chart.off("dataZoom", instance.onZoomRefresh);
    instance.onZoomRefresh = null;
  }
  const hasRounded = Array.isArray(instance._roundedSeries) && instance._roundedSeries.length > 0;
  const hasBars = Array.isArray(instance._barSeries) && instance._barSeries.length > 0;
  const hasTimeTicks = instance._xDomainSpan > 0;
  if (!hasRounded && !hasBars && !hasTimeTicks) return;
  const refresh = () => {
    if (hasRounded) refreshRoundedSteps(instance);
    if (hasBars) refreshBarWidths(instance);
    if (hasTimeTicks) refreshTimeTicks(instance);
  };
  // Initial pass: the time ticks are already set in the option (presetTimeTicks), and the rounded corners usually are, too (preRoundSteps).
  if (hasRounded && roundedStepsNeedRefresh(instance)) refreshRoundedSteps(instance);
  if (hasBars) refreshBarWidths(instance);
  instance.onZoomRefresh = refresh;
  chart.on("dataZoom", instance.onZoomRefresh);
}

// Mixed date/time x-axis labels shared by every time-axis chart: "HH:MM" normally,
// falling back to the day name + date at midnight, and the month name on the 1st.
function xAxisTimeFormatter(value) {
  const d = new Date(value);
  const h = d.getHours(), m = d.getMinutes();
  if (h === 0 && m === 0) {
    const DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
    const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
                    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
    if (d.getDate() === 1) return MONTHS[d.getMonth()];
    return DAYS[d.getDay()] + "\n" + String(d.getDate()).padStart(2, "0");
  }
  return String(h).padStart(2, "0") + ":" + String(m).padStart(2, "0");
}

// Custom toolbox icons: magnifier (Zoom), 4-way move (Pan), circular arrow (Reset).
const ZOOM_ICON =
  "path://M551.7,526.3l-155-155c26.1-34.6,41.6-77.7,41.6-124.4C438.3,132.5,349.8,44,244.1,44S49.9,132.5,49.9,246.9s88.5,202.9,194.2,202.9c46.7,0,89.8-15.5,124.4-41.6l155,155c3.5,3.5,8,5.2,12.6,5.2s9.1-1.7,12.6-5.2C558.7,544.5,558.7,533.3,551.7,526.3z M91.9,246.9c0-83.9,68.3-152.2,152.2-152.2s152.2,68.3,152.2,152.2s-68.3,152.2-152.2,152.2S91.9,330.8,91.9,246.9z";
const PAN_ICON =
  "path://M512,150 L432,230 L482,230 L482,482 L230,482 L230,432 L150,512 L230,592 L230,542 L482,542 L482,794 L432,794 L512,874 L592,794 L542,794 L542,542 L794,542 L794,592 L874,512 L794,432 L794,482 L542,482 L542,230 L592,230 Z";
// Two brackets joined by a bar: select a time range (for annotating it).
const SELECT_ICON = "path://M3 5 L3 19 M21 5 L21 19 M3 12 L21 12 M7 8 L3 12 L7 16 M17 8 L21 12 L17 16";
const RESET_ICON =
  "path://M868 545C868 736 713 891 522 891C331 891 176 736 176 545C176 354 331 199 522 199L522 95L722 255L522 415L522 311C393 311 289 415 289 544C289 672 393 776 522 776C650 776 754 672 754 544L868 545Z";
// Selected (active) vs idle toolbox icon colours — blue mimics ECharts' own active zoom.
const TOOL_BLUE = "#4e91fc";
const TOOL_GRAY = "#666";

// Whether the range selection is *effectively* active right now: the chosen mode, unless Ctrl is held to pan.
function effectiveSelect(instance) {
  return !!instance._selectable && !!instance._selectMode && !instance._drawMode && !instance._ctrlHeld;
}

// Whether the marquee zoom (vs pan) is *effectively* active right now: the chosen mode,
// inverted while Ctrl is held. Drives both the marquee and the blue button highlight.
// In select mode, Ctrl pans, as it does in zoom mode.
function effectiveZoom(instance) {
  if (instance._drawMode) return false;
  if (instance._selectMode && instance._selectable) return false;
  return (instance._zoomMode !== false) !== !!instance._ctrlHeld;
}

// The button colour of the Pan tool: blue when neither zooming nor selecting.
function panColor(instance) {
  return effectiveZoom(instance) || effectiveSelect(instance) || instance._drawMode ? TOOL_GRAY : TOOL_BLUE;
}

function toolboxFeatures(elementId, datasetName, isSensorPage, zoomable) {
  // Zoom/Pan are desktop-only (on touch, pinch/swipe do the same); Reset shows on both.
  const showZoomTools = zoomable && !IS_TOUCH;
  const instance = instances[elementId];
  const savePNG = {
    show: true,
    title: "Save as PNG",
    icon: "path://M4 5 L20 5 L20 19 L4 19 Z M8 14 L11 10 L13 13 L15 11 L18 15 L8 15 Z",
    onclick: () => exportPNG(elementId, datasetName),
  };
  const saveCSV = {
    show: true,
    title: "Save as CSV",
    icon: "path://M5 2 L13 2 L17 6 L17 20 L5 20 Z M7 11 L15 11 M7 14 L15 14 M7 17 L15 17",
    onclick: () => exportCSV(elementId, datasetName),
  };
  const saveSVG = {
    show: true,
    title: "Save as SVG",
    icon: "path://M5 2 L13 2 L17 6 L17 20 L5 20 Z M7 12 L11 17 L15 9",
    onclick: () => exportSVG(elementId, datasetName),
  };
  const feature = {};
  if (showZoomTools) {
    // Keep the built-in dataZoom feature present (its marquee brush is what
    // takeGlobalCursor drives) but invisible and tooltip-less — our own Zoom/Pan/Reset
    // buttons are the visible controls, so we can colour the active one blue.
    feature.dataZoom = {
      yAxisIndex: false,
      iconStyle: { opacity: 0 },
      emphasis: { iconStyle: { opacity: 0 } },
      title: { zoom: "", back: "" },
    };
    const zoomActive = effectiveZoom(instance);
    feature.myZoom = {
      show: true,
      title: "Zoom",
      icon: ZOOM_ICON,
      iconStyle: { borderColor: zoomActive ? TOOL_BLUE : TOOL_GRAY },
      onclick: () => setChartMode(elementId, true),
    };
    feature.myPan = {
      show: true,
      title: "Pan",
      icon: PAN_ICON,
      iconStyle: { borderColor: panColor(instance) },
      onclick: () => setChartMode(elementId, false),
    };
    if (instance._selectable) {
      feature.mySelect = {
        show: true,
        title: "Select a time range",
        icon: SELECT_ICON,
        iconStyle: { borderColor: effectiveSelect(instance) ? TOOL_BLUE : TOOL_GRAY },
        onclick: () => setSelectMode(elementId),
      };
      // ECharts gives a brush component its own toolbox buttons (box, lasso, keep, clear) unless told otherwise.
      feature.brush = { show: false };
    }
  } else if (!zoomable) {
    // histogram/heatmap keep the plain built-in dataZoom (zoom + reset), as before.
    feature.dataZoom = { yAxisIndex: false };
  }
  if (zoomable) {
    // Reset the zoom — a custom button so it shows on mobile too (double-tap also works).
    feature.myReset = {
      show: true,
      title: "Zoom reset",
      icon: RESET_ICON,
      onclick: () => resetChartZoom(elementId),
    };
  }
  if (isSensorPage) {
    feature.mySaveSVG = saveSVG;
    feature.mySavePNG = savePNG;
    feature.mySaveCSV = saveCSV;
  } else {
    feature.mySavePNG = savePNG;
    feature.mySaveCSV = saveCSV;
    feature.mySaveSVG = saveSVG;
  }
  return { right: 16, feature: feature };
}

// Apply the current mode: turn the marquee on when zoom is effectively active (mode XOR
// Ctrl), and recolour the Zoom/Pan buttons so the active one is blue.
//
// A freshly rendered option already has the buttons coloured by toolboxFeatures, so recolouring them can be skipped then.
function applyChartMode(instance, { recolour = true } = {}) {
  const chart = instance.chart;
  if (!chart || chart.isDisposed()) return;
  const zoomActive = effectiveZoom(instance);
  const selectActive = effectiveSelect(instance);
  const update = {};
  if (recolour) {
    const feature = {
      myZoom: { iconStyle: { borderColor: zoomActive ? TOOL_BLUE : TOOL_GRAY } },
      myPan: { iconStyle: { borderColor: panColor(instance) } },
    };
    if (instance._selectable) {
      feature.mySelect = { iconStyle: { borderColor: selectActive ? TOOL_BLUE : TOOL_GRAY } };
    }
    update.toolbox = { feature: feature };
  }
  // While drawing, a drag must draw rather than pan, so the inside zoom stops following the pointer.
  // A freshly rendered option follows the pointer, so it only needs this while drawing.
  const dataZoom = (instance.lastOption && instance.lastOption.dataZoom) || [];
  if (dataZoom.length > 0 && (recolour || instance._drawMode)) {
    update.dataZoom = dataZoom.map((dz) => (dz.type === "inside" ? { moveOnMouseMove: !instance._drawMode } : {}));
  }
  // Recolour the buttons first, then set the marquee (so the merge can't clear it).
  if (Object.keys(update).length > 0) chart.setOption(themedOption(update));
  // The global cursor goes to one tool at a time: taking it for the brush turns the marquee off, and vice versa.
  if (selectActive && instance.lastOption && instance.lastOption.brush) {
    chart.dispatchAction({ type: "takeGlobalCursor", key: "brush", brushOption: { brushType: "lineX", brushMode: "single" } });
  } else {
    chart.dispatchAction({ type: "takeGlobalCursor", key: "dataZoomSelect", dataZoomSelectActive: zoomActive });
  }
  drawSelection(instance);
}

// The Zoom / Pan buttons pick the mode (persists across re-renders); Ctrl inverts it.
function setChartMode(elementId, zoom) {
  const instance = instances[elementId];
  if (!instance || instance.chart.isDisposed()) return;
  instance._zoomMode = zoom;
  instance._selectMode = false;
  endDrawMode(instance, elementId);
  applyChartMode(instance);
}

// Picking another tool ends drawing, which the page is told, so a Draw toggle can follow.
function endDrawMode(instance, elementId) {
  if (!instance._drawMode) return;
  instance._drawMode = false;
  const container = document.getElementById(elementId);
  if (container) container.dispatchEvent(new CustomEvent("chartdrawmodeended", { bubbles: true }));
}

// The Select button makes a drag select a time range instead of zooming into it.
function setSelectMode(elementId) {
  const instance = instances[elementId];
  if (!instance || instance.chart.isDisposed()) return;
  instance._selectMode = true;
  endDrawMode(instance, elementId);
  applyChartMode(instance);
}

// Turn the select tool on, as its toolbox button does, or back off to zooming.
// Returns whether the chart offers the select tool at all (it does not on touch devices, nor on charts without a time axis).
export function setFastChartSelectMode(elementId, on) {
  const instance = instances[elementId];
  if (!instance || instance.chart.isDisposed() || !instance._selectable) return false;
  if (on) setSelectMode(elementId);
  else setChartMode(elementId, true);
  return true;
}

function resetChartZoom(elementId) {
  const instance = instances[elementId];
  if (!instance || instance.chart.isDisposed()) return;
  const dz = (instance.lastOption && instance.lastOption.dataZoom) || [];
  instance.chart.dispatchAction({ type: "dataZoom", dataZoomIndex: dz.map((_, i) => i), start: 0, end: 100 });
}

function downloadBlob(content, mimeType, filename) {
  const blob = new Blob([content], { type: mimeType });
  const link = document.createElement("a");
  link.href = URL.createObjectURL(blob);
  link.download = filename;
  link.click();
  URL.revokeObjectURL(link.href);
}

function exportCSV(elementId, datasetName) {
  const instance = instances[elementId];
  if (!instance || !instance.lastArgs) {
    return;
  }
  const csv = convertToCSV(instance.lastArgs.data || []);
  // convertToCSV prefixes the (unencoded) CSV content with a data-URI scheme
  const prefix = "data:text/csv;charset=utf-8,";
  const content = csv.startsWith(prefix) ? csv.slice(prefix.length) : csv;
  downloadBlob(content, "text/csv;charset=utf-8", (datasetName || "chart") + ".csv");
}

// Build the option used for image exports: no toolbox buttons, and "scroll"
// legends switched to "plain" so every entry renders instead of just one page.
//
// A plain legend needs more room than the paginated one it replaces: on screen
// only one page of entries shows beside its subplot, but all of them have to
// fit in the export. So each side legend gets the full vertical band beside its
// subplot and its labels in full (an image has no hover to reveal a truncated
// name), and when that still leaves entries wrapping into extra columns, the
// exported canvas grows to the right by just enough for them — otherwise the
// extra columns would spill over the plot (see #2513).
//
// While replaying, the export also shows the replay ruler at the given belief time
// (on screen it is laid over the chart, see drawReplayRuler).
//
// Returns the option together with the canvas size the export should use.
// (Exported for the JavaScript tests, which check the legend never covers a plot.)
export function buildExportOption(lastOption, width, height, replayTime = null) {
  const asList = (value) => (Array.isArray(value) ? value : value ? [value] : []);
  const grids = asList(lastOption.grid);
  // The room the on-screen layout reserves beside the plots for the legend
  // column (grid.right, minus the gap the legend keeps from the plot).
  const availableLegendWidth = LEGEND_WIDTH + 40 - LEGEND_PLOT_GAP;
  let extraWidth = 0;

  const legend = asList(lastOption.legend).map((l) => {
    const exportLegend = Object.assign({}, l, { type: "plain" });
    // Only the side legends are constrained; the legends-below layout already
    // grows the chart to fit every entry.
    if (l.orient !== "vertical" || typeof l.top !== "number" || l.height == null) {
      return exportLegend;
    }
    const grid = grids.find(
      (g) => l.top >= g.top && l.top <= g.top + g.height
    );
    if (!grid) return exportLegend;
    // The band beside this subplot: from its grid top down to where the next
    // subplot's title starts, or to the bottom of the canvas for the last one.
    const next = grids
      .filter((g) => g.top > grid.top)
      .reduce((a, g) => (a === null || g.top < a.top ? g : a), null);
    const bandTop = grid.top;
    const bandBottom = (next ? next.top - TITLE_RAISE : height) - 8;
    const bandHeight = Math.max(LEGEND_ROW_HEIGHT, bandBottom - bandTop);
    const labels = l.data || [];
    const rows = Math.max(1, Math.floor(bandHeight / LEGEND_ROW_HEIGHT));
    const columns = Math.ceil(labels.length / rows);
    // Show the names in full — an image has no hover to reveal a truncated one —
    // but keep a cap, so one very long sensor name cannot blow up the exported
    // image; only labels past that cap stay truncated.
    const widestLabel = labels.reduce((w, label) => Math.max(w, textWidth(label)), 0);
    const capped = widestLabel > MAX_EXPORT_LABEL_WIDTH;
    const labelWidth = capped ? MAX_EXPORT_LABEL_WIDTH : widestLabel;
    const columnWidth = LEGEND_LABEL_OFFSET + labelWidth + LEGEND_COLUMN_GAP;
    extraWidth = Math.max(extraWidth, columns * columnWidth - availableLegendWidth);
    exportLegend.top = bandTop;
    exportLegend.height = bandHeight;
    // Anchor the legend to the plot instead of to the right edge, so a legend
    // that needs fewer columns than the widest one still sits beside its own
    // subplot rather than drifting off to the right.
    exportLegend.left = width - grid.right + LEGEND_PLOT_GAP;
    exportLegend.right = null;
    exportLegend.textStyle = Object.assign({}, l.textStyle, {
      width: capped ? MAX_EXPORT_LABEL_WIDTH : null,
      overflow: capped ? "truncate" : "none",
    });
    return exportLegend;
  });
  extraWidth = Math.max(0, Math.ceil(extraWidth));

  // Render every series in a single synchronous pass. Heatmaps use progressive
  // rendering (cells drawn across animation frames); the export reads the
  // canvas/SVG immediately after setOption, so without this a large heatmap
  // (e.g. a year of data, > 5000 cells) loses every cell past the first chunk.
  const series = asList(lastOption.series).map((s) =>
    Object.assign({}, s, { progressive: 0, animation: false })
  );
  if (replayTime != null) {
    series.push(...replayRulerExportSeries(lastOption, replayTime));
  }
  // Widening the canvas must not stretch the plots: every grid keeps its width
  // by giving the added space to its right margin.
  const option = Object.assign({}, lastOption, {
    animation: false,
    backgroundColor: "#fff",
    toolbox: { show: false },
    legend: legend,
    series: series,
  });
  if (extraWidth > 0) {
    option.grid = grids.map((g) => Object.assign({}, g, { right: g.right + extraWidth }));
  }
  return { option: option, width: width + extraWidth, height: height };
}

// The replay ruler as data-less series with a markLine, one per time-axis subplot, drawn above the data.
function replayRulerExportSeries(lastOption, replayTime) {
  const asList = (value) => (Array.isArray(value) ? value : value ? [value] : []);
  const yAxes = asList(lastOption.yAxis);
  const series = [];
  asList(lastOption.xAxis).forEach((xAxis, i) => {
    if (!xAxis || xAxis.type !== "time") return;
    const gridIndex = xAxis.gridIndex || 0;
    const yAxisIndex = yAxes.findIndex((y) => (y.gridIndex || 0) === gridIndex);
    if (yAxisIndex < 0) return;
    series.push({
      type: "line",
      xAxisIndex: i,
      yAxisIndex: yAxisIndex,
      data: [],
      silent: true,
      animation: false,
      itemStyle: { color: "transparent" }, // keeps this empty series from consuming a data palette slot
      markLine: {
        z: REPLAY_RULER_Z,
        silent: true,
        animation: false,
        symbol: "none",
        label: { show: false },
        data: [{ xAxis: replayTime, lineStyle: { color: REPLAY_RULER_COLOR, width: REPLAY_RULER_WIDTH, type: "solid" } }],
      },
    });
  });
  return series;
}

function exportSVG(elementId, datasetName) {
  const instance = instances[elementId];
  if (!instance || !instance.lastOption || typeof echarts === "undefined") {
    return;
  }
  // Render the current option to SVG with a temporary server-side-rendering instance
  const exported = buildExportOption(
    instance.lastOption,
    instance.chart.getWidth(),
    instance.chart.getHeight(),
    replayRulerTime(instance)
  );
  const svgChart = echarts.init(null, null, {
    renderer: "svg",
    ssr: true,
    width: exported.width,
    height: exported.height,
  });
  try {
    svgChart.setOption(exported.option);
    downloadBlob(svgChart.renderToSVGString(), "image/svg+xml", (datasetName || "chart") + ".svg");
  } finally {
    svgChart.dispose();
  }
}

function exportPNG(elementId, datasetName) {
  const instance = instances[elementId];
  if (!instance || !instance.lastOption || typeof echarts === "undefined") {
    return;
  }
  // Render to a detached canvas instance so the saved PNG shows all legend
  // entries and no toolbox, instead of snapshotting the paginated on-screen chart.
  const exported = buildExportOption(
    instance.lastOption,
    instance.chart.getWidth(),
    instance.chart.getHeight(),
    replayRulerTime(instance)
  );
  const holder = document.createElement("div");
  holder.style.width = exported.width + "px";
  holder.style.height = exported.height + "px";
  const pngChart = echarts.init(holder, null, {
    renderer: "canvas",
    width: exported.width,
    height: exported.height,
  });
  try {
    pngChart.setOption(exported.option);
    const url = pngChart.getDataURL({
      type: "png",
      pixelRatio: 2,
      backgroundColor: "#fff",
    });
    const link = document.createElement("a");
    link.href = url;
    link.download = (datasetName || "chart") + ".png";
    link.click();
  } finally {
    pngChart.dispose();
  }
}

function noDataOption(message) {
  return {
    title: {
      text: message || "No data to show for this time range",
      left: "center",
      top: "middle",
      textStyle: { fontWeight: "normal", color: "#888" },
    },
  };
}

// Render one series' data point. Compact tooltips keep the exact value and time,
// plus the sensor on asset charts. The remaining belief provenance is opt-in.
export function singlePointTooltip(meta, value, options) {
  if (!meta || !value) {
    return "";
  }
  const opts = options || {};
  const rows = [
    [capFirst(meta.sensorType), formatQuantity(value[1], meta.unit)],
    ["Time and date", formatFullDate(value[0])],
  ];
  if (opts.showSensor) rows.unshift(["Sensor", meta.sensorDescription]);
  if (opts.fullBeliefInfo) {
    rows.push(
      ["Horizon", formatTimedelta(value[2])],
      ["Source", meta.source.name + " (ID: " + meta.source.id + ")"],
      ["Type", meta.source.display_type || ""],
      ["Model", meta.source.model || ""],
      ["Version", meta.source.version || ""]
    );
  }
  return tooltipTable(rows);
}

// How far, in pixels, the pointer is from an axis-trigger param's data point (Infinity when that cannot be told).
function paramPixelDistance(p, instance) {
  const pointer = instance && instance._pointerPixel;
  const chart = instance && instance.chart;
  if (!pointer || !chart || !p.value) return Infinity;
  let px;
  try {
    px = chart.convertToPixel({ seriesIndex: p.seriesIndex }, [p.value[0], p.value[1]]);
  } catch (e) {
    px = null;
  }
  if (!px) return Infinity;
  return Math.hypot(px[0] - pointer[0], px[1] - pointer[1]);
}

// Choose, among the axis-trigger params (one point per series at the ruler), the
// one whose data point is closest to the cursor. Since every series shares the
// ruler's x, the distance is dominated by the vertical gap to each line, so the
// tooltip reflects the line actually being hovered and switches from sensor to
// sensor as the cursor moves between traces (like the Vega-Lite charts).
function pickNearestParam(params, instance) {
  const pointer = instance && instance._pointerPixel;
  const chart = instance && instance.chart;
  if (pointer && chart) {
    let best = null;
    let bestDist = Infinity;
    for (const p of params) {
      const dist = paramPixelDistance(p, instance);
      if (dist < bestDist) {
        bestDist = dist;
        best = p;
      }
    }
    if (best) return best;
  }
  // Fallback (no pointer yet): the point closest to the ruler's x position.
  const ref = params[0].axisValue;
  let best = params[0];
  let bestDist = Infinity;
  for (const p of params) {
    const x = p.value && p.value[0];
    const dist = typeof x === "number" && typeof ref === "number" ? Math.abs(x - ref) : 0;
    if (dist < bestDist) {
      bestDist = dist;
      best = p;
    }
  }
  return best;
}

// Nearest real data point (in a series' original `points`) to a given x value.
// Used so the tooltip reports true data even when the drawn line carries extra,
// purely-visual vertices (the rounded step corners from roundedStepData),
// and when a bar is plotted half a resolution late so that it covers its own event (`xOffsetMs`, see buildLineBarOption).
export function nearestRealPoint(meta, value) {
  const pts = meta && meta.points;
  if (!Array.isArray(pts) || pts.length === 0 || !value) return value;
  const x = value[0] - ((meta && meta.xOffsetMs) || 0);
  // points are kept sorted by x (groupData sorts them), so binary-search the nearest.
  let lo = 0;
  let hi = pts.length - 1;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (pts[mid][0] < x) lo = mid + 1;
    else hi = mid;
  }
  if (lo > 0 && Math.abs(pts[lo - 1][0] - x) <= Math.abs(pts[lo][0] - x)) return pts[lo - 1];
  return pts[lo];
}

// Highlight exactly the given series/point (and downplay the rest), so the emphasis
// pop-out marker always matches the series the tooltip is showing. Deferred to the
// next frame to avoid re-entrancy while the tooltip is being rendered, and skipped
// when the target is unchanged so we don't dispatch on every mouse move.
function syncEmphasis(instance, seriesIndex, dataIndex) {
  const key = seriesIndex + ":" + dataIndex;
  if (instance._emphKey === key) return;
  instance._emphKey = key;
  const chart = instance.chart;
  requestAnimationFrame(() => {
    if (!chart || chart.isDisposed()) return;
    downplayEmphasis(instance);
    chart.dispatchAction({ type: "highlight", seriesIndex: seriesIndex, dataIndex: dataIndex });
    instance._emphasized = { seriesIndex: seriesIndex, dataIndex: dataIndex };
  });
}

// Downplay every series, and the point highlighted last by name:
// on a line without symbols (such as the draft values), ECharts adds a marker for a highlighted point,
// which only a downplay of that point removes, so a downplay of the whole chart would leave a trail of markers.
function downplayEmphasis(instance) {
  const chart = instance.chart;
  if (!chart || chart.isDisposed()) return;
  const previous = instance._emphasized;
  instance._emphasized = null;
  if (previous) chart.dispatchAction({ type: "downplay", seriesIndex: previous.seriesIndex, dataIndex: previous.dataIndex });
  chart.dispatchAction({ type: "downplay" });
}

// Whether a point belongs to the subplot the pointer is in.
// The ruler is linked across subplots, so ECharts also reports the points of the other subplots at the ruler's time,
// and a tooltip must describe the subplot being hovered, not a neighbour.
// With no known pointer (or nothing to say which subplot a series is in), the point is kept.
function paramInPointerSubplot(param, instance) {
  const pointer = instance && instance._pointerPixel;
  const chart = instance && instance.chart;
  const lastOption = (instance && instance.lastOption) || {};
  const xAxisIndex = ((lastOption.series || [])[param.seriesIndex] || {}).xAxisIndex;
  const gridIndex = ((lastOption.xAxis || [])[xAxisIndex] || {}).gridIndex;
  if (!pointer || !chart || gridIndex == null) {
    return true;
  }
  return chart.containPixel({ gridIndex: gridIndex }, pointer);
}

function seriesTooltipFormatter(seriesMeta, instance) {
  const tooltipOptions = () => ({
    showSensor: !(instance && instance.isSensorPage),
    fullBeliefInfo: !!(instance && instance.fullBeliefInfo),
  });
  return function (params) {
    // Axis trigger passes an array of the series' points near the ruler; item
    // trigger passes a single point. In both cases we show just the nearest one,
    // as in the Vega-Lite charts (which snap to the nearest data point on hover).
    if (Array.isArray(params)) {
      params = params.filter((p) => paramInPointerSubplot(p, instance));
      if (params.length === 0) {
        return "";
      }
      // The chart offers the series whose point lies closest in time to the pointer, which often leaves out the draft values,
      // so they are looked up at the pointer instead, and win when the pointer is closer to them than to the data.
      const isOverlay = (p) => seriesMeta[p.seriesIndex] && (seriesMeta[p.seriesIndex].isDraft || seriesMeta[p.seriesIndex].isSuperseded);
      const dataParams = params.filter((p) => !isOverlay(p));
      const best = dataParams.length > 0 ? pickNearestParam(dataParams, instance) : null;
      const draftHit = draftUnderPointer(instance, seriesMeta);
      if (draftHit && (!best || draftHit.distance <= paramPixelDistance(best, instance))) {
        syncDraftEmphasis(instance, draftHit);
        return draftTooltip(draftHit.meta, draftHit.draft);
      }
      if (!best) return "";
      const meta = seriesMeta[best.seriesIndex];
      // Charging sessions have no tooltip here (see buildSessionHitSeries), and the nearest one in time is often another charger's.
      if (!meta) return "";
      if (instance) syncEmphasis(instance, best.seriesIndex, best.dataIndex);
      return singlePointTooltip(meta, nearestRealPoint(meta, best.value), tooltipOptions());
    }
    if (params.componentType === "legend") {
      return escapeHtml(params.name); // legend hover: just reveal the full series name
    }
    if (!paramInPointerSubplot(params, instance)) {
      return "";
    }
    const meta = seriesMeta[params.seriesIndex];
    if (meta && meta.isDraft) {
      const draftHit = draftUnderPointer(instance, seriesMeta);
      if (draftHit) syncDraftEmphasis(instance, draftHit);
      return draftHit ? draftTooltip(draftHit.meta, draftHit.draft) : "";
    }
    if (meta && meta.isSuperseded) {
      const overlap = meta.overlaps[params.dataIndex];
      return overlap ? supersededTooltip(meta, overlap) : "";
    }
    return singlePointTooltip(meta, nearestRealPoint(meta, params.value), tooltipOptions());
  };
}

/* ============================== draft values ============================== */

// Draft values are not saved yet, so they stand apart from the data: their own colour, a dashed line, and a legend entry.
const DRAFT_VALUES_NAME = "Draft values";
const DRAFT_VALUES_COLOR = "#d6336c";

// The overlay for draft values ({start, end, value}, sorted by start): a level line across each slot.
// Neighbouring slots join with a step, and a gap between slots breaks the line.
// Whether the chart draws the draft values: not during a preview, whose values to save include them, so the legend names them once.
export function showsDraftValues(opts) {
  return Array.isArray(opts.draftValues) && opts.draftValues.length > 0 && !opts.previewValues;
}

export function buildDraftValuesSeries(drafts, axisIndex) {
  return {
    name: DRAFT_VALUES_NAME,
    type: "line",
    xAxisIndex: axisIndex,
    yAxisIndex: axisIndex,
    data: slotLineData(drafts),
    color: DRAFT_VALUES_COLOR,
    lineStyle: { width: 3, type: "dashed" },
    // Hovering the data fades the other series, but draft values are what the user is working on.
    blur: { lineStyle: { opacity: 1 } },
    showSymbol: false,
    connectNulls: false,
    z: 5, // above the data
    animation: false,
  };
}

// A level line across each slot ({start, end, value}, sorted by start), stepping between neighbours, and broken by a gap.
function slotLineData(slots) {
  const data = [];
  slots.forEach((slot, k) => {
    const start = slot.start.getTime();
    if (k > 0 && slots[k - 1].end.getTime() !== start) data.push([start, null]);
    data.push([start, slot.value], [slot.end.getTime(), slot.value]);
  });
  return data;
}

// What the preview of draft values would save (see draft-values-preview.js), and the existing values that would be superseded.
const PREVIEW_VALUES_NAME = "Values to save";
const SUPERSEDED_VALUES_NAME = "Superseded values";
const SUPERSEDED_VALUES_COLOR = "#fd7e14";

// The overlay for the values to save: a solid line in the colour of the draft values, which they include.
export function buildPreviewValuesSeries(points, axisIndex) {
  return {
    name: PREVIEW_VALUES_NAME,
    type: "line",
    xAxisIndex: axisIndex,
    yAxisIndex: axisIndex,
    data: slotLineData(points),
    color: DRAFT_VALUES_COLOR,
    lineStyle: { width: 2, opacity: 0.8 },
    blur: { lineStyle: { opacity: 0.8 } },
    showSymbol: false,
    connectNulls: false,
    z: 4, // above the data, below the draft values
    animation: false,
  };
}

// The overlay for the existing values that the values to save supersede: a ring on each, in the middle of its slot, where its bar is drawn.
export function buildSupersededValuesSeries(overlaps, axisIndex) {
  return {
    name: SUPERSEDED_VALUES_NAME,
    type: "scatter",
    xAxisIndex: axisIndex,
    yAxisIndex: axisIndex,
    data: overlaps.map((o) => [(o.start.getTime() + o.end.getTime()) / 2, o.existing]),
    color: SUPERSEDED_VALUES_COLOR,
    symbol: "emptyCircle",
    symbolSize: 9,
    itemStyle: { borderWidth: 2 },
    blur: { itemStyle: { opacity: 1 } },
    large: overlaps.length > 2000,
    z: 6,
    animation: false,
  };
}

// The draft value of the slot at the given time, if any.
export function draftValueAt(drafts, time) {
  return drafts.find((d) => d.start.getTime() <= time && time < d.end.getTime()) ||
    drafts.find((d) => d.end.getTime() === time) || null;
}

// The index in a draft values series of the end of a slot's line (see buildDraftValuesSeries) that lies closest to the given time.
export function draftPointIndex(drafts, draft, time) {
  let index = 0;
  for (let k = 0; k < drafts.length; k++) {
    // A gap before a slot adds a null point.
    if (k > 0 && drafts[k - 1].end.getTime() !== drafts[k].start.getTime()) index++;
    if (drafts[k] === draft) break;
    index += 2;
  }
  const nearerTheEnd = Math.abs(draft.end.getTime() - time) < Math.abs(time - draft.start.getTime());
  return nearerTheEnd ? index + 1 : index;
}

// Put the hover marker on the draft value the tooltip shows, as for a data point (see syncEmphasis).
function syncDraftEmphasis(instance, draftHit) {
  if (!instance) return;
  syncEmphasis(instance, draftHit.seriesIndex, draftPointIndex(draftHit.drafts, draftHit.draft, draftHit.time));
}

// The draft value (or value to save) in the slot under the pointer, and how far the pointer is from its line, in pixels.
// Of the overlays with slots, the one whose line is closest to the pointer wins.
function draftUnderPointer(instance, seriesMeta) {
  const pointer = instance && instance._pointerPixel;
  const chart = instance && instance.chart;
  if (!pointer || !chart || chart.isDisposed()) return null;
  let best = null;
  seriesMeta.forEach((meta, seriesIndex) => {
    if (!meta || !meta.isDraft) return;
    const time = chart.convertFromPixel({ seriesIndex: seriesIndex }, pointer)[0];
    const draft = isFinite(time) ? draftValueAt(meta.drafts, time) : null;
    if (!draft) return;
    const y = chart.convertToPixel({ seriesIndex: seriesIndex }, [time, draft.value])[1];
    const distance = Math.abs(y - pointer[1]);
    if (!best || distance < best.distance) {
      best = { meta: meta, draft: draft, drafts: meta.drafts, seriesIndex: seriesIndex, time: time, distance: distance };
    }
  });
  return best;
}

function draftTooltip(meta, draft) {
  return tooltipTable([
    [meta.label || "Draft value", formatQuantity(draft.value, meta.unit)],
    ["Time and date", formatFullDate(draft.start)],
  ]);
}

function supersededTooltip(meta, overlap) {
  return tooltipTable([
    ["Existing value", formatQuantity(overlap.existing, meta.unit)],
    ["Superseded by", formatQuantity(overlap.proposed, meta.unit)],
    ["Time and date", formatFullDate(overlap.start)],
  ]);
}

// The legend entries the overlays above add.
function overlayLegendEntries(opts) {
  const drafts = showsDraftValues(opts) ? 1 : 0;
  const preview = opts.previewValues ? (opts.previewValues.superseded.length > 0 ? 2 : 1) : 0;
  return drafts + preview;
}

/* ============================== annotations ============================== */

// Warm warning hue for 'alert' annotations, matching the Vega-Lite charts'
// ANNOTATION_ALERT_COLOR; other types use the neutral --gray.
// A hovered or pinned annotation of any type takes the secondary (highlight) colour, as in the Vega-Lite charts.
const ANNOTATION_ALERT_COLOR = "#d9822b";
// Near-black annotation text, legible on the white chart background, as in the Vega-Lite charts
const ANNOTATION_TEXT_COLOR = "#333";
const ANNOTATION_RESTING_OPACITY = 0.2;
const ANNOTATION_HOVER_OPACITY = 0.55;
const ANNOTATION_SELECT_OPACITY = 0.65;
// Extra strip below each subplot's x-axis labels where annotation text appears.
// It fits a pinned label and a second, hovered label without either moving.
const ANNOTATION_STRIP = 48;
const ANNOTATION_LABEL_OFFSET = 34; // text sits this far below the subplot, clear of the two-line x-axis labels
const ANNOTATION_LABEL_ROW_HEIGHT = FONT_SIZE + 4;

// Parse the annotation records into sorted entries with epoch-ms bounds.
// Preserve their provenance for the annotation label's hover tooltip. Zero-duration
// entries (start == end) are "instant" annotations, drawn as a rule.
export function normalizeAnnotations(raw) {
  if (!Array.isArray(raw) || raw.length === 0) return [];
  return raw
    .map((a) => ({
      start: new Date(a.start).getTime(),
      end: new Date(a.end).getTime(),
      beliefTime: a.belief_time == null ? null : new Date(a.belief_time).getTime(),
      label: Array.isArray(a.content) ? a.content.join("\n") : (a.content || ""),
      source:
        typeof a.source === "object" ? sourceLabel(a.source || {}) : (a.source || ""),
      type: a.type,
    }))
    .filter((a) => isFinite(a.start) && isFinite(a.end))
    .sort((a, b) => a.start - b.start);
}

// The colour of an annotation, given whether it is "pinned", "hovered" or neither.
export function annotationColor(a, highlight) {
  const cs = getComputedStyle(document.documentElement);
  if (highlight === "pinned") return cs.getPropertyValue("--secondary-color").trim() || "#f1a122";
  if (highlight === "hovered") return cs.getPropertyValue("--secondary-hover-color").trim() || "#f1a122";
  if (a.type === "alert") return ANNOTATION_ALERT_COLOR;
  return cs.getPropertyValue("--gray").trim() || "#bbb";
}

// The pinned annotations of a subplot: a set of indices, or a single index (-1 for none).
function pinnedSet(pinned) {
  return pinned instanceof Set ? pinned : new Set(pinned >= 0 ? [pinned] : []);
}

function annotationHighlight(idx, hoverIdx, pinned) {
  return pinned.has(idx) ? "pinned" : idx === hoverIdx ? "hovered" : null;
}

// Build the markArea config for one subplot's annotation bands (annotations
// with a non-zero duration). The band at hoverIdx/pinIdx darkens and its text
// shows below the subplot; the rest stay lightly shaded. Indices refer to the
// full annotations array (instants are skipped but keep their index).
function buildAnnotationMarkArea(annotations, hoverIdx, pinIdx) {
  const pinned = pinnedSet(pinIdx);
  return {
    silent: true, // hover is handled via the zrender mouse listeners instead (wireAnnotationHover)
    animation: false,
    data: annotations
      .map((a, idx) => {
        if (a.end <= a.start) return null; // instants are drawn by buildAnnotationMarkLine
        const itemStyle = {
          color: annotationColor(a, annotationHighlight(idx, hoverIdx, pinned)),
          opacity:
            pinned.has(idx)
              ? ANNOTATION_SELECT_OPACITY
              : idx === hoverIdx
              ? ANNOTATION_HOVER_OPACITY
              : ANNOTATION_RESTING_OPACITY,
        };
        return [
          {
            xAxis: a.start,
            itemStyle: itemStyle,
            // Highlighting a data series (emphasis focus "series", see syncEmphasis)
            // puts every other series in the grid — including the annotation
            // carrier — into the blur state, which would dim the marks to near
            // invisibility. Pin the blur state to the normal style instead.
            blur: { itemStyle: itemStyle },
            // Text is a DOM overlay managed by wireAnnotationHover. Keeping it
            // outside markArea prevents every hover update from recreating all
            // visible labels on the canvas.
            label: { show: false },
          },
          { xAxis: a.end },
        ];
      })
      .filter(Boolean),
  };
}

// Build the markLine config for one subplot: instant (zero-duration) annotations
// as a thin vertical rule with an enlarged triangle marker at the top. Returns null when
// there is nothing to draw.
function buildAnnotationMarkLine(annotations, hoverIdx, pinIdx) {
  const pinned = pinnedSet(pinIdx);
  const data = annotations
    .map((a, idx) => {
      if (a.end > a.start) return null;
      const color = annotationColor(a, annotationHighlight(idx, hoverIdx, pinned));
      const opacity = pinned.has(idx) ? 1 : idx === hoverIdx ? 0.9 : 0.5;
      const lineStyle = { color: color, width: 2, type: "solid", opacity: opacity };
      const itemStyle = { color: color, opacity: opacity }; // the triangle marker
      return {
        xAxis: a.start,
        lineStyle: lineStyle,
        itemStyle: itemStyle,
        // Immune to the blur state, like the markArea items (see there)
        blur: { lineStyle: lineStyle, itemStyle: itemStyle },
        // Text is a DOM overlay managed by wireAnnotationHover (see markArea).
        label: { show: false },
      };
    })
    .filter(Boolean);
  if (data.length === 0) return null;
  return {
    silent: true,
    animation: false,
    // Downward triangle at the top of each rule
    symbol: ["none", "path://M-6,-5 L6,-5 L0,5 Z"],
    symbolSize: 13,
    data: data,
  };
}

/* ============================== line / bar charts ============================== */

function buildLineBarOption(elementId, groups, opts) {
  const instance = instances[elementId];
  const container = document.getElementById(elementId);
  const annotations = normalizeAnnotations(opts.annotations);
  // Sensor page: legend always below (single sensor, sources are the legend entries)
  const legendsBelow = !!opts.legendsBelow || opts.isSensorPage;
  // Reserve a strip below every subplot for the hovered annotation's text, so
  // revealing it on hover never changes the chart layout.
  const annotGap = annotations.length > 0 ? ANNOTATION_STRIP : 0;
  const gridGap = SIDE_GRID_GAP + annotGap;
  const gridRight = legendsBelow ? 30 : LEGEND_WIDTH + 40;
  const containerWidth = container.clientWidth || 800;
  const plotCenter = (GRID_LEFT + containerWidth - gridRight) / 2;

  // The Source key is only shown when multiple source types are actually present,
  // matching Vega-Lite which only adds the strokeDash legend when needed.
  const allSourceTypes = new Set(
    groups.flatMap((g) => g.series.map((s) => lineTypeForSource(s.source)))
  );
  const showSourceKey = opts.chartType !== "bar-chart" && groups[0].nameBySensor && allSourceTypes.size > 1;
  const topOffset = TOP_OFFSET;

  // Vertical layout: subplots, then (in legends-below mode) the slider and
  // one combined legend at the very bottom, as in the Vega-Lite charts
  const lastGridBottom =
    topOffset + groups.length * GRID_HEIGHT + (groups.length - 1) * gridGap;
  // Bottom legend: stack vertically (one entry per row) when there are many
  // entries (asset charts with several sensors), as in the Vega-Lite charts;
  // keep it horizontal for a few entries (e.g. the sensor page's sources).
  const numLegendEntries = new Set(
    groups.flatMap((g) => g.series.map((s) => s.name))
  ).size + overlayLegendEntries(opts);
  const bottomLegendVertical = numLegendEntries > 4;
  const itemsPerRow = Math.max(Math.floor((containerWidth - GRID_LEFT - 30) / 220), 1);
  const legendHeight = bottomLegendVertical
    ? numLegendEntries * 24 + 8
    : Math.ceil(numLegendEntries / itemsPerRow) * 24 + 8;
  // The last subplot's annotation text strip sits between its x-axis labels and the legend zone.
  const legendZoneTop = lastGridBottom + 36 + annotGap;
  const bottomLegendTitleTop = legendZoneTop + 14; // "Source"/"Sensor" heading
  const legendTitleHeight = 24;
  const bottomLegendTop = bottomLegendTitleTop + legendTitleHeight;

  // The "Source" line-style key placement, matching the Vega-Lite charts:
  // - side-legend layout: bottom-left, below the last subplot's x-axis labels.
  // - legends-below layout: a second column to the right of, and top-aligned
  //   with, the "Sensor" legend (not stacked below it).
  const sourceKeyLeft = legendsBelow ? GRID_LEFT + 400 : GRID_LEFT;
  const sourceKeyTop = legendsBelow
    ? bottomLegendTitleTop
    : lastGridBottom + 44;

  // The container is a ".card" with vertical padding; under border-box sizing
  // that padding shrinks the usable canvas, which would clip the bottom legend
  // on short single-plot (sensor-page) charts. Add it back so nothing is cut off.
  const cs = window.getComputedStyle(container);
  const verticalPadding =
    (parseFloat(cs.paddingTop) || 0) + (parseFloat(cs.paddingBottom) || 0);
  // The bottom zone must fit whichever is taller: the Sensor legend column or
  // the (side-by-side) Source key column.
  const bottomLegendBottom = Math.max(
    bottomLegendTop + legendHeight + 12,
    showSourceKey && legendsBelow ? sourceKeyTop + SOURCE_KEY_HEIGHT + 12 : 0
  );
  container.style.height = legendsBelow
    ? bottomLegendBottom + verticalPadding + "px"
    : topOffset + groups.length * (GRID_HEIGHT + gridGap) + BOTTOM_OFFSET + verticalPadding + "px";

  const grids = [];
  const xAxes = [];
  const yAxes = [];
  const titles = [];
  const legends = [];
  const roundedList = []; // stepped series to re-round in pixel space (see refreshRoundedSteps)
  const barList = []; // bar series to re-width on zoom (see refreshBarWidths)
  const annotGrids = []; // per subplot: which series carries the annotation marks, and the instant-hover tolerance
  const series = [];
  const seriesMeta = [];
  const sensorColor = new Map();

  // Share one x domain across all subplots, as Vega-Lite does (resolve.scale.x =
  // "shared"), so the time axes stay aligned even when some subplots' data (e.g.
  // fixed-value lines spanning the full window) reach further than others'.
  let sharedMinTime = Infinity;
  let sharedMaxTime = -Infinity;
  groups.forEach((g) =>
    g.series.forEach((s) =>
      s.points.forEach((p) => {
        const x = typeof p[0] === "number" ? p[0] : +new Date(p[0]);
        if (isFinite(x)) {
          if (x < sharedMinTime) sharedMinTime = x;
          if (x > sharedMaxTime) sharedMaxTime = x;
        }
      })
    )
  );
  // Prefer the requested time window (the chart's query range) over the data
  // extent, so a day with data only between, say, 18:00 and 22:00 still shows the
  // whole day on the x-axis — exactly as the Vega-Lite charts do (their x scale is
  // fixed to event_starts_after/event_ends_before, not to the returned rows).
  const win = opts.timeWindow;
  const sharedXDomain =
    win && isFinite(win.start) && isFinite(win.end)
      ? { min: win.start, max: win.end }
      : isFinite(sharedMinTime) && isFinite(sharedMaxTime)
      ? { min: sharedMinTime, max: sharedMaxTime }
      : {};
  const xDomainSpan =
    typeof sharedXDomain.min === "number" && typeof sharedXDomain.max === "number"
      ? sharedXDomain.max - sharedXDomain.min
      : 0;
  const gridWidth = containerWidth - GRID_LEFT - gridRight;

  groups.forEach((group, i) => {
    const top = topOffset + i * (GRID_HEIGHT + gridGap);
    grids.push({
      top: top,
      height: GRID_HEIGHT,
      left: GRID_LEFT,
      right: gridRight,
      containLabel: false,
    });
    titles.push({
      text: group.title,
      left: plotCenter,
      textAlign: "center",
      top: top - TITLE_RAISE, // raised so it sits clearly above the y-axis title
      textStyle: { fontSize: Math.round(FONT_SIZE * 1.25), color: "#222" }, // matches Vega-Lite title size (20 px)
    });
    if (!legendsBelow) {
      const legendNames = Array.from(new Set(group.series.map((s) => s.name)));
      // Vertically center the legend beside its subplot rather than pinning it
      // to the top of the chart. Estimate the rendered height (one row per entry)
      // and offset from the grid top by half the leftover space.
      const rowHeight = FONT_SIZE + 6; // font size + itemGap between rows
      const legendContentHeight = legendNames.length * rowHeight;
      const legendTop = top + Math.max(0, (GRID_HEIGHT - legendContentHeight) / 2);
      legends.push({
        // One vertical legend beside each subplot, listing only its own series
        data: legendNames,
        type: "scroll",
        tooltip: { show: true }, // hover reveals truncated names in full
        orient: "vertical",
        right: 8,
        top: legendTop,
        height: GRID_HEIGHT,
        align: "left",
        itemWidth: 18,
        itemGap: 6,
        textStyle: {
          fontSize: FONT_SIZE,
          // Truncate long names with an ellipsis, e.g. "sensor-007 (bulk...)".
          // The full name is still revealed on hover via the legend tooltip.
          width: LEGEND_WIDTH - 30,
          overflow: "truncate",
        },
      });
    }
    xAxes.push({
      // A "time" axis so ticks land on nice clock times (03:00, 06:00…) even when
      // zoomed/panned. refreshTimeTicks then biases the granularity toward 3h/6h/12h
      // via minInterval. (A value axis honored a forced interval but placed the ticks
      // at the raw domain edges, e.g. 08:21 — which reads badly.)
      type: "time",
      gridIndex: i,
      ...sharedXDomain, // keep every subplot on the same time domain
      axisLine: { onZero: false },
      axisPointer: { show: true }, // vertical ruler, as in the Vega-Lite charts
      splitLine: { show: true, lineStyle: { opacity: 0.5 } },
      axisLabel: {
        fontSize: FONT_SIZE,
        color: "#222",
        formatter: xAxisTimeFormatter,
        hideOverlap: true, // drop colliding tick labels on narrow (small-screen) charts
      },
    });
    yAxes.push({
      type: "value",
      gridIndex: i,
      name: yAxisTitle(group.sensorType, group.units), // e.g. "Power (kW)"
      nameLocation: "end",
      // Hug the grid top so the y-axis title sits just below the centered subplot
      // title (as in the Vega-Lite charts), rather than floating up next to it.
      nameGap: 10,
      nameTextStyle: {
        fontSize: FONT_SIZE,
        fontWeight: "bold",
        color: "#222",
        align: "left",
        padding: [0, 0, 4, -GRID_LEFT + 16],
      },
      axisLabel: { fontSize: FONT_SIZE, color: "#222" },
      ...yAxisDomainOptions(group), // issue #2244 y-axis modes (zero / data / floor / strict)
      splitLine: { show: true, lineStyle: { opacity: 0.7 } },
      // A tick mark next to each labelled value, as in Vega-Lite. ECharts would
      // otherwise hide them ("auto" resolves to hidden for a value axis whose
      // other axis is a time axis), leaving the labels floating next to the grid —
      // with only the shorter minor ticks below, halfway between the labels.
      axisTick: { show: true, lineStyle: { color: "#888" } },
      // Finer gridlines between the major value lines, as in Vega-Lite, with
      // shorter tick marks to match.
      minorTick: { show: true, splitNumber: 2 },
      minorSplitLine: { show: true, lineStyle: { color: "#e0e0e0", width: 1 } },
    });
    // Linear or step-after for the whole row, as in Vega-Lite (see isGroupInstantaneous).
    const groupIsInstantaneous = isGroupInstantaneous(group);
    // Annotation marks (shaded bands, instant rules) live
    // on a dedicated, data-less carrier series, so they also show in subplots
    // that (still) have no data — parity with the Vega-Lite annotation layers.
    // The marks are silent and drawn behind the data, so the data tooltip keeps
    // working inside annotation bands; wireAnnotationHover darkens the hovered/
    // pinned annotation and reveals its text below the hovered subplot only.
    if (annotations.length > 0) {
      // Hover tolerance for instant annotations: one resolution bin of this
      // subplot's finest sensor, as in the Vega-Lite annotation layers.
      const groupResolutionsMs = group.series
        .map((s) => (typeof s.eventResolutionSec === "number" ? s.eventResolutionSec * 1000 : NaN))
        .filter((ms) => isFinite(ms) && ms > 0);
      annotGrids.push({
        seriesIndex: series.length,
        toleranceMs: groupResolutionsMs.length > 0 ? Math.min(...groupResolutionsMs) : 3600 * 1000,
        labelTop: top + GRID_HEIGHT + ANNOTATION_LABEL_OFFSET,
        labelLeft: GRID_LEFT,
        labelRight: containerWidth - gridRight,
      });
      const carrier = {
        type: "line",
        xAxisIndex: i,
        yAxisIndex: i,
        data: [],
        silent: true,
        animation: false,
        legendHoverLink: false, // not in any legend (legends list explicit entries only)
        // An explicit color keeps this empty carrier from consuming a data palette slot.
        // Annotation marks specify their own colors.
        itemStyle: { color: "transparent" },
        markArea: buildAnnotationMarkArea(annotations, -1, -1),
      };
      const markLine = buildAnnotationMarkLine(annotations, -1, -1);
      if (markLine) carrier.markLine = markLine;
      series.push(carrier);
      seriesMeta.push(null); // keep series/meta aligned for the tooltip formatter
    }
    const isBar = opts.chartType === "bar-chart";
    // One event reaching past the window draws the whole subplot's bars over their events, so they all sit on the same, unwidened axis.
    // So does a sensor whose events do not all last equally long, such as months, as ECharts gives all bars of a series the same width.
    const barsOverEvents = isBar && group.series.some((s) => s.calendar || barsReachPastWindow(s.points, barIntervalMs(s), opts.timeWindow));
    group.series.forEach((s) => {
      const entry = {
        name: s.name,
        type: isBar ? "bar" : "line",
        xAxisIndex: i,
        yAxisIndex: i,
        data: s.points,
        // Keep the highlight pop-out, but make sure it lands on the SAME series the
        // tooltip is showing. ECharts' axis hover would otherwise emphasize whichever
        // series it deems nearest, which can differ from our cursor-distance pick
        // (pickNearestParam) — the reported "tooltip on sensor A, marker on sensor B".
        // syncEmphasis() (driven from the tooltip formatter) re-highlights our pick.
        emphasis: { focus: "series" },
        animation: false,
      };
      // One color per sensor: series of the same sensor share their legend
      // entry's color, and sources are told apart by line style instead
      if (group.nameBySensor) {
        if (!sensorColor.has(s.name)) {
          sensorColor.set(s.name, SENSOR_COLORS[sensorColor.size % SENSOR_COLORS.length]);
        }
        entry.color = sensorColor.get(s.name);
      }
      let rounded = false;
      let barInterval = 0;
      if (isBar && barsOverEvents) {
        s.xOffsetMs = barIntervalMs(s) / 2;
        intervalBarSeries(entry, s.points, (start) => eventEnd(s, start));
      } else if (isBar) {
        Object.assign(entry, {
          barGap: "-100%", // overlay sources, as in the Vega-Lite bar chart
          large: true,
          itemStyle: { opacity: 0.7 },
        });
        // A bar stands for one event, so draw it one event resolution wide rather than leaving that to ECharts' guess (see barWidthPx).
        barInterval = barIntervalMs(s);
        const width = barWidthPx(barInterval, xDomainSpan, gridWidth);
        if (width) entry.barWidth = width;
        // An event covers the resolution that FOLLOWS its start, and the Vega-Lite bar chart draws it that way,
        // but ECharts centres a bar on its x value.
        // Plotting each bar half a resolution late lands it on its own event; the tooltip reads the real event start back off the series' points (see nearestRealPoint).
        if (barInterval > 0) {
          s.xOffsetMs = barInterval / 2;
          entry.data = s.points.map((p) => [p[0] + s.xOffsetMs, p[1], p[2]]);
        }
      } else {
        const lineStyle = { width: 2.2, type: lineTypeForSource(s.source) };
        // Round the stepped corners when the series is sparse enough to see them.
        // The initial data uses a data-space cut (roundedStepData) as a fallback;
        // refreshRoundedSteps then recomputes it with corners cut a fixed number of
        // *pixels* deep (recorded in roundedList), so the arcs stay circular at any
        // zoom level. The tooltip snaps back to the real points (seriesTooltipFormatter),
        // so the extra vertices are purely visual. Dense series keep sharp steps + LTTB.
        if (!groupIsInstantaneous && s.points.length <= STEP_ROUND_MAX_POINTS && s.points.length >= 2) {
          rounded = true;
          Object.assign(entry, {
            data: withSegmentEnds(roundedStepData(s.points, STEP_ROUND_FRACTION)),
            encode: { x: [0, SEGMENT_END_DIM, SEGMENT_START_DIM], y: 1 },
            smooth: 0.6, // arc the cut corners; straight runs stay straight (collinear)
            showSymbol: false,
            lineStyle: lineStyle,
          });
        } else {
          Object.assign(entry, {
            data: withSegmentEnds(s.points),
            encode: { x: [0, SEGMENT_END_DIM, SEGMENT_START_DIM], y: 1 },
            ...(groupIsInstantaneous ? {} : { step: "end" }), // step-after for interval data
            showSymbol: false,
            sampling: "lttb", // downsample to the available pixels, preserving peaks
            large: true, // batched canvas path: faster redraws while panning/zooming
            largeThreshold: 1000,
            lineStyle: lineStyle,
          });
        }
      }
      series.push(entry);
      seriesMeta.push(s);
      if (isBar && entry.barWidth) {
        // Record for the zoom-driven re-width (see refreshBarWidths).
        barList.push({ seriesIndex: series.length - 1, gridIndex: i, intervalMs: barInterval });
      }
      if (rounded) {
        // Record for the pixel-accurate corner recompute (see refreshRoundedSteps).
        roundedList.push({ seriesIndex: series.length - 1, points: s.points, gridIndex: i });
      }
    });
    // Draft values (see draft-values.js) overlay the first subplot, which on the sensor page shows the sensor they are for.
    if (i === 0 && showsDraftValues(opts)) {
      series.push(buildDraftValuesSeries(opts.draftValues, i));
      seriesMeta.push({ isDraft: true, name: DRAFT_VALUES_NAME, unit: group.units[0] || "", drafts: opts.draftValues });
    }
    // So do the values a preview of them would save, and the existing values those supersede.
    if (i === 0 && opts.previewValues) {
      const unit = group.units[0] || "";
      series.push(buildPreviewValuesSeries(opts.previewValues.points, i));
      seriesMeta.push({ isDraft: true, name: PREVIEW_VALUES_NAME, label: "Value to save", unit: unit, drafts: opts.previewValues.points });
      if (opts.previewValues.superseded.length > 0) {
        series.push(buildSupersededValuesSeries(opts.previewValues.superseded, i));
        seriesMeta.push({ isSuperseded: true, name: SUPERSEDED_VALUES_NAME, unit: unit, overlaps: opts.previewValues.superseded });
      }
    }
  });

  // Title above the bottom legend: "Sensor" for multi-sensor (asset) charts,
  // "Source" for single-sensor (sensor page) charts, as in the Vega-Lite charts.
  const bottomLegendTitle = legendsBelow
    ? {
        type: "text",
        left: GRID_LEFT,
        top: bottomLegendTitleTop,
        style: {
          text: groups[0].nameBySensor ? "Sensor" : "Source",
          font: "bold " + FONT_SIZE + "px " + CHART_FONT,
          fill: "#222",
        },
      }
    : null;

  if (legendsBelow) {
    // One combined legend below all subplots, stacked vertically (one entry per
    // row) as in the Vega-Lite charts rather than wrapping horizontally.
    legends.push({
      // "plain" (not "scroll"): the container height already grows to fit every
      // entry (see legendHeight), so all entries show without pagination
      // controls that would otherwise eat the space and hide the items.
      data: Array.from(new Set(seriesMeta.filter(Boolean).map((s) => s.name))), // null = annotation carrier
      type: "plain",
      orient: bottomLegendVertical ? "vertical" : "horizontal",
      left: GRID_LEFT,
      right: bottomLegendVertical ? undefined : 30,
      top: bottomLegendTop,
      itemWidth: 18,
      itemGap: bottomLegendVertical ? 6 : 12,
      textStyle: { fontSize: FONT_SIZE },
      tooltip: { show: true },
    });
  }

  // Source line-style key, as in the Vega-Lite charts' "Source" legend:
  // a vertical column at the bottom-left, below the chart / bottom legend.
  const sourceKey = showSourceKey ? buildSourceKey(sourceKeyLeft, sourceKeyTop) : null;

  const allAxisIndices = xAxes.map((_, i) => i);
  const toolbox = toolboxFeatures(elementId, opts.datasetName, opts.isSensorPage, true);
  if (toolbox.feature.dataZoom) toolbox.feature.dataZoom.xAxisIndex = allAxisIndices; // absent on touch
  // Keep a line segment or a bar that reaches into view from outside it (see SEGMENT_END_DIM).
  // A series with one x-dimension is filtered as before.
  if (toolbox.feature.dataZoom) toolbox.feature.dataZoom.filterMode = "weakFilter";
  toolbox.top = TOOLBOX_TOP; // drop the buttons below the (now higher) subplot title

  // Record the rounded series for pixel-space corner recompute. Skip when this call
  // builds a Charge Point companion subplot (its series get re-indexed by the caller,
  // so the recorded indices wouldn't line up); those keep their data-space rounding.
  if (!opts._companion) {
    instance._roundedSeries = roundedList;
    instance._barSeries = barList;
    instance._gridWidth = gridWidth;
    // Full visible time span, for the equidistant/adaptive x-axis ticks (see refreshTimeTicks).
    instance._xDomainSpan = xDomainSpan;
    // Context for the per-subplot annotation hover/pin handling (see wireAnnotationHover).
    instance._annotCtx = annotations.length > 0 ? { annotations: annotations, grids: annotGrids } : null;
  }

  return {
    textStyle: { fontFamily: CHART_FONT, fontSize: FONT_SIZE },
    graphic: [sourceKey, bottomLegendTitle].filter(Boolean),
    grid: grids,
    title: titles,
    xAxis: xAxes,
    yAxis: yAxes,
    series: series,
    legend: legends,
    axisPointer: {
      link: [{ xAxisIndex: "all" }], // sync the ruler across subplots
    },
    tooltip: {
      // Axis trigger so hovering anywhere snaps to the nearest data point (the
      // ruler), as in the Vega-Lite charts, instead of requiring a direct hit on
      // the thin line. The formatter then shows just that nearest point.
      trigger: "axis",
      confine: true,
      // On touch, show the tooltip on TAP only (not on the swipe/move), so a
      // one-finger drag scrolls the page instead of being swallowed by the tooltip.
      triggerOn: IS_TOUCH ? "click" : "mousemove|click",
      enterable: IS_TOUCH,
      // Force pointer-events on the tooltip so a tap lands on IT (target != canvas)
      // and wireTouchTooltipDismiss can close it; enterable alone left it click-through.
      extraCssText: IS_TOUCH ? "pointer-events: auto;" : undefined,
      axisPointer: { type: "line" },
      formatter: seriesTooltipFormatter(seriesMeta, instance),
    },
    toolbox: toolbox,
    dataZoom: [
      // Mouse-wheel zoom, and Ctrl+drag to pan. Plain drag is left to the toolbox
      // marquee zoom (pre-selected in wireZoomInteractions), so pan uses the Ctrl
      // modifier — matching the on-page "Hold Ctrl + drag to pan" hint. throttle
      // coalesces rapid wheel/drag ticks so we redraw at most every ~80 ms.
      {
        type: "inside",
        xAxisIndex: allAxisIndices,
        filterMode: "weakFilter", // see the toolbox zoom above
        throttle: 80,
        zoomOnMouseWheel: true, // desktop wheel zoom; touch pinch zoom is always on
        moveOnMouseWheel: false,
        // Drag pans whenever the marquee zoom tool is OFF (desktop pan mode, or a
        // touch horizontal drag). When the marquee is ON it captures the drag (zoom)
        // and this is shadowed. See wireZoomInteractions for the mode/Ctrl handling.
        // On touch, preventDefaultMouseMove:false lets a vertical swipe scroll the page.
        moveOnMouseMove: true,
        preventDefaultMouseMove: !IS_TOUCH,
      },
    ],
  };
}

/* ============================== histogram ============================== */

// Nice bin width (1/2/5 × 10^k), aiming for ~10 bins as Vega-Lite does
function niceBinWidth(span, targetBins) {
  const rawStep = span / targetBins;
  const magnitude = Math.pow(10, Math.floor(Math.log10(rawStep)));
  for (const m of [1, 2, 5, 10]) {
    if (rawStep <= m * magnitude) {
      return m * magnitude;
    }
  }
  return 10 * magnitude;
}

function buildHistogramOption(elementId, data, opts) {
  const rows = numericRows(data);
  if (rows.length === 0) {
    return null;
  }
  const container = document.getElementById(elementId);
  container.style.height = TOP_OFFSET + 400 + BOTTOM_OFFSET + "px";

  const values = rows.map((r) => r.event_value);
  const lo = Math.min(...values);
  const hi = Math.max(...values);
  const width = niceBinWidth(hi - lo || 1, 10);
  const start = Math.floor(lo / width) * width;
  const numBins = Math.max(Math.ceil((hi - start) / width), 1);
  const unit = rows[0].sensor ? rows[0].sensor.unit || "" : "";
  const sensorType = (opts.groupSpec && opts.groupSpec[0] && opts.groupSpec[0]["sensor-type"]) || "";

  // Count values per bin, per source
  const sourceLabels = computeSourceLabels(rows.map((row) => row.source));
  const sources = new Map(); // label -> counts array
  for (const row of rows) {
    const source = row.source || {};
    const label = sourceLabels.get(source.id) || sourceLabel(source);
    if (!sources.has(label)) {
      sources.set(label, new Array(numBins).fill(0));
    }
    let bin = Math.floor((row.event_value - start) / width);
    bin = Math.min(Math.max(bin, 0), numBins - 1);
    sources.get(label)[bin] += 1;
  }
  const binLabels = [];
  for (let b = 0; b < numBins; b++) {
    binLabels.push(formatQuantity(start + b * width, "") + " – " + formatQuantity(start + (b + 1) * width, ""));
  }

  const series = [];
  for (const [label, counts] of sources) {
    series.push({
      name: label,
      type: "bar",
      data: counts,
      stack: "counts", // stack sources, as in the Vega-Lite histogram
      barCategoryGap: "0%", // contiguous bins, as in the Vega-Lite histogram
      itemStyle: { opacity: 0.7 },
      animation: false,
    });
  }

  return {
    grid: { top: TOP_OFFSET + 60, height: 320, left: GRID_LEFT, right: opts.legendsBelow ? 30 : LEGEND_WIDTH + 40 },
    series: series,
    xAxis: {
      type: "category",
      data: binLabels,
      position: "top", // bin labels at the top, as in the Vega-Lite histogram
      name: yAxisTitle(sensorType, [unit]),
      nameLocation: "middle",
      nameGap: 40,
      nameTextStyle: { fontSize: FONT_SIZE, fontWeight: "bold", color: "#222" },
      axisLabel: { fontSize: FONT_SIZE },
    },
    yAxis: {
      type: "value",
      name: "Count",
      nameLocation: "end",
      nameTextStyle: { fontSize: FONT_SIZE, fontWeight: "bold", color: "#222", align: "left", padding: [0, 0, 4, -GRID_LEFT + 16] },
      splitLine: { show: true, lineStyle: { opacity: 0.7 } },
    },
    legend: {
      data: Array.from(sources.keys()),
      type: "scroll",
      orient: opts.legendsBelow ? "horizontal" : "vertical",
      right: opts.legendsBelow ? undefined : 8,
      left: opts.legendsBelow ? GRID_LEFT : undefined,
      top: opts.legendsBelow ? TOP_OFFSET + 395 : TOP_OFFSET + 60,
      textStyle: { fontSize: FONT_SIZE },
      tooltip: { show: true },
    },
    tooltip: {
      trigger: "item",
      confine: true,
      formatter: (params) => {
        if (params.componentType === "legend") {
          return escapeHtml(params.name);
        }
        return tooltipTable([
          [capFirst(sensorType || "value") + (unit ? " (" + unit + ")" : ""), binLabels[params.dataIndex]],
          ["Count", params.value],
          ["Source", params.seriesName],
        ]);
      },
    },
    textStyle: { fontFamily: CHART_FONT, fontSize: FONT_SIZE },
    toolbox: toolboxFeatures(elementId, opts.datasetName, opts.isSensorPage),
  };
}

/* ============================== heatmaps ============================== */

function buildHeatmapOption(elementId, data, opts) {
  const split = opts.chartType === "weekly-heatmap" ? "weekly" : "daily";
  const rows = mostPrevalentSourceRows(numericRows(data));
  if (rows.length === 0) {
    return null;
  }
  const resMs = inferResolutionMs(rows);
  const slotsPerDay = Math.max(Math.round((24 * 60 * 60 * 1000) / resMs), 1);
  const numSlots = split === "daily" ? slotsPerDay : 7 * slotsPerDay;
  const unit = rows[0].sensor ? rows[0].sensor.unit || "" : "";
  const sensorType = (opts.groupSpec && opts.groupSpec[0] && opts.groupSpec[0]["sensor-type"]) || "";
  const source = rows[0].source || {};

  // y categories: one row per day (daily) or per week starting Sunday (weekly)
  const yKey = (d) => {
    const day = new Date(d.getFullYear(), d.getMonth(), d.getDate());
    if (split === "weekly") {
      day.setDate(day.getDate() - day.getDay()); // back to Sunday
    }
    return day.getTime();
  };
  const yKeys = Array.from(new Set(rows.map((r) => yKey(new Date(r.event_start))))).sort((a, b) => a - b);
  const yIndex = new Map(yKeys.map((k, i) => [k, i]));

  const cells = [];
  let minVal = 0;
  let maxVal = 0;
  for (const row of rows) {
    const d = new Date(row.event_start);
    const minutesOfDay = d.getHours() * 60 + d.getMinutes();
    const slotOfDay = Math.floor((minutesOfDay * 60 * 1000) / resMs);
    const x = split === "daily" ? slotOfDay : d.getDay() * slotsPerDay + slotOfDay;
    const y = yIndex.get(yKey(d));
    cells.push({ value: [x, y, row.event_value], row: row });
    minVal = Math.min(minVal, row.event_value);
    maxVal = Math.max(maxVal, row.event_value);
  }
  // Symmetric range so that 0 sits at the white center of the diverging scale
  const absMax = Math.max(Math.abs(minVal), Math.abs(maxVal)) || 1;

  const xLabels = [];
  for (let i = 0; i < numSlots; i++) {
    if (split === "daily") {
      const minutes = Math.round((i * resMs) / 60000);
      xLabels.push(String(Math.floor(minutes / 60)).padStart(2, "0") + ":" + String(minutes % 60).padStart(2, "0"));
    } else {
      xLabels.push(DAY_NAMES[Math.floor(i / slotsPerDay)]);
    }
  }
  const labelEvery = split === "daily" ? Math.max(Math.round(slotsPerDay / 12), 1) : slotsPerDay;

  const gridHeight = Math.min(Math.max(yKeys.length * 26, 120), 460);
  const container = document.getElementById(elementId);
  container.style.height = TOP_OFFSET + gridHeight + BOTTOM_OFFSET + 40 + "px";

  return {
    grid: { top: TOP_OFFSET + 20, height: gridHeight, left: 110, right: LEGEND_WIDTH + 40 },
    xAxis: {
      type: "category",
      data: xLabels,
      splitArea: { show: false },
      axisLabel: {
        interval: (idx) => idx % labelEvery === 0,
        fontSize: 10,
      },
    },
    yAxis: {
      type: "category",
      data: yKeys.map(formatDate),
      inverse: true, // earliest at the top, as in the Vega-Lite heatmaps
      name: yAxisTitle(sensorType, [unit]),
      nameLocation: "start", // the top of an inverse axis; at its end, the title would overlap the x-axis labels
      nameTextStyle: { fontSize: FONT_SIZE, fontWeight: "bold", color: "#222", align: "left", padding: [0, 0, 4, -94] },
    },
    visualMap: {
      type: "continuous",
      min: -absMax,
      max: absMax,
      calculable: true, // draggable handles to filter the value range
      orient: "vertical",
      right: 30,
      top: TOP_OFFSET + 20,
      inRange: { color: BLUE_ORANGE },
      text: [formatQuantity(absMax, unit), formatQuantity(-absMax, unit)],
      textStyle: { fontSize: 10 },
    },
    tooltip: {
      confine: true,
      formatter: (params) => {
        const row = params.data && params.data.row;
        if (!row) {
          return "";
        }
        return tooltipTable([
          ["Time and date", formatFullDate(row.event_start)],
          [capFirst(sensorType || "value"), formatQuantity(row.event_value, unit)],
          ["Source", source.name + " (ID: " + source.id + ")"],
          ["Model", source.model || ""],
          ["Version", source.version || ""],
        ]);
      },
    },
    textStyle: { fontFamily: CHART_FONT, fontSize: FONT_SIZE },
    toolbox: toolboxFeatures(elementId, opts.datasetName, opts.isSensorPage),
    series: [
      {
        type: "heatmap",
        data: cells,
        emphasis: { itemStyle: { borderColor: "#333", borderWidth: 1 } },
        progressive: 5000,
        animation: false,
      },
    ],
  };
}

/* ============================== charge point sessions ============================== */

// Sensor names that report Charge Point session timestamps (unit "s", the value
// is itself an epoch time). Pivoted per (asset, event_start) into session bars,
// mirroring the Vega-Lite "Charge Point sessions" chart's arrival/departure,
// plug-in/plug-out and start/stop-charging layers.
const SESSION_SENSOR_NAMES = [
  "arrival", "departure", "plug in", "plug out", "start charging", "stop charging",
];

// Pivot session-marker rows into one record per (asset, session): each holds up
// to three timestamp pairs (in ms) reported for that session. Rows for the same
// session share both their asset and their event_start (the belief time at which
// the session's timestamps were reported), which is how Vega-Lite groups them too.
function pivotChargePointSessions(data) {
  const groups = new Map();
  for (const row of data || []) {
    const sensor = row.sensor || {};
    if (sensor.unit !== "s" || !SESSION_SENSOR_NAMES.includes(sensor.name)) {
      continue;
    }
    const ms = row.event_value instanceof Date ? row.event_value.getTime() : row.event_value;
    if (typeof ms !== "number" || !isFinite(ms) || ms <= 0) {
      continue;
    }
    const assetId = sensor.asset_id;
    const key = assetId + "_" + row.event_start;
    if (!groups.has(key)) {
      groups.set(key, {
        assetId: assetId,
        assetLabel: sensor.asset_description || "Asset " + assetId,
      });
    }
    groups.get(key)[sensor.name] = ms;
  }
  return Array.from(groups.values());
}

// Distinguish charge point assets that share the same description, mirroring
// computeSourceLabels: unique descriptions are shown as-is, duplicates get their id appended.
function computeAssetLabels(sessions) {
  const byId = new Map();
  for (const s of sessions) {
    if (!byId.has(s.assetId)) byId.set(s.assetId, s.assetLabel);
  }
  const nameCount = new Map();
  for (const label of byId.values()) {
    nameCount.set(label, (nameCount.get(label) || 0) + 1);
  }
  const labels = new Map();
  for (const [id, label] of byId) {
    labels.set(id, nameCount.get(label) === 1 ? label : label + " (ID: " + id + ")");
  }
  return labels;
}

// Group sessions by charge point asset, in order of first appearance.
function groupSessionsByAsset(sessions) {
  const byAsset = new Map();
  for (const s of sessions) {
    if (!byAsset.has(s.assetId)) byAsset.set(s.assetId, []);
    byAsset.get(s.assetId).push(s);
  }
  return byAsset;
}

// Build one "line" series per asset, holding all of its session segments (from -> to, on the asset's category row).
// ECharts' cost per series far exceeds its cost per point, so a series per session made the chart slow with many sessions.
// The series is named by asset, so ECharts' native legend groups every layer of the same asset under one clickable, color-coded entry,
// matching Vega-Lite's per-asset color legend and its "click legend to filter" behavior.
// Every point is drawn at its first x-dimension, and also carries both ends of its segment as x-dimensions (encode: x [0, 2, 3]),
// and the zoom's weakFilter drops a point only when all of its x-dimensions are out of the window on the same side,
// so zooming into the middle of a long segment keeps it, where plain points would both be dropped and the segment vanish.
// A third point, without a position in time, ends each segment, so that the line does not run on to the next one.
// It carries both ends, too, so the zoom keeps or drops it together with its segment.
// (Leaving out its y-value instead would not do: with a single asset, a category axis places any value on its one row.)
// The segments are silent: hover is handled by the asset's own hit areas (see buildSessionHitSeries).
function buildSessionSegmentSeries(sessionsByAsset, fromKey, toKey, categoryIndex, lineWidth, lineDash) {
  const series = [];
  for (const [assetId, sessions] of sessionsByAsset) {
    const catIdx = categoryIndex.get(assetId);
    const data = [];
    for (const s of sessions) {
      const from = s[fromKey];
      const to = s[toKey];
      if (typeof from !== "number" || typeof to !== "number") continue;
      data.push([from, catIdx, to, from], [to, catIdx, from, to], [NaN, catIdx, from, to]);
    }
    if (data.length === 0) continue;
    series.push({
      name: sessions[0].assetLabel,
      type: "line",
      xAxisIndex: 0,
      yAxisIndex: 0,
      symbol: "none",
      showSymbol: false,
      connectNulls: false,
      animation: false,
      color: SENSOR_COLORS[catIdx % SENSOR_COLORS.length],
      lineStyle: { width: lineWidth, type: lineDash || "solid" },
      emphasis: { focus: "series", lineStyle: { width: lineWidth + 2 } },
      encode: { x: [0, 2, 3], y: 1 },
      data: data,
      silent: true,
      z: 2,
    });
  }
  return series;
}

// Height in pixels of a session's hover area, much taller than its thinnest line so that the lines are easy to hover.
const SESSION_HIT_HEIGHT = 16;

// The timestamps a session tooltip lists, in the order a session runs through them.
const SESSION_TOOLTIP_ROWS = [
  ["arrival", "Arrival"], ["plug in", "Plug-in"], ["start charging", "Start charging"],
  ["stop charging", "Stop charging"], ["plug out", "Plug-out"], ["departure", "Departure"],
];

// The tooltip of one session: all of its timestamps, and its asset.
function sessionTooltip(session) {
  const rows = SESSION_TOOLTIP_ROWS
    .filter(([key]) => typeof session[key] === "number")
    .map(([key, label]) => [label, formatFullDate(session[key])]);
  rows.push(["Asset", session.assetLabel]);
  return tooltipTable(rows);
}

// Draw a session's hit area: a rectangle in pixel space, clipped to the subplot.
function renderSessionHitArea(params, api) {
  const start = api.coord([api.value(0), api.value(2)]);
  const end = api.coord([api.value(1), api.value(2)]);
  const shape = echarts.graphic.clipRectByRect(
    { x: start[0], y: start[1] - SESSION_HIT_HEIGHT / 2, width: Math.max(end[0] - start[0], 1), height: SESSION_HIT_HEIGHT },
    { x: params.coordSys.x, y: params.coordSys.y, width: params.coordSys.width, height: params.coordSys.height }
  );
  return shape ? { type: "rect", shape: shape, style: { fill: "rgba(0,0,0,0.001)" } } : null;
}

// One invisible hit area per session, spanning the whole session (its earliest to its latest timestamp),
// so hovering anywhere along it, including between its layers, shows one tooltip with all of its timestamps.
// A custom series draws a rectangle in pixel space, so the area stays hoverable at every zoom level
// (a line's symbols are spaced in time, and leave gaps once zoomed in), and its items carry the data index the item tooltip needs.
// Each asset's sessions share one series, for speed (see buildSessionSegmentSeries).
// It is named after the asset, like the visible lines, so it adds no legend entry and follows the legend's toggling.
function buildSessionHitSeries(sessionsByAsset, categoryIndex) {
  const series = [];
  for (const [assetId, sessions] of sessionsByAsset) {
    const catIdx = categoryIndex.get(assetId);
    series.push({
      name: sessions[0].assetLabel,
      type: "custom",
      xAxisIndex: 0,
      yAxisIndex: 0,
      color: SENSOR_COLORS[catIdx % SENSOR_COLORS.length],
      animation: false,
      progressive: 0, // draw all hit areas at once, however many, so that none is missing under the pointer
      legendHoverLink: false,
      clip: true,
      emphasis: { disabled: true },
      encode: { x: [0, 1], y: 2 },
      // Every session has at least one timestamp (see pivotChargePointSessions), so data and sessions share their indices.
      data: sessions.map((s) => {
        const times = SESSION_SENSOR_NAMES.map((key) => s[key]).filter((t) => typeof t === "number");
        return [Math.min(...times), Math.max(...times), catIdx];
      }),
      tooltip: { formatter: (params) => sessionTooltip(sessions[params.dataIndex]) },
      renderItem: renderSessionHitArea,
      z: 3,
    });
  }
  return series;
}

// The graph titles and sensor name that the Charge Points chart goes by come in as opts.chargePointChart,
// from the registry of asset chart types, whose layout of the Charge Points chart uses the same names (CHARGE_POINT_CHART_NAMES in chart_types.py):
// - sessionsTitle: the dashboard group holding the raw session-marker sensors (arrival, departure, plug in/out, start/stop charging).
//   Their values are epoch timestamps, not plottable quantities, so (like Vega-Lite) only the Charge Points chart type shows them;
//   the default multi-sensor view hides this group.
// - companionTitles: the two companion subplots Vega-Lite shows alongside the sessions chart (when present in the dashboard config),
//   restricted the same way the Python chart builder restricts them (see chart_for_chargepoint_sessions in belief_charts.py).
// - powerFlowTitle and powerSensorName: of the power flows, only this sensor is shown.

// Graph titles are matched as the Vega-Lite chart shows them, i.e. with a capital first letter,
// so a graph titled "prices" counts as a Prices graph (see charge_point_companion_graph in belief_charts.py).
function capitalizeTitle(title) {
  return title ? title[0].toUpperCase() + title.slice(1) : title;
}

/**
 * Whether the Charge Points chart shows this graph below its sessions.
 *
 * @param {string} title - The graph's title, as in sensors_to_show.
 * @param {Object} chargePointChart - The names the Charge Points chart goes by (CHARGE_POINT_CHART_NAMES in chart_types.py).
 * @returns {boolean}
 */
export function isChargePointCompanionTitle(title, chargePointChart) {
  return ((chargePointChart || {}).companionTitles || []).includes(capitalizeTitle(title));
}

/**
 * The names the Charge Points chart goes by, which an asset chart needs to tell its graphs apart.
 *
 * Throws when they are missing, rather than drawing an untitled sessions chart, or a default chart that shows the session timestamps:
 * includes/graphs.html always passes them, so their absence is a mistake in the caller, which should show.
 *
 * @param {Object} opts - The fast chart options.
 * @returns {Object} - opts.chargePointChart.
 */
function requireChargePointChart(opts) {
  if (!opts.chargePointChart) {
    throw new Error("An asset chart needs opts.chargePointChart (CHARGE_POINT_CHART_NAMES in chart_types.py) to tell its graphs apart.");
  }
  return opts.chargePointChart;
}

export function buildChargePointSessionsOption(elementId, data, opts) {
  const chargePointChart = requireChargePointChart(opts);
  const sessions = pivotChargePointSessions(data);
  if (sessions.length === 0) {
    return null;
  }
  const assetLabels = computeAssetLabels(sessions);
  for (const s of sessions) {
    s.assetLabel = assetLabels.get(s.assetId);
  }

  // y categories: one row per charge point asset, in order of first appearance
  const categoryOrder = [];
  const categoryIndex = new Map();
  for (const s of sessions) {
    if (!categoryIndex.has(s.assetId)) {
      categoryIndex.set(s.assetId, categoryOrder.length);
      categoryOrder.push(s.assetLabel);
    }
  }

  const sessionsByAsset = groupSessionsByAsset(sessions);
  const sessionSeries = [
    ...buildSessionSegmentSeries(sessionsByAsset, "arrival", "departure", categoryIndex, 1.5, "dashed"),
    ...buildSessionSegmentSeries(sessionsByAsset, "plug in", "plug out", categoryIndex, 2.5, "solid"),
    ...buildSessionSegmentSeries(sessionsByAsset, "start charging", "stop charging", categoryIndex, 6, "solid"),
    ...buildSessionHitSeries(sessionsByAsset, categoryIndex),
  ];

  // Same two companion subplots Vega-Lite stacks below the sessions chart, built
  // via the normal multi-sensor line-chart renderer and spliced in underneath.
  const companionSpec = (opts.groupSpec || []).filter((g) => isChargePointCompanionTitle(g.title, chargePointChart));
  let companionGroups = companionSpec.length > 0 ? groupData(data, companionSpec) : [];
  // groupData() falls back to grouping any row not covered by companionSpec's
  // sensor-ids by unit, producing extra ad-hoc groups for the asset's other
  // sensors (soc, power, ...) — drop everything except the two intended titles.
  companionGroups = companionGroups
    .filter((g) => isChargePointCompanionTitle(g.title, chargePointChart))
    .map((g) =>
      capitalizeTitle(g.title) === chargePointChart.powerFlowTitle
        ? Object.assign({}, g, { series: g.series.filter((s) => s.sensorName === chargePointChart.powerSensorName) })
        : g
    )
    .filter((g) => g.series.length > 0);

  // Give every subplot's x-axis the same explicit time domain, spanning both the
  // session timestamps (arrival/departure/etc., which can fall outside the belief
  // report window) and the companion sensors' event times. Without this, each
  // "time" axis auto-scales to its own series' range independently, so the same
  // clock time lands at a different x position in each subplot — unlike Vega-Lite,
  // which shares one scale across all layered/concatenated charts.
  let minTime = Infinity;
  let maxTime = -Infinity;
  for (const row of data || []) {
    if (typeof row.event_start === "number") {
      if (row.event_start < minTime) minTime = row.event_start;
      if (row.event_start > maxTime) maxTime = row.event_start;
    }
  }
  for (const s of sessions) {
    for (const key of SESSION_SENSOR_NAMES) {
      const t = s[key];
      if (typeof t === "number") {
        if (t < minTime) minTime = t;
        if (t > maxTime) maxTime = t;
      }
    }
  }
  const sharedTimeDomain = isFinite(minTime) && isFinite(maxTime) ? { min: minTime, max: maxTime } : {};
  // Give the sessions chart (and its companion subplots) the same equidistant,
  // adaptive x-axis ticks as the line charts (see refreshTimeTicks).
  const sessionsInstance = instances[elementId];
  if (sessionsInstance) {
    sessionsInstance._xDomainSpan = isFinite(minTime) && isFinite(maxTime) ? maxTime - minTime : 0;
  }

  const container = document.getElementById(elementId);
  const gridGap = SIDE_GRID_GAP;
  const containerWidth = container.clientWidth || 800;
  const plotCenter = (GRID_LEFT + containerWidth - 30) / 2;

  const sessionsTop = TOP_OFFSET;
  const sessionsGridHeight = Math.min(Math.max(categoryOrder.length * 32, 160), 460);
  const sessionsBottom = sessionsTop + sessionsGridHeight;

  // Side legend of asset colors, one entry per asset, matching the per-subplot
  // side legend style used by the other charts; clicking an entry toggles every
  // layer of that asset (they all share its name), just like Vega-Lite.
  const legendRowHeight = FONT_SIZE + 6;
  const legendContentHeight = categoryOrder.length * legendRowHeight;
  const legendTop = sessionsTop + Math.max(0, (sessionsGridHeight - legendContentHeight) / 2);

  const grids = [{ top: sessionsTop, height: sessionsGridHeight, left: GRID_LEFT, right: LEGEND_WIDTH + 40, containLabel: false }];
  const xAxes = [Object.assign({
    type: "time", // nice-aligned clock-time ticks (see line chart); minInterval biases granularity
    gridIndex: 0,
    axisLine: { onZero: false },
    // The ruler would highlight the session point nearest in time, which is often another charger's session.
    // Hover over a session is answered by its own hit area instead (see buildSessionHitSeries).
    axisPointer: { show: true, triggerEmphasis: false },
    splitLine: { show: true, lineStyle: { opacity: 0.5 } },
    axisLabel: { fontSize: FONT_SIZE, color: "#222", formatter: xAxisTimeFormatter, hideOverlap: true },
  }, sharedTimeDomain)];
  const yAxes = [{
    type: "category",
    gridIndex: 0,
    data: categoryOrder,
    name: "Sessions",
    nameLocation: "end",
    nameTextStyle: { fontSize: FONT_SIZE, fontWeight: "bold", color: "#222", align: "left", padding: [0, 0, 4, -GRID_LEFT + 16] },
    axisLabel: { show: false },
    axisTick: { show: false },
    splitLine: { show: false },
  }];
  const titles = [{
    text: chargePointChart.sessionsTitle,
    left: plotCenter,
    textAlign: "center",
    top: sessionsTop - TITLE_RAISE,
    textStyle: { fontSize: Math.round(FONT_SIZE * 1.25), color: "#222" },
  }];
  const legends = [{
    data: categoryOrder,
    type: "scroll",
    tooltip: { show: true },
    orient: "vertical",
    right: 8,
    top: legendTop,
    height: sessionsGridHeight,
    align: "left",
    itemWidth: 18,
    itemGap: 6,
    textStyle: { fontSize: FONT_SIZE, width: LEGEND_WIDTH - 30, overflow: "truncate" },
  }];
  const graphics = [
    { type: "text", left: containerWidth - LEGEND_WIDTH, top: sessionsTop - 20, style: { text: "Asset", font: "bold " + FONT_SIZE + "px " + CHART_FONT, fill: "#222" } },
  ];
  const series = sessionSeries.slice();
  // Aligned 1:1 with the final `series` array: null for the session segment
  // series (they carry their own per-series tooltip), real metadata for the
  // companion series, which rely on the shared seriesTooltipFormatter below.
  const seriesMeta = new Array(sessionSeries.length).fill(null);

  // Splice the companion subplots (each built independently by the normal
  // line-chart renderer, one group at a time so its own Source key — e.g. for
  // Prices' forecaster/scheduler/other sources — lands right above its own
  // subplot instead of a single misplaced key shared across both) in below the
  // sessions chart, re-indexed onto the shared grid/axis/dataZoom set.
  let runningTop = sessionsBottom + gridGap;
  let indexShift = 1;
  companionGroups.forEach((group) => {
    const companionOption = buildLineBarOption(elementId, [group], Object.assign({}, opts, {
      chartType: "line",
      legendsBelow: false,
      isSensorPage: false,
      annotations: [],
      _companion: true, // don't let it record rounded series (they get re-indexed below)
    }));
    const deltaTop = runningTop - companionOption.grid[0].top;
    const shiftedTop = runningTop; // capture before the mutations below shift grid[0].top in place
    companionOption.grid.forEach((g) => { g.top += deltaTop; grids.push(g); });
    companionOption.title.forEach((t) => { t.top += deltaTop; titles.push(t); });
    companionOption.xAxis.forEach((x) => { x.gridIndex = indexShift; Object.assign(x, sharedTimeDomain); xAxes.push(x); });
    companionOption.yAxis.forEach((y) => { y.gridIndex = indexShift; yAxes.push(y); });
    companionOption.series.forEach((s) => {
      s.xAxisIndex = indexShift;
      s.yAxisIndex = indexShift;
      series.push(s);
    });
    seriesMeta.push(...group.series);
    companionOption.legend.forEach((l) => { if (typeof l.top === "number") l.top += deltaTop; legends.push(l); });
    (companionOption.graphic || []).forEach((g) => { if (g && typeof g.top === "number") g.top += deltaTop; if (g) graphics.push(g); });
    // This subplot's own Source key (when present) now sits below its x-axis
    // labels, so reserve an extra SOURCE_KEY_HEIGHT strip before the next subplot
    // to keep it clear. Subplots without a Source key need no extra room.
    const hasSourceKey = (companionOption.graphic || []).some((g) => g && g.type === "group");
    runningTop = shiftedTop + GRID_HEIGHT + gridGap + (hasSourceKey ? SOURCE_KEY_HEIGHT + 12 : 0);
    indexShift += 1;
  });
  const bottomOffset = companionGroups.length > 0
    ? runningTop - gridGap + BOTTOM_OFFSET
    : sessionsBottom + BOTTOM_OFFSET;

  const cs = window.getComputedStyle(container);
  const verticalPadding = (parseFloat(cs.paddingTop) || 0) + (parseFloat(cs.paddingBottom) || 0);
  container.style.height = bottomOffset + verticalPadding + "px";

  const allAxisIndices = xAxes.map((_, i) => i);
  const toolbox = toolboxFeatures(elementId, opts.datasetName, opts.isSensorPage, true);
  if (toolbox.feature.dataZoom) toolbox.feature.dataZoom.xAxisIndex = allAxisIndices; // absent on touch
  // A session is one item spanning its start to its end, which the default filter would drop once both ends are out of the window.
  // weakFilter keeps an item that overlaps the window, and still rescales the companion subplots' y-axes to the visible data.
  if (toolbox.feature.dataZoom) toolbox.feature.dataZoom.filterMode = "weakFilter";
  toolbox.top = TOOLBOX_TOP; // drop the buttons below the subplot title

  return {
    textStyle: { fontFamily: CHART_FONT, fontSize: FONT_SIZE },
    graphic: graphics,
    grid: grids,
    title: titles,
    xAxis: xAxes,
    yAxis: yAxes,
    series: series,
    legend: legends,
    axisPointer: { link: [{ xAxisIndex: "all" }] },
    tooltip: {
      trigger: "item",
      confine: true,
      triggerOn: IS_TOUCH ? "click" : "mousemove|click", // tap-only on touch (see line chart)
      enterable: IS_TOUCH,
      extraCssText: IS_TOUCH ? "pointer-events: auto;" : undefined,
      formatter: seriesTooltipFormatter(seriesMeta, sessionsInstance),
    },
    toolbox: toolbox,
    dataZoom: [
      // Wheel zoom + Ctrl+drag pan; plain drag is the pre-selected marquee zoom.
      {
        type: "inside",
        xAxisIndex: allAxisIndices,
        filterMode: "weakFilter", // see the toolbox zoom above
        throttle: 80,
        zoomOnMouseWheel: true, // desktop wheel zoom; touch pinch zoom is always on
        moveOnMouseWheel: false,
        // Drag pans whenever the marquee zoom tool is OFF (desktop pan mode, or a
        // touch horizontal drag). When the marquee is ON it captures the drag (zoom)
        // and this is shadowed. See wireZoomInteractions for the mode/Ctrl handling.
        // On touch, preventDefaultMouseMove:false lets a vertical swipe scroll the page.
        moveOnMouseMove: true,
        preventDefaultMouseMove: !IS_TOUCH,
      },
    ],
  };
}

/* ============================== main entry points ============================== */

/**
 * Render (or re-render) the fast chart into the given container element.
 *
 * @param {string} elementId - The id of the container div.
 * @param {Object[]} data - Decompressed chart data rows.
 * @param {Object} [options] - { groupSpec, chartType, legendsBelow, datasetName,
 *   fullBeliefInfo }.
 *   chartType: "line" (default), "bar-chart", "histogram", "daily-heatmap",
 *   "weekly-heatmap" or "charge-point-sessions" (see fastChartDrawsChartType);
 *   the legacy names "bar_chart", "daily_heatmap" and "weekly_heatmap" are accepted, too.
 */
export function renderFastChart(elementId, data, options) {
  const container = document.getElementById(elementId);
  if (!container || typeof echarts === "undefined") {
    return;
  }
  // Work with the public chart type name, also when given a legacy one.
  const opts = { ...(options || {}) };
  opts.chartType = publicChartTypeName(opts.chartType);

  let instance = instances[elementId];
  if (!instance || instance.chart.isDisposed()) {
    const chart = echarts.init(container, null, { renderer: "canvas" });
    instance = { chart: chart, resizeTimer: null, lastArgs: null, lastOption: null, replayMotion: null };
    instance._lastWidth = container.clientWidth;
    // Re-render on resize (debounced), so centered titles stay centered — but ONLY when
    // the WIDTH changed. A height-only resize (mobile browsers fire one when the address
    // bar shows/hides on scroll) would otherwise re-render with notMerge and reset the
    // zoom. Layout only depends on width, so height-only resizes are safely ignored.
    instance.onResize = () => {
      if (instance.chart.isDisposed()) return;
      const width = instance.chart.getDom().clientWidth;
      if (width === instance._lastWidth) return;
      instance._lastWidth = width;
      clearTimeout(instance.resizeTimer);
      instance.resizeTimer = setTimeout(() => {
        if (!instance.chart.isDisposed() && instance.lastArgs) {
          renderFastChart(elementId, instance.lastArgs.data, instance.lastArgs.options);
        }
      }, 150);
    };
    window.addEventListener("resize", instance.onResize);
    instances[elementId] = instance;
  }
  instance.lastArgs = { data: data, options: options };
  instance.isSensorPage = !!opts.isSensorPage;
  instance.fullBeliefInfo = !!opts.fullBeliefInfo;
  // Range selection (for annotating) is a desktop tool on the time-axis charts; read by toolboxFeatures.
  instance._selectable = !!opts.selectable && !IS_TOUCH && isZoomableChartType(opts.chartType);
  // Zoom/Pan mode persists across re-renders; default to zoom. (Read by toolboxFeatures
  // to colour the initial buttons, and by applyChartMode.)
  if (instance._zoomMode === undefined) instance._zoomMode = true;
  // Ctrl is taken to be released by a re-render (see wireZoomInteractions), so the button colours are set accordingly.
  instance._ctrlHeld = false;

  instance._roundedSeries = []; // rebuilt by buildLineBarOption for line charts with rounded steps
  instance._barSeries = []; // rebuilt by buildLineBarOption for bar charts (see refreshBarWidths)
  instance._xDomainSpan = 0; // set by buildLineBarOption for time-axis charts (equidistant ticks)
  instance._annotCtx = null; // rebuilt by buildLineBarOption when annotations are shown

  let option;
  if (opts.chartType === "histogram") {
    option = buildHistogramOption(elementId, data, opts);
  } else if (opts.chartType === "daily-heatmap" || opts.chartType === "weekly-heatmap") {
    option = buildHeatmapOption(elementId, data, opts);
  } else if (opts.chartType === "charge-point-sessions") {
    option = buildChargePointSessionsOption(elementId, data, opts);
  } else {
    // On the sensor page there is one sensor, and no sessions graph to leave out.
    const sessionsTitle = opts.isSensorPage ? undefined : requireChargePointChart(opts).sessionsTitle;
    const groupSpec = (opts.groupSpec || []).filter((g) => g.title !== sessionsTitle);
    const groups = groupData(data, groupSpec);
    option = groups.length > 0 ? buildLineBarOption(elementId, groups, opts) : null;
  }
  if (!option) {
    option = noDataOption();
  }
  if (instance._selectable && Array.isArray(option.dataZoom) && option.dataZoom.length > 0) {
    option.brush = selectionBrush(option);
  }
  applyDrawScale(option, instance);
  // Settle what would otherwise take extra passes over the rendered chart, each about as costly as the render itself.
  presetTimeTicks(instance, option);
  preRoundSteps(instance, option);
  instance.lastOption = option;
  instance.chart.resize(); // pick up container size changes before drawing
  // Only what is drawn on the page follows the theme: lastOption stays light, and with it the exported images.
  instance.chart.setOption(themedOption(option, { complete: true }), { notMerge: true });

  wireAnnotationHover(instance);
  wirePointerTracking(instance);
  wireZoomInteractions(instance, opts);
  wireZoomRefresh(instance);
  wireSelection(instance, elementId);
  wireDrawing(instance, elementId);
  wireTouchTooltipDismiss(instance, elementId);
  wireReplayRuler(instance);
}

/* ============================== replay ruler ============================== */

const REPLAY_RULER_COLOR = "#555";
const REPLAY_RULER_WIDTH = 1.5;
// In exports, the ruler is a markLine above the series (z 2), so it stays visible inside bars and filled areas,
// at the default z of a markLine, where the ruler was drawn when it was one (as the Vega-Lite chart draws its ruler last).
const REPLAY_RULER_Z = 5;

// The replay's belief time at the given wall time, following the ruler's motion, or null when not replaying.
function replayRulerTime(instance, now = performance.now()) {
  const motion = instance.replayMotion;
  if (!motion) return null;
  const time = motion.time + (now - motion.wallTime) * motion.rate;
  // The ruler stops at the end of its motion, which lies before it while rewinding.
  return motion.rate < 0 ? Math.max(motion.end, time) : Math.min(motion.end, time);
}

// Draw the replay ruler: a vertical rule at the replay's belief time in each time-axis subplot, above the data, or clear it.
// The rules are HTML elements laid over the chart, moved by a CSS transform animation,
// which the browser runs off the main thread: so the ruler keeps moving at a steady speed while the chart redraws its data,
// which can block the main thread for a hundred milliseconds or more on a crowded chart.
// Each rule sits in a lane the size of its subplot, which hides it outside the subplot (also when zoomed in).
function drawReplayRuler(instance) {
  const chart = instance.chart;
  if (!chart || chart.isDisposed()) return;
  if (instance._replayRuler) {
    instance._replayRuler.remove();
    instance._replayRuler = null;
  }
  const motion = instance.replayMotion;
  if (!motion || !instance.lastOption) return;
  const now = performance.now();
  const time = replayRulerTime(instance, now);
  const holder = document.createElement("div");
  holder.className = "replay-ruler";
  holder.style.cssText = "position: absolute; inset: 0; pointer-events: none; z-index: 1;";
  const model = chart.getModel();
  [].concat(instance.lastOption.xAxis || []).forEach((xAxis, i) => {
    if (!xAxis || xAxis.type !== "time") return;
    const gridModel = model.getComponent("grid", xAxis.gridIndex || 0);
    const rect = gridModel && gridModel.coordinateSystem && gridModel.coordinateSystem.getRect();
    // A time axis maps time to pixels linearly, so the ruler moves at a constant pixel speed, too.
    const x = (t) => chart.convertToPixel({ xAxisIndex: i }, t) - rect.x - REPLAY_RULER_WIDTH / 2;
    if (!rect || !isFinite(x(time))) return;
    const lane = document.createElement("div");
    lane.style.cssText = `position: absolute; left: ${rect.x}px; top: ${rect.y}px; width: ${rect.width}px; height: ${rect.height}px; overflow: hidden;`;
    const rule = document.createElement("div");
    rule.style.cssText = `position: absolute; left: 0; top: 0; width: ${REPLAY_RULER_WIDTH}px; height: 100%; background: ${drawingColor(REPLAY_RULER_COLOR)}; will-change: transform;`;
    rule.style.transform = `translateX(${x(time)}px)`;
    if (motion.rate !== 0 && time !== motion.end && typeof rule.animate === "function") {
      const animation = rule.animate(
        [{ transform: `translateX(${x(time)}px)` }, { transform: `translateX(${x(motion.end)}px)` }],
        { duration: (motion.end - time) / motion.rate, easing: "linear", fill: "forwards" }
      );
      // Start from the moment the position was read, rather than from the next frame,
      // which comes late exactly when the chart is busy redrawing.
      animation.startTime = now;
    }
    lane.appendChild(rule);
    holder.appendChild(lane);
  });
  // ECharts' own root, positioned relative to the chart, whose pixel coordinates the lanes use
  chart.getZr().painter.getViewportRoot().appendChild(holder);
  instance._replayRuler = holder;
}

// Redraw the replay ruler now, and whenever zooming or panning moves the time axes.
function wireReplayRuler(instance) {
  const chart = instance.chart;
  if (instance.onReplayRulerZoom) {
    chart.off("dataZoom", instance.onReplayRulerZoom);
  }
  instance.onReplayRulerZoom = () => drawReplayRuler(instance);
  chart.on("dataZoom", instance.onReplayRulerZoom);
  drawReplayRuler(instance);
}

/* ============================== drawing values ============================== */

// Turn the draw tool on (a drag over the first plot draws values, see wireDrawing), or back off to zooming.
// Returns whether the chart offers it at all, which is where it offers the select tool.
export function setFastChartDrawMode(elementId, on) {
  const instance = instances[elementId];
  if (!instance || instance.chart.isDisposed() || !instance._selectable) return false;
  instance._drawMode = !!on;
  if (on) instance._selectMode = false;
  applyChartMode(instance);
  // The room to draw in applies while drawing only.
  if (!on && (isFiniteNumber(instance._drawYMax) || isFiniteNumber(instance._drawYMin))) {
    instance._drawYMax = null;
    instance._drawYMin = null;
    rerenderKeepingZoom(elementId, {});
  }
  return true;
}

// Let the first plot's y-axis reach up to yMax and down to yMin while drawing, so values beyond the data can be drawn.
// Either may be null, to leave that side to the data.
export function setFastChartDrawScale(elementId, yMax, yMin) {
  const instance = instances[elementId];
  if (!instance || instance.chart.isDisposed()) return;
  instance._drawYMax = isFiniteNumber(yMax) ? yMax : null;
  instance._drawYMin = isFiniteNumber(yMin) ? yMin : null;
  rerenderKeepingZoom(elementId, {});
}

// The top of the first plot's y-axis as shown, e.g. to propose a scale to draw on.
export function getFastChartYAxisMax(elementId) {
  const extent = yAxisExtent(elementId);
  return extent ? extent[1] : null;
}

// The bottom of the first plot's y-axis as shown, e.g. to propose a lowest value to draw.
export function getFastChartYAxisMin(elementId) {
  const extent = yAxisExtent(elementId);
  return extent ? extent[0] : null;
}

function yAxisExtent(elementId) {
  const instance = instances[elementId];
  if (!instance || instance.chart.isDisposed()) return null;
  const axis = instance.chart.getModel().getComponent("yAxis", 0);
  return axis && axis.axis ? axis.axis.scale.getExtent() : null;
}

function isFiniteNumber(x) {
  return typeof x === "number" && isFinite(x);
}

// While drawing, stretch the first plot's y-axis to the room to draw in, unless the data reach further.
function applyDrawScale(option, instance) {
  if (!instance._drawMode) return;
  if (!isFiniteNumber(instance._drawYMax) && !isFiniteNumber(instance._drawYMin)) return;
  fitYAxisToDraw(option, instance._drawYMax, instance._drawYMin);
}

// Let the first plot's y-axis reach up to drawMax and down to drawMin (either may be null), unless its values reach further.
// ECharts only calls a function-valued bound for an axis that shows values, so a plot without any (no data and no draft values yet) gets fixed bounds instead.
// Without a bound of its own, an axis keeps zero in view unless it fits the data (scale: true), as ECharts does.
export function fitYAxisToDraw(option, drawMax, drawMin) {
  const yAxis = Array.isArray(option.yAxis) ? option.yAxis[0] : option.yAxis;
  if (!yAxis || yAxis.type !== "value") return;
  let top = isFiniteNumber(drawMax) ? drawMax : null;
  let bottom = isFiniteNumber(drawMin) ? drawMin : null;
  // A lowest value typed above the highest one is read the other way round.
  if (top !== null && bottom !== null && bottom > top) [top, bottom] = [bottom, top];
  const hasValues = (option.series || []).some(
    (s) => (s.yAxisIndex || 0) === 0 && Array.isArray(s.data) && s.data.some((p) => Array.isArray(p) && p[1] !== null && p[1] !== undefined)
  );
  if (!hasValues) {
    yAxis.min = bottom !== null ? bottom : Math.min(0, top);
    yAxis.max = top !== null ? top : Math.max(0, bottom);
    return;
  }
  const bound = (own, extent, side) => {
    if (typeof own === "function") return own(extent);
    if (typeof own === "number") return own;
    return yAxis.scale ? extent[side] : side === "max" ? Math.max(extent.max, 0) : Math.min(extent.min, 0);
  };
  if (top !== null) {
    const max = yAxis.max;
    yAxis.max = (extent) => Math.max(bound(max, extent, "max"), top);
  }
  if (bottom !== null) {
    const min = yAxis.min;
    yAxis.min = (extent) => Math.min(bound(min, extent, "min"), bottom);
  }
}

// The finest step worth keeping in a drawn value: a power of ten no smaller than what one pixel of the y-axis spans.
export function drawnValueStep(valuePerPixel) {
  if (!(valuePerPixel > 0) || !isFinite(valuePerPixel)) return 1;
  return Math.pow(10, Math.ceil(Math.log10(valuePerPixel)));
}

// With the draw tool, a press and drag over the first plot draws a stroke that follows the pointer,
// and on release, the points it went through ({time, value}, in the order drawn) are reported,
// with the step their values are worth rounding to, as a "chartdrawn" DOM event on the chart container.
// The stroke is a plain zrender line, so the chart is not re-rendered while drawing.
function wireDrawing(instance, elementId) {
  const chart = instance.chart;
  const zr = chart.getZr();
  if (instance.onDrawDown) {
    zr.off("mousedown", instance.onDrawDown);
    zr.off("mousemove", instance.onDrawMove);
    zr.off("mouseup", instance.onDrawEnd);
    zr.off("globalout", instance.onDrawEnd);
    instance.onDrawDown = null;
  }
  instance._stroke = null;
  const container = document.getElementById(elementId);
  if (!container || !instance._selectable) return;
  const pointAt = (e) => {
    if (!chart.containPixel({ gridIndex: 0 }, [e.offsetX, e.offsetY])) return null;
    const [time, value] = chart.convertFromPixel({ gridIndex: 0 }, [e.offsetX, e.offsetY]);
    return isFinite(time) && isFinite(value) ? { time: new Date(time), value: value } : null;
  };
  instance.onDrawDown = (e) => {
    if (!instance._drawMode) return;
    const point = pointAt(e);
    if (!point) return;
    const line = new echarts.graphic.Polyline({
      shape: { points: [[e.offsetX, e.offsetY]] },
      style: { stroke: DRAFT_VALUES_COLOR, lineWidth: 3, fill: null },
      silent: true,
      z: 100,
    });
    zr.add(line);
    instance._stroke = { points: [point], line: line, y: e.offsetY };
  };
  instance.onDrawMove = (e) => {
    const stroke = instance._stroke;
    if (!stroke) return;
    const point = pointAt(e);
    if (!point) return;
    stroke.points.push(point);
    stroke.line.setShape({ points: stroke.line.shape.points.concat([[e.offsetX, e.offsetY]]) });
  };
  instance.onDrawEnd = () => {
    const stroke = instance._stroke;
    if (!stroke) return;
    instance._stroke = null;
    zr.remove(stroke.line);
    const valuePerPixel = Math.abs(
      chart.convertFromPixel({ gridIndex: 0 }, [0, stroke.y])[1] - chart.convertFromPixel({ gridIndex: 0 }, [0, stroke.y + 1])[1],
    );
    container.dispatchEvent(new CustomEvent("chartdrawn", {
      bubbles: true,
      detail: { points: stroke.points, step: drawnValueStep(valuePerPixel) },
    }));
  };
  zr.on("mousedown", instance.onDrawDown);
  zr.on("mousemove", instance.onDrawMove);
  zr.on("mouseup", instance.onDrawEnd);
  zr.on("globalout", instance.onDrawEnd);
}

/* ============================== range selection ============================== */

// The brush that draws the selected time range across the whole plot height.
// It selects no series, so the data keeps its colours inside and outside the selection.
function selectionBrush(option) {
  return {
    xAxisIndex: (option.xAxis || []).map((_, i) => i),
    brushType: "lineX",
    brushMode: "single",
    seriesIndex: "none",
    transformable: true,
    // A click selects an instant instead (see wireSelection), and a click outside the plot clears the selection
    removeOnClick: false,
    throttleType: "debounce",
    brushStyle: { borderWidth: 1, color: "rgba(78, 145, 252, 0.15)", borderColor: TOOL_BLUE },
    outOfBrush: { colorAlpha: 1 },
  };
}

// The time range a lineX brush covers, from the areas of a brushEnd event.
export function selectedRangeFromBrushAreas(areas) {
  const area = Array.isArray(areas) && areas.length > 0 ? areas[0] : null;
  const range = area && area.coordRange;
  if (!Array.isArray(range) || range.length !== 2) return null;
  const start = Math.min(range[0], range[1]);
  const end = Math.max(range[0], range[1]);
  if (!isFinite(start) || !isFinite(end)) return null;
  return { start: new Date(start), end: new Date(end) };
}

// Draw a selected instant as a blue rule with a triangle at its top, shaped like an instant annotation.
// These are plain zrender elements, kept out of the chart option, and redrawn on every render and zoom.
function drawSelectedInstant(instance, time) {
  const chart = instance.chart;
  const zr = chart.getZr();
  if (instance._instantMarker) {
    zr.remove(instance._instantMarker);
    instance._instantMarker = null;
  }
  if (time === null) return;
  const gridModel = chart.getModel().getComponent("grid", 0);
  const rect = gridModel && gridModel.coordinateSystem && gridModel.coordinateSystem.getRect();
  const x = chart.convertToPixel({ xAxisIndex: 0 }, time);
  if (!rect || !isFinite(x) || x < rect.x || x > rect.x + rect.width) return;
  const group = new echarts.graphic.Group({ silent: true, z: 100 });
  group.add(new echarts.graphic.Line({
    shape: { x1: x, y1: rect.y, x2: x, y2: rect.y + rect.height },
    style: { stroke: TOOL_BLUE, lineWidth: 2 },
    silent: true,
  }));
  group.add(new echarts.graphic.Polygon({
    shape: { points: [[x - 6.5, rect.y - 5.5], [x + 6.5, rect.y - 5.5], [x, rect.y + 5.5]] },
    style: { fill: TOOL_BLUE },
    silent: true,
  }));
  zr.add(group);
  instance._instantMarker = group;
}

// Draw the selected range or instant (kept on the instance, so it survives re-renders), or clear it.
// A range can be dragged and resized only with the select tool, so that zooming or panning never moves it.
function drawSelection(instance) {
  const chart = instance.chart;
  if (!chart || chart.isDisposed() || !instance.lastOption || !instance.lastOption.brush) return;
  const selection = instance._selection;
  const isInstant = !!selection && selection.start.getTime() === selection.end.getTime();
  chart.dispatchAction({
    type: "brush",
    areas: selection && !isInstant
      ? [{
          brushType: "lineX",
          xAxisIndex: 0,
          coordRange: [selection.start.getTime(), selection.end.getTime()],
          transformable: effectiveSelect(instance),
        }]
      : [],
  });
  drawSelectedInstant(instance, isInstant ? selection.start.getTime() : null);
}

// Report a drawn selection (or its removal) and zooming to the page,
// as DOM events on the chart container: "chartrangeselected" and "chartvisiblerangechanged".
// With the select tool, a drag selects a range and a click in a plot selects an instant.
// With any tool, a click outside the plots clears the selection, as it releases pinned annotations.
function wireSelection(instance, elementId) {
  const chart = instance.chart;
  const zr = chart.getZr();
  if (instance.onBrushEnd) {
    chart.off("brushEnd", instance.onBrushEnd);
    instance.onBrushEnd = null;
  }
  if (instance.onVisibleRangeChange) {
    chart.off("dataZoom", instance.onVisibleRangeChange);
    instance.onVisibleRangeChange = null;
  }
  if (instance.onSelectClick) {
    zr.off("mousedown", instance.onSelectMouseDown);
    zr.off("click", instance.onSelectClick);
    instance.onSelectMouseDown = null;
    instance.onSelectClick = null;
  }
  const container = document.getElementById(elementId);
  if (!container || !instance.lastOption || !Array.isArray(instance.lastOption.dataZoom)) return;
  const report = () => {
    container.dispatchEvent(new CustomEvent("chartrangeselected", { bubbles: true, detail: instance._selection }));
  };
  instance.onVisibleRangeChange = () => {
    drawSelectedInstant(instance, instance._selection && instance._selection.start.getTime() === instance._selection.end.getTime()
      ? instance._selection.start.getTime() : null);
    container.dispatchEvent(new CustomEvent("chartvisiblerangechanged", {
      bubbles: true,
      detail: visibleTimeRangeFromOption(chart.getOption()),
    }));
  };
  chart.on("dataZoom", instance.onVisibleRangeChange);
  if (!instance.lastOption.brush) return;
  instance.onBrushEnd = (params) => {
    const range = selectedRangeFromBrushAreas(params && params.areas);
    if (!range) return; // clearing is done by a click outside the plots
    instance._selection = range;
    report();
  };
  chart.on("brushEnd", instance.onBrushEnd);
  // The browser also fires a click at the end of a drag, so only a pointer that barely moved counts as a click.
  instance.onSelectMouseDown = (e) => {
    instance._selectPressedAt = [e.offsetX, e.offsetY];
  };
  instance.onSelectClick = (e) => {
    const pressedAt = instance._selectPressedAt;
    instance._selectPressedAt = null;
    if (pressedAt && Math.hypot(e.offsetX - pressedAt[0], e.offsetY - pressedAt[1]) > 3) return;
    const xAxes = instance.lastOption.xAxis || [];
    const grid = xAxes.findIndex((_, g) => chart.containPixel({ gridIndex: g }, [e.offsetX, e.offsetY]));
    if (grid < 0) {
      if (instance._selection) {
        instance._selection = null;
        drawSelection(instance);
        report();
      }
      return;
    }
    if (!effectiveSelect(instance)) return;
    const time = new Date(chart.convertFromPixel({ xAxisIndex: grid }, e.offsetX));
    instance._selection = { start: time, end: new Date(time) };
    report();
  };
  zr.on("mousedown", instance.onSelectMouseDown);
  zr.on("click", instance.onSelectClick);
  drawSelection(instance);
}

// Show a selected time range on the chart (e.g. after rounding it to whole events), or clear it with null.
// A range whose start equals its end is an instant.
export function setFastChartSelection(elementId, range) {
  const instance = instances[elementId];
  if (!instance || instance.chart.isDisposed()) return;
  instance._selection = range ? { start: new Date(range.start), end: new Date(range.end) } : null;
  drawSelection(instance);
}

// The sensor annotation form uses the time interval currently visible after
// mouse zooming, which can be narrower than the date picker's query window.
export function visibleTimeRangeFromOption(option) {
  const axis = option && option.xAxis && option.xAxis[0];
  const zoom = option && option.dataZoom && option.dataZoom[0];
  if (!axis || axis.type !== "time" || !zoom) return null;
  const min = new Date(axis.min).getTime();
  const max = new Date(axis.max).getTime();
  const start = typeof zoom.start === "number" ? zoom.start : 0;
  const end = typeof zoom.end === "number" ? zoom.end : 100;
  if (!isFinite(min) || !isFinite(max) || min >= max ||
      !isFinite(start) || !isFinite(end) || start < 0 || end > 100 || start >= end) return null;
  return {
    start: new Date(min + (max - min) * start / 100),
    end: new Date(min + (max - min) * end / 100),
  };
}

export function getFastChartVisibleTimeRange(elementId) {
  const instance = instances[elementId];
  if (!instance || instance.chart.isDisposed()) return null;
  return visibleTimeRangeFromOption(instance.chart.getOption());
}

// Refresh annotation marks without discarding the user's current zoom.
export function refreshFastChartAnnotations(elementId, annotations) {
  rerenderKeepingZoom(elementId, { annotations });
}

// Show draft values (see draft-values.js) on the chart, without discarding the user's current zoom.
export function refreshFastChartDraftValues(elementId, draftValues) {
  rerenderKeepingZoom(elementId, { draftValues });
}

// Show what a preview of draft values would save (see draft-values-preview.js), or nothing (null), without discarding the zoom.
export function refreshFastChartPreview(elementId, previewValues) {
  rerenderKeepingZoom(elementId, { previewValues });
}

// Redraw the charts in the colours of the theme the user switched to, without discarding the zoom.
document.addEventListener("flexmeasures:theme-changed", () => {
  Object.keys(instances).forEach((elementId) => rerenderKeepingZoom(elementId, {}));
});

function rerenderKeepingZoom(elementId, changedOptions) {
  const instance = instances[elementId];
  if (!instance || instance.chart.isDisposed() || !instance.lastArgs) return;
  const zoom = (instance.chart.getOption().dataZoom || [])[0];
  const { data, options } = instance.lastArgs;
  renderFastChart(elementId, data, { ...options, ...changedOptions });
  if (zoom && typeof zoom.start === "number" && typeof zoom.end === "number") {
    instance.chart.dispatchAction({ type: "dataZoom", dataZoomIndex: 0, start: zoom.start, end: zoom.end });
  }
}

// Charts with a time x-axis carry the toolbox dataZoom (zoom/reset) feature and a
// shared, resettable zoom; the category-axis charts (histogram, heatmaps) do not.
function isZoomableChartType(chartType) {
  return !["histogram", "daily-heatmap", "weekly-heatmap"].includes(publicChartTypeName(chartType));
}

// The legacy names of the sensor chart types, mapped to their public, kebab-case names (see flexmeasures/data/models/charts/chart_types.py).
const LEGACY_CHART_TYPE_NAMES = new Map([
  ["bar_chart", "bar-chart"],
  ["daily_heatmap", "daily-heatmap"],
  ["weekly_heatmap", "weekly-heatmap"],
]);

// The chart types the fast chart draws, by their public names:
// the default asset chart (drawn as lines), the Charge Points chart, and the built-in sensor chart types.
// Chart types registered by plugins are not among them, so pages draw those with Vega-Lite.
const FAST_CHART_TYPES = [
  "line",
  "default",
  "charge-point-sessions",
  "bar-chart",
  "histogram",
  "daily-heatmap",
  "weekly-heatmap",
];

/**
 * The public name of a chart type, given its public or legacy name; any other name is returned as it is.
 */
export function publicChartTypeName(chartType) {
  return LEGACY_CHART_TYPE_NAMES.get(chartType) || chartType;
}

/**
 * Whether the fast chart draws this chart type (given by its public or legacy name).
 * For other chart types, such as those registered by plugins, pages show the Vega-Lite chart instead.
 */
export function fastChartDrawsChartType(chartType) {
  return FAST_CHART_TYPES.includes(publicChartTypeName(chartType));
}

// Zoom conveniences on the time-axis charts. Desktop: pre-select the toolbox "Zoom"
// (marquee) tool so a plain drag zooms — the "Pan" button turns it off (drag pans),
// the "Zoom" button turns it back on — and double-click resets. Touch: pinch zooms,
// one/one-finger drag pans, double-tap resets (no toolbox zoom tools).
// Re-asserted on every render because setOption({notMerge:true}) resets toolbox state.
function wireZoomInteractions(instance, opts) {
  const chart = instance.chart;
  const zr = chart.getZr();
  // Drop any previous reset handlers (listen on the zrender canvas, not the ECharts
  // instance, so a double-click/tap on empty plot area still fires).
  if (instance.onDblClickReset) {
    zr.off("dblclick", instance.onDblClickReset);
    instance.onDblClickReset = null;
  }
  if (instance.onTouchStart) {
    const dom = chart.getDom();
    dom.removeEventListener("touchstart", instance.onTouchStart);
    dom.removeEventListener("touchend", instance.onTouchEnd);
    instance.onTouchStart = null;
    instance.onTouchEnd = null;
  }
  if (instance.onCtrlDown) {
    document.removeEventListener("keydown", instance.onCtrlDown);
    document.removeEventListener("keyup", instance.onCtrlUp);
    instance.onCtrlDown = null;
    instance.onCtrlUp = null;
  }
  // Skip category-axis charts and the no-data placeholder (neither has a dataZoom).
  const option = instance.lastOption || {};
  const hasDataZoom = Array.isArray(option.dataZoom) && option.dataZoom.length > 0;
  if (!isZoomableChartType((opts || {}).chartType) || !hasDataZoom) {
    return;
  }
  const resetZoom = () => {
    const dataZoomIndices = (option.dataZoom || []).map((_, i) => i);
    chart.dispatchAction({ type: "dataZoom", dataZoomIndex: dataZoomIndices, start: 0, end: 100 });
  };

  if (IS_TOUCH) {
    // Reset on a genuine double-tap, detected from NATIVE touch events (not zrender's
    // synthetic click, which is unreliable once touch-action:pan-y hands the gesture to
    // the browser for scrolling). A tap barely moves between touchstart and touchend; a
    // scroll swipe moves far, so it never counts — and a scroll between two taps clears
    // the sequence, so scrolling can never complete a double-tap and reset the zoom.
    instance._lastTapAt = 0;
    instance._lastTapXY = null;
    instance._touchStartXY = null;
    instance.onTouchStart = (e) => {
      instance._touchStartXY =
        e.touches && e.touches.length === 1 ? [e.touches[0].clientX, e.touches[0].clientY] : null;
    };
    instance.onTouchEnd = (e) => {
      const start = instance._touchStartXY;
      instance._touchStartXY = null;
      if (!start || (e.touches && e.touches.length > 0)) return; // pinch / fingers remaining
      const t = e.changedTouches && e.changedTouches[0];
      if (!t) return;
      if (Math.abs(t.clientX - start[0]) > 12 || Math.abs(t.clientY - start[1]) > 12) {
        instance._lastTapAt = 0; // a swipe/scroll — clear any pending first tap
        instance._lastTapXY = null;
        return;
      }
      const now = Date.now();
      const near =
        instance._lastTapXY &&
        Math.abs(t.clientX - instance._lastTapXY[0]) < 40 &&
        Math.abs(t.clientY - instance._lastTapXY[1]) < 40;
      if (now - instance._lastTapAt < 300 && near) {
        resetZoom();
        instance._lastTapAt = 0;
        instance._lastTapXY = null;
      } else {
        instance._lastTapAt = now;
        instance._lastTapXY = [t.clientX, t.clientY];
      }
    };
    const dom = chart.getDom();
    dom.addEventListener("touchstart", instance.onTouchStart, { passive: true });
    dom.addEventListener("touchend", instance.onTouchEnd, { passive: true });
    return;
  }

  // Desktop: apply the current Zoom/Pan mode (marquee + button colours); double-click
  // resets. Ctrl temporarily inverts the mode — the blue highlight jumps to the other
  // button and the marquee flips — restored on release.
  if (instance._zoomMode === undefined) instance._zoomMode = true;
  instance._ctrlHeld = false; // as already assumed in the option's button colours (see renderFastChart)
  applyChartMode(instance, { recolour: false });
  instance.onDblClickReset = () => resetZoom();
  zr.on("dblclick", instance.onDblClickReset);
  instance.onCtrlDown = (e) => {
    if (e.key === "Control" && !instance._ctrlHeld) {
      instance._ctrlHeld = true;
      applyChartMode(instance);
    }
  };
  instance.onCtrlUp = (e) => {
    if (e.key === "Control" && instance._ctrlHeld) {
      instance._ctrlHeld = false;
      applyChartMode(instance);
    }
  };
  document.addEventListener("keydown", instance.onCtrlDown);
  document.addEventListener("keyup", instance.onCtrlUp);
}

// On touch, close the tooltip when the user taps the tooltip itself, or taps outside
// the chart. Tapping a data point still shows/moves it (tooltip.triggerOn:"click").
// The tooltip renders as a DOM element over the canvas, so a tap whose target is not
// the canvas is a tap on the tooltip; a tap outside the container closes it too.
function wireTouchTooltipDismiss(instance, elementId) {
  const chart = instance.chart;
  if (instance.onDocTapDismiss) {
    document.removeEventListener("touchend", instance.onDocTapDismiss);
    document.removeEventListener("click", instance.onDocTapDismiss);
    instance.onDocTapDismiss = null;
  }
  const container = document.getElementById(elementId);
  if (!IS_TOUCH || !container) return;
  // Any tap whose target is NOT the chart canvas closes the tooltip: that covers the
  // tooltip itself (a DOM element over the canvas, pointer-events:auto) and taps
  // outside the chart. A tap on the canvas is a data point → let ECharts show/move it.
  // Listen on "touchend" (not just "click"): ECharts' touch handling can swallow the
  // synthetic click, so the click listener alone never fired on mobile.
  instance.onDocTapDismiss = (e) => {
    if (chart.isDisposed()) return;
    const t = e.target;
    if (t && t.tagName === "CANVAS" && container.contains(t)) return; // data-point tap
    chart.dispatchAction({ type: "hideTip" });
  };
  document.addEventListener("touchend", instance.onDocTapDismiss);
  document.addEventListener("click", instance.onDocTapDismiss);
}

// Track the cursor's canvas pixel position so the axis-trigger tooltip formatter
// can pick the series whose point is nearest to it (see pickNearestParam), making
// the tooltip reflect the line actually being hovered.
function wirePointerTracking(instance) {
  const zr = instance.chart.getZr();
  if (instance.onPointerMove) {
    zr.off("mousemove", instance.onPointerMove);
  }
  instance.onPointerMove = (e) => {
    instance._pointerPixel = [e.offsetX, e.offsetY];
  };
  zr.on("mousemove", instance.onPointerMove);
  // The tooltip is drawn while the chart handles a move, before the handler above runs,
  // so also record the pointer from the container, in the capture phase, which comes first.
  const container = instance.chart.getDom();
  if (instance.onPointerMoveEarly) {
    container.removeEventListener("mousemove", instance.onPointerMoveEarly, true);
  }
  instance.onPointerMoveEarly = (e) => {
    const root = instance.chart.isDisposed() ? null : instance.chart.getZr().painter.getViewportRoot();
    if (!root) return;
    const rect = root.getBoundingClientRect();
    instance._pointerPixel = [e.clientX - rect.left, e.clientY - rect.top];
  };
  container.addEventListener("mousemove", instance.onPointerMoveEarly, true);
  // Record the press position too, so a touch tap's tooltip has a pointer to snap to
  // (there's no mousemove before a tap).
  if (instance.onPointerDown) {
    zr.off("mousedown", instance.onPointerDown);
  }
  instance.onPointerDown = (e) => {
    instance._pointerPixel = [e.offsetX, e.offsetY];
  };
  zr.on("mousedown", instance.onPointerDown);
  // Clear the synced tooltip highlight (see syncEmphasis) when the cursor leaves.
  if (instance.onPointerOut) {
    zr.off("globalout", instance.onPointerOut);
  }
  instance.onPointerOut = () => {
    instance._pointerPixel = null;
    instance._emphKey = null;
    downplayEmphasis(instance);
  };
  zr.on("globalout", instance.onPointerOut);
}

// Highlight the annotation band/rule under the cursor and show its text below the
// hovered subplot ONLY (the other subplots keep the light shading), matching the
// Vega-Lite annotation layers. Clicking (or tapping, on touch) pins the highlight;
// clicking it again, or clicking outside any annotation, releases it.
// Shift-click pins another annotation, or releases a pinned one, keeping the other pins. markArea
// emphasis does not fire because the axisPointer intercepts mouse events. Track
// hover on the chart container, rather than the canvas: crossing belief hit areas
// or the HTML data tooltip must not briefly clear the annotation. ZRender still
// handles clicks, including touch taps. The regular data tooltip is untouched
// throughout (the annotation marks are silent and sit behind the data).
export function wireAnnotationHover(instance) {
  const chart = instance.chart;
  const zr = chart.getZr();
  const container = chart.getDom();
  // The chart container has card padding, while containPixel/convertFromPixel
  // use canvas coordinates. Keep the canvas as the coordinate reference even
  // when the mouse event bubbles from the HTML tooltip.
  const canvas = container.querySelector("canvas") || container;

  // Drop any handlers from a previous render before deciding whether to add new ones.
  if (instance.onAnnotMove) {
    container.removeEventListener("mousemove", instance.onAnnotMove);
    container.removeEventListener("mouseleave", instance.onAnnotOut);
    zr.off("click", instance.onAnnotClick);
    instance.onAnnotMove = null;
    instance.onAnnotOut = null;
    instance.onAnnotClick = null;
  }
  if (instance.onAnnotZoom) {
    chart.off("datazoom", instance.onAnnotZoom);
    instance.onAnnotZoom = null;
  }
  if (instance._annotLabels) {
    instance._annotLabels.forEach((label) => label.remove());
    instance._annotLabels = null;
  }
  const ctx = instance._annotCtx;
  if (!ctx) return;
  const annotations = ctx.annotations;

  // Keep text outside the ECharts canvas. Updating markArea/markLine rebuilds
  // those canvas elements, which made both the hovered label and an existing
  // pinned label blink. These two stable DOM nodes are independent of that
  // redraw. A simultaneous hover uses the second row below the pinned label.
  if (getComputedStyle(container).position === "static") container.style.position = "relative";
  const makeLabel = (kind) => {
    const label = document.createElement("div");
    label.dataset.annotationLabel = kind;
    Object.assign(label.style, {
      position: "absolute",
      display: "none",
      pointerEvents: "auto",
      whiteSpace: "nowrap",
      overflow: "hidden",
      textOverflow: "ellipsis",
      width: "max-content",
      fontFamily: CHART_FONT,
      fontSize: FONT_SIZE + "px",
      fontStyle: "italic",
      lineHeight: ANNOTATION_LABEL_ROW_HEIGHT + "px",
      zIndex: "10",
    });
    container.appendChild(label);
    return label;
  };
  // One label per pinned annotation (added as needed), and one for the hovered annotation.
  const pinLabels = [makeLabel("pin")];
  const hoverLabel = makeLabel("hover");
  instance._annotLabels = [pinLabels[0], hoverLabel];

  const NONE = { grid: -1, idx: -1 };
  const key = (state) => state.grid + ":" + state.idx;
  let hover = NONE;
  let pins = [];

  // Which annotation is at the given pixel position, and in which subplot?
  // Bands match when the time under the cursor falls inside their window;
  // instants match within one resolution bin of the subplot's finest sensor.
  const locate = (px) => {
    for (let g = 0; g < ctx.grids.length; g++) {
      if (!chart.containPixel({ gridIndex: g }, px)) continue;
      const xVal = chart.convertFromPixel({ xAxisIndex: g }, px[0]);
      const idx = annotations.findIndex((a) =>
        a.start === a.end
          ? Math.abs(xVal - a.start) <= ctx.grids[g].toleranceMs
          : xVal >= a.start && xVal < a.end
      );
      return { grid: g, idx: idx };
    }
    return { grid: -1, idx: -1 };
  };

  const stateFor = (g, hv, pns) => ({
    h: hv.grid === g ? hv.idx : -1,
    p: new Set(pns.filter((pn) => pn.grid === g).map((pn) => pn.idx)),
  });
  const sameSet = (a, b) => a.size === b.size && [...a].every((x) => b.has(x));

  const renderLabel = (label, state, row) => {
    if (state.grid < 0 || state.idx < 0) {
      label.style.display = "none";
      return;
    }
    const annotation = annotations[state.idx];
    const grid = ctx.grids[state.grid];
    const annotationX = chart.convertToPixel({ xAxisIndex: state.grid }, annotation.start);
    const containerRect = container.getBoundingClientRect();
    const canvasRect = canvas.getBoundingClientRect();
    const canvasLeft = canvasRect.left - containerRect.left - container.clientLeft;
    const canvasTop = canvasRect.top - containerRect.top - container.clientTop;
    const plotWidth = grid.labelRight - grid.labelLeft;
    // A label is one row even when annotation content has several lines. The
    // full content and annotation context remain available through the native
    // title on hover.
    label.textContent = annotation.label.replace(/\n+/g, " · ");
    label.title = [
      annotation.label,
      "Source: " + (annotation.source || "Unknown"),
      "Belief time: " + (
        annotation.beliefTime == null || !isFinite(annotation.beliefTime)
          ? "Unknown"
          : formatFullDate(annotation.beliefTime)
      ),
      "Start: " + formatFullDate(annotation.start),
      "End: " + formatFullDate(annotation.end),
    ].join("\n");
    label.style.color = drawingColor(ANNOTATION_TEXT_COLOR);
    label.style.maxWidth = plotWidth + "px";
    label.style.display = "inline-block";
    // Measure after showing it, then shift a right-edge label left instead of
    // squeezing it into a narrow column. Long labels use the whole plot width.
    const labelWidth = Math.min(label.offsetWidth, plotWidth);
    const x = Math.max(grid.labelLeft, Math.min(annotationX, grid.labelRight - labelWidth));
    label.style.left = Math.round(canvasLeft + x) + "px";
    label.style.top =
      Math.round(canvasTop + grid.labelTop + row * ANNOTATION_LABEL_ROW_HEIGHT) + "px";
    label.dataset.grid = state.grid;
  };

  const labelsOverlap = (first, second) => {
    const firstLeft = parseFloat(first.style.left);
    const secondLeft = parseFloat(second.style.left);
    return (
      firstLeft < secondLeft + second.offsetWidth &&
      secondLeft < firstLeft + first.offsetWidth
    );
  };

  // Show a label in the first row where it overlaps none of the labels already shown in its subplot.
  // The strip below a subplot has two rows, so a third overlapping label shares the second row.
  const placeLabel = (label, state, shown) => {
    renderLabel(label, state, 0);
    const clashes = shown.some(
      (other) => other.dataset.grid === label.dataset.grid && other.style.top === label.style.top && labelsOverlap(other, label)
    );
    if (clashes) renderLabel(label, state, 1);
  };

  const shownPinLabels = () => pinLabels.filter((label) => label.style.display !== "none");

  const renderPinLabels = (newPins) => {
    while (pinLabels.length < newPins.length) {
      const label = makeLabel("pin");
      pinLabels.push(label);
      instance._annotLabels.push(label);
    }
    const shown = [];
    pinLabels.forEach((label, i) => {
      if (i >= newPins.length) {
        renderLabel(label, NONE, 0);
        return;
      }
      placeLabel(label, newPins[i], shown);
      shown.push(label);
    });
  };

  const renderHoverLabel = (newHover, newPins) => {
    const hoverDuplicatesPin = newHover.idx >= 0 && newPins.some((pn) => key(pn) === key(newHover));
    if (hoverDuplicatesPin) {
      renderLabel(hoverLabel, NONE, 0);
      return;
    }
    if (newHover.grid < 0) {
      renderLabel(hoverLabel, newHover, 0);
      return;
    }
    placeLabel(hoverLabel, newHover, shownPinLabels());
  };

  // Re-shade the subplots whose highlight state changed. setOption merges series
  // by position, so build a patch array up to the last changed annotation-bearing
  // series; only those carry new marks, the rest pass through untouched.
  const apply = (newHover, newPins) => {
    const hoverChanged = key(newHover) !== key(hover);
    const pinChanged = newPins.map(key).join() !== pins.map(key).join();
    if (!hoverChanged && !pinChanged) return;
    const patches = new Map();
    let maxSeriesIdx = -1;
    ctx.grids.forEach((info, g) => {
      const before = stateFor(g, hover, pins);
      const after = stateFor(g, newHover, newPins);
      if (before.h === after.h && sameSet(before.p, after.p)) return;
      const marks = { markArea: buildAnnotationMarkArea(annotations, after.h, after.p) };
      const markLine = buildAnnotationMarkLine(annotations, after.h, after.p);
      if (markLine) marks.markLine = markLine;
      patches.set(info.seriesIndex, marks);
      if (info.seriesIndex > maxSeriesIdx) maxSeriesIdx = info.seriesIndex;
    });
    if (maxSeriesIdx >= 0) {
      const seriesPatch = [];
      for (let i = 0; i <= maxSeriesIdx; i++) {
        seriesPatch.push(patches.get(i) || {});
      }
      chart.setOption(themedOption({ series: seriesPatch }));
    }
    if (pinChanged) renderPinLabels(newPins);
    renderHoverLabel(newHover, newPins);
    hover = newHover;
    pins = newPins;
  };

  instance.onAnnotMove = (e) => {
    // Let a user reach an ellipsized label's native title without clearing the
    // hover that made the label visible.
    if (e.target && e.target.closest && e.target.closest("[data-annotation-label]")) return;
    // offsetX/offsetY would be relative to the tooltip when it covers the
    // canvas, so convert viewport coordinates to chart coordinates instead.
    const rect = canvas.getBoundingClientRect();
    apply(locate([e.clientX - rect.left, e.clientY - rect.top]), pins);
  };
  instance.onAnnotOut = () => apply(NONE, pins);
  instance.onAnnotClick = (e) => {
    const at = locate([e.offsetX, e.offsetY]);
    const isPinned = at.idx >= 0 && pins.some((pn) => key(pn) === key(at));
    if (e.event && e.event.shiftKey) {
      // Shift-click adds the annotation to the pins, or releases it, keeping the other pins
      if (at.idx < 0) return;
      apply(hover, isPinned ? pins.filter((pn) => key(pn) !== key(at)) : [...pins, at]);
      return;
    }
    apply(hover, at.idx < 0 || (isPinned && pins.length === 1) ? [] : [at]);
  };
  instance.onAnnotZoom = () => {
    renderPinLabels(pins);
    renderHoverLabel(hover, pins);
  };
  container.addEventListener("mousemove", instance.onAnnotMove);
  container.addEventListener("mouseleave", instance.onAnnotOut);
  zr.on("click", instance.onAnnotClick);
  chart.on("datazoom", instance.onAnnotZoom);
}

/**
 * Set (or clear, with null) the replay belief time, shown as a vertical ruler.
 *
 * While the replay plays, pass its rate and end: the ruler then moves on by itself, at that rate, until the end,
 * so this needs calling only when the replay starts, pauses, resumes, seeks or changes speed, not on every frame.
 *
 * @param {string} elementId          The chart's element id.
 * @param {?number} beliefTimeMs      The replay's belief time, in ms, or null to clear the ruler.
 * @param {Object} motion             How the ruler moves on from there:
 * @param {number} motion.rate        Belief time passing per ms of wall time (0 while paused, negative while rewinding).
 * @param {number} motion.end         The belief time at which the ruler stops, in ms.
 * @param {number} motion.now         The wall time at which the belief time was read, in ms, such as performance.now().
 */
export function setFastChartReplayTime(elementId, beliefTimeMs, { rate = 0, end = Infinity, now = performance.now() } = {}) {
  const instance = instances[elementId];
  if (instance) {
    instance.replayMotion = beliefTimeMs == null ? null : { time: beliefTimeMs, rate: rate, end: end, wallTime: now };
    drawReplayRuler(instance);
  }
}

/**
 * Show or hide belief provenance fields without rebuilding or fetching chart data.
 * Refresh an open tooltip at its last known pointer position when possible.
 */
export function setFastChartFullBeliefInfo(elementId, showFullBeliefInfo) {
  const instance = instances[elementId];
  if (!instance || instance.chart.isDisposed()) return;
  instance.fullBeliefInfo = !!showFullBeliefInfo;
  if (instance._pointerPixel) {
    instance.chart.dispatchAction({ type: "hideTip" });
    instance.chart.dispatchAction({
      type: "showTip",
      x: instance._pointerPixel[0],
      y: instance._pointerPixel[1],
    });
  }
}

/**
 * Dispose the fast chart instance for the given container, freeing its canvas.
 *
 * @param {string} elementId - The id of the container div.
 */
export function disposeFastChart(elementId) {
  const instance = instances[elementId];
  if (instance) {
    if (instance.onAnnotMove && !instance.chart.isDisposed()) {
      const container = instance.chart.getDom();
      container.removeEventListener("mousemove", instance.onAnnotMove);
      container.removeEventListener("mouseleave", instance.onAnnotOut);
    }
    if (instance._annotLabels) {
      Object.values(instance._annotLabels).forEach((label) => label.remove());
      instance._annotLabels = null;
    }
    if (instance.onAnnotZoom && !instance.chart.isDisposed()) {
      instance.chart.off("datazoom", instance.onAnnotZoom);
    }
    if (instance.onPointerMoveEarly && !instance.chart.isDisposed()) {
      instance.chart.getDom().removeEventListener("mousemove", instance.onPointerMoveEarly, true);
    }
    window.removeEventListener("resize", instance.onResize);
    // These are document-level listeners, so chart.dispose() won't remove them.
    if (instance.onCtrlDown) {
      document.removeEventListener("keydown", instance.onCtrlDown);
      document.removeEventListener("keyup", instance.onCtrlUp);
    }
    if (instance.onDocTapDismiss) {
      document.removeEventListener("touchend", instance.onDocTapDismiss);
      document.removeEventListener("click", instance.onDocTapDismiss);
    }
    // Native touch listeners live on the container DOM, so remove them before disposing.
    if (instance.onTouchStart && !instance.chart.isDisposed()) {
      const dom = instance.chart.getDom();
      dom.removeEventListener("touchstart", instance.onTouchStart);
      dom.removeEventListener("touchend", instance.onTouchEnd);
    }
    clearTimeout(instance.resizeTimer);
    if (!instance.chart.isDisposed()) {
      instance.chart.dispose();
    }
  }
  delete instances[elementId];
}
