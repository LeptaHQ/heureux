(function () {
  "use strict";
  var root = document.documentElement;
  var themeColor = document.querySelector('meta[name="theme-color"]');
  var brandColor = themeColor.content;
  var readerColors = { reader: "#ffffff", "reader-dark": "#000000" };

  function initPreference(key, values, onChange) {
    var option = key + "Option";
    var buttons = [];

    function syncOption(button) {
      button.setAttribute("aria-pressed", String(button.dataset[option] === root.dataset[key]));
    }

    function apply(value) {
      root.dataset[key] = values.includes(value) ? value : values[0];
      if (onChange) onChange(root.dataset[key]);
      buttons.forEach(syncOption);
    }

    function restore() {
      var saved = root.dataset[key];
      try { saved = localStorage.getItem(key); } catch (error) {}
      apply(saved);
    }

    restore();
    window.addEventListener("pageshow", function (event) {
      if (event.persisted) restore();
    });
    window.addEventListener("storage", function (event) {
      if (event.key === key || event.key === null) restore();
    });
    document.addEventListener("DOMContentLoaded", function () {
      var attribute = key.replace(/[A-Z]/g, "-$&").toLowerCase();
      buttons = document.querySelectorAll("[data-" + attribute + "-option]");
      buttons.forEach(function (button) {
        syncOption(button);
        button.addEventListener("click", function () {
          apply(button.dataset[option]);
          try { localStorage.setItem(key, root.dataset[key]); } catch (error) {}
        });
      });
    });
  }

  // Restore preferences before CSS loads, including on the offline page.
  initPreference("theme", ["light", "dark", "reader", "reader-dark"], function (name) {
    themeColor.content = readerColors[name] || brandColor;
  });
  initPreference("layout", ["auto", "mobile", "tablet"]);
  initPreference("readerSize", ["normal", "small", "large", "xl"]);
  initPreference("readerSpacing", ["normal", "compact", "wide"]);
  initPreference("readerAudio", root.hasAttribute("data-co-listening") ? ["sentence", "word"] : ["word", "sentence"]);
  initPreference("readerEdges", ["on", "off"]);
  initPreference("readerResume", ["last", "start"]);

  // The shared shell has no account attribute. A sign-out or account change
  // revokes automatic access without erasing the previous account's downloads.
  document.addEventListener("DOMContentLoaded", function () {
    var page = document.querySelector("main[data-reader-account]");
    var key = "heureux:offline:account";
    try {
      if (!page) return;
      var previous = localStorage.getItem(key);
      if (previous === null && !page.querySelector("[data-offline-library]")) return;
      if (previous !== page.dataset.readerAccount) {
        localStorage.removeItem("heureux:offline:access");
        localStorage.setItem(key, page.dataset.readerAccount);
      }
      if (page.hasAttribute("data-offline-paths")) {
        localStorage.setItem("heureux:offline:paths", page.dataset.offlinePaths);
      } else {
        localStorage.removeItem("heureux:offline:paths");
      }
    } catch (error) { /* Local storage is optional for online study. */ }
  });

  try {
    // Also release the retired override in tabs running the previous version.
    localStorage.removeItem("orientation");
    var preference = root.getAttribute("data-collection-view-preference")
      || "collectionViewMode";
    var collectionView = root.getAttribute("data-initial-collection-view")
      || localStorage.getItem(preference);
    if (collectionView === "cards" || collectionView === "table") {
      root.setAttribute("data-collection-view-mode", collectionView);
    }
  } catch (error) {
    // Storage can be unavailable in private browsing; defaults remain safe.
  }
})();
