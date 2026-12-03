/** Display the selected plan's quota warning. */
export function initPlanQuotaWarning(select, warning) {
  if (!select || !warning) return;
  function update() {
    const message = select.selectedOptions[0]?.dataset.quotaWarning ?? "";
    warning.textContent = message;
    warning.hidden = !message;
  }
  select.addEventListener("change", update);
  update();
}
