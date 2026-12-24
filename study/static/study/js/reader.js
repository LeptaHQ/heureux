(function () {
  "use strict";

  var root = document.documentElement;
  var main = document.getElementById("main");
  var content = main.querySelector(".detail-grid > .answer-columns, .eo1-response__body, .learn-lesson-content");
  var listening = main.querySelector(".co");
  var library = main.querySelector("[data-offline-library]");
  if (!content && !listening && !library) return;

  var nav = document.querySelector("header.nav");
  var interactive = "a, button, input, select, textarea, label, summary, nav, .nav, .co-position--exam, [contenteditable], " +
    "[role='button'], [role='dialog'], [role='toolbar'], [data-eo3-player], [data-narrator], .user-highlight, .ce-reading-card";
  var overlay = "dialog[open], [data-nav-more][open], [data-eo3-speed-toggle][aria-expanded='true'], " +
    "[data-selection-translate]:not(.hidden), [data-translation-panel]:not(.hidden), [data-note-panel]:not(.hidden)";
  var tap = null;
  var touchTurn = false;

  function canTurn(event) {
    return (content || listening) && root.matches('[data-theme|="reader"]') && root.dataset.readerEdges === "on" &&
      !event.defaultPrevented && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey &&
      !root.classList.contains("nav-open") && !event.target.closest(interactive) &&
      !(window.visualViewport && window.visualViewport.scale > 1) &&
      window.getSelection().isCollapsed && !document.querySelector(overlay);
  }

  function turn(direction) {
    var height = window.innerHeight - (parseFloat(getComputedStyle(root).scrollPaddingTop) || nav.offsetHeight);
    // Keep a couple of lines in view so a page break never loses a line.
    var step = Math.max(1, Math.floor(height - Math.max(48, height * 0.08)));
    window.scrollBy(0, direction * step);
    window.dispatchEvent(new CustomEvent("heureux:page-turn"));
  }

  // Check before a tap can dismiss the selection, menu or translation panel.
  document.addEventListener("pointerdown", function (event) {
    tap = null;
    touchTurn = false;
    if (!event.isPrimary || event.pointerType === "pen" || event.button !== 0) return;
    var edge = Math.max(44, Math.min(140, root.clientWidth * 0.13));
    if (event.clientX > edge && event.clientX < root.clientWidth - edge) return;
    if (!canTurn(event)) return;
    tap = {
      id: event.pointerId, x: event.clientX, y: event.clientY, time: event.timeStamp,
      direction: event.clientX <= edge ? -1 : 1
    };
  }, true);
  document.addEventListener("pointercancel", function () { tap = null; });
  // WebKit does not synthesize clicks on empty page margins.
  document.addEventListener("pointerup", function (event) {
    var start = tap;
    tap = null;
    if (!start || event.pointerId !== start.id || event.timeStamp - start.time > 500 ||
        Math.hypot(event.clientX - start.x, event.clientY - start.y) > 10 || !canTurn(event)) return;
    touchTurn = event.pointerType === "touch";
    turn(start.direction);
  });
  // WebKit can send the tap's click to an answer that just scrolled under the finger.
  document.addEventListener("touchend", function (event) {
    if (touchTurn && event.cancelable) event.preventDefault();
  }, { passive: false });
  document.addEventListener("keydown", function (event) {
    if ((event.key !== "PageUp" && event.key !== "PageDown") || !canTurn(event)) return;
    event.preventDefault();
    turn(event.key === "PageDown" ? 1 : -1);
  });

  if (listening || library) {
    main.addEventListener("click", function (event) {
      var target = event.target.closest(".ce-zoom, .ce-reading-card");
      if (!target) return;
      event.preventDefault();
      if (!target.matches(".ce-zoom") && !window.getSelection().isCollapsed) return;
      var button = target.closest(".ce-document").querySelector(".ce-zoom") || target;
      var enlarged = button.getAttribute("aria-pressed") === "true";
      button.setAttribute("aria-pressed", String(!enlarged));
      button.title = enlarged ? "Agrandir le document" : "Réduire le document";
    });

    var session = library || listening.querySelector(".co-session");
    if (session) {
      // The player can change when a recording is prepared or a download is opened.
      var resize = new ResizeObserver(function () {
        var bar = session.querySelector(".co-position--exam, [data-co-audio-reader]");
        root.style.setProperty("--co-nav-height", nav.offsetHeight + "px");
        root.style.setProperty("--co-bar-height", (bar ? bar.offsetHeight : 0) + "px");
      });
      resize.observe(nav);
      resize.observe(session);
    }

    // Corrections can arrive after answering, and native toggle events don't bubble.
    main.addEventListener("toggle", function (event) {
      if (event.target.matches(".co-notebook > details[open]") && root.matches('[data-theme|="reader"]')) {
        event.target.scrollIntoView({ block: "nearest" });
      }
    }, true);
    if (!library) return;
  }

  var positionKey;
  var paragraphs;
  var paragraphSelector =
    ".tache-two-consigne p, .markdown-prose p, .markdown-prose li, .ee-source-doc p, .spine-text, " +
    ".arg__idea, .arg__part, [data-tache-two-question], .eo2-dialogue__boundary, .eo2-personal-boundary, " +
    ".formulation-teaching dd, .learn-content-section > p, .learn-key-points li, " +
    ".learn-example, .learn-mistake, .offline-document .arg > p";
  var pending = 0;

  function track(account, path) {
    positionKey = "heureux:reading:" + account + ":" + path;
    paragraphs = content.querySelectorAll(paragraphSelector);
  }

  function rememberPlace() {
    return content && root.matches('[data-theme|="reader"]') && root.dataset.readerResume === "last" && !location.hash;
  }

  function save() {
    if (!pending) return;
    clearTimeout(pending);
    pending = 0;
    if (!rememberPlace()) return;
    var top = nav.offsetHeight + 12;
    var mark = null;
    if (window.scrollY > 0 && content.getBoundingClientRect().top < top) {
      for (var index = 0; index < paragraphs.length; index++) {
        var box = paragraphs[index].getBoundingClientRect();
        if (!box.height) continue;
        // Save a location, never the response text or the learner's notes.
        mark = { paragraph: index, fraction: 0 };
        if (box.bottom <= top) continue;
        if (box.height > window.innerHeight - top && box.top < top) {
          mark.fraction = (top - box.top) / box.height;
        }
        break;
      }
    }
    try {
      if (mark) localStorage.setItem(positionKey, JSON.stringify(mark));
      else localStorage.removeItem(positionKey);
    } catch (error) { /* Reading still works without storage. */ }
  }

  window.addEventListener("scroll", function () {
    if (!rememberPlace()) return;
    clearTimeout(pending);
    pending = setTimeout(save, 250);
  }, { passive: true });
  window.addEventListener("pagehide", save);
  document.addEventListener("visibilitychange", function () {
    if (document.hidden) save();
  });
  function resume() {
    if (window.scrollY || !rememberPlace() ||
        main.querySelector("[data-eo3-toggle][aria-pressed='true']")) return;
    var mark;
    try { mark = JSON.parse(localStorage.getItem(positionKey)); } catch (error) { return; }
    if (!mark || !Number.isInteger(mark.paragraph) || !Number.isFinite(mark.fraction) ||
        mark.fraction < 0 || mark.fraction >= 1) return;
    var paragraph = paragraphs[mark.paragraph];
    if (!paragraph) return;
    var box = paragraph.getBoundingClientRect();
    if (box.height) window.scrollBy(0, box.top + mark.fraction * box.height - nav.offsetHeight - 12);
  }

  if (library) {
    document.addEventListener("heureux:reading-page", function (event) {
      save();
      tap = content = listening = paragraphs = null;
      if (!event.detail) return;
      listening = library.querySelector(".co");
      content = library.querySelector(".detail-grid > .answer-columns");
      if (content) track(main.dataset.offlineUnlocked, "offline:" + event.detail.path);
      window.scrollTo(0, 0);
      requestAnimationFrame(resume);
    });
  } else {
    track(main.dataset.readerAccount, location.pathname);
    window.addEventListener("pageshow", function (event) {
      if (!event.persisted) resume();
    });
  }
})();
