/* IndexedDB is shared by browser users. Never persist a readable library key or code. */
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

  async function derive(code, salt, forWrapping) {
    const material = await crypto.subtle.importKey(
      "raw", new TextEncoder().encode(code), "PBKDF2", false, ["deriveKey"]
    );
    return crypto.subtle.deriveKey(
      { name: "PBKDF2", salt: salt, iterations: 600000, hash: "SHA-256" },
      material, { name: "AES-GCM", length: 256 }, forWrapping, ["encrypt", "decrypt"]
    );
  }

  function unwrap(bytes, device) {
    return crypto.subtle.unwrapKey(
      "raw", bytes, device, "AES-KW", "AES-GCM", false, ["encrypt", "decrypt"]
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

    async function openIndex(candidate) {
      const bytes = await crypto.subtle.decrypt(cipher("index", header.iv), candidate, header.bytes);
      return decode(bytes);
    }

    async function seal(id, bytes) {
      const iv = crypto.getRandomValues(new Uint8Array(12));
      return { iv: iv, bytes: await crypto.subtle.encrypt(cipher(id, iv), key, bytes) };
    }

    async function read(id) {
      const record = await get(id);
      if (!record) throw new Error("Téléchargement incomplet. Mettez vos téléchargements à jour.");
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

    async function commit(next, { file, signal, salt = header.salt, personal = header?.personal, device = header?.device } = {}) {
      const previous = header;
      const session = key;
      const encrypted = await seal("index", encode(next));
      const updated = { ...encrypted, revision: crypto.randomUUID(), salt, personal, device };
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

    function mediaUrls(pack) {
      return pack.tracks.concat(pack.images || []);
    }

    function savePacks(packs, files = index.media, options) {
      const media = {};
      for (const pack of Object.values(packs)) {
        for (const url of mediaUrls(pack)) media[url] = files[url];
      }
      return commit({ ...index, packs: packs, media: media }, options);
    }

    return {
      get exists() { return Boolean(header); },
      get personal() { return Boolean(header?.personal); },
      get index() { return index; },

      async restore(access) {
        if (!header?.device || !access) return false;
        try {
          const candidate = await unwrap(new Uint8Array(JSON.parse(access)), header.device);
          index = await openIndex(candidate);
          key = candidate;
          return true;
        } catch (error) {
          return false;
        }
      },
      async unlock(code, { personal = false, remember = false } = {}) {
        const latest = await get("index");
        if (Boolean(latest) !== Boolean(header) || (latest && Boolean(latest.personal) !== personal)) {
          throw new Error("La bibliothèque a changé. Rechargez la page.");
        }
        header = latest;
        const salt = header ? header.salt : crypto.getRandomValues(new Uint8Array(16));
        const candidate = await derive(code, salt, remember);
        let next = { packs: {}, media: {}, sync: false };
        if (header) {
          try {
            next = await openIndex(candidate);
          } catch (error) {
            throw new Error(personal ? "Téléchargements illisibles sur cet appareil." : "Code local incorrect ou bibliothèque illisible.");
          }
        }
        if (remember) {
          // The non-exportable wrapping key stays with the encrypted index.
          // Only the wrapped bytes survive navigation; sign-out removes them synchronously.
          const device = await crypto.subtle.generateKey({ name: "AES-KW", length: 256 }, false, ["wrapKey", "unwrapKey"]);
          const wrapped = await crypto.subtle.wrapKey("raw", candidate, device, "AES-KW");
          key = await unwrap(wrapped, device);
          await commit(next, { salt, personal, device });
          return JSON.stringify(Array.from(new Uint8Array(wrapped)));
        }
        key = candidate;
        if (header) index = next;
        else await commit(next, { salt });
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
      async save(data, withAudio, loadMedia, signal) {
        const previous = header;
        const media = { ...index.media };
        const staged = [];
        try {
          // Stage encrypted files one at a time. Publish only complete downloads.
          for (const url of mediaUrls(data)) {
            if (media[url]) continue;
            const id = crypto.randomUUID();
            const blob = await loadMedia(url);
            const encrypted = await seal(id, await blob.arrayBuffer());
            await change(previous, store => store.put(encrypted, id), signal);
            staged.push(id);
            media[url] = { id: id, size: encrypted.bytes.byteLength, type: blob.type };
          }
          const id = index.packs[data.url]?.id || crypto.randomUUID();
          const file = { id: id, data: await seal(id, encode(data.items)) };
          if (header !== previous) throw new Error("La bibliothèque a changé. Rouvrez-la.");
          const pack = {
            id: id, url: data.url, task: data.task, label: data.label, size: file.data.bytes.byteLength,
            paths: data.items.map(item => item.url), tracks: data.tracks,
            images: data.images, testUrl: data.testUrl, questionCount: data.questionCount,
            supportsAudio: data.supportsAudio, withAudio: withAudio
          };
          await savePacks({ ...index.packs, [data.url]: pack }, media, { file: file, signal: signal });
        } catch (error) {
          if (staged.length) await write(db, store => staged.forEach(id => store.delete(id)));
          throw error;
        }
      },
      async pages(id) {
        return decode(await read(id));
      },
      async media(url) {
        const file = index.media[url];
        return new Blob([await read(file.id)], { type: file.type || "audio/mpeg" });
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
