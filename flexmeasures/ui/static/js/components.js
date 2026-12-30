/**
 * UI Components
 * =============
 *
 * This file contains reusable UI components for the FlexMeasures frontend.
 * Moving forward, new UI elements and sub-components (graphs, cards, lists)
 * should be defined here to promote reusability and cleaner template files.
 */

import {
  getAsset,
  getAccountOfAsset,
  lookUpSensor,
  apiBasePath,
  missingSensorLabel,
  unitHtml,
} from "./ui-utils.js";

/**
 * Helper function to add key-value information to a container.
 *
 * @param {string} label - The label text (e.g., "ID").
 * @param {string|number} value - The value to display.
 * @param {HTMLElement} infoDiv - The container element to append to.
 * @param {Object} resource - The generic resource object (Asset or Sensor).
 * @param {boolean} [isLink=false] - If true, renders the value as a hyperlink to the resource page.
 */
const addInfo = (label, value, infoDiv, resource, isLink = false) => {
  const b = document.createElement("b");
  b.textContent = `${label}: `;
  infoDiv.appendChild(b);
  const isSensor = resource.hasOwnProperty("unit");

  if (isLink) {
    const a = document.createElement("a");
    a.href = `${apiBasePath}/${isSensor ? "sensors" : "assets"}/${resource.id}`;
    a.textContent = value;
    infoDiv.appendChild(a);
  } else {
    infoDiv.appendChild(document.createTextNode(value));
  }
};

/**
 * The icon which takes a sensor out of the graph it is configured in.
 *
 * @param {function} removeAssetPlotFromGraph - What to call to take the sensor out; nothing happens without a plot index.
 * @param {number} graphIndex - The index of the graph in the sensors_to_show array.
 * @param {number} plotIndex - The index of the sensor's plot within the graph's plots array.
 * @param {number} sensorIndex - The index of the sensor within the plot's sensors array.
 * @returns {HTMLElement} The icon element.
 */
const removeSensorIcon = (
  removeAssetPlotFromGraph,
  graphIndex,
  plotIndex,
  sensorIndex,
) => {
  const closeIcon = document.createElement("i");
  closeIcon.className = "fa fa-times";
  closeIcon.style.cursor = "pointer";
  closeIcon.setAttribute("data-bs-toggle", "tooltip");
  closeIcon.title = "Remove Sensor";

  closeIcon.addEventListener("click", (e) => {
    if (plotIndex !== null) {
      e.stopPropagation(); // Prevent card selection click
      removeAssetPlotFromGraph(plotIndex, graphIndex, sensorIndex);
    }
  });

  return closeIcon;
};

/**
 * Renders a card representing an Asset Plot configuration.
 *
 * Creates a visual element displaying the Asset ID, Name, and its associated
 * Flex Context or Flex Model configuration. Includes a remove button.
 *
 * @param {Object} assetPlot - The configuration object for the asset plot.
 *                             Expected structure: { asset: <id>, "flex-context"?: <string>, "flex-model"?: <string> }
 * @param {number} graphIndex - The index of the parent graph in the sensors_to_show array.
 * @param {number} plotIndex - The index of this specific plot within the graph's plots array.
 * @returns {Promise<{element: HTMLElement, missing: boolean}>} The card, and whether the sensor its flex config refers to is gone.
 */
export async function renderAssetPlotCard(
  assetPlot,
  removeAssetPlotFromGraph,
  graphIndex,
  plotIndex,
) {
  let Asset;
  try {
    Asset = await getAsset(assetPlot.asset, false);
  } catch (e) {
    Asset = null;
  }
  let IsFlexContext = false;
  let IsFlexModel = false;
  let flexConfigValue = null;

  if ("flex-context" in assetPlot) {
    IsFlexContext = true;
    flexConfigValue = assetPlot["flex-context"];
  }

  if ("flex-model" in assetPlot) {
    IsFlexModel = true;
    flexConfigValue = assetPlot["flex-model"];
  }

  const container = document.createElement("div");
  container.className = "p-1 mb-3 border-bottom border-secondary";

  const flexDiv = document.createElement("div");
  flexDiv.className = "d-flex justify-content-between";

  const infoDiv = document.createElement("div");
  infoDiv.className = "flex-grow-1 me-2";

  const closeIcon = document.createElement("i");
  closeIcon.className = "fa fa-times";
  closeIcon.style.cursor = "pointer";
  closeIcon.setAttribute("data-bs-toggle", "tooltip");
  closeIcon.title = "Remove Asset Plot";

  // Attach the actual function here
  closeIcon.addEventListener("click", (e) => {
    e.stopPropagation(); // Prevent card selection click
    removeAssetPlotFromGraph(plotIndex, graphIndex);
  });

  // Disabled input to show data
  const disabledInput = document.createElement("input");
  disabledInput.type = "text";
  disabledInput.className = "form-control fst-italic mt-2";
  disabledInput.style.width = "80%";
  disabledInput.disabled = true;

  let flexConfigData = IsFlexContext
    ? Asset?.["flex_context"]
    : IsFlexModel
      ? Asset?.["flex_model"]
      : null;

  // convert string to object if it's a string, otherwise keep it as is (could be null or already an object)
  if (typeof flexConfigData === "string") {
    try {
      flexConfigData = JSON.parse(flexConfigData);
    } catch (e) {
      console.error("Failed to parse flexConfigData:", e);
    }
  }

  const flexConfigField = assetPlot[IsFlexContext ? "flex-context" : "flex-model"];
  const hasConfigObject =
    flexConfigData !== null && typeof flexConfigData === "object";
  const valueToDisplay = hasConfigObject
    ? flexConfigData[flexConfigField]
    : undefined;

  if (valueToDisplay === undefined || valueToDisplay === null) {
    disabledInput.value = "FlexConfig Not configured";
    infoDiv.appendChild(disabledInput);
    flexDiv.appendChild(infoDiv);
    flexDiv.appendChild(closeIcon);
    container.appendChild(flexDiv);
    return { element: container, missing: false };
  }
  const isSensorReference =
    typeof valueToDisplay === "object" &&
    valueToDisplay !== null &&
    Object.keys(valueToDisplay).length === 1 &&
    Object.prototype.hasOwnProperty.call(valueToDisplay, "sensor") &&
    Number.isInteger(valueToDisplay.sensor);

  let missing = false;
  if (isSensorReference) {
    try {
      // The asset is looked up afresh on every render, so the sensor its flex config refers to is too:
      // the editor only forgets the sensors a plot names itself when it opens,
      // and this one could otherwise still show as the sensor it was when we last looked.
      const sensorReference = await renderSensorCard(
        valueToDisplay.sensor,
        graphIndex,
        null,
        null,
        null,
        true,
        false,
      );
      missing = sensorReference.missing;
      const sensorElement = sensorReference.element;
      sensorElement.classList.remove("mb-3");
      infoDiv.appendChild(sensorElement);
    } catch (e) {
      console.error("Failed to render sensor reference card:", e);
      disabledInput.value = JSON.stringify(valueToDisplay);
      infoDiv.appendChild(disabledInput);
    }
  } else {
    if (typeof valueToDisplay === "object") {
      disabledInput.value = JSON.stringify(valueToDisplay);
    } else {
      disabledInput.value = valueToDisplay;
    }
    infoDiv.appendChild(disabledInput);
  }

  flexDiv.appendChild(infoDiv);
  flexDiv.appendChild(closeIcon);
  container.appendChild(flexDiv);

  return { element: container, missing };
}

/**
 * Renders a card representing a single Sensor.
 *
 * Creates a visual element displaying Sensor ID, Unit, Name, Asset Name,
 * and Account Name. Used within the list of sensors for a graph.
 *
 * @param {number} sensorId - The ID of the sensor to display.
 * @param {number} graphIndex - The index of the parent graph in the sensors_to_show array.
 * @param {function} [removeAssetPlotFromGraph=null] - Optional function to remove the sensor's plot from the graph when the close icon is clicked.
 * @param {number} [plotIndex=null] - The index of this sensor's plot within the graph's plots array, required if removeAssetPlotFromGraph is provided.
 * @param {number} [sensorIndex=null] - The index of this sensor within the plot's sensors array, required if removeAssetPlotFromGraph is provided.
 * @param {boolean} [childRender=false] - Internal flag to indicate if this render is part of a nested call (e.g., rendering a sensor reference within an asset plot card).
 * @param {boolean} [useCache=true] - Whether a remembered copy of the sensor may be shown.
 * @returns {Promise<{element: HTMLElement, unit: string|null, missing: boolean}>} An object containing the card element, the sensor's unit (null if the sensor could not be looked up), and whether the API says the sensor is gone.
 */
export async function renderSensorCard(
  sensorId,
  graphIndex,
  removeAssetPlotFromGraph = null,
  plotIndex = null,
  sensorIndex = null,
  childRender = false,
  useCache = true,
) {
  const { resource: Sensor, gone } = await lookUpSensor(sensorId, useCache);
  const Asset = Sensor === null ? null : await getAsset(Sensor.generic_asset_id);
  const Account = await getAccountOfAsset(Asset);

  const container = document.createElement("div");
  container.className = `mb-3 border-secondary ${childRender ? "pt-2 pb-1" : "p-1 border-bottom"}`;

  const flexDiv = document.createElement("div");
  flexDiv.className = "d-flex justify-content-between";

  const infoDiv = document.createElement("div");

  // A graph can still refer to a sensor which is gone, so name the reference and leave the card removable,
  // rather than letting the whole dialogue fail to render.
  // Only a sensor the API says does not exist is called gone; any other failed lookup only says it could not be loaded.
  // Either card keeps the remove control every sensor card has, as a reference the user cannot read is one they may want gone too.
  if (Sensor === null) {
    const missingInfo = document.createElement("div");
    missingInfo.className = "text-warning";
    missingInfo.textContent = missingSensorLabel(sensorId, gone);
    infoDiv.appendChild(missingInfo);
    flexDiv.appendChild(infoDiv);
    if (!childRender) {
      flexDiv.appendChild(
        removeSensorIcon(
          removeAssetPlotFromGraph,
          graphIndex,
          plotIndex,
          sensorIndex,
        ),
      );
    }
    container.appendChild(flexDiv);
    return { element: container, unit: null, missing: gone };
  }

  addInfo(
    `${childRender ? "Sensor ID" : "ID"}`,
    Sensor.id,
    infoDiv,
    Sensor,
    true,
  );
  infoDiv.appendChild(document.createTextNode(", "));
  addInfo("Unit", "", infoDiv, Sensor);
  infoDiv.insertAdjacentHTML("beforeend", unitHtml(Sensor.unit));
  infoDiv.appendChild(document.createTextNode(", "));
  addInfo("Name", Sensor.name, infoDiv, Sensor);

  const spacer = document.createElement("div");
  spacer.style.paddingTop = "1px";
  infoDiv.appendChild(spacer);

  addInfo(
    "Asset",
    Asset === null ? "unknown" : Asset.name,
    infoDiv,
    Asset || {},
  );
  infoDiv.appendChild(document.createTextNode(", "));
  addInfo(
    "Organisation",
    Account?.name ? Account.name : "Public",
    infoDiv,
    Account || {},
  );

  flexDiv.appendChild(infoDiv);
  if (!childRender) {
    flexDiv.appendChild(
      removeSensorIcon(
        removeAssetPlotFromGraph,
        graphIndex,
        plotIndex,
        sensorIndex,
      ),
    );
  }
  container.appendChild(flexDiv);

  // Return the element and the unit (so we can check for mixed units later), and whether the sensor is still there.
  return { element: container, unit: Sensor.unit, missing: false };
}

/**
 * Renders a list of sensors for a specific graph card.
 *
 * Iterates through a list of sensor IDs, creates cards for them, and
 * aggregates their units to help detect unit mismatches.
 *
 * @param {number[]} sensorIds - Array of sensor IDs to render.
 * @param {number} graphIndex - The index of the parent graph being rendered.
 * @param {function} [removeAssetPlotFromGraphV2=null] - Optional function to remove the sensor's plot from the graph when the close icon is clicked.
 * @param {number} [plotIndex=null] - The index of this sensor's plot within the graph's plots array, required if removeAssetPlotFromGraphV2 is provided.
 * @returns {Promise<{element: HTMLElement, uniqueUnits: string[], missingCount: number}>} An object containing the container element with all sensors, a list of unique units found, and how many of the sensors are gone.
 */
export async function renderSensorsList(
  sensorIds,
  graphIndex,
  removeAssetPlotFromGraphV2 = null,
  plotIndex = null,
) {
  const listContainer = document.createElement("div");
  const units = [];

  if (sensorIds.length === 0) {
    listContainer.innerHTML = `<div class="alert alert-warning">No sensors added to this graph.</div>`;
    return { element: listContainer, uniqueUnits: [], missingCount: 0 };
  }

  // Using Promise.all to maintain order and wait for all sensors
  const results = await Promise.all(
    sensorIds.map((id, sIdx) =>
      renderSensorCard(
        id,
        graphIndex,
        removeAssetPlotFromGraphV2,
        plotIndex,
        sIdx,
      ),
    ),
  );

  results.forEach((res) => {
    listContainer.appendChild(res.element);
    // A sensor we could not look up has no unit to compare, and so cannot make the units of a graph mixed.
    if (res.unit !== null) {
      units.push(res.unit);
    }
  });

  return {
    element: listContainer,
    uniqueUnits: [...new Set(units)],
    missingCount: results.filter((res) => res.missing).length,
  };
}
