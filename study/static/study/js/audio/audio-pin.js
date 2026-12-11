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
    var options = field.querySelector("[data-audio-voice-options]");
    var custom = field.querySelector("[data-audio-voice-custom]");
    var input = field.querySelector("[data-audio-voice-input]");
    var lookupButton = field.querySelector("[data-audio-voice-lookup]");
    var status = field.querySelector("[data-audio-voice-status]");
    var audio = field.querySelector("[data-audio-voice-preview]");
    var defaultOption = choice.options[0], defaultText = defaultOption.textContent;
    var manual = "manual:", catalogue = {voices: []}, pristine = true;
    var missing = "Aucun extrait public n’est disponible pour cette voix.";
    var availability = "Chargement des voix…";
    var unavailable = "Impossible de charger les extraits. Vous pouvez toujours choisir la voix par défaut ou saisir un ID.";
    var url = new URL(field.dataset.audioVoiceUrl, location.href);
    var loading = new AbortController(), lookup = null;

    function showPreview(voice, fallback) {
      if (audio.hasAttribute("src")) {
        audio.pause();
        audio.removeAttribute("src");
        audio.load();
      }
      audio.hidden = !(voice && voice.preview_url);
      if (!audio.hidden) audio.src = voice.preview_url;
      status.textContent = audio.hidden ? fallback : voice.preview_in_french
        ? "Écouter l’extrait en français" : "Écouter l’extrait";
    }

    function cancelLookup() {
      if (lookup) lookup.abort();
      lookup = null;
    }

    function renderChoice() {
      cancelLookup();
      var isManual = choice.value === manual;
      custom.hidden = input.disabled = !isManual;
      lookupButton.disabled = !isManual || !/^[A-Za-z0-9_-]{1,128}$/.test(input.value.trim());
      var voice = choice.value ? catalogue.voices.find(function (item) {
        return item.id === choice.value;
      }) : catalogue.default;
      showPreview(voice, isManual ? "" : availability);
    }

    function changeChoice() {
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

    function playbackFailed() {
      if (!audio.hidden && audio.error) showPreview(null, "Impossible de lire cet extrait.");
    }

    function lookupOnEnter(event) {
      if (event.key !== "Enter" || event.isComposing) return;
      event.preventDefault();
      if (!lookupButton.disabled) findPreview();
    }

    field.hidden = false;
    input.value = previousVoiceId || "";
    choice.value = previousVoiceId ? manual : "";
    choice.addEventListener("change", changeChoice);
    input.addEventListener("input", changeChoice);
    input.addEventListener("keydown", lookupOnEnter);
    lookupButton.addEventListener("click", findPreview);
    audio.addEventListener("error", playbackFailed);
    renderChoice();
    fetchVoices(url, loading.signal).then(function (data) {
      if (loading.signal.aborted) return;
      catalogue = data;
      availability = missing;
      if (data.default) defaultOption.textContent = defaultText + " — " + data.default.name;
      data.voices.forEach(function (voice) { options.append(new Option(voice.name, voice.id)); });
      options.hidden = !data.voices.length;
      if (pristine && previousVoiceId && data.voices.some(function (voice) {
        return voice.id === previousVoiceId;
      })) choice.value = previousVoiceId;
      if (choice.value !== manual) renderChoice();
    }).catch(function () {
      if (loading.signal.aborted) return;
      availability = unavailable;
      if (choice.value !== manual) renderChoice();
    });

    return {
      choice: choice,
      value: function () { return choice.value === manual ? input.value.trim() : choice.value; },
      close: function () {
        loading.abort();
        cancelLookup();
        choice.removeEventListener("change", changeChoice);
        input.removeEventListener("input", changeChoice);
        input.removeEventListener("keydown", lookupOnEnter);
        lookupButton.removeEventListener("click", findPreview);
        audio.removeEventListener("error", playbackFailed);
        showPreview(null, "");
        options.replaceChildren();
        options.hidden = true;
        defaultOption.textContent = defaultText;
        choice.value = input.value = "";
        custom.hidden = input.disabled = lookupButton.disabled = field.hidden = true;
      }
    };
  }

  function requestPin(message, signal, prompt, voiceId) {
    if (signal && signal.aborted) return Promise.reject(cancelled());
    if (!dialog || typeof dialog.showModal !== "function") {
      return Promise.reject(new Error("Le formulaire PIN est indisponible. Rechargez la page."));
    }
    if (pending) return Promise.reject(new Error("Une saisie de code PIN est déjà en cours."));
    pending = true;
    return new Promise(function (resolve, reject) {
      var form = dialog.querySelector("[data-audio-pin-form]");
      var input = dialog.querySelector("[data-audio-pin-input]");
      var voiceField = dialog.querySelector("[data-audio-voice-field]");
      var picker = prompt && prompt.chooseVoice && voiceField && voiceField.dataset.audioVoiceUrl
        ? voicePicker(voiceField, voiceId) : null;
      var customPrompt = prompt && prompt.title;
      var status = dialog.querySelector("[data-audio-pin-error]");
      var cancelButtons = dialog.querySelectorAll("[data-audio-pin-cancel]");
      var previousFocus = document.activeElement;
      var title = dialog.querySelector("h2");
      var description = dialog.querySelector("[data-audio-pin-description]");
      var submitButton = form.querySelector("[type=submit]");
      var originalTitle = title.textContent, originalDescription = description.textContent;
      var originalAction = submitButton.getAttribute("aria-label");
      function setAction(label) {
        submitButton.title = label;
        submitButton.setAttribute("aria-label", label);
      }
      if (customPrompt) {
        title.textContent = prompt.title;
        description.textContent = prompt.description;
        setAction(prompt.action);
      }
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
        if (signal) signal.removeEventListener("abort", close);
        pending = false;
        if (dialog.open) dialog.close();
        if (customPrompt) {
          title.textContent = originalTitle;
          description.textContent = originalDescription;
          setAction(originalAction);
        }
        if (previousFocus && previousFocus.isConnected) previousFocus.focus({preventScroll: true});
        // AudioContext.resume must run in the PIN submit gesture, before any fetch.
        if (value !== null && prompt && prompt.onConfirm) {
          try { resolve(Promise.resolve(prompt.onConfirm()).then(function () { return value; })); }
          catch (error) { reject(error); }
        } else resolve(value);
      }
      function close() { finish(null); }
      function submit(event) {
        event.preventDefault();
        if (!form.reportValidity()) return;
        var credentials = {pin: input.value};
        if (picker) credentials.voice_id = picker.value();
        finish(credentials);
      }
      form.addEventListener("submit", submit);
      dialog.addEventListener("cancel", close);
      dialog.addEventListener("close", close);
      cancelButtons.forEach(function (button) { button.addEventListener("click", close); });
      if (signal) signal.addEventListener("abort", close, {once: true});
      dialog.showModal();
      (picker && !message ? picker.choice : input).focus();
    });
  }

  window.HeureuxAudioRequest = function (url, options, prompt) {
    if (new URL(url, location.href).origin !== location.origin) {
      return Promise.reject(new Error("La demande audio doit rester sur ce site."));
    }
    var original = JSON.parse(options.body);
    function askThenSend(message, voiceId) {
      if (prompt && prompt.onPrompt && !(options.signal && options.signal.aborted)) prompt.onPrompt();
      return requestPin(message, options.signal, prompt, voiceId).then(function (value) {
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
        if (response.status !== 403) return response;
        return response.clone().json().then(function (data) {
          if (data.error !== "pin_required" && data.error !== "pin_invalid") return response;
          return askThenSend(data.error === "pin_invalid" ? data.message : "", payload.voice_id);
        });
      });
    }
    return prompt && prompt.confirmBeforeSend ? askThenSend("") : send();
  };
})();
