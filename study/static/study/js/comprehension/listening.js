(() => {
  "use strict";

  const form = document.querySelector(".co-answer");
  const player = document.querySelector("[data-co-autoplay] [data-co-audio-reader]");
  const play = player?.querySelector('[data-co-audio-target][aria-pressed="false"]:enabled');
  if (play && !player.hasAttribute("data-co-prepare")) {
    let pending;
    const schedule = () => {
      window.clearTimeout(pending);
      if (!document.hidden) pending = window.setTimeout(() => play.click(), 1000);
    };
    const cancel = () => {
      window.clearTimeout(pending);
      document.removeEventListener("visibilitychange", schedule);
    };
    play.addEventListener("click", cancel, {once: true});
    form.addEventListener("submit", cancel, {once: true});
    document.addEventListener("heureux:speech-start", cancel, {once: true});
    window.addEventListener("pagehide", cancel, {once: true});
    document.addEventListener("visibilitychange", schedule);
    schedule();
  }

  const timer = document.querySelector(".co-position [data-remaining]");
  if (timer) {
    const deadline = Date.now() + Number(timer.dataset.remaining) * 1000;
    const answerTimer = document.querySelector("[data-answer-seconds]");
    const duration = Number(answerTimer.dataset.answerSeconds) * 1000;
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
      answerTimer.textContent = `${Math.ceil(answer / 1000)} s`;
      answerTimer.classList.toggle("is-warning", answer <= 5000);
      if (!total) {
        location.replace(timer.dataset.results);
      } else if (!answer) {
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
    form.addEventListener("submit", () => {
      submitted = true;
      try { sessionStorage.removeItem(key); } catch {}
    });
    window.addEventListener("pageshow", tick);
    document.addEventListener("visibilitychange", tick);
    tick();
    return;
  }

  function showCurrentQuestion() {
    const map = document.querySelector(".co-map");
    const current = map?.querySelector("[aria-current]");
    if (current) map.scrollTop = current.offsetTop - (map.clientHeight - current.offsetHeight) / 2;
  }

  showCurrentQuestion();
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
      const card = document.querySelector(".ce-document");
      const reviewed = page.querySelector(".ce-document");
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
