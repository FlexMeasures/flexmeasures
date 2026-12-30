/**
 * The colours of the fast (ECharts) charts in the dark theme (see theme.js).
 *
 * The chart builders in fast-chart.js write their options in the colours of the light theme.
 * Those options are translated here just before they are drawn on the page,
 * so the options themselves stay light, and so do the images exported from them.
 */

// The light colours that the chart builders use for text and lines, and what to draw instead on a dark page.
// Colours that carry meaning, such as those of the data series, are legible on both and stay the same.
const DARK_COLORS = {
  "#222": "#dfe3e8", // titles and labels
  "#333": "#dfe3e8", // annotation text, and the outline of a highlighted heatmap cell
  "#555": "#aab4c0", // the source key and the replay ruler
  "#666": "#9aa4b2", // toolbox buttons
  "#888": "#9aa4b2", // axis ticks and notes
  "#e0e0e0": "#2f3740", // minor gridlines
};
const DARK_TEXT = "#dfe3e8";
const DARK_MUTED = "#9aa4b2";
const DARK_GRID_LINE = "#3a444f";
const DARK_SURFACE = "#1d2329";

export function isDarkTheme() {
  return document.documentElement.getAttribute("data-bs-theme") === "dark";
}

/**
 * Translate a colour of the light theme to the current theme.
 *
 * @param {string} color - The colour in the light theme.
 * @returns {string} - The colour to draw with.
 */
export function drawingColor(color) {
  return (isDarkTheme() && DARK_COLORS[color]) || color;
}

/**
 * Translate a chart option (or a partial update of one) to the current theme.
 *
 * @param {Object} option - The ECharts option, in the colours of the light theme. It is left as it is.
 * @param {Object} [settings]
 * @param {boolean} [settings.complete=false] - Whether this is a complete option rather than an update,
 *   in which case the colours that it leaves to ECharts are set, too.
 * @returns {Object} - The option to draw.
 */
export function themedOption(option, { complete = false } = {}) {
  if (!isDarkTheme()) return option;
  const themed = translateColors(option);
  return complete ? withDarkDefaults(themed) : themed;
}

// Copy plain objects and lists, translating the colours in them.
// Data points can number many thousands and hold no light colours, so data is shared rather than copied.
function translateColors(value, key) {
  if (key === "data") return value;
  if (typeof value === "string") return DARK_COLORS[value] || value;
  if (Array.isArray(value)) return value.map((item) => translateColors(item));
  if (value && Object.getPrototypeOf(value) === Object.prototype) {
    return Object.fromEntries(Object.entries(value).map(([k, v]) => [k, translateColors(v, k)]));
  }
  return value;
}

// Merge defaults under a component, or under each component in a list. Leave out components that the chart does not have.
function withDefaults(component, defaults) {
  if (Array.isArray(component)) return component.map((item) => withDefaults(item, defaults));
  if (!component) return component;
  const merged = { ...defaults, ...component };
  Object.keys(defaults).forEach((key) => {
    if (isPlainObject(defaults[key]) && isPlainObject(component[key])) {
      merged[key] = withDefaults(component[key], defaults[key]);
    }
  });
  return merged;
}

function isPlainObject(value) {
  return !!value && typeof value === "object" && !Array.isArray(value);
}

// ECharts' own default colours assume a light page.
function withDarkDefaults(option) {
  const axis = {
    axisLine: { lineStyle: { color: DARK_MUTED } },
    axisLabel: { color: DARK_TEXT },
    nameTextStyle: { color: DARK_TEXT },
    splitLine: { lineStyle: { color: DARK_GRID_LINE } },
  };
  return {
    ...option,
    darkMode: true,
    textStyle: { color: DARK_TEXT, ...option.textStyle },
    title: withDefaults(option.title, { textStyle: { color: DARK_TEXT } }),
    xAxis: withDefaults(option.xAxis, axis),
    yAxis: withDefaults(option.yAxis, axis),
    legend: withDefaults(option.legend, {
      textStyle: { color: DARK_TEXT },
      inactiveColor: "#5b6673",
      pageTextStyle: { color: DARK_TEXT },
      pageIconColor: DARK_MUTED,
      pageIconInactiveColor: DARK_GRID_LINE,
    }),
    visualMap: withDefaults(option.visualMap, { textStyle: { color: DARK_TEXT } }),
    toolbox: withDefaults(option.toolbox, { iconStyle: { borderColor: DARK_MUTED } }),
    tooltip: withDefaults(option.tooltip, {
      backgroundColor: DARK_SURFACE,
      borderColor: DARK_GRID_LINE,
      textStyle: { color: DARK_TEXT },
    }),
  };
}
