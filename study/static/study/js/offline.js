(function () {
  "use strict";

  const main = document.getElementById("main");
  const root = main.querySelector("[data-offline-library]");
  const find = name => root.querySelector("[data-offline-" + name + "]");
  const catalogue = document.getElementById("offline-catalogue");
  const available = catalogue ? JSON.parse(catalogue.textContent) : [];
  const byUrl = new Map(available.map(entry => [entry.url, entry]));
  const accountKey = "heureux:offline:account";
  const accessKey = "heureux:offline:access";
  const pathsKey = "heureux:offline:paths";
  const connection = window.HeureuxConnection;
  const libraryPath = root.dataset.offlineLibrary;
  const expressionPath = root.dataset.offlineExpression;
  const comprehensionPath = root.dataset.offlineComprehension;
  const learnPath = document.querySelector('[data-nav-tone="learning"]')?.pathname;
  const simulationPath = document.querySelector('[data-nav-tone="simulation"]')?.pathname;
  const routes = new Map();
  const directories = main.querySelectorAll("[data-offline-directory]");
  main.querySelectorAll("[data-offline-route]").forEach(panel => {
    routes.set(panel.dataset.offlineRoute, panel);
    if (panel.dataset.offlineDirectory) routes.set(panel.dataset.offlineDirectory, panel);
  });
  const resumeButtons = main.querySelectorAll("[data-offline-resume]");
  const empty = main.querySelector("[data-offline-empty]");
  const access = find("access");
  const submit = access.querySelector("[type=submit]");
  const confirmation = find("repeat").querySelector("input");
  const title = document.getElementById("offline-title");
  const shelf = find("shelf");
  const theme = find("theme");
  const reading = find("reading");
  const page = find("page");
  const script = new URL(document.currentScript.src);
  const mediaLimit = 8 * 1024 * 1024;
  let activePanel;
  let account;
  let allowedPaths;
  let store;
  let downloading;
  let refreshPending = false;
  let current;
  let items = [];
  let position;
  let generation = 0;
  const blobs = [];

  function message(text) {
    find("status").textContent = text;
    find("message").hidden = !text;
  }

  function report(error) {
    if (error.name === "QuotaExceededError") {
      message("Espace insuffisant. Libérez de la place, puis réessayez.");
    } else {
      message(error.constructor === Error ? error.message : "Action impossible. Rouvrez la bibliothèque et réessayez.");
    }
  }

  function button(label, action, icon) {
    const node = document.createElement("button");
    node.type = "button";
    if (icon) {
      node.className = "icon-button";
      node.title = label;
      node.setAttribute("aria-label", label);
      node.append(find("icons").content.querySelector('[data-icon="' + icon + '"]').cloneNode(true));
    } else {
      node.className = "btn";
      node.textContent = label;
    }
    node.addEventListener("click", action);
    return node;
  }

  function size(bytes) {
    const mb = bytes >= 1024 * 1024;
    return (bytes / (mb ? 1024 * 1024 : 1024)).toLocaleString("fr", {
      maximumFractionDigits: 1
    }) + (mb ? " Mo" : " Ko");
  }

  function allowed(path) {
    if (!allowedPaths || !(path.startsWith(expressionPath) || path.startsWith(comprehensionPath) ||
        path === learnPath || path === simulationPath)) return true;
    return allowedPaths.some(prefix => path.startsWith(prefix) || prefix.startsWith(path));
  }

  function visiblePacks() {
    return Object.values(store?.index?.packs || {}).filter(pack =>
      allowed(pack.testUrl || pack.url.replace(libraryPath, expressionPath))
    );
  }

  function packFor(state) {
    return state?.id && visiblePacks().find(pack => pack.id === state.id);
  }

  function lastPage() {
    if (!store?.index || document.documentElement.dataset.readerResume === "start") return null;
    try {
      const state = JSON.parse(localStorage.getItem("heureux:offline:last:" + account));
      if (packFor(state)) return state;
    } catch (error) { /* A lost bookmark does not invalidate the library. */ }
    return null;
  }

  function forgetReading(pack, index) {
    const prefix = "heureux:reading:" + account + ":offline:" + (pack ? pack.id + ":" : "");
    const last = "heureux:offline:last:" + account;
    try {
      if (index !== undefined) {
        localStorage.removeItem(prefix + index);
      } else {
        for (const key of Object.keys(localStorage)) {
          if (key.startsWith(prefix)) localStorage.removeItem(key);
        }
      }
      const saved = JSON.parse(localStorage.getItem(last));
      if (!pack || (saved?.id === pack.id && (index === undefined || saved.index === index))) {
        localStorage.removeItem(last);
      }
    } catch (error) { /* No text or code is stored in a bookmark. */ }
  }

  function savedEntries() {
    if (!catalogue) return visiblePacks();
    return available.filter(entry => store.index.packs[entry.url]);
  }

  function itemCount(pack) {
    if (pack.testUrl) return pack.questionCount + (pack.questionCount === 1 ? " question" : " questions");
    return pack.paths.length + (pack.paths.length === 1 ? " fiche" : " fiches");
  }

  function themeRow(entry) {
    const row = document.createElement("div");
    row.className = "offline-entry";
    const pack = store.index.packs[entry.url];
    if (pack) {
      const open = button(pack.label, () => navigate({ id: pack.id }));
      open.className = "offline-open";
      const status = document.createElement("small");
      const bytes = pack.tracks.concat(pack.images || []).reduce((sum, url) => sum + store.index.media[url].size, pack.size);
      const audio = pack.tracks.length;
      status.textContent = itemCount(pack) +
        (audio ? " · " + audio + (audio === 1 ? " audio" : " audios") : "") + " · " + size(bytes);
      open.append(status);
      row.append(open);
    } else {
      const label = document.createElement("span");
      label.textContent = entry.label;
      row.append(label);
    }
    if (byUrl.has(entry.url)) {
      row.append(button((pack ? "Mettre à jour " : "Télécharger ") + entry.label,
        () => download([entry], find("audio-option").checked), pack ? "reset" : "download"));
    }
    if (pack) row.append(button("Retirer " + entry.label, () => remove(pack), "trash"));
    return row;
  }

  function renderShelf() {
    const index = store.index;
    const saved = Object.values(index.packs);
    const media = Object.values(index.media);
    const total = saved.concat(media).reduce((sum, file) => sum + file.size, 0);
    find("size").textContent = saved.length ? saved.length + (saved.length === 1 ? " téléchargement" : " téléchargements") +
      " · " + size(total) : "Aucun téléchargement";
    find("downloads").hidden = !available.length;
    find("audio-option").parentElement.hidden = !available.some(entry => entry.supportsAudio);
    find("sync").checked = index.sync;
    const updates = savedEntries();
    find("update").hidden = !updates.length;
    find("add-audio").hidden = !updates.some(entry => entry.supportsAudio);
    find("remove-audio").hidden = !saved.some(pack => pack.tracks.length);
    const tasks = find("tasks");
    const expanded = new Set(Array.from(tasks.querySelectorAll("details[open]"), el => el.dataset.task));
    const groups = new Map();
    const entries = new Map(byUrl);
    visiblePacks().forEach(pack => { if (!entries.has(pack.url)) entries.set(pack.url, pack); });
    entries.forEach(function (entry) {
      if (!groups.has(entry.task)) groups.set(entry.task, []);
      groups.get(entry.task).push(entry);
    });
    tasks.replaceChildren();
    groups.forEach(function (entries, task) {
      const group = document.createElement("details");
      group.className = "card";
      group.dataset.task = task;
      group.open = expanded.has(task) || groups.size === 1;
      const summary = document.createElement("summary");
      summary.textContent = task;
      const count = document.createElement("span");
      count.textContent = entries.filter(entry => index.packs[entry.url]).length + " / " + entries.length;
      summary.append(count);
      group.append(summary);
      const published = entries.filter(entry => byUrl.has(entry.url));
      if (published.length > 1) {
        const label = published[0].testUrl ? "Télécharger tous les tests" : "Télécharger cette tâche";
        group.append(button(label, () => download(published, find("audio-option").checked)));
      }
      entries.forEach(entry => group.append(themeRow(entry)));
      tasks.append(group);
    });
  }

  // Check the active worker, not a newer cache still waiting to take over.
  function shellReady(signal) {
    return new Promise(function (resolve) {
      const channel = new MessageChannel();
      const timer = setTimeout(() => finish(false), 15000);
      function finish(ready) {
        clearTimeout(timer);
        channel.port1.close();
        resolve(ready);
      }
      signal.addEventListener("abort", () => finish(false), { once: true });
      channel.port1.onmessage = event => finish(event.data === true);
      navigator.serviceWorker.ready.then(function (registration) {
        registration.active.postMessage({
          type: "OFFLINE_READY", script: script.pathname + script.search
        }, [channel.port2]);
      }).catch(() => finish(false));
    });
  }

  async function fetchFile(url, type, signal) {
    if (localStorage.getItem(accountKey) !== account) throw new Error("Le compte a changé.");
    if (!connection.online) throw new Error("Téléchargement interrompu. Vérifiez votre connexion Internet.");
    let response;
    try {
      response = await fetch(url, {
        cache: "no-store", mode: "same-origin", redirect: "error", signal: signal
      });
    } catch (error) {
      if (signal?.aborted) throw error;
      throw new Error("Téléchargement interrompu. Vérifiez la connexion et votre session, puis réessayez.");
    }
    if (response.status !== 200 || !(response.headers.get("Content-Type") || "").startsWith(type)) {
      throw new Error("Fichier indisponible. Réessayez la mise à jour plus tard.");
    }
    return response;
  }

  async function fetchMedia(url, image, signal) {
    const file = await fetchFile(url, image ? "image/" : "audio/", signal);
    const length = Number(file.headers.get("Content-Length"));
    if (length > mediaLimit) throw new Error("Fichier trop volumineux.");
    const blob = await file.blob();
    if (image && !["image/webp", "image/png"].includes(blob.type)) throw new Error("Format d’image non pris en charge.");
    if (!blob.size || blob.size > mediaLimit || (length && length !== blob.size)) {
      throw new Error("Fichier incomplet. Relancez le téléchargement.");
    }
    return blob;
  }

  async function download(entries, audio) {
    if (downloading || !entries.length || !store?.index) return;
    if (!connection.online) {
      connection.notify(audio ? "Connectez-vous à Internet pour télécharger les audios disponibles." :
        "Une connexion Internet est nécessaire pour télécharger des thèmes ou des tests.");
      return;
    }
    const job = new AbortController();
    downloading = job;
    shelf.inert = true;
    find("cancel").hidden = false;
    message("Préparation…");
    find("message").scrollIntoView({ block: "nearest" });
    try {
      if (!await shellReady(job.signal)) {
        throw new Error("Mettez l’application à jour ou rechargez-la avant de télécharger.");
      }
      if (navigator.storage?.persist) navigator.storage.persist().catch(() => {});
      let addedAudio = false;
      for (const [number, entry] of entries.entries()) {
        const caption = (number + 1) + "/" + entries.length + " · " + entry.label;
        message(caption);
        const include = entry.supportsAudio && Boolean(audio || store.index.packs[entry.url]?.withAudio);
        const response = await fetchFile(entry.url + (include ? "?audio=1" : ""), "application/json", job.signal);
        const data = await response.json();
        if (data.account !== account || data.url !== entry.url || localStorage.getItem(accountKey) !== account) {
          throw new Error("Le compte a changé. Rouvrez la bibliothèque.");
        }
        await store.save(data, include, function (url) {
          const image = data.images?.includes(url);
          const files = image ? data.images : data.tracks;
          if (!image) addedAudio = true;
          message(caption + (image ? " · Image " : " · Audio ") + (files.indexOf(url) + 1) + "/" + files.length);
          return fetchMedia(url, image, job.signal);
        }, job.signal);
        if (job.signal.aborted) return;
      }
      message("Téléchargement terminé." + (audio && !addedAudio ? " Aucun nouvel audio disponible." : ""));
    } catch (error) {
      if (downloading === job && !job.signal.aborted) report(error);
    } finally {
      if (downloading === job) {
        if (job.signal.aborted) message("Téléchargement arrêté. Les fichiers déjà enregistrés restent disponibles.");
        downloading = null;
        shelf.inert = false;
        find("cancel").hidden = true;
        if (store.index) renderShelf();
      }
    }
  }

  function refresh() {
    if (!connection.online || !store?.index?.sync) return;
    refreshPending = Boolean(current || activePanel);
    if (!refreshPending) download(savedEntries());
  }

  function closePage() {
    generation++;
    document.dispatchEvent(new CustomEvent("heureux:reading-page"));
    page.querySelectorAll("audio").forEach(audio => audio.pause());
    page.replaceChildren();
    page.classList.remove("ce-shell", "co");
    document.documentElement.removeAttribute("data-co-listening");
    find("counter").textContent = "";
    find("online").hidden = find("get-audio").hidden = find("context").hidden = true;
    blobs.splice(0).forEach(url => URL.revokeObjectURL(url));
  }

  function positions() {
    const deduplicate = find("deduplicate").checked;
    return items.flatMap((item, index) => item.review || (deduplicate && item.duplicate) ? [] : [index]);
  }

  function showContents() {
    const list = find("contents");
    list.replaceChildren();
    find("review").hidden = !items.some(item => item.review);
    find("deduplicate").parentElement.hidden = !items.some(item => item.duplicate);
    for (const index of positions()) {
      const row = document.createElement("li");
      if (items[index].number) row.value = items[index].number;
      const open = button(items[index].title, () => navigate({ id: current.id, index: index }));
      open.className = "offline-open";
      open.append(find("icons").content.querySelector('[data-icon="arrow-right"]').cloneNode(true));
      row.append(open);
      list.append(row);
    }
    theme.hidden = false;
  }

  async function mediaUrl(url, token) {
    const blob = await store.media(url);
    if (token !== generation) return;
    const local = URL.createObjectURL(blob);
    blobs.push(local);
    return local;
  }

  async function showPage(index) {
    const token = generation;
    const item = items[index];
    const pack = current;
    if (item.duplicate) find("deduplicate").checked = false;
    const visible = positions();
    const offset = visible.indexOf(index);
    const fragment = document.createElement("template");
    // Only authenticated, encrypted fragments from the dedicated read-only template.
    fragment.innerHTML = item.html;
    // Older downloads included a magnifier or a link to the full-size image.
    fragment.content.querySelector(".ce-zoom")?.remove();
    const image = fragment.content.querySelector(".ce-reading-card img, .co-picture");
    if (image) {
      const src = await mediaUrl(image.getAttribute("src"), token);
      if (token !== generation) return;
      const correction = fragment.content.querySelector("[data-offline-correction]").content;
      for (const img of [image, ...correction.querySelectorAll(".ce-reading-card img")]) {
        img.src = src;
        const link = img.closest("a.ce-reading-card");
        if (link) {
          link.removeAttribute("href");
          link.removeAttribute("title");
          link.querySelector(".sr-only")?.remove();
        }
      }
    }
    for (const audio of fragment.content.querySelectorAll("[data-offline-audio]")) {
      const url = audio.dataset.offlineAudio;
      if (pack.tracks.includes(url)) {
        try {
          const src = await mediaUrl(url, token);
          if (token !== generation) return;
          audio.src = src;
          continue;
        } catch (error) {
          if (token !== generation) return;
          message("Audio illisible. Retirez les audios, puis téléchargez-les à nouveau.");
        }
      }
      const fallback = fragment.content.querySelector("[data-offline-voice]");
      audio.closest("[data-eo3-player]").replaceWith(fallback ? fallback.content : "");
    }
    position = index;
    if (pack.testUrl) page.classList.add("ce-shell", "co");
    if (fragment.content.querySelector("[data-co-audio-reader]")) document.documentElement.setAttribute("data-co-listening", "");
    find("navigation").hidden = Boolean(item.review);
    find("navigation").setAttribute("aria-label", pack.testUrl ? "Navigation entre les questions" : "Navigation entre les sujets");
    find("prev").setAttribute("aria-label", pack.testUrl ? "Question précédente" : "Sujet précédent");
    find("next").setAttribute("aria-label", pack.testUrl ? "Question suivante" : "Sujet suivant");
    find("prev").disabled = offset === 0;
    find("next").disabled = offset === visible.length - 1;
    find("counter").textContent = item.review ? "" : (offset + 1) + " / " + visible.length;
    const currentLabel = find("current");
    if (pack.testUrl && item.number) currentLabel.textContent = "Question " + item.number;
    else if (fragment.content.querySelector(".tache-two-consigne")) currentLabel.textContent = "Sujet " + (offset + 1);
    else currentLabel.textContent = item.title;
    if (item.review) title.textContent += " · " + item.title;
    page.append(fragment.content);
    reading.hidden = false;
    updatePageActions();
    document.dispatchEvent(new CustomEvent("heureux:reading-page", {
      detail: { path: pack.id + ":" + index }
    }));
    if (document.documentElement.dataset.readerResume !== "start") {
      try {
        localStorage.setItem("heureux:offline:last:" + account, JSON.stringify({ id: pack.id, index: index }));
      } catch (error) { /* A full bookmark store must not prevent reading. */ }
    }
  }

  function updatePageActions() {
    const url = items[position].url;
    find("online").hidden = !url || !connection.online;
    find("online").href = url;
    find("get-audio").hidden = !url || !current.supportsAudio || items[position].review || connection.online ||
      Boolean(page.querySelector("[data-offline-audio]"));
  }

  page.addEventListener("click", function (event) {
    const button = event.target.closest(".co-answer button");
    if (!button) return;
    const template = find("correction");
    const result = template.content;
    const choice = result.querySelector(`[data-choice="${button.value}"]`);
    if (choice) {
      const letter = choice.querySelector(".co-letter").textContent;
      const correct = result.querySelector(".is-correct .co-letter").textContent;
      const verdict = result.querySelector(".co-verdict");
      verdict.querySelector("strong").replaceChildren(choice.querySelector("svg").cloneNode(true),
        (letter === correct ? "" : "Votre choix : " + letter + " · ") + "Bonne réponse : " + correct);
      if (letter !== correct) {
        choice.classList.add("is-wrong");
        choice.querySelector(".co-wrong").hidden = false;
        const reason = result.querySelector(`[data-reason="${button.value}"]`);
        reason.className = "co-why";
        reason.lang = "en";
        const label = reason.querySelector("strong");
        label.lang = "fr";
        label.textContent = "Pourquoi pas " + letter + " ?";
        verdict.after(reason);
      }
    }
    page.querySelector("[data-co-audio-stop]:enabled")?.click();
    const reviewed = result.querySelector(".ce-reading-card");
    if (reviewed) {
      page.querySelector(".ce-reading-card").replaceWith(reviewed);
      result.querySelector(".ce-document").remove();
    }
    page.querySelector(".co-pending").replaceWith(result);
    const heading = page.querySelector(".co-heading h2");
    if (template.dataset.offlineCorrection) heading.textContent = template.dataset.offlineCorrection;
    heading.focus({ preventScroll: true });
    if (heading.getBoundingClientRect().top < 0) heading.scrollIntoView();
  });

  // Download URLs use the same part and task segments as the study pages.
  // Deriving the directory here also works for themes saved before this shell.
  function directoryFor(pack) {
    return Array.from(directories).find(panel => pack.testUrl
      ? pack.testUrl.startsWith(panel.dataset.offlineRoute)
      : pack.url.startsWith(panel.dataset.offlineRoute.replace(expressionPath, libraryPath))
    );
  }

  function themeSlug(pack) {
    return pack.url.split("/").at(-2).replace(/^ee-tache-3-/, "");
  }

  function destination(pack, index) {
    if (pack.paths[index]) return pack.paths[index];
    if (pack.testUrl) return pack.testUrl;
    const directory = directoryFor(pack);
    return directory ? directory.dataset.offlineDirectory + "?theme=" + themeSlug(pack) : libraryPath;
  }

  function resolve(url) {
    const path = url.pathname;
    if (path === libraryPath) return null;
    if (path === "/offline/") return { route: "/" };
    const panel = routes.get(path);
    const packs = visiblePacks();
    if (panel) {
      const slug = url.searchParams.get("theme") || url.hash.replace(/^#theme-/, "");
      if (panel.dataset.offlineDirectory && slug && store?.index) {
        const pack = packs.find(pack => directoryFor(pack) === panel && themeSlug(pack) === slug);
        if (pack) return { id: pack.id };
      }
      return { route: path };
    }
    const pack = packs.find(entry => entry.testUrl === path || entry.paths.includes(path));
    if (pack?.testUrl === path) return { id: pack.id };
    if (pack) return { id: pack.id, index: pack.paths.indexOf(path) };
    return undefined;
  }

  function initialState() {
    const previous = history.state?.offline;
    if (packFor(previous)) return previous;
    if (catalogue) return null;
    const state = resolve(new URL(location.href));
    if (state !== undefined) return state;
    // Keep a direct study URL until the protected index can resolve it.
    if (store?.exists && !store.index && (location.pathname.startsWith(expressionPath) ||
        location.pathname.startsWith(comprehensionPath))) {
      return { route: location.pathname };
    }
    connection.notify("Cette page n’est pas téléchargée. Ouvrez-la avec une connexion Internet.");
    return { route: "/" };
  }

  function showDirectory(panel, path) {
    panel.querySelectorAll(".task-nav a").forEach(link => {
      link.classList.toggle("is-active", link.pathname === path);
    });
    const themes = panel.querySelector("[data-offline-themes]");
    const template = panel.querySelector("template") || main.querySelector("[data-offline-destination]");
    themes.replaceChildren();
    for (const pack of visiblePacks()) {
      if (directoryFor(pack) !== panel) continue;
      const link = template.content.firstElementChild.cloneNode(true);
      link.href = destination(pack);
      link.querySelector("strong").textContent = pack.label;
      link.querySelector(".home-destination__copy span").textContent = itemCount(pack);
      themes.append(link);
    }
    if (!themes.childElementCount) {
      const hint = document.createElement("p");
      hint.className = "muted";
      hint.textContent = path.startsWith(comprehensionPath) ? "Aucun test téléchargé sur cet appareil." :
        "Aucun thème de cette tâche n’est téléchargé sur cet appareil.";
      themes.append(hint);
    }
  }

  function showAccess() {
    access.reset();
    find("setup").hidden = store.exists && !store.personal;
    find("shared").hidden = store.exists;
    access.hidden = !find("setup").hidden;
    find("intro").hidden = find("repeat").hidden = find("back").hidden = store.exists;
    find("remember-option").hidden = !store.exists;
    confirmation.disabled = store.exists;
    confirmation.required = !store.exists;
    find("reset").hidden = !store.exists || !catalogue;
    submit.textContent = store.exists ? "Déverrouiller" : "Activer la lecture hors ligne";
  }

  function setArea(area) {
    if (catalogue) return;
    document.body.dataset.activeArea = area;
    document.querySelector(".area-atmosphere").className = "area-atmosphere area-atmosphere--" + (area || "general");
    document.querySelectorAll("[data-nav-tone]").forEach(link => {
      const active = link.dataset.navTone === area;
      link.classList.toggle("is-active", active);
      if (active) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
    });
    const labels = { home: "Accueil", expression: "Expression", comprehension: "Compréhension" };
    document.title = (labels[area] || "Mes téléchargements") + " · Heureux";
  }

  async function navigate(state, mode = "push") {
    if (downloading) return;
    closePage();
    const token = generation;
    message("");
    if (activePanel) activePanel.hidden = true;
    if (empty) empty.hidden = true;
    activePanel = null;
    shelf.hidden = theme.hidden = reading.hidden = access.hidden = find("setup").hidden = true;
    const pack = packFor(state);
    const panel = routes.get(state?.route);
    let path = libraryPath;
    let heading = title;
    root.hidden = false;
    resumeButtons.forEach(button => { button.hidden = !lastPage(); });
    try {
      if (pack) {
        if (current !== pack) {
          const loaded = await store.pages(pack.id);
          if (generation !== token) return;
          items = loaded;
          current = pack;
        }
        title.textContent = pack.label;
        find("area").textContent = pack.testUrl ? "Compréhension" : "Expression";
        find("area").href = pack.testUrl ? comprehensionPath : expressionPath;
        const part = find("part");
        const code = pack.task.split(" ")[0].toLowerCase();
        const expression = !pack.testUrl && (code === "eo" || code === "ee");
        part.hidden = find("part-separator").hidden = !expression;
        if (expression) {
          part.href = part.dataset[code];
          part.textContent = code === "eo" ? "Orale" : "Écrite";
        }
        find("task-link").textContent = pack.testUrl ? (pack.task === "Compréhension orale" ? "Orale" : "Écrite")
          : expression ? pack.task.slice(3) : pack.task;
        find("task-link").href = directoryFor(pack)?.dataset.offlineDirectory || libraryPath;
        const item = items[state.index];
        const contents = find("list");
        contents.hidden = find("contents-separator").hidden = !item;
        contents.textContent = pack.label;
        contents.setAttribute("aria-label", "Sommaire : " + pack.label);
        find("current").textContent = pack.label;
        find("context").hidden = false;
        path = destination(pack, state.index);
        if (item) await showPage(state.index);
        else showContents();
      } else {
        current = null;
        items = [];
        title.textContent = "Mes téléchargements";
        path = state?.route || libraryPath;
        if (panel && (!panel.dataset.offlineDirectory || !store?.exists || store.index)) {
          root.hidden = true;
          if (panel.dataset.offlineDirectory) showDirectory(panel, path);
          activePanel = panel;
          activePanel.hidden = false;
          heading = panel.querySelector("h1");
        } else if (store?.index) {
          renderShelf();
          shelf.hidden = false;
          if (refreshPending) refresh();
        } else if (catalogue || (store?.exists && !store.personal)) {
          showAccess();
        } else {
          root.hidden = true;
          empty.hidden = false;
          heading = empty.querySelector("h1");
          if (store?.personal) empty.querySelector("p").textContent =
            "Pour réactiver cet appareil, ouvrez vos téléchargements en ligne.";
        }
      }
      if (generation !== token) return;
      if (catalogue) path = libraryPath;
      setArea(path === "/" ? "home" : path.startsWith(expressionPath) ? "expression" :
        path.startsWith(comprehensionPath) ? "comprehension" : "");
      if (mode === "push") history.pushState({ offline: state }, "", path);
      if (mode === "replace") history.replaceState({ offline: state }, "", state?.route === location.pathname ? location.href : path);
      heading.tabIndex = -1;
      heading.focus({ preventScroll: true });
      if (reading.hidden) window.scrollTo(0, 0);
    } catch (error) {
      if (generation !== token) return;
      current = null;
      shelf.hidden = false;
      report(error);
    }
  }

  function turn(step) {
    const visible = positions();
    const index = visible[visible.indexOf(position) + step];
    if (index !== undefined) navigate({ id: current.id, index: index }, "replace");
  }

  function release() {
    downloading?.abort();
    downloading = null;
    refreshPending = false;
    closePage();
    store?.lock();
    current = null;
    items = [];
    main.removeAttribute("data-offline-unlocked");
    shelf.inert = false;
    root.hidden = shelf.hidden = theme.hidden = reading.hidden = true;
    resumeButtons.forEach(button => { button.hidden = true; });
    directories.forEach(panel => panel.querySelector("[data-offline-themes]").replaceChildren());
    find("tasks").replaceChildren();
    find("contents").replaceChildren();
    find("size").textContent = "";
    find("online").removeAttribute("href");
    find("task-link").textContent = "";
    find("task-link").removeAttribute("href");
    find("list").textContent = "";
    find("list").removeAttribute("aria-label");
    find("current").textContent = "";
    find("cancel").hidden = find("lock").hidden = true;
    title.textContent = "Mes téléchargements";
    message("");
    access.reset();
  }

  async function openLibrary() {
    if (store?.index) {
      // Older EO2 packs ended with a URL-less vocabulary page. Keep subject indices and bookmarks.
      const token = generation;
      for (const pack of visiblePacks()) {
        if (!pack.url.startsWith(libraryPath + "orale/tache-2/") || pack.paths.at(-1) !== "") continue;
        try {
          const pages = await store.pages(pack.id);
          if (generation !== token) return;
          if (pages.at(-1)?.title !== "Vocabulaire" || pages.at(-1).url) continue;
          await store.save({ ...pack, items: pages.slice(0, -1) }, pack.withAudio);
          if (generation !== token) return;
          forgetReading(pack, pages.length - 1);
        } catch (error) {
          if (generation !== token) return;
          connection.notify("Mise à jour impossible. Téléchargez à nouveau le thème « " + pack.label + " ».");
        }
      }
      find("lock").hidden = false;
      main.dataset.offlineUnlocked = account;
    }
    await navigate(initialState(), "replace");
    refresh();
  }

  async function unlock(personal) {
    if (submit.disabled) return;
    if (personal && (!catalogue || !connection.online)) {
      connection.notify("Connectez-vous à Internet pour autoriser cet appareil.");
      return;
    }
    let code = find("code").value;
    const remember = personal || find("remember").checked;
    access.reset();
    submit.disabled = find("personal").disabled = find("shared").disabled = true;
    const token = generation;
    try {
      if (personal) {
        const response = await fetchFile(find("personal").dataset.offlinePersonal, "application/json");
        const device = await response.json();
        if (generation !== token || account !== localStorage.getItem(accountKey)) return;
        if (device.account !== account || !device.input) throw new Error("Le compte a changé. Rouvrez les téléchargements.");
        code = device.input;
      }
      const wrapped = await store.unlock(code, { personal, remember });
      if (generation !== token || localStorage.getItem(accountKey) !== account) {
        store.lock();
        return;
      }
      if (wrapped) localStorage.setItem(accessKey, wrapped);
      await openLibrary();
    } catch (error) {
      store.lock();
      if (token === generation) report(error);
    } finally {
      submit.disabled = find("personal").disabled = find("shared").disabled = false;
    }
  }

  access.addEventListener("submit", function (event) {
    event.preventDefault();
    if (!store.exists && find("code").value !== confirmation.value) {
      message("Les deux codes ne correspondent pas.");
      return;
    }
    unlock(false);
  });

  async function remove(pack, audioOnly = false) {
    const label = pack ? "Retirer « " + pack.label + " »" : audioOnly ? "Retirer les audios" : "Effacer les téléchargements et le code local";
    const text = label + " de cet appareil ? Les données en ligne ne changeront pas.";
    const confirmed = window.HeureuxConfirm ?
      await window.HeureuxConfirm({ message: text, label: "Retirer", tone: "danger" }) : window.confirm(text);
    if (!confirmed || downloading || localStorage.getItem(accountKey) !== account) return;
    try {
      if (pack) {
        await store.remove(pack.url);
        forgetReading(pack);
      } else if (audioOnly) {
        await store.removeAudio();
        find("audio-option").checked = false;
      } else {
        await store.clear();
        localStorage.removeItem(accessKey);
        release();
        forgetReading();
        localStorage.setItem("heureux:offline:cleared:" + account, String(Date.now()));
        await navigate(null, "replace");
        return;
      }
      message("");
      renderShelf();
      resumeButtons.forEach(button => { button.hidden = !lastPage(); });
    } catch (error) { report(error); }
  }

  find("personal").onclick = () => unlock(true);
  find("shared").onclick = () => {
    find("setup").hidden = true;
    access.hidden = false;
    find("code").focus();
  };
  find("back").onclick = () => navigate(null, "replace");
  find("lock").onclick = () => {
    localStorage.removeItem(accessKey);
    release();
    navigate(null, "replace");
  };
  find("clear").onclick = find("reset").onclick = () => remove(null);
  find("remove-audio").onclick = () => remove(null, true);
  find("all").onclick = () => download(available, find("audio-option").checked);
  find("update").onclick = () => download(savedEntries());
  find("add-audio").onclick = () => download(savedEntries().filter(entry => entry.supportsAudio), true);
  find("cancel").onclick = () => downloading?.abort();
  find("sync").onchange = async function () {
    this.disabled = true;
    try { await store.sync(this.checked); }
    catch (error) { this.checked = !this.checked; report(error); }
    finally { this.disabled = false; }
  };
  resumeButtons.forEach(button => { button.onclick = () => navigate(lastPage()); });
  find("home").onclick = () => navigate(null, "replace");
  find("list").onclick = () => navigate({ id: current.id }, "replace");
  find("review").onclick = () => navigate({ id: current.id, index: items.findIndex(item => item.review) });
  find("get-audio").onclick = () => connection.notify(
    "Cet audio n’est pas téléchargé. Une connexion Internet est nécessaire pour le récupérer ou le créer avec ElevenLabs."
  );
  if (catalogue) find("task-link").onclick = event => {
    event.preventDefault();
    navigate(null, "replace");
  };
  find("deduplicate").onchange = showContents;
  find("prev").onclick = () => turn(-1);
  find("next").onclick = () => turn(1);
  document.addEventListener("click", function (event) {
    const link = event.target.closest("a[href]");
    if (!link || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey ||
        event.shiftKey || event.altKey || link.origin !== location.origin || link.protocol === "blob:") return;
    if ((catalogue || connection.online) && !link.closest("[data-offline-page] .co-review")) return;
    if (link.hasAttribute("data-offline-retry") && navigator.onLine) return;
    if (link.getAttribute("href").startsWith("#")) return;
    event.preventDefault();
    const state = resolve(new URL(link.href));
    if (state === undefined || link.hasAttribute("data-offline-retry")) {
      connection.notify("Cet espace nécessite une connexion Internet.");
    } else {
      navigate(state);
    }
  }, true);
  window.addEventListener("popstate", () => navigate(initialState(), "back"));
  window.addEventListener("pagehide", release);
  window.addEventListener("pageshow", event => {
    if (event.persisted) location.reload();
  });
  window.addEventListener("storage", function (event) {
    if (event.key === null || event.key === accountKey || event.key === pathsKey || event.key === "heureux:offline:cleared:" + account) {
      release();
      location.reload();
    } else if (event.key === accessKey && !event.newValue && store) {
      release();
      navigate(null, "replace");
    }
  });
  for (const event of ["online", "offline"]) {
    window.addEventListener(event, function () {
      if (!store?.index) return;
      if (!reading.hidden) updatePageActions();
      if (connection.online) refresh();
    });
  }

  async function start() {
    account = localStorage.getItem(accountKey);
    // The shared shell is account-neutral. Use the last online grants without deleting saved work.
    allowedPaths = localStorage.getItem(pathsKey)?.split(" ").filter(Boolean);
    if (!catalogue && allowedPaths) {
      for (const path of routes.keys()) {
        if (!allowed(path)) routes.delete(path);
      }
      document.querySelectorAll("a[href]").forEach(link => {
        if (!allowed(link.pathname)) link.remove();
      });
    }
    if (!account && !catalogue) return openLibrary();
    if (catalogue && account !== main.dataset.readerAccount) throw new Error("Le compte a changé.");
    if (!window.indexedDB || !window.crypto?.subtle || !crypto.randomUUID ||
        !navigator.serviceWorker || !window.caches) {
      throw new Error("Le stockage hors ligne est indisponible dans ce navigateur.");
    }
    const token = generation;
    store = await window.HeureuxOfflineStore(account);
    const wrapped = localStorage.getItem(accessKey);
    await store.restore(wrapped);
    if (generation !== token || account !== localStorage.getItem(accountKey) || wrapped !== localStorage.getItem(accessKey)) {
      store.lock();
      return;
    }
    await openLibrary();
  }
  document.addEventListener("DOMContentLoaded", function () {
    start().catch(function (error) {
      if (!catalogue) {
        navigate({ route: "/" }, "replace");
        connection.notify("Les téléchargements sont indisponibles dans ce navigateur.");
      } else {
        root.hidden = false;
        report(error);
      }
    });
  });
})();
