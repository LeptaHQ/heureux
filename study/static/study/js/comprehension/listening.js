(() => {
  "use strict";

  const form = document.querySelector(".co-answer");
  const player = document.querySelector("[data-co-autoplay] [data-co-audio-reader]");
  const play = player?.querySelector('[data-co-audio-target][aria-pressed="false"]:enabled');
  if (play && !player.hasAttribute("data-co-prepare")) {
    const start = () => {
      if (document.hidden) document.addEventListener("visibilitychange", start, {once: true});
      else play.click();
    };
    const cancel = () => {
      document.removeEventListener("DOMContentLoaded", start);
      document.removeEventListener("visibilitychange", start);
    };
    play.addEventListener("click", cancel, {once: true});
    form.addEventListener("submit", cancel, {once: true});
    document.addEventListener("heureux:speech-start", cancel, {once: true});
    window.addEventListener("pagehide", cancel, {once: true});
    // Player navigation can start playback at the saved speed before this handler.
    document.addEventListener("DOMContentLoaded", start, {once: true});
  }

  function showCurrentQuestion() {
    const map = document.querySelector(".co-map");
    const current = map?.querySelector("[aria-current]");
    if (current) map.scrollTop = current.offsetTop - (map.clientHeight - current.offsetHeight) / 2;
  }

  function saveReadingChoices() {
    const error = form.querySelector("[role=alert]");
    const current = document.querySelector(".co-map [aria-current]");
    const progress = document.querySelector(".co-position--exam progress");
    let saving = false;
    let next;
    async function save() {
      if (saving) return;
      saving = true;
      error.hidden = true;
      const body = new FormData(form);
      body.set("action", "save");
      try {
        const response = await fetch(location.href, {
          method: "POST", body, cache: "no-store", keepalive: true, signal: AbortSignal.timeout(5000)
        });
        if (response.redirected) {
          location.replace(response.url);
          return;
        }
        if (response.status !== 204) throw new Error();
        if (!current.classList.contains("is-answered")) {
          current.classList.add("is-answered");
          current.setAttribute("aria-label", `Question ${current.value}, terminée`);
          progress.value += 1;
          progress.nextElementSibling.textContent = `${progress.value} / ${progress.max}`;
        }
      } catch {
        error.textContent = "Réponse non enregistrée. Changez de question pour réessayer.";
        error.hidden = false;
      }
      saving = false;
      if (current.disabled) return;
      // Navigation submits the latest choice too. Don't let an older save arrive after it.
      if (next) form.requestSubmit(next);
      else if (form.elements.choice.value !== body.get("choice")) save();
    }
    form.addEventListener("change", save);
    form.addEventListener("submit", event => {
      if (!saving) return;
      event.preventDefault();
      next = event.submitter;
    });
  }

  showCurrentQuestion();
  const timer = document.querySelector(".co-position [data-remaining]");
  if (timer) {
    const answerTimer = document.querySelector("[data-answer-seconds]");
    // Loading the reading card shouldn't add time on each jump.
    const received = !answerTimer && performance.getEntriesByType("navigation")[0]?.responseStart;
    const deadline = (received ? performance.timeOrigin + received : Date.now()) + Number(timer.dataset.remaining) * 1000;
    const duration = answerTimer ? Number(answerTimer.dataset.answerSeconds) * 1000 : 0;
    const key = `heureux:co-answer:${location.pathname}`;
    let answerDeadline = 0;
    let submitted = false;
    let timeout;
    if (player?.hasAttribute("data-co-played")) {
      try { answerDeadline = Number(sessionStorage.getItem(key)); } catch {}
    }
    const tick = () => {
      window.clearTimeout(timeout);
      if (submitted) return;
      const now = Date.now();
      const total = Math.max(0, deadline - now);
      const answer = answerDeadline ? Math.max(0, answerDeadline - now) : duration;
      const left = Math.ceil(total / 1000);
      timer.textContent = `${String(Math.floor(left / 60)).padStart(2, "0")}:${String(left % 60).padStart(2, "0")}`;
      timer.classList.toggle("is-warning", left < 180);
      if (answerTimer) {
        answerTimer.textContent = `${Math.ceil(answer / 1000)} s`;
        answerTimer.classList.toggle("is-warning", answer <= 5000);
      }
      if (!total) {
        submitted = true;
        for (const control of form.elements) control.disabled = true;
        location.replace(timer.dataset.results);
      } else if (answerTimer && !answer) {
        form.requestSubmit(form.querySelector('[value="timeout"]'));
      } else {
        // Playback can finish between two ticks of the exam clock.
        timeout = window.setTimeout(tick, Math.min(total % 1000 || 1000, answer % 1000 || 1000));
      }
    };
    player?.addEventListener("heureux:co-audio-ended", () => {
      answerDeadline = Date.now() + duration;
      try { sessionStorage.setItem(key, answerDeadline); } catch {}
      tick();
    }, {once: true});
    if (answerTimer) {
      form.addEventListener("submit", () => {
        submitted = true;
        try { sessionStorage.removeItem(key); } catch {}
      });
    } else if (window.fetch) {
      saveReadingChoices();
    }
    window.addEventListener("pageshow", event => {
      if (event.persisted) location.reload();
      else tick();
    });
    document.addEventListener("visibilitychange", tick);
    tick();
    return;
  }

  const panel = document.getElementById("co-transcript");
  if (panel) {
    const transcript = panel.querySelector("[data-co-transcript]");
    const show = form.querySelector('[aria-controls="co-transcript"]');
    const sync = () => {
      panel.classList.toggle("hidden", !transcript.open);
      show.classList.toggle("hidden", transcript.open);
    };
    sync();
    show.addEventListener("click", () => { transcript.open = true; });
    transcript.addEventListener("toggle", () => {
      sync();
      (transcript.open ? transcript.querySelector("summary") : show).focus();
      if (transcript.open) transcript.scrollIntoView({block: "nearest"});
    });
  }

  if (!form || !window.fetch) return;

  form.addEventListener("submit", async event => {
    if (!event.submitter) return;
    event.preventDefault();
    if (form.hasAttribute("aria-busy")) return;

    const body = new FormData(form);
    body.set(event.submitter.name, event.submitter.value);
    form.setAttribute("aria-busy", "true");
    event.submitter.classList.add("is-pending");
    form.querySelectorAll("button").forEach(button => { button.disabled = true; });
    const error = form.querySelector("[role=alert]");
    error.hidden = true;

    try {
      const response = await fetch(location.href, {
        method: "POST", body, cache: "no-store", headers: {"X-Requested-With": "fetch"}
      });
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
      const card = document.querySelector(".ce-reading-card");
      const reviewed = page.querySelector(".ce-reading-card");
      if (!feedback || !heading || (progress && !updated) || (card && !reviewed)) throw new Error();

      const correction = response.headers.get("Content-Location");
      if (correction || response.redirected) history.replaceState(history.state, "", correction || response.url);
      document.querySelector("[data-co-audio-stop]:enabled")?.click();
      document.title = page.title;
      document.querySelector(".co-sheet h1").replaceWith(heading);
      if (card) card.replaceWith(reviewed);
      if (progress) {
        progress.replaceWith(updated);
        // The next unanswered question and completed-attempt URLs can change after a choice.
        for (const link of document.querySelectorAll("[data-co-audio-reader] [data-eo3-nav]")) {
          const target = feedback.querySelector(`[rel="${link.dataset.eo3Nav}"]`);
          if (target) link.href = target.getAttribute("href");
          else link.remove();
        }
      }
      showCurrentQuestion();
      form.closest(".co-pending").replaceWith(feedback);
      heading.focus({preventScroll: true});
      if (heading.getBoundingClientRect().top < 0) heading.scrollIntoView();
    } catch {
      error.textContent = "Impossible d’afficher la correction. Actualisez la question avant de réessayer.";
      error.hidden = false;
      form.removeAttribute("aria-busy");
      event.submitter.classList.remove("is-pending");
      form.querySelectorAll("button").forEach(button => { button.disabled = false; });
    }
  });
})();
