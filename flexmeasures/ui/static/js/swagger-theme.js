/**
 * Let the API documentation (Swagger UI) follow the colour theme that the user chose in the UI (see theme.js, which is loaded first).
 *
 * Swagger UI brings its own dark styles, which apply when the html element has the class "dark-mode".
 */
(function () {
  function apply() {
    document.documentElement.classList.toggle("dark-mode", window.flexmeasuresTheme.isDark());
  }
  apply();
  document.addEventListener("flexmeasures:theme-changed", apply);
})();
