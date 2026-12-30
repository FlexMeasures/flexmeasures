"""Browser checks for the plan selector's quota warnings."""


def test_plan_selection_displays_the_servers_quota_warning(assert_js):
    assert_js(r"""
        import { initPlanQuotaWarning } from "/js/plan-quota-warning.js";
        const select = document.createElement("select");
        select.innerHTML = `<option value="unlimited">Unlimited</option>
          <option value="limited" data-quota-warning="Usage exceeds the quota.
Existing resources stay in place.">Limited</option>`;
        const warning = document.createElement("div");
        initPlanQuotaWarning(select, warning);
        check("unlimited plan needs no warning", warning.hidden);
        select.value = "limited";
        select.dispatchEvent(new Event("change"));
        check("warning is visible", !warning.hidden);
        eq("the option supplies the warning", warning.textContent,
           "Usage exceeds the quota.\nExisting resources stay in place.");
        select.value = "unlimited";
        select.dispatchEvent(new Event("change"));
        check("switching back clears the warning", warning.hidden && warning.textContent === "");
        """)
