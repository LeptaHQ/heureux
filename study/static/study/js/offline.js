(function () {
  "use strict";

  const main = document.getElementById("main");
  const root = main.querySelector("[data-offline-library]");
  const find = name => root.querySelector("[data-offline-" + name + "]");
  const catalogue = document.getElementById("offline-catalogue");
  const available = catalogue ? JSON.parse(catalogue.textContent) : [];
  const byUrl = new Map(available.map(entry => [entry.url, entry]));
  const accountKey = "heureux:offline:account";
  const access = find("access");
  const submit = access.querySelector("[type=submit]");
  const confirmation = find("repeat").querySelector("input");
  const title = document.getElementById("offline-title");
  const shelf = find("shelf");
  const theme = find("theme");
  const reading = find("reading");
  const page = find("page");
  const script = new URL(document.currentScript.src);
  const audioLimit = 8 * 1024 * 1024;
  let account;
  let store;
  let downloading;
  // The fallback is served after a failed navigation, even on Wi-Fi without internet.
  let connected = Boolean(catalogue) && navigator.onLine;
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
      message("Espace insuffisant. Retirez des audios ou des thèmes, puis réessayez.");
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

  function packFor(state) {
    return state && Object.values(store.index.packs).find(pack => pack.id === state.id);
  }

  function lastPage() {
    if (document.documentElement.dataset.readerResume === "start") return null;
    try {
      const state = JSON.parse(localStorage.getItem("heureux:offline:last:" + account));
      if (packFor(state)) return state;
    } catch (error) { /* A lost bookmark does not invalidate the library. */ }
    return null;
  }

  function forgetReading(pack) {
    const prefix = "heureux:reading:" + account + ":offline:" + (pack ? pack.id + ":" : "");
    const last = "heureux:offline:last:" + account;
    try {
      for (const key of Object.keys(localStorage)) {
        if (key.startsWith(prefix)) localStorage.removeItem(key);
      }
      if (!pack || JSON.parse(localStorage.getItem(last))?.id === pack.id) localStorage.removeItem(last);
    } catch (error) { /* No text or code is stored in a bookmark. */ }
  }

  function savedEntries() {
    if (!catalogue) return Object.values(store.index.packs);
    return available.filter(entry => store.index.packs[entry.url]);
  }

  function themeRow(entry) {
    const row = document.createElement("div");
    row.className = "offline-entry";
    const pack = store.index.packs[entry.url];
    if (pack) {
      const open = button(pack.label, () => navigate({ id: pack.id }));
      open.className = "offline-open";
      const status = document.createElement("small");
      const bytes = pack.tracks.reduce((sum, url) => sum + store.index.media[url].size, pack.size);
      const audio = pack.tracks.length;
      status.textContent = pack.paths.length + (pack.paths.length === 1 ? " fiche" : " fiches") +
        (audio ? " · " + audio + (audio === 1 ? " audio" : " audios") : "") + " · " + size(bytes);
      open.append(status);
      row.append(open);
    } else {
      const label = document.createElement("span");
      label.textContent = entry.label;
      row.append(label);
    }
    if (connected && byUrl.has(entry.url)) {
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
    find("size").textContent = saved.length ? saved.length + (saved.length === 1 ? " thème" : " thèmes") +
      " · " + size(total) : "Aucun téléchargement";
    find("resume").hidden = !lastPage();
    find("downloads").hidden = !connected || !available.length;
    find("audio-option").parentElement.hidden = !available.some(entry => entry.supportsAudio);
    find("sync").checked = index.sync;
    const updates = savedEntries();
    find("update").hidden = !connected || !updates.length;
    find("add-audio").hidden = !connected || !updates.some(entry => entry.supportsAudio);
    find("remove-audio").hidden = !media.length;
    const tasks = find("tasks");
    const expanded = new Set(Array.from(tasks.querySelectorAll("details[open]"), el => el.dataset.task));
    const groups = new Map();
    const entries = new Map(byUrl);
    saved.forEach(pack => { if (!entries.has(pack.url)) entries.set(pack.url, pack); });
    entries.forEach(function (entry) {
      if (!index.packs[entry.url] && !connected) return;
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
      if (connected && published.length > 1) {
        group.append(button("Télécharger cette tâche", () => download(published, find("audio-option").checked)));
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
    let response;
    try {
      response = await fetch(url, {
        cache: "no-store", mode: "same-origin", redirect: "error", signal: signal
      });
    } catch (error) {
      if (signal.aborted) throw error;
      throw new Error("Téléchargement interrompu. Vérifiez la connexion et votre session, puis réessayez.");
    }
    if (response.status !== 200 || !(response.headers.get("Content-Type") || "").startsWith(type)) {
      throw new Error("Fichier indisponible. Reconnectez-vous et mettez le thème à jour.");
    }
    return response;
  }

  async function fetchAudio(url, signal) {
    const track = await fetchFile(url, "audio/", signal);
    const length = Number(track.headers.get("Content-Length"));
    if (length > audioLimit) throw new Error("Enregistrement trop volumineux.");
    const bytes = await track.arrayBuffer();
    if (!bytes.byteLength || bytes.byteLength > audioLimit || (length && length !== bytes.byteLength)) {
      throw new Error("Audio incomplet. Mettez le thème à jour.");
    }
    return bytes;
  }

  async function download(entries, audio) {
    if (downloading || !entries.length || !store?.index) return;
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
      let files = 0;
      for (const [number, entry] of entries.entries()) {
        const caption = (number + 1) + "/" + entries.length + " · " + entry.label;
        message(caption);
        const include = entry.supportsAudio && Boolean(audio || store.index.packs[entry.url]?.withAudio);
        const response = await fetchFile(entry.url + (include ? "?audio=1" : ""), "application/json", job.signal);
        const data = await response.json();
        if (data.account !== account || data.url !== entry.url || localStorage.getItem(accountKey) !== account) {
          throw new Error("Le compte a changé. Rouvrez la bibliothèque.");
        }
        files += await store.save(data, include, function (url, index) {
          message(caption + " · Audio " + (index + 1) + "/" + data.tracks.length);
          return fetchAudio(url, job.signal);
        }, job.signal);
        if (job.signal.aborted) return;
      }
      message("Téléchargement terminé." + (audio && !files ? " Aucun nouvel audio disponible." : ""));
    } catch (error) {
      if (downloading === job && !job.signal.aborted) report(error);
    } finally {
      if (downloading === job) {
        if (job.signal.aborted) message("Téléchargement arrêté. Les thèmes déjà enregistrés restent disponibles.");
        downloading = null;
        shelf.inert = false;
        find("cancel").hidden = true;
        if (store.index) renderShelf();
      }
    }
  }

  function refresh() {
    if (!connected || !store?.index?.sync) return;
    refreshPending = Boolean(current);
    if (!current) download(savedEntries());
  }

  function closePage() {
    generation++;
    document.dispatchEvent(new CustomEvent("heureux:reading-page"));
    page.querySelectorAll("audio").forEach(audio => audio.pause());
    page.replaceChildren();
    blobs.splice(0).forEach(url => URL.revokeObjectURL(url));
  }

  function positions() {
    return items.map((item, index) => index).filter(index => !find("deduplicate").checked || !items[index].duplicate);
  }

  function showContents() {
    const list = find("contents");
    list.replaceChildren();
    find("deduplicate").parentElement.hidden = !items.some(item => item.duplicate);
    for (const index of positions()) {
      const row = document.createElement("li");
      const open = button(items[index].title, () => navigate({ id: current.id, index: index }));
      open.className = "offline-open";
      open.append(find("icons").content.querySelector('[data-icon="arrow-right"]').cloneNode(true));
      row.append(open);
      list.append(row);
    }
    theme.hidden = false;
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
    for (const audio of fragment.content.querySelectorAll("[data-offline-audio]")) {
      const url = audio.dataset.offlineAudio;
      if (!pack.tracks.includes(url) || !store.index.media[url]) {
        audio.closest("[data-eo3-player]").remove();
        continue;
      }
      try {
        const blob = await store.audio(url);
        if (token !== generation) return;
        audio.src = URL.createObjectURL(blob);
        blobs.push(audio.src);
      } catch (error) {
        if (token !== generation) return;
        audio.closest("[data-eo3-player]").remove();
        message("Audio illisible. Retirez les audios, puis téléchargez-les à nouveau.");
      }
    }
    position = index;
    find("online").hidden = !item.url || !connected;
    find("online").href = item.url;
    find("prev").disabled = offset === 0;
    find("next").disabled = offset === visible.length - 1;
    find("counter").textContent = (offset + 1) + " / " + visible.length;
    page.append(fragment.content);
    reading.hidden = false;
    document.dispatchEvent(new CustomEvent("heureux:reading-page", {
      detail: { path: pack.id + ":" + index }
    }));
    if (document.documentElement.dataset.readerResume !== "start") {
      try {
        localStorage.setItem("heureux:offline:last:" + account, JSON.stringify({ id: pack.id, index: index }));
      } catch (error) { /* A full bookmark store must not prevent reading. */ }
    }
  }

  async function navigate(state, mode = "push") {
    if (!store?.index || downloading) return;
    closePage();
    const token = generation;
    message("");
    shelf.hidden = theme.hidden = reading.hidden = true;
    const pack = packFor(state);
    try {
      if (pack) {
        if (current !== pack) {
          const loaded = await store.pages(pack.id);
          if (generation !== token) return;
          items = loaded;
          current = pack;
        }
        title.textContent = pack.task + " · " + pack.label;
        if (Number.isInteger(state.index) && items[state.index]) await showPage(state.index);
        else showContents();
      } else {
        current = null;
        items = [];
        title.textContent = "Hors ligne";
        renderShelf();
        shelf.hidden = false;
        if (refreshPending) refresh();
      }
      if (generation !== token) return;
      if (mode === "push") history.pushState({ offline: state }, "");
      if (mode === "replace") history.replaceState({ offline: state }, "");
      title.focus({ preventScroll: true });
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

  function lock() {
    downloading?.abort();
    downloading = null;
    refreshPending = false;
    closePage();
    store.lock();
    current = null;
    items = [];
    main.removeAttribute("data-offline-unlocked");
    shelf.inert = false;
    shelf.hidden = theme.hidden = reading.hidden = true;
    find("tasks").replaceChildren();
    find("contents").replaceChildren();
    find("size").textContent = "";
    find("counter").textContent = "";
    find("online").removeAttribute("href");
    find("cancel").hidden = find("lock").hidden = true;
    title.textContent = "Hors ligne";
    message("");
    access.reset();
    access.hidden = false;
    find("intro").hidden = find("repeat").hidden = store.exists;
    confirmation.disabled = store.exists;
    confirmation.required = !store.exists;
    find("reset").hidden = !store.exists || !catalogue;
    submit.textContent = store.exists ? "Déverrouiller" : "Activer la lecture hors ligne";
  }

  access.addEventListener("submit", async function (event) {
    event.preventDefault();
    if (submit.disabled) return;
    const code = find("code").value;
    if (!store.exists && code !== confirmation.value) {
      message("Les deux codes ne correspondent pas.");
      return;
    }
    access.reset();
    submit.disabled = true;
    const token = generation;
    try {
      await store.unlock(code);
      if (generation !== token || localStorage.getItem(accountKey) !== account) {
        store.lock();
        return;
      }
      access.hidden = true;
      find("lock").hidden = false;
      main.dataset.offlineUnlocked = account;
      const pack = Object.values(store.index.packs).find(entry => entry.paths.includes(location.pathname));
      await navigate(pack ? { id: pack.id, index: pack.paths.indexOf(location.pathname) } : null, "replace");
      refresh();
    } catch (error) {
      report(error);
    } finally {
      submit.disabled = false;
    }
  });

  async function remove(pack, audioOnly = false) {
    const label = pack ? "Retirer « " + pack.label + " »" : audioOnly ? "Retirer les audios" : "Effacer les téléchargements et le code local";
    const text = label + " de cet appareil ? Les données en ligne ne changeront pas.";
    const confirmed = window.HeureuxConfirm ?
      await window.HeureuxConfirm({ message: text, label: "Retirer", tone: "danger" }) : window.confirm(text);
    if (!confirmed || downloading) return;
    try {
      if (pack) {
        await store.remove(pack.url);
        forgetReading(pack);
      } else if (audioOnly) {
        await store.removeAudio();
        find("audio-option").checked = false;
      } else {
        await store.clear();
        lock();
        forgetReading();
        localStorage.setItem("heureux:offline:cleared:" + account, String(Date.now()));
        if (!catalogue) {
          root.hidden = true;
          main.querySelector("[data-offline-empty]").hidden = false;
        }
        return;
      }
      message("");
      renderShelf();
    } catch (error) { report(error); }
  }

  find("lock").onclick = lock;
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
  find("resume").onclick = () => navigate(lastPage());
  find("home").onclick = () => navigate(null, "replace");
  find("list").onclick = () => navigate({ id: current.id }, "replace");
  find("deduplicate").onchange = showContents;
  find("prev").onclick = () => turn(-1);
  find("next").onclick = () => turn(1);
  window.addEventListener("popstate", event => navigate(event.state?.offline, "back"));
  window.addEventListener("pagehide", () => { if (store) lock(); });
  window.addEventListener("storage", function (event) {
    if (event.key === null || event.key === accountKey || event.key === "heureux:offline:cleared:" + account) {
      if (store) lock();
      location.reload();
    }
  });
  for (const event of ["online", "offline"]) {
    window.addEventListener(event, function () {
      connected = event === "online";
      if (!store?.index) return;
      if (!reading.hidden) find("online").hidden = !connected || !items[position].url;
      if (!shelf.hidden) renderShelf();
      if (connected) refresh();
    });
  }

  async function start() {
    if (!catalogue) {
      const settings = document.getElementById("reader-settings");
      document.querySelector("[data-offline-settings]").onclick = () => settings.showModal();
      settings.querySelector("[data-dialog-close]").onclick = () => settings.close();
    }
    if (catalogue) localStorage.setItem(accountKey, main.dataset.readerAccount);
    account = localStorage.getItem(accountKey);
    if (!account) return;
    if (!window.indexedDB || !window.crypto?.subtle || !crypto.randomUUID ||
        !navigator.serviceWorker || !window.caches) {
      throw new Error("Le stockage hors ligne est indisponible dans ce navigateur.");
    }
    store = await window.HeureuxOfflineStore(account);
    if (!catalogue && !store.exists) return;
    if (!catalogue) main.querySelector("[data-offline-empty]").hidden = true;
    root.hidden = false;
    lock();
  }
  start().catch(function (error) {
    if (!catalogue) return;
    root.hidden = false;
    report(error);
  });
})();
