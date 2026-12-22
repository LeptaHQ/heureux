(function () {
  "use strict";

  var active = null;
  var selector = "audio[data-eo3-audio]";
  var continueKey = "heureux:eo3-continue";

  function announce(player, text, visible) {
    var status = player.querySelector("[data-eo3-audio-status]");
    status.textContent = text;
    if (player.matches("[data-timed-response], [data-co-audio-reader]")) status.classList.toggle("sr-only", !visible);
  }

  var narrator = window.HeureuxNarrator;
  var devicePlayback = null;
  var ExamAudio = window.AudioContext || window.webkitAudioContext;

  function initializeListening(player) {
    if (player.hasAttribute("data-co-played")) return;
    if (player.querySelector(selector)) return;
    var restart = player.querySelector("[data-eo3-restart]");
    if (restart) restart.disabled = true;
    if (!player.dataset.coPrepare && (player.hasAttribute("data-co-recorded") ? !ExamAudio : !narrator || !narrator.supported)) {
      announce(player, "Audio français indisponible dans ce navigateur.", true);
      return;
    }
    player.querySelector("[data-eo3-toggle]").disabled = false;
  }

  async function playOnce(player, button, autoplay) {
    button.disabled = true;
    announce(player, "Chargement…", true);
    var context, source;
    function requireTap() {
      button.disabled = false;
      announce(player, "Touchez lecture pour écouter.", true);
    }
    function ended() {
      player.dispatchEvent(new Event("heureux:co-audio-ended"));
    }
    function finishRecording() {
      document.removeEventListener("heureux:speech-start", finishRecording);
      window.removeEventListener("pagehide", finishRecording);
      if (source) source.onended = null;
      if (context && context.state !== "closed") context.close();
      button.setAttribute("aria-pressed", "false");
      announce(player, "Écoute utilisée", true);
    }
    try {
      if (player.hasAttribute("data-co-recorded")) {
        context = new ExamAudio();
        if (autoplay && context.state === "suspended") {
          // WebKit starts suspended even when autoplay is allowed. A blocked resume may never settle.
          await Promise.race([
            context.resume().catch(function () {}),
            new Promise(function (resolve) { window.setTimeout(resolve, 1000); })
          ]);
          if (context.state !== "running") {
            context.close();
            requireTap();
            return;
          }
        } else await context.resume();
      }
      var body = new FormData();
      body.set("action", "play");
      body.set("csrfmiddlewaretoken", document.querySelector(".co-exam [name=csrfmiddlewaretoken]").value);
      var response = await fetch(location.href, {method: "POST", body: body, redirect: "error", cache: "no-store"});
      if (response.status === 409) {
        finishRecording();
        announce(player, "Écoute déjà utilisée.", true);
        return;
      }
      if (!response.ok) throw new Error();
      if (response.headers.get("Content-Type") === "audio/mpeg") {
        if (!context) context = new ExamAudio();
        source = context.createBufferSource();
        source.buffer = await context.decodeAudioData(await response.arrayBuffer());
        source.connect(context.destination);
        source.onended = function () { finishRecording(); ended(); };
        document.dispatchEvent(new CustomEvent("heureux:speech-start", {detail: {source: "co-exam"}}));
        document.addEventListener("heureux:speech-start", finishRecording);
        window.addEventListener("pagehide", finishRecording);
        source.start();
        button.setAttribute("aria-pressed", "true");
        announce(player, "Lecture en cours…", true);
        return;
      }
      if (context) context.close();
      var data = await response.json();
      var speech = narrator.start({
        source: "comprehension-audio", inline: true, nodes: [player], text: data.parts, rate: 1,
        onstate: function (state) {
          var playing = state === "playing";
          button.setAttribute("aria-pressed", String(playing));
          announce(player, playing ? "Lecture en cours…" : "Écoute utilisée", true);
        },
        onend: ended,
        onerror: function (reason) {
          if (autoplay && (reason === "not-allowed" || reason === "NotAllowedError")) {
            // Retry the blocked utterance on a tap without claiming the question again.
            requireTap();
            button.addEventListener("click", function (event) {
              event.stopPropagation();
              button.disabled = true;
              autoplay = false;
              speech.restart();
            }, { once: true });
          } else {
            announce(player, "Lecture interrompue. Vérifiez la voix de l’appareil.", true);
          }
        },
        onstop: function () { announce(player, "Écoute utilisée", true); }
      });
    } catch {
      finishRecording();
      announce(player, "Écoute indisponible. Actualisez la page pour vérifier son état.", true);
    }
  }

  function syncListening(player, button, playing, paused) {
    var action = playing ? "Mettre en pause" : (paused ? "Reprendre" : "Écouter");
    button.title = action + " " + button.dataset.coAudioLabel;
    button.setAttribute("aria-label", button.title);
    button.setAttribute("aria-pressed", String(playing));
    player.querySelector("[data-co-audio-stop]").disabled = !playing && !paused;
  }

  function selectedRate(player) {
    var option = player.querySelector('[data-eo3-speed][aria-checked="true"]');
    return option ? Number(option.dataset.eo3Speed) : 0.85;
  }

  function toggleDevice(player, button) {
    if (devicePlayback && devicePlayback.button === button) {
      var handle = devicePlayback.handle;
      if (handle.state() === "playing") handle.pause();
      else handle.resume();
      return;
    }
    var nodes = Array.from(player.querySelectorAll("[data-co-audio-text]"));
    var follow;
    var state;
    function sync(value) {
      if (value === "playing" && state !== "paused") {
        var transcript = openListeningTranscript(player);
        if (transcript) follow = deviceReading(transcript);
      }
      if (follow && value !== "playing" && value !== "paused") paint.clear();
      state = value;
      syncListening(player, button, value === "playing", value === "paused");
      player.querySelector("[data-eo3-restart]").disabled = value === "stopped" || value === "error";
    }
    // Browser speech has no duration or seek position. Only the active track owns the transport.
    devicePlayback = {
      button: button,
      handle: narrator.start({
        source: "comprehension-audio", inline: true, text: nodes.map(narrator.nodeText), nodes: nodes,
        rate: selectedRate(player), onstate: sync,
        onboundary: function (parts, index, offset) {
          if (follow) follow(parts, index, offset);
        },
        onstatus: function (text) { announce(player, text, state === "error"); },
        onstop: function () {
          devicePlayback = null;
          sync("stopped");
          announce(player, "Lecture arrêtée.");
        }
      })
    };
  }

  function syncToggles(audio) {
    var player = audio.closest("[data-eo3-player]");
    document.querySelectorAll("[data-eo3-toggle]").forEach(function (button) {
      if (button.closest("[data-eo3-player]") !== player &&
          (!player.id || button.dataset.eo3Toggle !== player.id)) return;
      var playing = !audio.paused && !audio.ended;
      button.disabled = false;
      button.removeAttribute("data-eo3-unavailable");
      button.removeAttribute("aria-busy");
      if (player.id) button.setAttribute("aria-controls", player.id);
      if (button.dataset.coAudioLabel) {
        syncListening(player, button, playing, audio.currentTime > 0 && !audio.ended);
      } else {
        button.setAttribute("aria-label", "Écouter la réponse");
        button.setAttribute("aria-pressed", String(playing));
        button.title = playing ? "Mettre la lecture en pause" : "Écouter la réponse";
      }
    });
  }

  function clock(seconds) {
    if (!isFinite(seconds)) return "–:––";
    seconds = Math.max(0, Math.round(seconds));
    return Math.floor(seconds / 60) + ":" + String(seconds % 60).padStart(2, "0");
  }

  function renderPlayer(audio) {
    var player = audio.closest("[data-eo3-player]");
    if (!player) return;
    var rate = audio.playbackRate || 1;
    var time = player.querySelector("[data-eo3-time]");
    var elapsed = clock(audio.currentTime / rate);
    var total = clock(audio.duration / rate);
    if (time && time.textContent !== elapsed + " / " + total) {
      time.innerHTML = "";
      time.appendChild(document.createTextNode(elapsed));
      var rest = document.createElement("span");
      rest.className = "eo3-audio__total";
      rest.textContent = " / " + total;
      time.appendChild(rest);
    }
    var seek = player.querySelector("[data-eo3-seek]");
    if (seek && isFinite(audio.duration) && audio.duration > 0 && !seek.matches(":active")) {
      seek.value = String(Math.round(audio.currentTime / audio.duration * 1000));
    }
  }

  // Read-along: paint the spoken text without touching the annotated DOM.
  var WORD = /[\p{L}\p{N}]+(?:['’-][\p{L}\p{N}]+)*/gu;
  var supportsHighlight = Boolean(window.CSS && CSS.highlights && window.Highlight);
  var paint = supportsHighlight ? new Highlight() : null;
  if (paint) CSS.highlights.set("eo3-reading", paint);
  var readAlong = new WeakMap();
  var userScrolledAt = 0;
  ["wheel", "touchmove", "heureux:page-turn"].forEach(function (name) {
    window.addEventListener(name, function () { userScrolledAt = Date.now(); }, { passive: true });
  });

  function sentenceMode() {
    var root = document.documentElement;
    return root.dataset.readerAudio === "sentence" && root.matches('[data-co-listening], [data-theme|="reader"]');
  }

  function normalize(word) {
    return word.normalize("NFC").toLowerCase().replace(/’/g, "'");
  }

  function textTokens(element, separateBlocks, bySentence) {
    var nodes = [];
    var text = "";
    var flags = NodeFilter.SHOW_TEXT | (separateBlocks ? NodeFilter.SHOW_ELEMENT : 0);
    var walker = document.createTreeWalker(element, flags, {
      acceptNode: function (node) {
        var host = node.nodeType === 1 ? node : node.parentElement;
        // A spoken title can sit inside a header excluded from saved annotations.
        var excluded = host.closest("[data-annotation-exclude], .sr-only, [aria-hidden='true'], script, style");
        if (excluded && element.contains(excluded))
          return NodeFilter.FILTER_REJECT;
        if (node.nodeType === 1 && !node.matches("br, p, li, th, td, h1, h2, h3, h4, h5, h6, blockquote"))
          return NodeFilter.FILTER_SKIP;
        return NodeFilter.FILTER_ACCEPT;
      }
    });
    while (walker.nextNode()) {
      var node = walker.currentNode;
      if (node.nodeType === 1) text += node.localName === "br" ? " " : "\n";
      else {
        nodes.push({ node: node, start: text.length });
        text += node.data;
      }
    }
    function locate(offset, end) {
      for (var index = nodes.length - 1; index >= 0; index--) {
        if (nodes[index].start < offset || (!end && nodes[index].start === offset)) {
          return { node: nodes[index].node, offset: offset - nodes[index].start };
        }
      }
      return { node: nodes[0].node, offset: 0 };
    }
    function textRange(start, end) {
      var first = locate(start, false);
      var last = locate(end, true);
      var range = document.createRange();
      range.setStart(first.node, first.offset);
      range.setEnd(last.node, last.offset);
      return range;
    }
    var tokens = [];
    var segments = bySentence ? window.HeureuxFrenchSpeech.sentenceSegments(text) : [{ index: 0, segment: text }];
    segments.forEach(function (part) {
      var phrase = part.segment.trim();
      if (!phrase) return;
      var start = part.index + part.segment.indexOf(phrase);
      var sentence = bySentence ? textRange(start, start + phrase.length) : null;
      var match;
      WORD.lastIndex = 0;
      while ((match = WORD.exec(phrase))) {
        var offset = start + match.index;
        tokens.push({
          word: normalize(match[0]), range: textRange(offset, offset + match[0].length), sentence: sentence
        });
      }
    });
    return tokens;
  }

  function align(words, tokens, entries) {
    var cursor = 0;
    words.forEach(function (item, index) {
      var word = normalize(String(item[0]));
      for (var look = cursor; look < Math.min(tokens.length, cursor + 30); look++) {
        if (tokens[look].word !== word) continue;
        var next = words[index + 1];
        if (look !== cursor && next && tokens[look + 1] && tokens[look + 1].word !== normalize(String(next[0]))) {
          continue;
        }
        entries.push({ start: item[1], range: tokens[look].range, sentence: tokens[look].sentence });
        cursor = look + 1;
        return;
      }
    });
  }

  function readingScope(player) {
    var scope = player.parentElement;
    while (scope && !scope.querySelector("[data-response-field]")) scope = scope.parentElement;
    return scope;
  }

  function listeningTranscript(player) {
    if (!paint || !player.hasAttribute("data-co-audio-reader")) return null;
    return player.parentElement.querySelector("[data-co-transcript]");
  }

  function openListeningTranscript(player) {
    var transcript = listeningTranscript(player);
    if (transcript) {
      // Scrolling back to Play shouldn't suppress following the first words.
      userScrolledAt = 0;
      if (transcript.closest(".co-feedback")) transcript.open = true;
    }
    return transcript;
  }

  function listeningWords(transcript, bySentence) {
    return Array.from(transcript.querySelectorAll("[data-co-spoken]")).flatMap(function (field) {
      return textTokens(field, true, bySentence);
    });
  }

  function deviceReading(transcript) {
    var words = listeningWords(transcript, true);
    var chunks;
    return function (parts, index, offset) {
      // Speech offsets restart at zero for every utterance, including after a pause.
      if (!chunks) {
        var cursor = 0;
        chunks = parts.map(function (part) {
          return Array.from(part.matchAll(WORD), function (match) {
            return { start: match.index, entry: words[cursor++] };
          });
        });
      }
      var chunk = chunks[index];
      var word = offset === null ? chunk[0] : chunk.findLast(function (item) { return item.start <= offset; });
      if (!word || !word.entry) return;
      // Voices without word boundaries can still follow the current sentence.
      showReading(word.entry, transcript.open, offset === null || sentenceMode());
    };
  }

  function buildReadAlong(audio) {
    var state = readAlong.get(audio);
    var bySentence = sentenceMode();
    // Answering replaces the transcript but keeps the same audio player.
    if (state && !state.dirty && state.bySentence === bySentence &&
        (!state.transcript || state.transcript.isConnected)) return state;
    var player = audio.closest("[data-eo3-player]");
    var transcript = listeningTranscript(player);
    if (!transcript && !audio.dataset.eo3Timing) return null;
    var timing;
    try { timing = JSON.parse(audio.dataset.coStarts || audio.dataset.eo3Timing || "[]"); } catch (error) { timing = []; }
    var writing = player.hasAttribute("data-timed-response");
    var scope = transcript || (writing ? document.getElementById(player.id + "-text") : readingScope(player));
    var subject = writing ? player.closest("[data-ee2-audio-scope]") : scope;
    var prompt = subject && subject.querySelector("[data-eo3-read-prompt]");
    var fields = !scope ? [] : (writing || transcript) ? [scope] : Array.from(scope.querySelectorAll("[data-response-field]"));
    if (writing && scope && scope.hasAttribute("data-timed-response-parts")) {
      fields = Array.from(scope.querySelectorAll(".spine-text"));
    }
    var entries = [];
    var estimated = false;
    if (transcript) {
      entries = listeningWords(transcript, bySentence);
      estimated = timing.length !== entries.length;
      // Older MP3s have no alignment. Weight their progress by word length without re-synthesizing.
      var weight = 0;
      entries.forEach(function (entry, index) {
        entry.start = estimated ? weight : timing[index];
        weight += entry.word.length + 2;
      });
      if (estimated) entries.forEach(function (entry) { entry.start /= weight; });
    } else if (scope && Array.isArray(timing) && timing.length > 1) {
      if (prompt) align(timing[0], textTokens(prompt, writing, bySentence), entries);
      var tokens = [];
      fields.forEach(function (field) {
        tokens = tokens.concat(textTokens(field, writing, bySentence));
      });
      align([].concat.apply([], timing.slice(1)), tokens, entries);
    }
    entries.sort(function (a, b) { return a.start - b.start; });
    state = state || { frame: 0 };
    state.entries = entries;
    state.estimated = estimated;
    state.transcript = transcript;
    state.current = -1;
    state.bySentence = bySentence;
    state.dirty = false;
    // The player clock changes continually. Only changes to the text invalidate ranges.
    if (state.observer) state.observer.disconnect();
    if (scope) {
      state.observer = new MutationObserver(function () { state.dirty = true; });
      if (prompt) fields.push(prompt);
      fields.forEach(function (field) {
        state.observer.observe(field, { childList: true, subtree: true, characterData: true });
      });
    }
    readAlong.set(audio, state);
    return state;
  }

  function clearReading(audio) {
    var state = readAlong.get(audio);
    if (state) state.current = -1;
    if (paint && (!active || active === audio)) paint.clear();
  }

  var readAlongKey = "heureux:eo3-read-along";
  function readAlongOn() {
    try { return localStorage.getItem(readAlongKey) !== "off"; } catch (error) { return true; }
  }
  function syncReadAlongToggles() {
    var on = readAlongOn();
    var label = sentenceMode() ? "Surligner la phrase lue" : "Surligner le mot lu";
    document.querySelectorAll("[data-eo3-read-along-toggle]").forEach(function (button) {
      button.setAttribute("aria-pressed", String(on));
      button.setAttribute("aria-label", label);
      button.title = label;
    });
  }

  function updateReading(audio) {
    if (!paint || active !== audio || audio.ended) return;
    var state = buildReadAlong(audio);
    if (!state) return;
    if (!state.transcript && !readAlongOn()) { clearReading(audio); return; }
    var entries = state.entries;
    if (!entries.length) { paint.clear(); return; }
    var now = audio.currentTime * 1000;
    if (state.estimated) {
      // Spread untimed CO words over the speech, not the silent second at the end.
      var duration = audio.duration;
      now = audio.currentTime / (duration > 1 ? duration - 1 : duration);
    }
    var low = 0;
    var high = entries.length - 1;
    var found = -1;
    while (low <= high) {
      var middle = (low + high) >> 1;
      if (entries[middle].start <= now) { found = middle; low = middle + 1; } else { high = middle - 1; }
    }
    if (found === state.current) return;
    state.current = found;
    if (found < 0) { paint.clear(); return; }
    var follow = !audio.paused && (!state.transcript || state.transcript.open);
    showReading(entries[found], follow, state.bySentence);
  }

  function showReading(entry, follow, bySentence) {
    var range = bySentence && entry.sentence ? entry.sentence : entry.range;
    if (!paint.has(range)) {
      paint.clear();
      paint.add(range);
    }
    if (!follow || Date.now() - userScrolledAt < 4000) return;
    var rect = range.getBoundingClientRect();
    var page = getComputedStyle(document.documentElement);
    var top = parseFloat(page.scrollPaddingTop) || 80;
    var bottom = window.innerHeight - (parseFloat(page.scrollPaddingBottom) || 80);
    if (entry.sentence && rect.height > bottom - top) {
      rect = entry.range.getBoundingClientRect();
    }
    if (!rect.height) return;
    if (rect.top < top || rect.bottom > bottom) {
      var target = Math.max(top, Math.min(window.innerHeight * 0.35, bottom - rect.height));
      window.scrollBy({
        top: rect.top - target,
        behavior: document.documentElement.matches('[data-theme|="reader"]') ? "auto" : "smooth"
      });
    }
  }

  function trackReading(audio) {
    var state = readAlong.get(audio) || buildReadAlong(audio);
    if (!state) return;
    cancelAnimationFrame(state.frame);
    (function tick() {
      updateReading(audio);
      if (!audio.paused && !audio.ended && !sentenceMode()) state.frame = requestAnimationFrame(tick);
    })();
  }

  new MutationObserver(function () {
    syncReadAlongToggles();
    if (active) trackReading(active);
  }).observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme", "data-reader-audio"] });

  function initialize(root) {
    var players = [];
    if (root.matches && root.matches(selector)) players.push(root);
    if (root.querySelectorAll) {
      root.querySelectorAll("[data-co-audio-reader]").forEach(initializeListening);
      players = players.concat(Array.from(root.querySelectorAll(selector)));
    }
    players.forEach(function (audio) {
      if (audio.dataset.eo3Initialized) {
        syncToggles(audio);
        return;
      }
      audio.dataset.eo3Initialized = "true";
      syncReadAlongToggles();
      audio.defaultPlaybackRate = selectedRate(audio.closest("[data-eo3-player]"));
      audio.playbackRate = audio.defaultPlaybackRate;
      audio.preservesPitch = true;
      if ("webkitPreservesPitch" in audio) audio.webkitPreservesPitch = true;
      ["loadedmetadata", "durationchange", "timeupdate", "ratechange", "play", "pause", "ended", "seeked"]
        .forEach(function (name) {
          audio.addEventListener(name, function () { renderPlayer(audio); });
        });
      renderPlayer(audio);
      audio.addEventListener("play", function () { trackReading(audio); });
      audio.addEventListener("timeupdate", function () {
        if (sentenceMode()) updateReading(audio);
      });
      audio.addEventListener("seeked", function () { updateReading(audio); });
      audio.addEventListener("ended", function () { finishReading(audio); });
      audio.addEventListener("error", function () {
        finishReading(audio);
        syncToggles(audio);
        announce(audio.closest("[data-eo3-player]"),
          "Lecture indisponible. Rechargez la page pour vérifier la version de la réponse, puis réessayez.", true);
      });
      audio.addEventListener("pause", function () {
        syncToggles(audio);
        if (audio.error || audio.ended) return;
        announce(audio.closest("[data-eo3-player]"), "Lecture en pause.");
      });
      audio.addEventListener("ended", function () {
        syncToggles(audio);
        announce(audio.closest("[data-eo3-player]"), "Lecture terminée.");
      });
      syncToggles(audio);
    });
  }

  function playNarration(audio) {
    var player = audio.closest("[data-eo3-player]");
    audio.play().catch(function (error) {
      if (error.name === "AbortError" && audio.paused) return;
      announce(player, error.name === "NotAllowedError"
        ? "Touchez lecture pour écouter." : "Lecture impossible. Réessayez.", true);
      syncToggles(audio);
    });
  }

  function finishReading(audio) {
    if (active !== audio) return;
    clearReading(audio);
    active = null;
  }

  function stop() {
    if (active) {
      active.pause();
      clearReading(active);
    }
    document.querySelectorAll(selector).forEach(function (audio) {
      if (audio !== active) audio.pause();
      audio.removeEventListener("seeked", rewindAfterSeek);
    });
    active = null;
  }

  document.addEventListener("play", function (event) {
    var audio = event.target;
    if (!audio.matches || !audio.matches(selector)) return;
    if (audio.paused || audio.ended) return;
    if (audio.closest(".hidden, [hidden], [aria-hidden='true'], [inert], details:not([open])")) {
      audio.pause();
      return;
    }
    if (active && active !== audio) {
      active.pause();
      clearReading(active);
    }
    var player = audio.closest("[data-eo3-player]");
    if (active !== audio) openListeningTranscript(player);
    active = audio;
    syncToggles(audio);
    document.dispatchEvent(new CustomEvent("heureux:speech-start", {
      detail: { source: "eo3-narration" }
    }));
    announce(player, player.hasAttribute("data-co-recorded") ? "Lecture en français · ElevenLabs." : "Lecture de la réponse française.");
  }, true);

  document.addEventListener("toggle", function (event) {
    if (active && event.target.matches("details:not([open])") && event.target.contains(active)) stop();
  }, true);

  function rewindAfterSeek(event) {
    var audio = event.currentTarget;
    if (audio.seeking) return;
    audio.removeEventListener("seeked", rewindAfterSeek);
    audio.currentTime = 0;
  }

  document.addEventListener("input", function (event) {
    if (!event.target.matches("[data-eo3-seek]")) return;
    var audio = event.target.closest("[data-eo3-player]").querySelector(selector);
    if (!isFinite(audio.duration) || audio.duration <= 0) return;
    audio.removeEventListener("seeked", rewindAfterSeek);
    audio.currentTime = Number(event.target.value) / 1000 * audio.duration;
  });

  function closeSpeedMenus(except) {
    document.querySelectorAll("[data-eo3-speed-menu]").forEach(function (menu) {
      if (menu === except) return;
      menu.querySelector("[role=menu]").hidden = true;
      menu.querySelector("[data-eo3-speed-toggle]").setAttribute("aria-expanded", "false");
    });
  }

  document.addEventListener("keydown", function (event) {
    if (event.key !== "Escape") return;
    var open = document.querySelector("[data-eo3-speed-toggle][aria-expanded='true']");
    if (!open) return;
    closeSpeedMenus();
    open.focus();
  });

  document.addEventListener("click", function (event) {
    var speedToggle = event.target.closest("[data-eo3-speed-toggle]");
    var option = event.target.closest("[data-eo3-speed]");
    if (!speedToggle && !option) {
      if (!event.target.closest("[data-eo3-speed-menu]")) closeSpeedMenus();
      return;
    }
    var wrapper = (speedToggle || option).closest("[data-eo3-speed-menu]");
    var list = wrapper.querySelector("[role=menu]");
    var trigger = wrapper.querySelector("[data-eo3-speed-toggle]");
    if (speedToggle) {
      var opening = list.hidden;
      closeSpeedMenus(wrapper);
      list.hidden = !opening;
      trigger.setAttribute("aria-expanded", String(opening));
      if (opening) (list.querySelector("[aria-checked=true]") || list.firstElementChild).focus();
      return;
    }
    var rate = Number(option.dataset.eo3Speed);
    if ([0.5, 0.6, 0.75, 0.85, 1, 1.25, 1.5, 1.75, 2].indexOf(rate) === -1) return;
    var player = option.closest("[data-eo3-player]");
    var series = option.closest("[data-eo3-series-panel]");
    if (series) {
      var speed = series.querySelector("[data-eo3-series-speed]");
      speed.value = String(rate);
      speed.dispatchEvent(new Event("change", { bubbles: true }));
    } else if (option.closest("[data-narrator], [data-co-audio-reader]:not([data-co-recorded])")) {
      if (!player || !player.dataset.coPrepare || (devicePlayback && player.contains(devicePlayback.button))) {
        if (!narrator || !narrator.supported) return;
        narrator.setRate(rate);
      }
    } else if (player) {
      var audio = player.querySelector(selector);
      audio.defaultPlaybackRate = rate;
      audio.playbackRate = rate;
    } else return;
    list.querySelectorAll("[data-eo3-speed]").forEach(function (item) {
      item.setAttribute("aria-checked", String(item === option));
    });
    trigger.textContent = option.textContent;
    trigger.setAttribute("aria-label", "Vitesse de lecture : " + option.textContent);
    list.hidden = true;
    trigger.setAttribute("aria-expanded", "false");
    trigger.focus();
    if (player && !player.hasAttribute("data-co-audio-reader")) {
      announce(player, "Vitesse de lecture : " + option.textContent + ".");
    }
  });

  document.addEventListener("click", function (event) {
    var toggle = event.target.closest("[data-eo3-toggle]");
    if (toggle && !toggle.disabled) {
      var player = toggle.closest("[data-eo3-player]") ||
        (toggle.dataset.eo3Toggle && document.getElementById(toggle.dataset.eo3Toggle));
      var narration = player && player.querySelector(selector);
      if (toggle.hasAttribute("data-co-audio-target") && !narration) {
        if (player.hasAttribute("data-co-single")) playOnce(player, toggle, !event.isTrusted);
        else if (player.dataset.coPrepare && window.HeureuxConnection.online &&
                 (!devicePlayback || devicePlayback.button !== toggle || devicePlayback.handle.state() === "ended")) {
          if (devicePlayback) devicePlayback.handle.stop();
          window.HeureuxPrepareAudio(toggle, narrator && narrator.supported ? function () {
            toggleDevice(player, toggle);
          } : null);
        } else if (narrator && narrator.supported) toggleDevice(player, toggle);
        else announce(player, "Une connexion Internet est nécessaire pour obtenir un nouvel audio.", true);
        return;
      }
      if (!narration) {
        var preparation = player && player.querySelector("[data-eo3-prepare]");
        if (preparation && !preparation.disabled) {
          preparation.click();
          return;
        }
        console.error("Le lecteur de narration est introuvable.");
        toggle.disabled = true;
        toggle.title = "Lecture indisponible. Rechargez la page.";
        return;
      }
      if (!narration.paused) {
        narration.pause();
      } else {
        playNarration(narration);
      }
      return;
    }
    var readToggle = event.target.closest("[data-eo3-read-along-toggle]");
    if (readToggle) {
      var turnOn = !readAlongOn();
      try { localStorage.setItem(readAlongKey, turnOn ? "on" : "off"); } catch (error) {}
      syncReadAlongToggles();
      var readPlayer = readToggle.closest("[data-eo3-player]");
      var reading = active || readPlayer.querySelector(selector);
      if (reading) {
        var readState = readAlong.get(reading);
        if (readState) readState.current = -1;
        updateReading(reading);
      }
      var unit = sentenceMode() ? "de la phrase lue" : "du mot lu";
      announce(readPlayer, "Surlignage " + unit + (turnOn ? " activé." : " désactivé."));
      return;
    }
    var loop = event.target.closest("[data-eo3-loop]");
    if (loop) {
      var loopPlayer = loop.closest("[data-eo3-player]");
      var looped = loopPlayer.querySelector(selector);
      looped.loop = !looped.loop;
      loop.setAttribute("aria-pressed", String(looped.loop));
      announce(loopPlayer, looped.loop ? "Lecture en boucle activée." : "Lecture en boucle désactivée.");
      return;
    }
    var nav = event.target.closest("[data-eo3-nav]");
    if (nav) {
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      var navPlayer = nav.closest("[data-eo3-player]");
      var current = navPlayer.querySelector(selector);
      try {
        sessionStorage.setItem(continueKey, JSON.stringify({
          playerId: navPlayer.id,
          destination: navPlayer.matches("[data-timed-response], [data-co-audio-reader]") ? nav.href : "",
          rate: current ? current.playbackRate : selectedRate(navPlayer),
          loop: Boolean(current && current.loop)
        }));
      } catch (error) { /* Navigation still works without autoplay. */ }
      return;
    }
    var button = event.target.closest("[data-eo3-restart], [data-co-audio-stop]");
    if (!button) return;
    var owner = button.closest("[data-eo3-player]");
    var audio = owner.querySelector(selector);
    if (owner.hasAttribute("data-co-audio-reader") && !audio) {
      if (!devicePlayback || !owner.contains(devicePlayback.button)) return;
      if (button.hasAttribute("data-co-audio-stop")) devicePlayback.handle.stop();
      else devicePlayback.handle.restart();
      return;
    }
    if (button.hasAttribute("data-co-audio-stop")) {
      audio.pause();
      finishReading(audio);
      audio.currentTime = 0;
      syncToggles(audio);
      announce(owner, "Lecture arrêtée.");
      return;
    }
    if (audio.seeking) {
      // Interrupting an in-flight seek can stall Chromium.
      audio.addEventListener("seeked", rewindAfterSeek);
    } else {
      audio.removeEventListener("seeked", rewindAfterSeek);
      audio.currentTime = 0;
    }
    playNarration(audio);
  });

  document.addEventListener("heureux:speech-start", function (event) {
    if (!event.detail || event.detail.source !== "eo3-narration") stop();
  });
  function stopForNavigation() {
    document.dispatchEvent(new CustomEvent("heureux:speech-start", {
      detail: { source: "page-navigation" }
    }));
  }
  document.addEventListener("click", function (event) {
    var link = event.target.closest("a[href]");
    if (!link || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey ||
        event.shiftKey || event.altKey || link.hasAttribute("download") ||
        (link.target && link.target !== "_self")) return;
    var destination = new URL(link.href, location.href);
    if (!/^https?:$/.test(destination.protocol) ||
        (destination.origin === location.origin && destination.pathname === location.pathname &&
         destination.search === location.search)) return;
    stopForNavigation();
  });
  document.addEventListener("change", function (event) {
    if (event.target.matches("[data-subject-select]")) stopForNavigation();
  });
  document.addEventListener("heureux:audio-prepared", function () {
    initialize(document);
  });
  document.addEventListener("heureux:flashcard-change", function (event) {
    stop();
    initialize(event.target);
  });
  window.addEventListener("pagehide", stop);
  window.addEventListener("beforeunload", stopForNavigation);
  new MutationObserver(function (mutations) {
    if (active && !active.isConnected) stop();
    mutations.forEach(function (mutation) {
      mutation.addedNodes.forEach(function (node) {
        if (node.nodeType === 1) initialize(node);
      });
    });
  }).observe(document.body, { childList: true, subtree: true });
  initialize(document);

  var pendingSettings = null;

  function applySettings(player, saved) {
    var option = player.querySelector('[data-eo3-speed="' + Number(saved.rate) + '"]');
    if (!option) return false;
    option.click();
    if (document.activeElement) document.activeElement.blur();
    var loop = player.querySelector("[data-eo3-loop]");
    if (loop && saved.loop && loop.getAttribute("aria-pressed") !== "true") loop.click();
    return true;
  }

  function resume() {
    var saved;
    try {
      saved = JSON.parse(sessionStorage.getItem(continueKey) || "null");
      sessionStorage.removeItem(continueKey);
    } catch (error) { return; }
    if (!saved || (saved.destination && saved.destination !== location.href)) return;
    var player = document.getElementById(saved.playerId || "eo3-response-player");
    var toggle = player && player.querySelector("[data-eo3-toggle]");
    if (!toggle || toggle.disabled || player.hasAttribute("data-co-single")) return;
    if (!applySettings(player, saved)) pendingSettings = saved;
    if (player.dataset.coPrepare) return;
    if (!player.querySelector("[data-eo3-on-demand]")) {
      toggle.click();
      return;
    }
    if (!window.HeureuxConfirm) return;
    window.HeureuxConfirm({
      message: "L’audio de ce sujet n’est pas encore prêt. Le générer maintenant avec ElevenLabs ? " +
        "Cette action consomme des crédits ; les écoutes suivantes réutilisent le même enregistrement.",
      label: "Générer et écouter", tone: "safe", icon: "download", title: "Préparer l’audio"
    }).then(function (confirmed) {
      if (confirmed) toggle.click();
      else pendingSettings = null;
    });
  }
  document.addEventListener("heureux:audio-prepared", function (event) {
    var player = event.detail && event.detail.player;
    if (!player) return;
    if (event.detail.playback) applySettings(player, event.detail.playback);
    if (pendingSettings && player.id === (pendingSettings.playerId || "eo3-response-player") &&
        applySettings(player, pendingSettings)) pendingSettings = null;
  });
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", resume);
  else resume();
})();
