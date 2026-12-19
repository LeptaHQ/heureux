/* Use the shared audio PIN dialog for actions that require authorization. */
(function () {
  "use strict";
  var dialog = document.querySelector("[data-audio-pin-dialog]");
  var pending = false;

  function cancelled() {
    var error = new Error("Préparation annulée.");
    error.name = "AbortError";
    return error;
  }

  function fetchVoices(url, signal) {
    return fetch(url, {credentials: "same-origin", redirect: "error", signal: signal}).then(function (response) {
      if (!response.ok) throw new Error();
      return response.json();
    });
  }

  function voicePicker(field, previousVoiceId) {
    var choice = field.querySelector("[data-audio-voice-choice]");
    var label = field.querySelector("[data-audio-voice-label]");
    var options = field.querySelector("[data-audio-voice-options]");
    var shuffle = field.querySelector("[data-audio-voice-shuffle]");
    var custom = field.querySelector("[data-audio-voice-custom]");
    var input = field.querySelector("[data-audio-voice-input]");
    var lookupButton = field.querySelector("[data-audio-voice-lookup]");
    var status = field.querySelector("[data-audio-voice-status]");
    var audio = field.querySelector("[data-audio-voice-preview]");
    var playTemplate = field.querySelector("[data-audio-voice-play-template]");
    var defaultText = label.textContent, manualText = "Autre voix (saisir un ID)";
    var manual = "manual:", catalogue = {voices: []}, pristine = true;
    var selected = previousVoiceId ? manual : "";
    var currentVoice = null, playing = null, playToken = 0;
    var missing = "Aucun extrait public n’est disponible pour cette voix.";
    var availability = "Chargement des voix…";
    var unavailable = "Impossible de charger les extraits. Vous pouvez toujours choisir la voix par défaut ou saisir un ID.";
    var url = new URL(field.dataset.audioVoiceUrl, location.href);
    var loading = new AbortController(), lookup = null;

    function syncPlayButtons() {
      field.querySelectorAll("[data-audio-voice-play]").forEach(function (button) {
        button.setAttribute("aria-pressed", String(Boolean(playing && button.dataset.voiceId === playing.id)));
      });
    }

    function stopPreview() {
      playToken += 1;
      playing = null;
      if (audio.hasAttribute("src")) {
        audio.muted = true;
        audio.pause();
        audio.removeAttribute("src");
        audio.load();
      }
      syncPlayButtons();
    }

    function playbackFailed(event) {
      if (!playing || (event && !audio.error)) return;
      stopPreview();
      status.textContent = "Impossible de lire cet extrait.";
    }

    function playbackEnded() {
      if (audio.ended) stopPreview();
    }

    function replacePreview(event) {
      if (!event.detail || event.detail.source !== "voice-preview") stopPreview();
    }

    function stopForDismissal(event) {
      if ((event.type === "click" && event.target === dialog) ||
          (event.type === "beforetoggle" && event.newState === "closed")) stopPreview();
    }

    function togglePreview(voice) {
      var alreadyPlaying = playing && playing.id === voice.id;
      stopPreview();
      if (alreadyPlaying) return;
      document.dispatchEvent(new CustomEvent("heureux:speech-start", {
        detail: { source: "voice-preview" }
      }));
      playing = voice;
      status.textContent = "";
      syncPlayButtons();
      audio.src = voice.preview_url;
      audio.muted = false;
      var token = playToken;
      audio.play().catch(function () {
        if (token === playToken) playbackFailed();
      });
    }

    function setPlayButton(button, voice) {
      var hasPreview = voice && voice.preview_url;
      button.hidden = !hasPreview;
      button.dataset.voiceId = hasPreview ? voice.id : "";
      button.onclick = hasPreview ? function () { togglePreview(voice); } : null;
      if (hasPreview) {
        var title = (voice.preview_in_french ? "Extrait en français : " : "Extrait : ") + voice.name;
        button.title = title;
        button.setAttribute("aria-label", title);
      }
    }

    function showPreview(voice, fallback) {
      currentVoice = voice || null;
      setPlayButton(currentPlay, currentVoice);
      status.textContent = voice ? "" : fallback;
    }

    function makeOption(id, name, voice) {
      var row = document.createElement("div");
      row.className = "audio-pin-dialog__voice-row";
      var option = document.createElement("button");
      option.type = "button";
      option.className = "audio-pin-dialog__voice-option";
      option.dataset.audioVoiceOption = id;
      option.textContent = name;
      var play = playTemplate.content.firstElementChild.cloneNode(true);
      setPlayButton(play, voice);
      row.append(option, play);
      return row;
    }

    function cancelLookup() {
      if (lookup) lookup.abort();
      lookup = null;
    }

    function setExpanded(expanded) {
      if (!expanded && playing) stopPreview();
      choice.setAttribute("aria-expanded", String(expanded));
      options.hidden = !expanded;
    }

    function toggleOptions() { setExpanded(options.hidden); }

    function escapeOptions(event) {
      if (event.key !== "Escape" || options.hidden) return;
      event.preventDefault();
      setExpanded(false);
      choice.focus();
    }

    function renderChoice() {
      cancelLookup();
      stopPreview();
      var isManual = selected === manual;
      custom.hidden = input.disabled = !isManual;
      lookupButton.disabled = !isManual || !/^[A-Za-z0-9_-]{1,128}$/.test(input.value.trim());
      var voice = selected ? catalogue.voices.find(function (item) {
        return item.id === selected;
      }) : catalogue.default;
      label.textContent = isManual ? manualText : selected ? voice.name : defaultRow.firstElementChild.textContent;
      options.querySelectorAll("[data-audio-voice-option]").forEach(function (option) {
        option.setAttribute("aria-pressed", String(option.dataset.audioVoiceOption === selected));
      });
      showPreview(voice, isManual ? "" : availability);
    }

    function selectVoice(id) {
      selected = id;
      pristine = false;
      renderChoice();
      setExpanded(false);
    }

    function chooseOption(event) {
      var option = event.target.closest("[data-audio-voice-option]");
      if (!option) return;
      selectVoice(option.dataset.audioVoiceOption);
      (selected === manual ? input : choice).focus();
    }

    function selectedVoiceId() { return selected === manual ? input.value.trim() : selected; }

    function shuffleVoice() {
      var id = selected === "" && catalogue.default ? catalogue.default.id : selectedVoiceId();
      var candidates = catalogue.voices.filter(function (voice) { return voice.id !== id; });
      if (!candidates.length) return;
      var voice = candidates[Math.floor(Math.random() * candidates.length)];
      selectVoice(voice.id);
      status.textContent = "Voix choisie : " + voice.name;
    }

    function changeInput() {
      pristine = false;
      renderChoice();
    }

    function findPreview() {
      pristine = false;
      cancelLookup();
      lookup = new AbortController();
      var signal = lookup.signal;
      var requestUrl = new URL(url);
      requestUrl.searchParams.set("voice_id", input.value.trim());
      lookupButton.disabled = true;
      stopPreview();
      showPreview(null, "Recherche de l’extrait…");
      fetchVoices(requestUrl, signal).then(function (data) {
        if (!signal.aborted) showPreview(data.voice, missing);
      }).catch(function () {
        if (!signal.aborted) showPreview(null, "Extrait indisponible. Vous pouvez quand même saisir cet ID.");
      }).finally(function () {
        if (!signal.aborted) {
          lookup = null;
          lookupButton.disabled = false;
        }
      });
    }

    function lookupOnEnter(event) {
      if (event.key !== "Enter" || event.isComposing) return;
      event.preventDefault();
      if (!lookupButton.disabled) findPreview();
    }

    field.hidden = false;
    input.value = previousVoiceId || "";
    var currentPlay = playTemplate.content.firstElementChild.cloneNode(true);
    choice.after(currentPlay);
    var defaultRow = makeOption("", defaultText);
    var manualRow = makeOption(manual, manualText);
    options.replaceChildren(defaultRow, manualRow);
    choice.addEventListener("click", toggleOptions);
    field.addEventListener("keydown", escapeOptions);
    options.addEventListener("click", chooseOption);
    shuffle.addEventListener("click", shuffleVoice);
    input.addEventListener("input", changeInput);
    input.addEventListener("keydown", lookupOnEnter);
    lookupButton.addEventListener("click", findPreview);
    audio.addEventListener("error", playbackFailed);
    audio.addEventListener("ended", playbackEnded);
    document.addEventListener("heureux:speech-start", replacePreview);
    dialog.addEventListener("click", stopForDismissal, true);
    dialog.addEventListener("beforetoggle", stopForDismissal);
    renderChoice();
    fetchVoices(url, loading.signal).then(function (data) {
      if (loading.signal.aborted) return;
      catalogue = data;
      availability = "";
      if (data.default) {
        defaultRow.firstElementChild.textContent = defaultText + " — " + data.default.name;
        setPlayButton(defaultRow.lastElementChild, data.default);
      }
      data.voices.forEach(function (voice) {
        var row = makeOption(voice.id, voice.name, voice);
        row.firstElementChild.setAttribute("aria-pressed", "false");
        options.insertBefore(row, manualRow);
      });
      shuffle.disabled = !data.voices.length;
      if (pristine && previousVoiceId && data.voices.some(function (voice) {
        return voice.id === previousVoiceId;
      })) selected = previousVoiceId;
      if (selected !== manual) renderChoice();
    }).catch(function () {
      if (loading.signal.aborted) return;
      availability = unavailable;
      if (selected !== manual) renderChoice();
    });

    return {
      choice: choice,
      value: selectedVoiceId,
      close: function () {
        loading.abort();
        cancelLookup();
        choice.removeEventListener("click", toggleOptions);
        field.removeEventListener("keydown", escapeOptions);
        options.removeEventListener("click", chooseOption);
        shuffle.removeEventListener("click", shuffleVoice);
        input.removeEventListener("input", changeInput);
        input.removeEventListener("keydown", lookupOnEnter);
        lookupButton.removeEventListener("click", findPreview);
        audio.removeEventListener("error", playbackFailed);
        audio.removeEventListener("ended", playbackEnded);
        document.removeEventListener("heureux:speech-start", replacePreview);
        dialog.removeEventListener("click", stopForDismissal, true);
        dialog.removeEventListener("beforetoggle", stopForDismissal);
        stopPreview();
        setExpanded(false);
        currentPlay.remove();
        options.replaceChildren();
        label.textContent = defaultText;
        status.textContent = input.value = "";
        custom.hidden = input.disabled = lookupButton.disabled = shuffle.disabled = field.hidden = true;
      }
    };
  }

  function requestAuthorization(message, signal, prompt, voiceId, withoutPin) {
    if (signal && signal.aborted) return Promise.reject(cancelled());
    if (!dialog || typeof dialog.showModal !== "function") {
      return Promise.reject(new Error("Le formulaire PIN est indisponible. Rechargez la page."));
    }
    if (pending) return Promise.reject(new Error("Une confirmation est déjà en cours."));
    pending = true;
    return new Promise(function (resolve, reject) {
      var form = dialog.querySelector("[data-audio-pin-form]");
      var input = dialog.querySelector("[data-audio-pin-input]");
      var pinLabel = input.closest("label");
      var pinHelp = dialog.querySelector("#audio-pin-help");
      var voiceField = dialog.querySelector("[data-audio-voice-field]");
      var picker = prompt && prompt.chooseVoice && voiceField && voiceField.dataset.audioVoiceUrl
        ? voicePicker(voiceField, voiceId) : null;
      var customPrompt = prompt && prompt.title;
      var status = dialog.querySelector("[data-audio-pin-error]");
      var cancelButtons = dialog.querySelectorAll("[data-audio-pin-cancel]");
      var device = dialog.querySelector("[data-audio-pin-device]");
      var previousFocus = document.activeElement;
      var title = dialog.querySelector("h2");
      var description = dialog.querySelector("[data-audio-pin-description]");
      var submitButton = form.querySelector("[type=submit]");
      var checkIcon = submitButton.querySelector('[data-icon="check"]');
      var downloadIcon = submitButton.querySelector('[data-icon="download"]');
      var download = Boolean(withoutPin && prompt && prompt.download);
      var originalTitle = title.textContent, originalDescription = description.textContent;
      var originalAction = submitButton.getAttribute("aria-label");
      function setAction(label) {
        submitButton.title = label;
        submitButton.setAttribute("aria-label", label);
      }
      function setPinless(pinless) {
        input.disabled = pinLabel.hidden = pinHelp.hidden = pinless;
        checkIcon.toggleAttribute("hidden", pinless && download);
        downloadIcon.toggleAttribute("hidden", !(pinless && download));
      }
      if (customPrompt) {
        title.textContent = prompt.title;
        description.textContent = prompt.description;
      }
      if (download || customPrompt) setAction(download ? "Télécharger l’audio" : prompt.action || originalAction);
      setPinless(Boolean(withoutPin));
      var settled = false;
      input.value = "";
      input.setAttribute("aria-invalid", message ? "true" : "false");
      status.textContent = message || "";

      function finish(value) {
        if (settled) return;
        settled = true;
        input.value = "";
        if (picker) picker.close();
        form.removeEventListener("submit", submit);
        dialog.removeEventListener("cancel", close);
        dialog.removeEventListener("close", close);
        cancelButtons.forEach(function (button) { button.removeEventListener("click", close); });
        if (device) {
          device.hidden = true;
          device.removeEventListener("click", useDevice);
        }
        if (signal) signal.removeEventListener("abort", close);
        pending = false;
        if (dialog.open) dialog.close();
        setPinless(false);
        if (customPrompt) {
          title.textContent = originalTitle;
          description.textContent = originalDescription;
        }
        if (download || customPrompt) setAction(originalAction);
        if (previousFocus && previousFocus.isConnected) previousFocus.focus({preventScroll: true});
        // AudioContext.resume must run in the submit gesture, before any fetch.
        if (value !== null && prompt && prompt.onConfirm) {
          try { resolve(Promise.resolve(prompt.onConfirm()).then(function () { return value; })); }
          catch (error) { reject(error); }
        } else resolve(value);
      }
      function close() { finish(null); }
      function useDevice() {
        prompt.onDevice();
        close();
      }
      function submit(event) {
        event.preventDefault();
        if (!form.reportValidity()) return;
        var credentials = withoutPin ? {} : {pin: input.value};
        if (picker) credentials.voice_id = picker.value();
        finish(credentials);
      }
      form.addEventListener("submit", submit);
      dialog.addEventListener("cancel", close);
      dialog.addEventListener("close", close);
      cancelButtons.forEach(function (button) { button.addEventListener("click", close); });
      if (device && prompt && prompt.onDevice) {
        device.hidden = false;
        device.addEventListener("click", useDevice);
      }
      if (signal) signal.addEventListener("abort", close, {once: true});
      dialog.showModal();
      (picker && !message ? picker.choice : withoutPin ? submitButton : input).focus();
    });
  }

  // Authorization belongs only to this list. Each question still goes through
  // the ordinary server-side permission, quota, cache and spending checks.
  window.HeureuxPrepareListening = async function (test, missing, signal, progress) {
    var characters = 0;
    var questions = missing.map(function (item) {
      if (!Number.isInteger(item.number) || item.number < 1 ||
          !Number.isInteger(item.characters) || item.characters < 1 ||
          typeof item.prepare_url !== "string" ||
          !/^\/comprehension\/orale\/audio\/\d+\/[a-f0-9]{64}\/preparer\/$/.test(item.prepare_url)) {
        throw new Error("La liste des questions à préparer est invalide.");
      }
      characters += item.characters;
      return {number: item.number, url: item.prepare_url};
    });
    var updates = missing.filter(function (item) { return item.stale; }).length;
    var count = questions.length - updates;
    var summary = [];
    if (count) summary.push(count + (count === 1 ? " audio manquant" : " audios manquants"));
    if (updates) summary.push(updates + (updates === 1 ? " audio à mettre à jour" : " audios à mettre à jour"));
    var credentials = await requestAuthorization("", signal, {
      title: test + " · Télécharger les audios",
      description: summary.join(" · ") +
        " · " + characters + " caractères au maximum. Seuls les nouveaux enregistrements consomment des crédits ElevenLabs.",
      download: true,
      action: "Autoriser et générer l'audio"
    }, undefined, dialog && dialog.hasAttribute("data-audio-admin"));
    if (!credentials) throw cancelled();
    var csrf = document.querySelector("[name=csrfmiddlewaretoken]");
    for (var i = 0; i < questions.length; i++) {
      if (signal.aborted) throw cancelled();
      var question = questions[i];
      progress(question.number, i + 1, questions.length);
      var response, data;
      try {
        response = await fetch(question.url, {
          method: "POST", credentials: "same-origin", redirect: "error", signal: signal,
          headers: {"Content-Type": "application/json", "X-CSRFToken": csrf.value},
          body: JSON.stringify({confirm_cost: true, ...credentials})
        });
        data = await response.json();
      } catch (error) {
        if (signal.aborted) throw cancelled();
        throw new Error("Question " + question.number + " : préparation non confirmée. " +
          "Vérifiez la consommation ElevenLabs avant de relancer.");
      }
      if (!response.ok || !data || data.state !== "ready") {
        throw new Error("Question " + question.number + " : " +
          (data && data.message || "préparation non confirmée. Vérifiez la consommation ElevenLabs avant de relancer."));
      }
    }
  };

  window.HeureuxAudioRequest = function (url, options, prompt) {
    if (new URL(url, location.href).origin !== location.origin) {
      return Promise.reject(new Error("La demande audio doit rester sur ce site."));
    }
    var original = JSON.parse(options.body);
    var withoutPin = Boolean(dialog && dialog.hasAttribute("data-audio-admin"));
    function askThenSend(message, voiceId, withoutPin) {
      if (prompt && prompt.onPrompt && !(options.signal && options.signal.aborted)) prompt.onPrompt();
      return requestAuthorization(message, options.signal, prompt, voiceId, withoutPin).then(function (value) {
        if (value === null || (options.signal && options.signal.aborted)) throw cancelled();
        return send(value);
      });
    }
    function send(credentials) {
      var payload = Object.assign({}, original, credentials);
      var request = Object.assign({}, options, {
        body: JSON.stringify(payload), redirect: "error"
      });
      return fetch(url, request).then(function (response) {
        if (response.status !== 403 || !response.headers.get("Content-Type")?.includes("application/json")) return response;
        return response.clone().json().then(function (data) {
          if (data.error !== "pin_required" && data.error !== "pin_invalid") return response;
          return askThenSend(data.error === "pin_invalid" ? data.message : "", payload.voice_id);
        });
      });
    }
    return withoutPin || (prompt && prompt.confirmBeforeSend) ? askThenSend("", undefined, withoutPin) : send();
  };
})();
