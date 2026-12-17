(() => {
  "use strict";

  function showCurrentQuestion() {
    const map = document.querySelector(".co-map");
    const current = map?.querySelector("[aria-current]");
    if (current) map.scrollTop = current.offsetTop - (map.clientHeight - current.offsetHeight) / 2;
  }

  showCurrentQuestion();
  const form = document.querySelector(".co-answer");
  if (!form || !window.fetch) return;

  form.addEventListener("submit", async event => {
    if (!event.submitter) return;
    event.preventDefault();
    if (form.hasAttribute("aria-busy")) return;

    const body = new FormData(form);
    body.set(event.submitter.name, event.submitter.value);
    form.setAttribute("aria-busy", "true");
    form.querySelectorAll("button").forEach(button => { button.disabled = true; });
    const error = form.querySelector("[role=alert]");
    error.hidden = true;

    try {
      const response = await fetch(location.href, {method: "POST", body, cache: "no-store"});
      if (!response.ok) throw new Error();
      if (new URL(response.url).pathname !== location.pathname) {
        location.assign(response.url);
        return;
      }
      // Render the server's immutable result, including a first answer from another tab.
      const page = new DOMParser().parseFromString(await response.text(), "text/html");
      const feedback = page.querySelector(".co-feedback");
      const heading = page.querySelector(".co-sheet h1");
      const progress = document.querySelector(".co-position");
      const updated = page.querySelector(".co-position");
      if (!feedback || !heading || (progress && !updated)) throw new Error();

      if (response.redirected) history.replaceState(history.state, "", response.url);
      document.querySelector("[data-co-audio-stop]:enabled")?.click();
      document.title = page.title;
      document.querySelector(".co-sheet h1").replaceWith(heading);
      if (progress) progress.replaceWith(updated);
      showCurrentQuestion();
      form.closest(".co-pending").replaceWith(feedback);
      heading.focus({preventScroll: true});
      if (heading.getBoundingClientRect().top < 0) heading.scrollIntoView();
    } catch {
      error.textContent = "Impossible d’afficher la correction. Actualisez la question avant de réessayer.";
      error.hidden = false;
      form.removeAttribute("aria-busy");
      form.querySelectorAll("button").forEach(button => { button.disabled = false; });
    }
  });
})();
