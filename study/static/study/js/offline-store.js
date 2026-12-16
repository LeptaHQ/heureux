/* IndexedDB is shared by browser users. Only keep the decryption key in this page. */
(function () {
  "use strict";

  function requestResult(request) {
    return new Promise(function (resolve, reject) {
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error);
    });
  }

  function write(db, apply) {
    return new Promise(function (resolve, reject) {
      const tx = db.transaction("library", "readwrite");
      tx.oncomplete = resolve;
      tx.onabort = () => reject(tx.error || new Error("La bibliothèque a changé. Rouvrez-la."));
      apply(tx.objectStore("library"));
    });
  }

  async function derive(code, salt) {
    const material = await crypto.subtle.importKey(
      "raw", new TextEncoder().encode(code), "PBKDF2", false, ["deriveKey"]
    );
    return crypto.subtle.deriveKey(
      { name: "PBKDF2", salt: salt, iterations: 600000, hash: "SHA-256" },
      material, { name: "AES-GCM", length: 256 }, false, ["encrypt", "decrypt"]
    );
  }

  window.HeureuxOfflineStore = async function (account) {
    const request = indexedDB.open("heureux:offline:v1:" + account, 1);
    request.onupgradeneeded = () => request.result.createObjectStore("library");
    const db = await requestResult(request);
    db.onversionchange = () => db.close();
    const get = id => requestResult(db.transaction("library").objectStore("library").get(id));
    const encode = data => new TextEncoder().encode(JSON.stringify(data));
    const decode = bytes => JSON.parse(new TextDecoder().decode(bytes));
    const cipher = (id, iv) => ({
      name: "AES-GCM", iv: iv, additionalData: new TextEncoder().encode(account + ":" + id)
    });
    let header = await get("index");
    let key = null;
    let index = null;

    async function seal(id, bytes) {
      const iv = crypto.getRandomValues(new Uint8Array(12));
      return { iv: iv, bytes: await crypto.subtle.encrypt(cipher(id, iv), key, bytes) };
    }

    async function read(id) {
      const record = await get(id);
      if (!record) throw new Error("Téléchargement incomplet. Mettez le thème à jour.");
      return crypto.subtle.decrypt(cipher(id, record.iv), key, record.bytes);
    }

    function change(previous, apply, signal) {
      return write(db, function (store) {
        const check = store.get("index");
        check.onsuccess = function () {
          if (signal?.aborted || check.result?.revision !== previous?.revision) {
            store.transaction.abort();
            return;
          }
          apply(store);
        };
      });
    }

    async function commit(next, { file, signal, salt = header.salt } = {}) {
      const previous = header;
      const session = key;
      const encrypted = await seal("index", encode(next));
      const updated = { ...encrypted, revision: crypto.randomUUID(), salt: salt };
      const keep = new Set(["index"]);
      Object.values(next.packs).forEach(pack => keep.add(pack.id));
      Object.values(next.media).forEach(track => keep.add(track.id));
      await change(previous, function (store) {
        if (session !== key) return store.transaction.abort();
        if (file) store.put(file.data, file.id);
        store.put(updated, "index");
        // Also collect files left by a closed tab. The revision check prevents
        // a concurrent download whose staged files were removed from publishing.
        const keys = store.getAllKeys();
        keys.onsuccess = () => keys.result.forEach(id => {
          if (!keep.has(id)) store.delete(id);
        });
      }, signal);
      header = updated;
      if (session === key) index = next;
    }

    function savePacks(packs, tracks = index.media, options) {
      const media = {};
      for (const pack of Object.values(packs)) {
        for (const url of pack.tracks) media[url] = tracks[url];
      }
      return commit({ ...index, packs: packs, media: media }, options);
    }

    return {
      get exists() { return Boolean(header); },
      get index() { return index; },

      async unlock(code) {
        const latest = await get("index");
        if (Boolean(latest) !== Boolean(header)) throw new Error("La bibliothèque a changé. Rechargez la page.");
        header = latest;
        const salt = header ? header.salt : crypto.getRandomValues(new Uint8Array(16));
        key = await derive(code, salt);
        if (header) {
          try {
            const bytes = await crypto.subtle.decrypt(cipher("index", header.iv), key, header.bytes);
            index = decode(bytes);
          } catch (error) {
            key = null;
            throw new Error("Code hors ligne incorrect ou bibliothèque illisible.");
          }
        } else {
          await commit({ packs: {}, media: {}, sync: false }, { salt: salt });
        }
      },
      lock() {
        key = null;
        index = null;
      },
      async clear() {
        await change(header, store => store.clear());
        header = key = index = null;
      },
      sync(enabled) {
        return commit({ ...index, sync: enabled });
      },
      async save(data, withAudio, loadAudio, signal) {
        const previous = header;
        const media = { ...index.media };
        const staged = [];
        try {
          // Stage one encrypted track at a time, without replacing the previous
          // theme or exposing an incomplete download in the library.
          for (const [number, url] of data.tracks.entries()) {
            if (media[url]) continue;
            const id = crypto.randomUUID();
            const bytes = await loadAudio(url, number);
            const encrypted = await seal(id, bytes);
            await change(previous, store => store.put(encrypted, id), signal);
            staged.push(id);
            media[url] = { id: id, size: encrypted.bytes.byteLength };
          }
          const id = index.packs[data.url]?.id || crypto.randomUUID();
          const file = { id: id, data: await seal(id, encode(data.items)) };
          if (header !== previous) throw new Error("La bibliothèque a changé. Rouvrez-la.");
          const pack = {
            id: id, url: data.url, task: data.task, label: data.label, size: file.data.bytes.byteLength,
            paths: data.items.map(item => item.url), tracks: data.tracks,
            supportsAudio: data.supportsAudio, withAudio: withAudio
          };
          await savePacks({ ...index.packs, [data.url]: pack }, media, { file: file, signal: signal });
          return staged.length;
        } catch (error) {
          if (staged.length) await write(db, store => staged.forEach(id => store.delete(id)));
          throw error;
        }
      },
      async pages(id) {
        return decode(await read(id));
      },
      async audio(url) {
        const bytes = await read(index.media[url].id);
        return new Blob([bytes], { type: "audio/mpeg" });
      },
      remove(url) {
        const packs = { ...index.packs };
        delete packs[url];
        return savePacks(packs);
      },
      removeAudio() {
        const packs = {};
        for (const [url, pack] of Object.entries(index.packs)) {
          packs[url] = { ...pack, withAudio: false, tracks: [] };
        }
        return savePacks(packs);
      }
    };
  };
})();
