/** Keep the draft of a notification in the browser, until it is sent. */

const DRAFT_KEY = "fm-notification-draft";
const DRAFT_FIELDS = ["title", "type_id", "body"];

/** Forget the stored draft. */
export function forgetNotificationDraft() {
  try {
    localStorage.removeItem(DRAFT_KEY);
  } catch (error) {
    // Without local storage, there is no draft to forget.
  }
}

/** Return the stored draft, or null if there is none that can be read. */
function storedDraft() {
  try {
    return JSON.parse(localStorage.getItem(DRAFT_KEY));
  } catch (error) {
    return null;
  }
}

/**
 * Fill the form with the stored draft, and store what is typed from then on.
 *
 * A form that the server returned filled in, because nothing was sent, is left as it is.
 * The Send button works once, so that a double click does not notify everybody twice.
 *
 * @param {HTMLFormElement} form - The form to send a notification with.
 */
export function initNotificationDraft(form) {
  const draft = storedDraft();
  const isBlank = !form.elements["title"].value && !form.elements["body"].value;
  if (draft && isBlank) {
    DRAFT_FIELDS.forEach((name) => {
      const field = form.elements[name];
      // A type that no longer exists is left out.
      const isOffered =
        !field.options || Array.from(field.options).some((option) => option.value === draft[name]);
      if (typeof draft[name] === "string" && isOffered) {
        field.value = draft[name];
      }
    });
  }

  form.addEventListener("input", () => {
    const values = Object.fromEntries(
      DRAFT_FIELDS.map((name) => [name, form.elements[name].value]),
    );
    try {
      localStorage.setItem(DRAFT_KEY, JSON.stringify(values));
    } catch (error) {
      // Without local storage, the draft lasts as long as the page.
    }
  });

  const sendButton = form.querySelector('button[type="submit"]');
  form.addEventListener("submit", () => {
    sendButton.disabled = true;
  });
  // The browser may show the page again as it was left, when going back to it.
  window.addEventListener("pageshow", () => {
    sendButton.disabled = false;
  });
}
