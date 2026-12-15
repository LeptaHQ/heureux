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

  var portraitScreen = window.matchMedia("(orientation: portrait)");
  var lockRequested = false;

  function pageScroller() {
    return root.classList.contains("is-rotated") ? document.body : root;
  }

  // Client coordinates stay in screen space even when the page has turned.
  function pageRect(rect) {
    if (!root.classList.contains("is-rotated")) return rect;
    if (root.classList.contains("is-portrait")) {
      return new DOMRect(window.innerHeight - rect.bottom, rect.left, rect.height, rect.width);
    }
    return new DOMRect(rect.top, window.innerWidth - rect.right, rect.height, rect.width);
  }

  window.HeureuxViewport = {
    scroller: pageScroller,
    rect: pageRect,
    pointer: function (event) {
      return pageRect(new DOMRect(event.clientX, event.clientY));
    },
    bounds: function () {
      var view = window.visualViewport;
      return pageRect(view
        ? new DOMRect(view.offsetLeft, view.offsetTop, view.width, view.height)
        : new DOMRect(0, 0, window.innerWidth, window.innerHeight));
    }
  };

  function fitPage() {
    var choice = root.dataset.orientation;
    var portrait = choice === "auto" ? portraitScreen.matches : choice === "portrait";
    var rotate = portrait !== portraitScreen.matches;
    var wasRotated = root.classList.contains("is-rotated");
    var offset = document.body && rotate !== wasRotated ? pageScroller().scrollTop : 0;

    // Some readers accept a lock without resizing. Turn only the page until
    // the viewport matches, so a later device rotation never turns it twice.
    root.classList.toggle("is-portrait", portrait);
    root.classList.toggle("is-rotated", rotate);
    if (offset) pageScroller().scrollTop = offset;
  }

  function setOrientation(choice) {
    fitPage();
    var orientation = window.screen.orientation;
    if (!orientation || document.hidden) return;
    try {
      if (choice === "auto" && lockRequested) {
        orientation.unlock();
        lockRequested = false;
      } else if (choice !== "auto" && orientation.lock) {
        lockRequested = true;
        orientation.lock(choice).catch(function () {});
      }
    } catch (error) {
      // Keep the page rotation without forcing the browser into fullscreen.
    }
  }

  // Restore preferences before CSS loads, including on the offline page.
  initPreference("theme", ["light", "dark", "reader"], function (name) {
    themeColor.content = name === "reader" ? "#ffffff" : brandColor;
  });
  initPreference("layout", ["auto", "mobile", "tablet"]);
  initPreference("orientation", ["auto", "portrait", "landscape"], setOrientation);
  if (portraitScreen.addEventListener) portraitScreen.addEventListener("change", fitPage);
  else portraitScreen.addListener(fitPage);
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden) setOrientation(root.dataset.orientation);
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
