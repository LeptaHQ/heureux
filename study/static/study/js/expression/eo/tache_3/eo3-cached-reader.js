/* One native audio element. Only CO offers a separately confirmed preparation. */
(function () {
  "use strict";
  var toggle = document.querySelector("[data-eo3-series-toggle]");
  var panel = document.querySelector("[data-eo3-series-panel]");
  if (!toggle || !panel) return;
  var listening = toggle.hasAttribute("data-co-series");
  var startLabel = toggle.getAttribute("aria-label");
  var startTitle = toggle.title;
  var audio = panel.querySelector("[data-eo3-series-audio]");
  var pause = panel.querySelector("[data-eo3-series-pause]");
  var next = panel.querySelector("[data-eo3-series-next]");
  var speed = panel.querySelector("[data-eo3-series-speed]");
  var repeat = panel.querySelector("[data-eo3-series-repeat]");
  var title = panel.querySelector("[data-eo3-series-title]");
  var status = document.querySelector("[data-eo3-series-status]");
  var label = panel.querySelector("[data-eo3-series-state]");
  var skips = panel.querySelector("[data-eo3-series-skips]");
  var progress = panel.querySelector("[data-eo3-series-progress]");
  var tracks = [];
  var index = -1;
  var totalSubjects = 0;
  var skipped = 0;
  var active = false;
  var phase = "idle";
  var epoch = 0;
  var playTicket = 0;
  var request = null;
  var source = "eo3-cached-series";
  var rate = Number(speed.value);
  var repeatTwice = false;
  var playNumber = 1;
  var lastTime = 0;
  var priorSessionType;
  // A 10 ms local silent WAV preserves Safari's per-element user-gesture grant.
  var unlock = "data:audio/wav;base64,UklGRsQAAABXQVZFZm10IBAAAAABAAEAQB8AAIA+AAACABAAZGF0YaAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA";

  function message(text) {
    status.textContent = text || "";
    status.hidden = !text;
  }
  function clock(value) {
    if (!isFinite(value)) return "–:––";
    value = Math.max(0, Math.round(value));
    return Math.floor(value / 60) + ":" + String(value % 60).padStart(2, "0");
  }
  function setProgress(percent) {
    progress.setAttribute("aria-valuenow", String(Math.round(percent)));
    progress.querySelector("span").style.width = percent + "%";
  }
  function renderTime() {
    if (index < 0) return;
    panel.querySelector("[data-eo3-series-time]").textContent =
      clock(audio.currentTime / rate) + " / " + clock(audio.duration / rate);
    setProgress(isFinite(audio.duration) && audio.duration > 0
      ? Math.min(100, audio.currentTime / audio.duration * 100) : 0);
  }
  function applyRate() {
    audio.defaultPlaybackRate = rate;
    audio.playbackRate = rate;
    audio.preservesPitch = true;
    if ("webkitPreservesPitch" in audio) audio.webkitPreservesPitch = true;
    renderTime();
  }
  function syncBackgroundLoop() {
    // Let the browser loop before the track can end and close its locked-screen media session.
    audio.loop = active && index >= 0 && document.hidden;
  }
  function setPlaybackSession(enabled) {
    if (!navigator.audioSession) return;
    try {
      if (enabled) {
        priorSessionType = navigator.audioSession.type;
        navigator.audioSession.type = "playback";
      } else if (priorSessionType !== undefined) {
        if (navigator.audioSession.type === "playback") navigator.audioSession.type = priorSessionType;
        priorSessionType = undefined;
      }
    } catch (error) { /* The browser may not allow setting the audio session. */ }
  }
  function render() {
    toggle.setAttribute("aria-pressed", String(active));
    var stopLabel = phase === "preparing" ? "Arrêter la préparation" : "Arrêter la lecture continue";
    toggle.setAttribute("aria-label", active ? stopLabel : startLabel);
    toggle.title = active ? stopLabel : startTitle;
    panel.hidden = !active;
    if (listening) panel.querySelector(".eo3-cached-reader__controls").classList.toggle("hidden", index < 0);
    pause.disabled = index < 0;
    next.disabled = index < 0 || index + 1 >= tracks.length;
    var playing = phase === "playing";
    pause.setAttribute("aria-label", playing ? "Mettre en pause" : "Reprendre la lecture");
    pause.title = pause.getAttribute("aria-label");
    panel.classList.toggle("is-paused", !playing);
    repeat.setAttribute("aria-pressed", String(repeatTwice));
    label.textContent = phase === "preparing" ? "Préparation…" : playing ? "En lecture" : phase === "paused"
      ? "En pause" : phase === "blocked" ? "En attente" : "Chargement…";
    if (repeatTwice && index >= 0) label.textContent += " · écoute " + playNumber + "/2";
    skips.textContent = skipped ? skippedMessage() : "";
    renderTime();
  }
  function skippedMessage() {
    if (listening) return skipped + (skipped === 1 ? " question sans audio ignorée." : " questions sans audio ignorées.");
    return skipped + (skipped === 1 ? " sujet sans audio ignoré." : " sujets sans audio ignorés.");
  }
  function stop(text) {
    active = false;
    epoch += 1;
    playTicket += 1;
    if (request) request.abort();
    request = null;
    phase = "idle";
    index = -1;
    tracks = [];
    lastTime = 0;
    audio.loop = false;
    audio.pause();
    audio.removeAttribute("src");
    audio.load();
    setPlaybackSession(false);
    render();
    message(text);
  }
  function advance(failed) {
    if (!active || index < 0) return;
    if (failed) skipped += 1;
    if (index + 1 >= tracks.length) {
      skipped += totalSubjects - tracks[index].position;
      var ending = listening ? "Fin de l’écoute du test." : "Fin des enregistrements disponibles dans ce thème.";
      if (skipped) ending += " " + skippedMessage();
      stop(ending);
      return;
    }
    skipped += tracks[index + 1].position - tracks[index].position - 1;
    loadTrack(index + 1);
  }
  function play() {
    if (!active || index < 0) return;
    var ticket = ++playTicket;
    phase = "playing";
    message("");
    render();
    document.dispatchEvent(new CustomEvent("heureux:speech-start", {detail: {source: source}}));
    audio.play().catch(function (error) {
      if (!active || ticket !== playTicket || (phase === "paused" && error.name === "AbortError")) return;
      if (audio.error) {
        advance(true);
      } else {
        phase = "blocked";
        render();
        message("Appuyez sur Lecture pour continuer.");
      }
    });
  }
  function loadTrack(number) {
    if (!active) return;
    audio.pause();
    index = number;
    playNumber = 1;
    lastTime = 0;
    var track = tracks[index];
    phase = "track-loading";
    title.textContent = listening ? track.title : "Sujet " + track.position + " · " + track.title;
    title.href = track.source_url;
    title.title = track.title;
    var version = panel.querySelector("[data-eo3-series-version]");
    version.hidden = !track.previous_version;
    version.textContent = track.previous_version
      ? "Enregistrement précédent · le texte a été modifié." : "";
    panel.querySelector("[data-eo3-series-counter]").textContent =
      (index + 1) + " / " + tracks.length + " audios";
    syncBackgroundLoop();
    audio.src = track.audio_url;
    applyRate();
    play();
  }
  function validate(data) {
    if (!data || !Array.isArray(data.tracks) || typeof data.theme !== "string" ||
        (listening && !Array.isArray(data.missing)) ||
        !Number.isInteger(data.start_position) || !Number.isInteger(data.total_subjects) ||
        data.start_position < 1 || data.start_position > data.total_subjects) {
      throw new Error("La liste des enregistrements est invalide.");
    }
    var previous = data.start_position - 1;
    var writing = toggle.dataset.eo3SeriesUrl.startsWith("/expression/ecrite/tache-2/");
    var mediaPath = listening ? /^\/comprehension\/orale\/audio\/\d+\/[a-f0-9]{64}\/$/ : writing
      ? /^\/expression\/ecrite\/tache-2\/audio\/\d+\/[a-z0-9_-]+\/[a-f0-9]{64}\/$/
      : /^\/expression\/orale\/tache-3\/audio\/[a-z0-9_-]+\/[a-f0-9]{64}\/$/i;
    var subjectPath = listening ? /^\/comprehension\/orale\/tests\/[\w-]+\/questions\/\d+\/$/ : writing
      ? /^\/expression\/ecrite\/tache-2\/sujets\/messages\/\d+\/$/
      : /^\/expression\/orale\/tache-3\/sujets\/\d+\/$/;
    return data.tracks.map(function (track) {
      if (!Number.isInteger(track.position) || track.position <= previous ||
          track.position > data.total_subjects || typeof track.title !== "string" ||
          typeof track.audio_url !== "string" || typeof track.source_url !== "string" ||
          (track.previous_version !== undefined && typeof track.previous_version !== "boolean")) {
        throw new Error("Un enregistrement de la liste est invalide.");
      }
      previous = track.position;
      var media = new URL(track.audio_url, location.href);
      var link = new URL(track.source_url, location.href);
      if (media.origin !== location.origin || media.search || media.hash ||
          !mediaPath.test(media.pathname) || link.origin !== location.origin || !subjectPath.test(link.pathname)) {
        throw new Error("La lecture continue accepte uniquement les audios enregistrés de ce site.");
      }
      return Object.assign({}, track, {audio_url: media.href, source_url: link.href});
    });
  }
  async function playlist(url, signal) {
    var response = await fetch(url, {credentials: "same-origin", redirect: "error", signal: signal});
    if (!response.headers.get("Content-Type")?.includes("application/json")) {
      throw new Error("Lecture continue indisponible. Rechargez la page.");
    }
    var data = await response.json();
    if (!response.ok) throw new Error(data.message || "Lecture continue indisponible.");
    var validated = validate(data);
    if (listening && !signal.aborted) {
      var missing = data.missing.length > 0;
      toggle.dataset.coSeries = missing ? "download" : "play";
      startLabel = startTitle = missing ? "Télécharger les audios du test" : "Écouter le test";
      toggle.querySelector("[data-co-series-download]").classList.toggle("hidden", !missing);
      toggle.querySelector("[data-co-series-play]").classList.toggle("hidden", missing);
    }
    return {data: data, tracks: validated};
  }
  async function start() {
    active = true;
    phase = toggle.dataset.coSeries === "download" ? "preparing" : "playlist-loading";
    skipped = 0;
    index = -1;
    tracks = [];
    var token = ++epoch;
    request = new AbortController();
    var signal = request.signal;
    title.removeAttribute("href");
    title.removeAttribute("title");
    title.textContent = "Recherche des audios déjà préparés…";
    setProgress(0);
    panel.querySelector("[data-eo3-series-counter]").textContent = "";
    var theme = panel.querySelector("[data-eo3-series-theme]");
    theme.textContent = listening ? "" : "Audios enregistrés uniquement";
    render();
    message("");
    if (phase !== "preparing") {
      document.dispatchEvent(new CustomEvent("heureux:speech-start", {detail: {source: source}}));
      setPlaybackSession(true);
      audio.src = unlock;
      audio.play().catch(function () {
        if (!listening && active && token === epoch && index < 0) {
          message("Si nécessaire, appuyez sur Lecture après le chargement.");
        }
      });
    }
    var url = new URL(toggle.dataset.eo3SeriesUrl, location.href);
    if (url.origin !== location.origin) {
      stop("Le lien de lecture continue est invalide.");
      return;
    }
    try {
      var list = await playlist(url, signal);
      if (signal.aborted) return;
      if (listening && list.data.missing.length) {
        await window.HeureuxPrepareListening(list.data.theme, list.data.missing, signal, function (number, step, count) {
          phase = "preparing";
          title.textContent = "Question " + number;
          panel.querySelector("[data-eo3-series-counter]").textContent = step + " / " + count;
          setProgress((step - 1) / count * 100);
          theme.textContent = "Un enregistrement déjà lancé peut être facturé même après l’arrêt.";
          render();
        });
        if (signal.aborted) return;
        // Re-read the cache once, never extend the approved list or retry a charge.
        list = await playlist(url, signal);
        if (signal.aborted) return;
        if (list.data.missing.length) throw new Error("Le test a changé. Vérifiez les audios avant de relancer.");
      }
      request = null;
      tracks = list.tracks;
      totalSubjects = list.data.total_subjects;
      if (!tracks.length) {
        stop(listening ? "Aucun audio disponible pour ce test. La préparation est désactivée."
          : "Aucun audio enregistré disponible à partir de ce sujet dans ce thème.");
        return;
      }
      if (phase === "preparing") {
        stop("Les audios sont prêts.");
        return;
      }
      skipped = tracks[0].position - list.data.start_position;
      theme.textContent = list.data.theme + (listening ? "" : " · audios enregistrés uniquement");
      loadTrack(0);
    } catch (error) {
      if (!signal.aborted) stop(error.message || "Lecture continue indisponible. Rechargez la page.");
    }
  }

  toggle.addEventListener("click", function () {
    if (active) stop(phase === "preparing" ? "Préparation arrêtée. L’audio en cours peut être facturé."
      : "Lecture continue arrêtée.");
    else start();
  });
  pause.addEventListener("click", function () {
    if (!active || index < 0) return;
    if (phase === "playing") {
      phase = "paused";
      audio.pause();
      render();
    } else play();
  });
  next.addEventListener("click", function () { advance(false); });
  speed.addEventListener("change", function () {
    var selected = Number(speed.value);
    if ([0.5, 0.6, 0.75, 0.85, 1, 1.25, 1.5, 1.75, 2].indexOf(selected) === -1) {
      speed.value = String(rate);
      message("Cette vitesse de lecture n’est pas disponible.");
      return;
    }
    rate = selected;
    applyRate();
  });
  repeat.addEventListener("click", function () {
    repeatTwice = !repeatTwice;
    render();
  });
  ["loadedmetadata", "durationchange", "timeupdate", "ratechange"].forEach(function (name) {
    audio.addEventListener(name, renderTime);
  });
  audio.addEventListener("play", function () {
    if (active && index >= 0) { phase = "playing"; message(""); render(); }
  });
  audio.addEventListener("pause", function () {
    if (active && index >= 0 && audio.paused && !audio.ended && !audio.error && phase === "playing") {
      phase = "paused";
      render();
    }
  });
  function finishTrack(wrapped) {
    lastTime = 0;
    if (repeatTwice && playNumber === 1) {
      playNumber = 2;
      if (wrapped) render();
      else {
        audio.currentTime = 0;
        play();
      }
    } else advance(false);
  }
  audio.addEventListener("ended", function () {
    if (active && index >= 0 && audio.ended) finishTrack(false);
  });
  function watchLoopBoundary() {
    var previous = lastTime;
    lastTime = audio.currentTime;
    var duration = audio.duration;
    if (!audio.loop || !active || phase !== "playing" || audio.paused ||
        audio.currentSrc !== tracks[index].audio_url ||
        !isFinite(duration) || duration <= 0) return;
    // A native loop seeks to the beginning, not to an arbitrary point near it.
    if (audio.seeking && lastTime > 0.05) return;
    var startWindow = Math.min(duration / 4, 1);
    if (previous >= Math.max(duration / 2, duration - 3) && lastTime < startWindow) finishTrack(true);
  }
  ["seeking", "timeupdate"].forEach(function (name) {
    audio.addEventListener(name, watchLoopBoundary);
  });
  document.addEventListener("visibilitychange", syncBackgroundLoop);
  audio.addEventListener("error", function () { if (active && index >= 0 && audio.error) advance(true); });
  document.addEventListener("heureux:speech-start", function (event) {
    if (active && (!event.detail || event.detail.source !== source)) stop();
  });
  document.addEventListener("play", function (event) {
    if (active && event.target !== audio && event.target instanceof HTMLMediaElement) stop();
  }, true);
  document.addEventListener("heureux:flashcard-change", function () { if (active) stop(); });
  window.addEventListener("pagehide", function () { if (active) stop(); });
  render();
})();
