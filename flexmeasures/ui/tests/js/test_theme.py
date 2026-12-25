"""Tests for the colour theme of the UI: flexmeasures/ui/static/js/theme.js."""

# theme.js is a classic script that runs on loading, so each test loads it after preparing the page.
LOAD_THEME = """
const root = document.documentElement;
const systemListeners = [];
const system = {matches: false, addEventListener: (type, listener) => systemListeners.push(listener)};
window.matchMedia = () => system;
const setSystem = (dark) => { system.matches = dark; systemListeners.forEach((listener) => listener()); };
const changes = [];
document.addEventListener("flexmeasures:theme-changed", (event) => changes.push(event.detail.theme));
const loadTheme = () => new Promise((resolve) => {
    const script = document.createElement("script");
    script.src = "/js/theme.js";
    script.onload = resolve;
    document.head.appendChild(script);
});
const theme = () => root.getAttribute("data-bs-theme");
localStorage.removeItem("flexmeasures-theme");
"""


def test_light_by_default_even_if_the_system_is_dark(assert_js):
    assert_js(LOAD_THEME + """
        system.matches = true;
        await loadTheme();
        eq("the page is light", theme(), "light");
        eq("as is the choice", flexmeasuresTheme.choice(), "light");
        """)


def test_choice_is_applied_and_remembered(assert_js):
    assert_js(LOAD_THEME + """
        document.body.insertAdjacentHTML("beforeend",
            '<a href="#" data-fm-theme-choice="light">Light</a><a href="#" data-fm-theme-choice="dark"><b>Dark</b></a>');
        await loadTheme();
        changes.length = 0;
        document.querySelector("[data-fm-theme-choice=dark] b").click();
        eq("clicking the menu item changes the theme", theme(), "dark");
        eq("the page hears about it once", changes, ["dark"]);
        eq("the choice is remembered", localStorage.getItem("flexmeasures-theme"), "dark");
        eq("the menu shows the current choice",
           [...document.querySelectorAll("[data-fm-theme-choice].active")].map((e) => e.textContent), ["Dark"]);

        root.removeAttribute("data-bs-theme");
        await loadTheme();
        eq("the next page starts with it", theme(), "dark");
        localStorage.removeItem("flexmeasures-theme");
        """)


def test_auto_follows_the_system(assert_js):
    assert_js(LOAD_THEME + """
        await loadTheme();
        flexmeasuresTheme.choose("auto");
        eq("light system", theme(), "light");
        setSystem(true);
        eq("the system turns dark", theme(), "dark");
        flexmeasuresTheme.choose("light");
        eq("an explicit choice overrides the system", theme(), "light");
        localStorage.removeItem("flexmeasures-theme");
        """)


def test_unknown_stored_choice_is_ignored(assert_js):
    assert_js(LOAD_THEME + """
        localStorage.setItem("flexmeasures-theme", "purple");
        await loadTheme();
        eq("the default applies", theme(), "light");
        localStorage.removeItem("flexmeasures-theme");
        """)


def test_swagger_ui_follows_the_theme(assert_js):
    """The API documentation has its own dark styles, which it applies by class."""
    assert_js(LOAD_THEME + """
        localStorage.setItem("flexmeasures-theme", "dark");
        await loadTheme();
        await new Promise((resolve) => {
            const script = document.createElement("script");
            script.src = "/js/swagger-theme.js";
            script.onload = resolve;
            document.head.appendChild(script);
        });
        check("dark from the start", root.classList.contains("dark-mode"));
        flexmeasuresTheme.choose("light");
        check("and light after switching", !root.classList.contains("dark-mode"));
        localStorage.removeItem("flexmeasures-theme");
        """)


def test_dark_text_contrasts_with_its_own_background(assert_js):
    """Places where the background is not that of the page stay legible in the dark theme."""
    assert_js("""
        const root = document.documentElement;
        root.setAttribute("data-bs-theme", "dark");
        // Set by base.html, from the organisation's colours.
        root.style.setProperty("--black", "#000");
        root.style.setProperty("--nav-current-color", "#000");
        root.style.setProperty("--primary-hover-color", "#183140");
        root.style.setProperty("--primary-text-hover-color", "#fff");
        await new Promise((resolve) => {
            const link = document.createElement("link");
            link.rel = "stylesheet";
            link.href = "/css/flexmeasures.css";
            link.onload = resolve;
            document.head.appendChild(link);
        });
        document.body.insertAdjacentHTML("beforeend", `
            <div class="litepicker"><div class="container__days">
                <div id="start" class="day-item is-today is-start-date">25</div>
                <div id="today" class="day-item is-today">25</div>
            </div></div>
            <div id="problem" class="text-danger">Not reachable</div>
            <div id="cluster" class="marker-cluster"><span>3</span></div>
            <div class="map-icon"><i id="pin" class="icon-empty-marker"></i><i id="icon" class="overlay"></i></div>`);
        const color = (selector) => getComputedStyle(document.querySelector(selector)).color;
        const black = "rgb(0, 0, 0)";
        eq("today, as the first day of the range, on the secondary colour", color("#start"), black);
        check("today, on the calendar itself", color("#today") !== black, color("#today"));
        eq("an error message", color("#problem"), "rgb(255, 138, 155)");
        eq("the number in a cluster of assets", color("#cluster span"), black);
        check("an asset's pin, on a dark map", color("#pin") !== black, color("#pin"));
        eq("the icon in the pin", color("#icon"), black);
        root.removeAttribute("data-bs-theme");
        """)
