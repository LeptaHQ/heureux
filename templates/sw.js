{% load static %}/* Heureux service worker — offline app shell. */
var CACHE = "heureux-v394";
var SHELL = [
  "{% url 'offline' %}",
  "{% static 'study/css/app.css' %}?v=379",
  "{% static 'study/css/listening.css' %}?v=39",
  "{% static 'study/fonts/inter-latin-wght-normal.woff2' %}?v=1",
  "{% static 'study/js/theme-init.js' %}?v=12",
  "{% static 'study/js/audio/speech.js' %}?v=7",
  "{% static 'study/js/audio/audio-pin.js' %}?v=17",
  "{% static 'study/js/audio/narration.js' %}?v=15",
  "{% static 'study/js/expression/eo/tache_3/audio-preparation.js' %}?v=13",
  "{% static 'study/js/expression/eo/tache_3/eo3-audio.js' %}?v=38",
  "{% static 'study/js/expression/eo/tache_3/eo3-cached-reader.js' %}?v=10",
  "{% static 'study/js/review/flashcards.js' %}?v=7",
  "{% static 'study/js/app.js' %}?v=90",
  "{% static 'study/js/reader.js' %}?v=11",
  "{% static 'study/js/offline-store.js' %}?v=3",
  "{% static 'study/js/offline.js' %}?v=6",
  "{% static 'study/js/notes/selection-toolbar.js' %}?v=25",
  "{% static 'study/js/notes/annotations.js' %}?v=48",
  "{% static 'study/js/expression/eo/tache_2/eo2-question-languages.js' %}?v=2",
  "{% static 'study/js/expression/eo/tache_3/eo3-response-languages.js' %}?v=3",
  "{% static 'study/js/expression/subject-directory.js' %}?v=4",
  "{% static 'study/js/expression/subject-progress.js' %}?v=10",
  "{% static 'study/js/expression/subject-retry.js' %}?v=5",
  "{% static 'study/js/expression/ee/writing-word-count.js' %}?v=2",
  "{% static 'study/js/comprehension/comprehension-progress.js' %}?v=8",
  "{% static 'study/js/expression/memory-progress.js' %}?v=7",
  "{% static 'study/js/expression/ee/formulations/formulation-progress.js' %}?v=3",
  "{% static 'study/js/learning/learning.js' %}?v=14",
  "/manifest.webmanifest",
  "{% static 'study/icons/icon-192.png' %}?v=2",
  "{% static 'study/icons/icon-512.png' %}?v=2",
  "{% static 'study/icons/favicon-32.png' %}?v=2",
  "{% static 'study/icons/logo.svg' %}?v=2",
  "{% static 'study/icons/ui-icons.svg' %}?v=14"
];

self.addEventListener("install", function (event) {
  event.waitUntil(
    caches.open(CACHE).then(function (cache) {
      return cache.addAll(SHELL);
    })
  );
});

self.addEventListener("message", function (event) {
  if (event.data && event.data.type === "SKIP_WAITING") {
    self.skipWaiting();
  }
  if (event.data && event.data.type === "OFFLINE_READY" && event.ports[0]) {
    event.waitUntil(caches.open(CACHE).then(function (cache) {
      return cache.keys();
    }).then(function (requests) {
      var cached = new Set(requests.map(function (request) { return request.url; }));
      event.ports[0].postMessage(SHELL.includes(event.data.script) && SHELL.every(function (path) {
        return cached.has(new URL(path, self.location.origin).href);
      }));
    }));
  }
});

self.addEventListener("activate", function (event) {
  event.waitUntil(
    caches.keys().then(function (keys) {
      return Promise.all(keys.map(function (k) {
        if (k !== CACHE && k.indexOf("heureux-") === 0) {
          return caches.delete(k);
        }
      }));
    }).then(function () { return self.clients.claim(); })
  );
});

self.addEventListener("fetch", function (event) {
  var req = event.request;
  if (req.method !== "GET") { return; }
  var url = new URL(req.url);
  if (url.origin !== self.location.origin) { return; }

  // Never intercept the dynamic review API (keep study state fresh).
  if (url.pathname.indexOf("/revision/") === 0 && url.pathname !== "/revision/") {
    return;
  }

  // Cache-first for versioned static assets.
  if (url.pathname.indexOf("/static/") === 0) {
    // Explicit downloads belong to the encrypted library, not the shared shell.
    if (req.cache === "no-store") return;
    event.respondWith(
      caches.match(req).then(function (hit) {
        return hit || fetch(req).then(function (res) {
          if (res.ok) {
            var copy = res.clone();
            event.waitUntil(caches.open(CACHE).then(function (cache) {
              return cache.put(req, copy);
            }));
          }
          return res;
        });
      })
    );
    return;
  }

  // Never persist account-specific pages in a cache shared by browser users.
  if (req.mode === "navigate") {
    event.respondWith(
      fetch(req, { cache: "no-store" }).catch(function () {
        return caches.match("{% url 'offline' %}", { cacheName: CACHE });
      })
    );
  }
});
