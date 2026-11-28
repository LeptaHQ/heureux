(function () {
  "use strict";

  var bookmarks = {
    attribute: "data-subject-bookmark-key", field: "bookmarked", property: "bookmarked",
    add: "Ajouter aux favoris", remove: "Retirer des favoris", error: "Impossible d’enregistrer ce favori.",
    matches: (data, key) => data.key === key, update: "bookmark"
  };
  var retries = {
    attribute: "data-subject-retry-key", field: "value", property: "value",
    add: "Garder dans les sujets à refaire", remove: "Retirer des sujets à refaire",
    error: "Impossible d’enregistrer ce sujet à refaire.",
    matches: data => data.field === "retry", update: "retry"
  };
  var selector = "[data-subject-bookmark-form], [data-subject-retry-key]";
  var toast = document.querySelector("[data-subject-progress-toast]");
  if (!toast || !document.querySelector(selector)) return;

  function matchingForms(marker, key) {
    return document.querySelectorAll(
      '[' + marker.attribute + '="' + CSS.escape(key) + '"]'
    );
  }

  function setPending(marker, key, pending) {
    matchingForms(marker, key).forEach(function (form) {
      var button = form.querySelector("button");
      form.dataset.pending = pending ? "true" : "false";
      button.disabled = pending;
      if (pending) {
        button.setAttribute("aria-busy", "true");
      } else {
        button.removeAttribute("aria-busy");
      }
    });
  }

  function showError(message) {
    toast.textContent = message;
    toast.classList.toggle("hidden", !message);
  }

  function setMarked(marker, key, marked) {
    matchingForms(marker, key).forEach(function (matching) {
      var button = matching.querySelector("button");
      matching.classList.toggle("is-bookmarked", marked);
      matching.elements[marker.field].value = marked ? "0" : "1";
      button.setAttribute("aria-pressed", String(marked));
      button.title = marked ? marker.remove : marker.add;
    });
  }

  document.addEventListener("submit", function (event) {
    var form = event.target.closest(selector);
    if (!form) return;
    event.preventDefault();
    if (form.dataset.pending === "true") return;

    var marker = form.hasAttribute(retries.attribute) ? retries : bookmarks;
    var key = form.getAttribute(marker.attribute);
    var directory = window.HeureuxSubjectDirectory;
    var focus = directory.saveFocus(form);
    var body = new FormData(form);
    var marked = body.get(marker.field) === "1";
    var csrf = form.querySelector("input[name='csrfmiddlewaretoken']");
    showError("");
    setPending(marker, key, true);
    setMarked(marker, key, marked);

    fetch(form.action, {
      method: "POST",
      body: body, keepalive: true,
      credentials: "same-origin",
      headers: {
        "Accept": "application/json",
        "X-CSRFToken": csrf.value,
        "X-Requested-With": "fetch"
      }
    }).then(function (response) {
      return response.json().catch(function () {
        throw new Error("La réponse du serveur est inattendue.");
      }).then(function (data) {
        if (!response.ok) {
          throw new Error(data && data.error || marker.error);
        }
        if (!data || !marker.matches(data, key) || typeof data[marker.property] !== "boolean") {
          throw new Error("La réponse du serveur est inattendue.");
        }
        return data;
      });
    }).then(function (data) {
      var saved = data[marker.property];
      setMarked(marker, key, saved);
      var rows = Array.from(matchingForms(marker, key), item => item.closest("[data-subject-collection-row]")).filter(Boolean);
      directory[marker.update](rows, saved, focus.current());
    }).catch(function (error) {
      setMarked(marker, key, !marked);
      showError(error.message || marker.error);
    }).finally(function () {
      setPending(marker, key, false);
      focus.restore();
    });
  });
})();
