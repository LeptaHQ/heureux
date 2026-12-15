(function () {
  "use strict";
  var root = document.documentElement;
  var themeColor = document.querySelector('meta[name="theme-color"]');
  var brandColor = themeColor.content;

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
      buttons = document.querySelectorAll("[data-" + key + "-option]");
      buttons.forEach(function (button) {
        syncOption(button);
        button.addEventListener("click", function () {
          apply(button.dataset[option]);
          try { localStorage.setItem(key, root.dataset[key]); } catch (error) {}
        });
      });
    });
  }

  // Restore both choices before CSS loads, including on the offline page.
  initPreference("theme", ["light", "dark", "reader"], function (name) {
    themeColor.content = name === "reader" ? "#ffffff" : brandColor;
  });
  initPreference("layout", ["auto", "mobile", "tablet"]);

  try {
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
