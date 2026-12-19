/* Only an explicitly confirmed preparation can spend synthesis credits. */
(function () {
  "use strict";
  document.addEventListener("click", function (event) {
    var button = event.target.closest("[data-eo3-prepare]");
    if (!button || button.disabled) return;
    event.preventDefault();
    event.stopPropagation();
    prepare(button);
  });

  function prepare(button, playDevice) {
    var player = button.closest("[data-eo3-player]");
    var listening = player.hasAttribute("data-co-audio-reader");
    var useDevice = false;
    var status = player.querySelector("[data-eo3-prepare-status]");
    var toggle = player.querySelector("[data-eo3-toggle]") ||
      (player.id && document.querySelector('[data-eo3-toggle="' + player.id + '"]'));
    var previousToggle = toggle && {
      disabled: toggle.disabled, title: toggle.title, label: toggle.getAttribute("aria-label")
    };
    var refreshing = button.hasAttribute("data-eo3-refresh");
    var onDemand = listening || refreshing || button.hasAttribute("data-eo3-on-demand");
    var writing = player.hasAttribute("data-timed-response");
    var privateResponse = player.hasAttribute("data-timed-private");
    var confirmWithoutPin = Boolean(document.querySelector("[data-audio-pin-dialog][data-audio-admin]"));
    var confirmation = refreshing ? {
      message: "L’enregistrement conservé reste disponible. Préparer le texte actuel avec la voix par défaut " +
        "ou une autre voix ? Seul un nouvel enregistrement consomme des crédits ElevenLabs.",
      label: "Continuer avec le code PIN", tone: "safe", icon: "download", title: "Créer un nouvel audio"
    } : onDemand ? null : {
      message: "Préparer uniquement le premier extrait Culture, sujet 1 (" +
        button.dataset.eo3Characters + " caractères), voix configurée " + button.dataset.eo3Voice +
        ", avec ElevenLabs ? Cette action consomme des crédits. " +
        "Un seul essai est autorisé pour toute l’application avant votre écoute. Aucun autre texte ne sera généré.",
      label: "Confirmer et préparer cet extrait", tone: "safe", icon: "download", title: "Préparer l’audio"
    };
    var privateNotice = writing && privateResponse
      ? "La consigne et votre réponse personnelle seront envoyées à ElevenLabs pour créer un enregistrement privé."
      : "";
    var prompt = listening ? {
      confirmBeforeSend: true,
      title: "Préparer l’audio avec ElevenLabs",
      description: "Cette question complète (" + player.dataset.eo3Characters +
        " caractères) consommera des crédits ElevenLabs. Les écoutes suivantes réutiliseront l’enregistrement.",
      onDevice: playDevice && function () { useDevice = true; },
      action: "Autoriser et générer l'audio"
    } : writing ? {
      confirmBeforeSend: true,
      chooseVoice: onDemand,
      title: "Nouvel audio ElevenLabs",
      description: privateNotice,
      action: "Autoriser et générer l'audio"
    } : onDemand ? { confirmBeforeSend: refreshing, chooseVoice: true } : {};
    if (confirmWithoutPin) {
      prompt.download = true;
      if (confirmation) {
        prompt.title = confirmation.title;
        prompt.description = [confirmation.message, privateNotice].filter(Boolean).join(" ");
      } else if (writing) {
        prompt.description = [privateNotice, "Ce nouvel audio consomme des crédits ElevenLabs."].filter(Boolean).join(" ");
      }
    }
    (confirmation && !confirmWithoutPin ? window.HeureuxConfirm(confirmation) : Promise.resolve(true)).then(function (confirmed) {
      if (!confirmed) return;
      button.disabled = true;
      if (toggle) {
        toggle.disabled = true;
        toggle.setAttribute("aria-busy", "true");
        toggle.title = "Préparation de l’audio en cours…";
        toggle.setAttribute("aria-label", "Préparation de l’audio en cours");
      }
      status.textContent = writing || listening ? "Préparation de l’enregistrement…" : onDemand ? "" :
        "Préparation en cours… Cela peut prendre jusqu’à deux minutes. " +
        "Ne relancez pas l’action : un délai dépassé peut tout de même être facturé.";
      var csrf = document.querySelector("[name=csrfmiddlewaretoken]");
      return window.HeureuxAudioRequest(listening ? player.dataset.coPrepare : button.dataset.eo3Prepare, {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-CSRFToken": csrf ? csrf.value : "" },
        body: JSON.stringify({
          confirm_cost: true, player_id: player.id || "", refresh: refreshing, consent: privateResponse
        })
      }, prompt).then(function (response) {
        if (!response.headers.get("Content-Type")?.includes("application/json")) {
          throw new Error("Réponse du serveur non confirmée (HTTP " + response.status + ").");
        }
        return response.json().then(function (data) {
          if (!response.ok) {
            var error = new Error(data.message || "Préparation indisponible.");
            error.code = data.error;
            throw error;
          }
          if (!data || data.state !== "ready" || typeof data.html !== "string" || !data.html.trim()) {
            throw new Error("Réponse audio invalide.");
          }
          return data;
        });
      }).then(function (data) {
        if (!player.isConnected) return;
        player.insertAdjacentHTML("afterend", data.html);
        var fresh = player.nextElementSibling;
        var oldAudio = player.querySelector("[data-eo3-audio]");
        var wasPlaying = oldAudio && !oldAudio.paused && !oldAudio.ended;
        var playback = oldAudio && {rate: oldAudio.playbackRate, loop: oldAudio.loop};
        if (listening) playback = {rate: player.querySelector('[data-eo3-speed][aria-checked="true"]').dataset.eo3Speed};
        var row = fresh && fresh.querySelector(".eo3-audio__row");
        if (row) player.querySelectorAll("[data-eo3-nav]").forEach(function (link) {
          var copy = link.cloneNode(true);
          if (link.previousElementSibling) {
            row.querySelector("[data-eo3-toggle]").insertAdjacentElement("afterend", copy);
          } else row.insertBefore(copy, row.firstChild);
        });
        var id = player.id;
        player.remove();
        if (fresh && id) fresh.id = id;
        document.dispatchEvent(new CustomEvent("heureux:audio-prepared", {
          detail: {player: fresh, playback: playback}
        }));
        if (listening) fresh.querySelector("[data-eo3-toggle]").focus({preventScroll: true});
        if (onDemand && fresh && (!refreshing || wasPlaying) &&
            !fresh.closest(".hidden, [hidden], [aria-hidden='true'], [inert], details:not([open])")) {
          var freshToggle = fresh.querySelector("[data-eo3-toggle]") || toggle;
          if (freshToggle && fresh.querySelector("[data-eo3-audio]")) freshToggle.click();
        }
      }).catch(function (error) {
        if (!player.isConnected) return;
        if (error.name === "AbortError" || listening) {
          var cancelled = error.name === "AbortError";
          if (cancelled) status.textContent = useDevice ? "" : "Préparation annulée.";
          else if (error.code === "recording_busy") status.textContent = error.message;
          else {
            var message = error instanceof SyntaxError || error instanceof TypeError
              ? "Réponse du serveur non reçue ou invalide." : error.message;
            status.textContent = message + " Actualisez la page pour vérifier le résultat avant toute nouvelle demande.";
            delete player.dataset.coPrepare;
          }
          button.disabled = false;
          if (toggle) {
            toggle.removeAttribute("aria-busy");
            toggle.disabled = previousToggle.disabled;
            toggle.title = previousToggle.title;
            toggle.setAttribute("aria-label", previousToggle.label);
          }
          if (useDevice) playDevice();
          return;
        }
        status.textContent = onDemand ? error.message :
          error.message + " Rechargez la page pour vérifier le résultat. Ne répétez pas une préparation incertaine.";
        button.disabled = !onDemand;
        if (toggle) {
          toggle.removeAttribute("aria-busy");
          toggle.disabled = !onDemand;
          toggle.setAttribute("aria-label", "Écouter la réponse");
          toggle.title = onDemand ? "Réessayer la lecture" :
            "Préparation non terminée. Rechargez la page pour vérifier le résultat.";
        }
        window.HeureuxConfirm({message: status.textContent, label: "Fermer", tone: "safe", notice: true, title: "Lecture indisponible"});
      });
    });
  }
  window.HeureuxPrepareAudio = prepare;
})();
