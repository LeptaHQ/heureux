(function () {
  "use strict";
  var root = document.documentElement;
  var themeColor = document.querySelector('meta[name="theme-color"]');
  var brandColor = themeColor.content;

  function syncOption(button) {
    button.setAttribute("aria-pressed", String(button.dataset.themeOption === root.dataset.theme));
  }

  function applyTheme(name) {
    root.dataset.theme = name === "dark" || name === "reader" ? name : "light";
    themeColor.content = name === "reader" ? "#ffffff" : brandColor;
    document.querySelectorAll("[data-theme-option]").forEach(syncOption);
  }

  function restoreTheme() {
    try { applyTheme(localStorage.getItem("theme")); } catch (error) {}
  }

  // Paint the right palette before loading CSS, including on the offline page.
  restoreTheme();
  window.addEventListener("pageshow", function (event) {
    if (event.persisted) restoreTheme();
  });
  window.addEventListener("storage", function (event) {
    if (event.key === "theme" || event.key === null) restoreTheme();
  });
  document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll("[data-theme-option]").forEach(function (button) {
      syncOption(button);
      button.addEventListener("click", function () {
        applyTheme(button.dataset.themeOption);
        try { localStorage.setItem("theme", root.dataset.theme); } catch (error) {}
      });
    });
  });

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
