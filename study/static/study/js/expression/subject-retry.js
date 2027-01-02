(() => {
  "use strict";
  const retryKey = "data-subject-retry-key", completionKey = "data-topic-completion-key";
  const selector = `[${retryKey}], [${completionKey}]`;
  const results = document.querySelector("[data-simulation-picker-results]");
  const toast = document.querySelector("[data-subject-progress-toast]");
  const directory = window.HeureuxSubjectDirectory;
  if (!toast || !document.querySelector(selector) || !window.fetch) return;
  let pending = 0, revision = 0, refreshNeeded = false;

  function message(text) {
    toast.textContent = text;
    toast.classList.toggle("hidden", !text);
  }

  function mark(form, done, checked) {
    const button = form.querySelector("button");
    form.elements[done ? "value" : "retry"].value = checked ? "0" : "1";
    if (done) form.classList.toggle("is-complete", checked);
    button.setAttribute(done ? "aria-checked" : "aria-pressed", String(checked));
    if (done) {
      button.setAttribute("aria-label", (checked ? "Marquer ce sujet comme non terminé : " :
        "Marquer ce sujet comme terminé : ") + button.dataset.subjectLabel);
      button.title = checked ? "Sujet terminé" : "Marquer comme terminé";
    } else {
      button.title = checked ?
        button.dataset.retryMarkedTitle || "Retirer des sujets à refaire" :
        button.dataset.retryUnmarkedTitle || "Garder dans les sujets à refaire";
    }
  }

  async function refreshFilteredList(version) {
    try {
      const response = await fetch(location.href, {
        headers: {"X-Requested-With": "fetch"}, cache: "no-store", redirect: "error"
      });
      if (!response.ok) throw new Error();
      const doc = new DOMParser().parseFromString(await response.text(), "text/html");
      const fresh = doc.getElementById(results.id);
      if (!fresh) throw new Error();
      // Do not replace newer optimistic changes with an older snapshot.
      if (version !== revision) return;
      const focused = document.activeElement;
      const row = focused.closest("tbody tr[id]");
      const marker = focused.closest(`[${retryKey}]`) ? `[${retryKey}] button` :
        focused.closest(`[${completionKey}]`) ? `[${completionKey}] button` :
        focused.matches("button[aria-checked]") ? "button[aria-checked]" : null;
      const visibleRows = "tbody tr[id]:not(details:not([open]) *)";
      const index = Array.from(results.querySelectorAll(visibleRows)).indexOf(row);
      for (const group of results.querySelectorAll("details[id]")) {
        fresh.querySelector(`#${CSS.escape(group.id)}`)?.toggleAttribute("open", group.open);
      }
      results.replaceChildren(...fresh.childNodes);
      if (row && marker) {
        const rows = results.querySelectorAll(visibleRows);
        const target = document.getElementById(row.id) || rows[Math.min(index, rows.length - 1)];
        (target?.querySelector(marker) || document.getElementById("subject-directory-search"))?.focus({preventScroll: true});
      }
      refreshNeeded = false;
    } catch {
      if (version === revision) message("Modification enregistrée. Réappliquez le filtre pour actualiser la liste.");
    }
  }

  function pickerSave(saving, changed = false) {
    if (saving) {
      pending++;
      revision++;
      return;
    }
    refreshNeeded ||= changed;
    if (--pending === 0 && refreshNeeded) refreshFilteredList(revision);
  }

  results?.addEventListener("heureux:picker-save", event => pickerSave(event.detail.saving));

  document.addEventListener("submit", async event => {
    const form = event.target.closest(selector);
    if (!form) return;
    event.preventDefault();
    if (form.querySelector("button").hasAttribute("aria-busy")) return;
    const done = form.hasAttribute(completionKey);
    const attribute = done ? completionKey : retryKey;
    const key = form.getAttribute(attribute);
    const matching = [...document.querySelectorAll(`[${attribute}="${CSS.escape(key)}"]`)];
    const children = [...document.querySelectorAll(`[data-retry-parent="${CSS.escape(key)}"]`)];
    if (children.some(item => item.querySelector("button").hasAttribute("aria-busy"))) return;
    const inPicker = Boolean(results?.contains(form));
    const focus = directory.saveFocus(form);
    const body = new FormData(form);
    const checked = body.get(done ? "value" : "retry") === "1";
    const feedback = window.HeureuxProgressFeedback?.(form);
    let cue;
    if (inPicker) pickerSave(true);
    for (const item of children) item.querySelector("button").disabled = true;
    for (const item of matching) {
      const button = item.querySelector("button");
      button.setAttribute("aria-busy", "true");
      if (inPicker) button.setAttribute("aria-disabled", "true");
      else button.disabled = true;
      mark(item, done, checked);
    }
    message("");
    let saved = false;
    let failure = done ? "Impossible d’enregistrer cette progression. Réessayez." :
      "Impossible d’enregistrer ce sujet à refaire. Réessayez.";
    try {
      const response = await fetch(form.action, {
        method: "POST", body, keepalive: true, redirect: "error",
        headers: {Accept: "application/json", "X-Requested-With": "fetch"}
      });
      const data = await response.json().catch(() => null);
      if (!response.ok) {
        if (typeof data?.error === "string") failure = data.error;
        throw new Error();
      }
      if (done ? data?.field !== "done" || data.value !== checked : data?.key !== key || data.retry !== checked) {
        failure = "La réponse du serveur est inattendue.";
        throw new Error();
      }
      saved = true;
      if (data.marked_ids) {
        document.dispatchEvent(new CustomEvent("heureux:question-bookmarks", {detail: data}));
      }
      if (checked) cue = feedback?.(done ? "done" : "review");
    } catch {
      for (const item of matching) mark(item, done, !checked);
      message(failure);
    } finally {
      for (const item of children) item.querySelector("button").disabled = false;
      for (const item of matching) {
        const button = item.querySelector("button");
        button.removeAttribute("aria-busy");
        button.removeAttribute("aria-disabled");
        button.disabled = false;
      }
      if (saved && !inPicker) {
        const rows = matching.map(item => item.closest("[data-subject-collection-row]")).filter(row => row?.isConnected);
        directory.retry(rows, checked, focus.current());
      }
      focus.restore();
      if (inPicker) {
        if (cue) await cue;
        pickerSave(false, saved);
      }
    }
  });
})();
