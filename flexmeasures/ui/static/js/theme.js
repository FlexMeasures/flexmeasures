/**
 * The colour theme of the UI: "light", "dark" or "auto" (follow the operating system).
 *
 * This is a classic script, loaded in the head before any stylesheet,
 * so that the theme is set before the browser paints anything, and dark pages do not flash white.
 * The choice is kept in the browser's local storage.
 *
 * The theme in effect ("light" or "dark") is the data-bs-theme attribute of the html element, which Bootstrap and flexmeasures.css respond to.
 * Scripts that draw in colours of their own listen for the "flexmeasures:theme-changed" event on the document.
 * A page that cannot be dark sets data-fm-light-only on the html element.
 */
(function () {
  const STORAGE_KEY = "flexmeasures-theme";
  const CHOICES = ["light", "dark", "auto"];
  // Hosts may have custom CSS that assumes a light page (see FLEXMEASURES_EXTRA_CSS_PATH), so dark is opt-in.
  const DEFAULT_CHOICE = "light";
  const root = document.documentElement;
  const systemPrefersDark = window.matchMedia("(prefers-color-scheme: dark)");
  let choice = storedChoice();

  function storedChoice() {
    let stored = null;
    try {
      stored = localStorage.getItem(STORAGE_KEY);
    } catch (error) {
      // Storage may be blocked, in which case a choice lasts until the next page.
    }
    return CHOICES.includes(stored) ? stored : DEFAULT_CHOICE;
  }

  function effectiveTheme() {
    if (root.hasAttribute("data-fm-light-only")) return "light";
    if (choice === "auto") return systemPrefersDark.matches ? "dark" : "light";
    return choice;
  }

  function apply() {
    const theme = effectiveTheme();
    const changed = root.getAttribute("data-bs-theme") !== theme;
    root.setAttribute("data-bs-theme", theme);
    markChoice();
    if (changed) {
      document.dispatchEvent(new CustomEvent("flexmeasures:theme-changed", { detail: { theme: theme } }));
    }
  }

  // Show the current choice in the menu.
  function markChoice() {
    document.querySelectorAll("[data-fm-theme-choice]").forEach((item) => {
      const current = item.dataset.fmThemeChoice === choice;
      item.classList.toggle("active", current);
      item.setAttribute("aria-pressed", String(current));
    });
  }

  function choose(newChoice) {
    if (!CHOICES.includes(newChoice)) return;
    choice = newChoice;
    try {
      localStorage.setItem(STORAGE_KEY, choice);
    } catch (error) {
      // See storedChoice.
    }
    apply();
  }

  window.flexmeasuresTheme = {
    choose: choose,
    choice: () => choice,
    isDark: () => root.getAttribute("data-bs-theme") === "dark",
  };

  apply();
  systemPrefersDark.addEventListener("change", apply);
  // Follow a choice made in another tab.
  window.addEventListener("storage", (event) => {
    if (event.key !== STORAGE_KEY && event.key !== null) return;
    choice = storedChoice();
    apply();
  });
  document.addEventListener("click", (event) => {
    const item = event.target.closest && event.target.closest("[data-fm-theme-choice]");
    if (!item) return;
    event.preventDefault();
    choose(item.dataset.fmThemeChoice);
  });
  document.addEventListener("DOMContentLoaded", markChoice);
})();
