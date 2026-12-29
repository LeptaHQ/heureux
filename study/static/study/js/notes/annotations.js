/* Private notes and persistent highlights for selected study text. */
(function () {
  "use strict";

  var clipboard = window.HeureuxClipboard;
  var main = document.getElementById("main");
  var action = document.querySelector("[data-selection-translate]");
  var noteButton = document.querySelector("[data-note-selection]");
  var translateNoteOnlyButton = document.querySelector("[data-translate-note-only-selection]");
  var translateNoteButton = document.querySelector("[data-translate-note-selection]");
  var translateNoteButtons = [translateNoteOnlyButton, translateNoteButton].filter(Boolean);
  var highlightButton = document.querySelector("[data-highlight-selection]");
  var highlightLabel = highlightButton
    ? highlightButton.querySelector(".selection-translate__label")
    : null;
  var notePanel = document.querySelector("[data-note-panel]");
  var sourceUrl = document.body.dataset.annotationSourceUrl;
  var createUrl = document.body.dataset.annotationCreateUrl;
  if (
    !main ||
    !action ||
    !noteButton ||
    !highlightButton ||
    !highlightLabel ||
    !notePanel ||
    !sourceUrl ||
    !createUrl
  ) {
    return;
  }

  var noteSource = notePanel.querySelector("[data-note-source]");
  var noteBody = notePanel.querySelector("[data-note-body]");
  var notePaste = notePanel.querySelector("[data-note-paste]");
  var noteStatus = notePanel.querySelector("[data-note-status]");
  var noteSaveClose = notePanel.querySelector("[data-note-save-close]");
  var noteSaveOnly = notePanel.querySelector("[data-note-save-only]");
  var notePasteClose = notePanel.querySelector("[data-note-paste-close]");
  var noteCloseButtons = notePanel.querySelectorAll(
    "[data-note-close], [data-note-cancel]"
  );
  if (
    !noteSource ||
    !noteBody ||
    !noteStatus ||
    !noteSaveClose ||
    !noteSaveOnly ||
    !notePasteClose
  ) {
    return;
  }
  var toast = document.querySelector("[data-annotation-toast]");
  var sourcePath = window.location.pathname + window.location.search;
  var currentSelection = null;
  var noteSelection = null;
  var notePanelRevision = 0;
  var highlights = [];
  var toastTimer = null;
  var mutationTimer = null;
  var highlightsRevision = 0;
  var highlightsRequest = 0;
  var translatedNotePending = null;
  var translatedNoteSavedSelection = null;
  var englishSelector = "[data-eo2-english], [data-eo3-english]";

  function csrfToken() {
    var match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
    return match ? decodeURIComponent(match[1]) : "";
  }

  function selectionElement(range) {
    var node = range.commonAncestorContainer;
    return node.nodeType === Node.ELEMENT_NODE ? node : node.parentElement;
  }

  function elementForNode(node) {
    return node.nodeType === Node.ELEMENT_NODE ? node : node.parentElement;
  }

  function rootForNode(node, language) {
    var element = elementForNode(node);
    return element ? element.closest(language === "en"
      ? "[data-annotation-english-source-key]" : "[data-annotation-root]") : null;
  }

  function englishForNode(node) {
    var element = elementForNode(node);
    return element ? element.closest(englishSelector) : null;
  }

  function annotationSourceKey(root, language) {
    return (language === "en"
      ? root.dataset.annotationEnglishSourceKey
      : root.dataset.annotationSourceKey) || "";
  }

  function annotationExcluded(node) {
    var element = node.nodeType === Node.ELEMENT_NODE ? node : node.parentElement;
    return Boolean(element && element.closest("[data-annotation-exclude]"));
  }

  function annotationTextWalker(root, language) {
    return document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
      acceptNode: function (node) {
        if (language === "en") {
          if (rootForNode(node, "en") !== root) return NodeFilter.FILTER_REJECT;
          var english = englishForNode(node);
          if (english) {
            return node.parentElement.closest("[data-annotation-exclude]") === english
              ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_REJECT;
          }
          // Retain block separators, never the canonical French words.
          return !node.data.trim() && !annotationExcluded(node) &&
            !node.parentElement.closest(
              "[data-eo2-french], [data-eo3-french], button, script, style"
            ) ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_REJECT;
        }
        return annotationExcluded(node)
          ? NodeFilter.FILTER_REJECT
          : NodeFilter.FILTER_ACCEPT;
      }
    });
  }

  function annotationText(root, language) {
    var walker = annotationTextWalker(root, language);
    var text = "";
    var node;
    while ((node = walker.nextNode())) text += node.data;
    return text;
  }

  function selectedNodeText(range, node) {
    if (!range.intersectsNode(node)) return "";
    var start = node === range.startContainer ? range.startOffset : 0;
    var end = node === range.endContainer ? range.endOffset : node.data.length;
    return node.data.slice(start, end);
  }

  function annotationRangeText(range, root, language) {
    var walker = annotationTextWalker(root, language);
    var text = "";
    var node;
    while ((node = walker.nextNode())) text += selectedNodeText(range, node);
    return text;
  }

  function selectionLanguage(range, root) {
    var walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    var language = null;
    var whitespaceLanguage = null;
    var node;
    while ((node = walker.nextNode())) {
      if (node.parentElement.closest("button, input, textarea, select, script, style, [hidden], [data-language-caption]")) {
        continue;
      }
      var selected = selectedNodeText(range, node);
      if (!selected) continue;
      var english = englishForNode(node);
      if (!english && annotationExcluded(node)) continue;
      var current = english ? "en" : "fr";
      if (!selected.trim()) {
        if (english) whitespaceLanguage = current;
        continue;
      }
      if (language && language !== current) return null;
      language = current;
    }
    return language || whitespaceLanguage;
  }

  function rangeTouchesExcluded(range, root, language) {
    var excluded = [];
    [range.startContainer, range.endContainer].forEach(function (node) {
      var element = elementForNode(node);
      var ancestor = element && element.closest("[data-annotation-exclude]");
      if (ancestor) excluded.push(ancestor);
    });
    var container = range.commonAncestorContainer;
    if (container.querySelectorAll) {
      excluded = excluded.concat(Array.from(container.querySelectorAll("[data-annotation-exclude]")));
    }
    return excluded.some(function (element) {
      // A drag across translated blocks can cross a pill without selecting its labels.
      if (element.closest("[hidden], button[data-language-label]")) return false;
      if (language === "en" && element.matches(englishSelector) &&
          rootForNode(element, "en") === root) return false;
      var walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
      var node;
      while ((node = walker.nextNode())) {
        if (!node.parentElement.closest("[hidden]") && selectedNodeText(range, node).trim()) {
          return true;
        }
      }
      return false;
    });
  }

  function scopedSelectionRange(range, language) {
    var startRoot = rootForNode(range.startContainer, language);
    var endRoot = rootForNode(range.endContainer, language);
    if (startRoot !== endRoot) {
      // A drag or triple-click can spill past the annotation root (browsers
      // extend the range into the next block). Clamp it back to the root
      // that anchors the selection instead of discarding it.
      var anchorRoot = startRoot || endRoot;
      if (!anchorRoot) return null;
      range = range.cloneRange();
      if (startRoot !== anchorRoot) range.setStart(anchorRoot, 0);
      if (endRoot !== anchorRoot) {
        range.setEnd(anchorRoot, anchorRoot.childNodes.length);
      }
      if (range.collapsed) return null;
      startRoot = anchorRoot;
    }
    return { range: range, root: startRoot || (language === "en" ? null : main) };
  }

  function captureSelection(preserveWhitespace) {
    var selection = window.getSelection();
    if (!selection || selection.isCollapsed || selection.rangeCount === 0) {
      return null;
    }
    var scope = scopedSelectionRange(selection.getRangeAt(0));
    if (!scope) return null;
    var range = scope.range;
    var element = selectionElement(range);
    if (
      !element ||
      !main.contains(element) ||
      element.closest(
        "button, input, textarea, select, [contenteditable='true'], " +
        "[data-translation-panel], [data-note-panel]"
      )
    ) {
      return null;
    }
    var language = selectionLanguage(range, scope.root);
    if (!language) return null;
    if (language === "en") {
      scope = scopedSelectionRange(range, language);
      if (!scope || !scope.root || annotationExcluded(scope.root)) return null;
      range = scope.range;
    }
    var root = scope.root;
    if (rangeTouchesExcluded(range, root, language)) return null;
    var rawQuote = language === "en"
      ? annotationRangeText(range, root, language) : annotationText(range.cloneContents());
    if (!rawQuote || (!preserveWhitespace && !rawQuote.trim())) return null;

    var before = range.cloneRange();
    before.selectNodeContents(root);
    before.setEnd(range.startContainer, range.startOffset);
    var rawStart = language === "en"
      ? annotationRangeText(before, root, language).length
      : annotationText(before.cloneContents()).length;
    // Trailing block boundaries drag in whitespace; keep the quote tight so
    // the stored offsets match what the reader actually selected.
    var quote = preserveWhitespace ? rawQuote : rawQuote.trim();
    var start = rawStart + (preserveWhitespace
      ? 0 : rawQuote.length - rawQuote.replace(/^\s+/, "").length);
    var end = start + quote.length;
    var pageText = annotationText(root, language);
    var coverage = highlightCoverage(root, start, end, language);
    var highlightStart = Math.min(start, coverage.start);
    var highlightEnd = Math.max(end, coverage.end);
    return {
      root: root,
      language: language,
      quote: quote,
      start: start,
      end: end,
      prefix: pageText.slice(Math.max(0, start - 160), start),
      suffix: pageText.slice(end, end + 160),
      fullyHighlighted: coverage.fullyHighlighted,
      highlightIds: coverage.ids,
      highlightRevisions: coverage.revisions,
      highlight: {
        quote: pageText.slice(highlightStart, highlightEnd),
        start: highlightStart,
        end: highlightEnd,
        prefix: pageText.slice(Math.max(0, highlightStart - 160), highlightStart),
        suffix: pageText.slice(highlightEnd, highlightEnd + 160)
      },
      sourceKey: annotationSourceKey(root, language),
      sourcePath: sourcePath,
      sourceTitle: document.title,
      taskId: document.body.dataset.annotationTaskId || ""
    };
  }

  function translatedSelectionKey(details) {
    return details ? JSON.stringify([
      details.sourcePath, details.sourceKey, details.taskId,
      details.start, details.end, details.quote, details.prefix, details.suffix
    ]) : null;
  }

  function updateTranslateNoteButtons(details) {
    var saved = details && !translatedNotePending && translatedNoteSavedSelection &&
      translatedNoteSavedSelection.key === translatedSelectionKey(details);
    translateNoteButtons.forEach(function (button) {
      var highlight = button === translateNoteButton;
      var busy = translatedNotePending === button;
      var done = Boolean(saved && translatedNoteSavedSelection.button === button &&
        (!highlight || details.fullyHighlighted));
      button.disabled = Boolean(translatedNotePending) || done;
      button.classList.toggle("is-busy", busy);
      button.classList.toggle("is-saved", done);
      button.setAttribute("aria-busy", String(busy));
      var label = highlight ? "Translate + save + highlight" : "Translate + save";
      var title = highlight ? "Translate, add to Notes and highlight"
        : "Translate and add to Notes without highlighting";
      if (busy) {
        label = "Translating & saving…";
        title = highlight ? "Translating, saving to Notes and highlighting" : "Translating and saving to Notes";
      } else if (done) {
        label = highlight ? "Saved & highlighted" : "Saved to Notes";
        title = highlight ? "Translation saved to Notes and passage highlighted" : "Translation saved to Notes";
      }
      button.querySelector(".selection-translate__label").textContent = label;
      button.setAttribute("aria-label", title);
      button.title = title;
    });
  }

  function updateHighlightButton(details) {
    var shouldRemove = Boolean(details && details.fullyHighlighted);
    highlightLabel.textContent = shouldRemove ? "Unhighlight" : "Highlight";
    highlightButton.classList.toggle("is-highlighted", shouldRemove);
    highlightButton.setAttribute(
      "aria-label",
      shouldRemove ? "Unhighlight selected text" : "Highlight selected text"
    );
  }

  function rememberSelection() {
    var details = captureSelection();
    if (!details) {
      var selection = window.getSelection();
      if (!selection || selection.isCollapsed || !selection.rangeCount) return;
    }
    // A rejected range must never reuse the previous selection's anchor.
    currentSelection = details;
    [noteButton].concat(translateNoteButtons).forEach(function (button) {
      button.hidden = !details || details.language === "en";
      button.classList.toggle("hidden", button.hidden);
    });
    highlightButton.hidden = !details;
    highlightButton.classList.toggle("hidden", highlightButton.hidden);
    updateTranslateNoteButtons(details);
    updateHighlightButton(details);
  }

  function showToast(message) {
    if (!toast) return;
    window.clearTimeout(toastTimer);
    toast.textContent = message;
    toast.classList.remove("hidden");
    toastTimer = window.setTimeout(function () {
      toast.classList.add("hidden");
    }, 2200);
  }

  function readJson(response) {
    if (response.redirected) {
      return Promise.reject(
        new Error("Votre session a expiré. Reconnectez-vous.")
      );
    }
    var contentType = response.headers.get("Content-Type") || "";
    if (contentType.indexOf("application/json") === -1) {
      return Promise.reject(
        new Error("La réponse du serveur est inattendue.")
      );
    }
    return response.json().catch(function () {
      throw new Error("La réponse du serveur est invalide.");
    }).then(function (data) {
      if (!data || typeof data !== "object" || Array.isArray(data)) {
        throw new Error("La réponse du serveur est invalide.");
      }
      if (!response.ok) {
        var error = new Error(data.error || "L'enregistrement a échoué.");
        error.status = response.status;
        throw error;
      }
      return data;
    });
  }

  function announceAnnotationProgress(data) {
    if (!data) return;
    if (data.writing_sujet_progress) {
      document.dispatchEvent(new CustomEvent("heureux:writing-sujet-progress", {
        detail: data.writing_sujet_progress
      }));
    }
    if (data.subject_progress) {
      document.dispatchEvent(new CustomEvent("heureux:subject-progress", {
        detail: data.subject_progress
      }));
    }
    if (data.formulation_progress) {
      document.dispatchEvent(new CustomEvent("heureux:formulation-progress", {
        detail: data.formulation_progress
      }));
    }
  }

  function annotationBody(kind, details, body) {
    var selected = kind === "highlight" ? details.highlight : details;
    var values = new URLSearchParams();
    values.set("kind", kind);
    values.set("quote", selected.quote);
    values.set("start_offset", selected.start);
    values.set("end_offset", selected.end);
    values.set("prefix", selected.prefix);
    values.set("suffix", selected.suffix);
    values.set("source_path", details.sourcePath);
    values.set("source_key", details.sourceKey || "");
    values.set("source_title", details.sourceTitle);
    values.set("body", body || "");
    if (kind === "highlight") {
      values.set("overlap_ids", details.highlightIds.join(","));
      values.set(
        "overlap_revisions",
        JSON.stringify(details.highlightRevisions)
      );
    }
    var taskId = details.taskId;
    if (taskId) values.set("task_id", taskId);
    return values;
  }

  function createAnnotation(kind, details, body, translateWithDeepL, alsoHighlight) {
    var values = annotationBody(kind, details, body);
    if (translateWithDeepL) {
      values.set("translate_with", "deepl");
      if (alsoHighlight !== false) {
        values.set("highlight_selection", JSON.stringify({
          quote: details.highlight.quote,
          start: details.highlight.start,
          end: details.highlight.end,
          prefix: details.highlight.prefix,
          suffix: details.highlight.suffix,
          fully_highlighted: details.fullyHighlighted
        }));
        values.set("overlap_ids", details.highlightIds.join(","));
        values.set("overlap_revisions", JSON.stringify(details.highlightRevisions));
      }
    }
    return fetch(createUrl, {
      method: "POST",
      headers: {
        "X-CSRFToken": csrfToken(),
        "X-Requested-With": "fetch",
        "Content-Type": "application/x-www-form-urlencoded"
      },
      body: values.toString(),
      keepalive: Boolean(translateWithDeepL)
    }).then(readJson).then(function (data) {
      announceAnnotationProgress(data);
      return data;
    });
  }

  function saveTranslatedSelectionNote(alsoHighlight) {
    alsoHighlight = alsoHighlight !== false;
    var button = alsoHighlight ? translateNoteButton : translateNoteOnlyButton;
    if (!button || translatedNotePending || button.disabled) return;
    rememberSelection();
    var details = currentSelection;
    if (!details) {
      showToast("Sélectionnez du texte avant de continuer.");
      return;
    }
    if (details.language === "en") {
      showToast("Sélectionnez le texte français pour traduire et créer une note.");
      return;
    }
    translatedNotePending = button;
    updateTranslateNoteButtons(details);
    createAnnotation("note", details, "", true, alsoHighlight)
      .then(function (data) {
        if (
          data.provider !== "deepl" ||
          !Number.isSafeInteger(data.id) || data.id <= 0 ||
          typeof data.created !== "boolean"
        ) {
          throw new Error("Impossible de confirmer l’enregistrement. Consultez vos notes.");
        }
        if (!alsoHighlight) {
          translatedNoteSavedSelection = { button: button, key: translatedSelectionKey(details) };
          showToast(data.created ? "Note enregistrée." : "Note déjà enregistrée.");
          return;
        }
        var result = data.highlight;
        if (result && result.error) {
          showToast("Note enregistrée. Surlignage impossible. " + result.error);
          fetchHighlights();
          return;
        }
        if (
          !result || !Array.isArray(result.items) || !result.items.length ||
          !Array.isArray(result.removed_ids) ||
          !result.items.every(function (item) {
            return item && Number.isSafeInteger(item.id) && item.id > 0 &&
              typeof item.quote === "string" &&
              Number.isSafeInteger(item.start_offset) && item.start_offset >= 0 &&
              Number.isSafeInteger(item.end_offset) && item.end_offset > item.start_offset &&
              typeof item.source_key === "string" &&
              typeof item.revision === "string" &&
              typeof item.delete_url === "string";
          })
        ) {
          showToast("Note enregistrée. Impossible de confirmer le surlignage. Consultez vos notes.");
          return;
        }
        recordSavedHighlights(result.items, result.removed_ids, details);
        translatedNoteSavedSelection = { button: button, key: translatedSelectionKey(details) };
        showToast(data.created
          ? "Note enregistrée et passage surligné."
          : "Note déjà enregistrée et passage surligné.");
      })
      .catch(function (error) {
        showToast(error.message);
      })
      .finally(function () {
        translatedNotePending = null;
        updateTranslateNoteButtons(currentSelection);
      });
  }

  function resetNoteFormState() {
    noteSaveClose.disabled = false;
    noteSaveOnly.disabled = false;
    notePasteClose.disabled = false;
    noteBody.readOnly = false;
    if (notePaste) notePaste.disabled = false;
  }

  function notePanelIsCurrent(revision) {
    return (
      revision === notePanelRevision
      && !notePanel.classList.contains("hidden")
    );
  }

  function closeNotePanel(expectedRevision, restoreFocus) {
    if (
      expectedRevision !== undefined
      && expectedRevision !== notePanelRevision
    ) {
      return false;
    }
    var hadFocus = notePanel.contains(document.activeElement);
    notePanelRevision += 1;
    notePanel.classList.add("hidden");
    noteStatus.textContent = "";
    resetNoteFormState();
    noteSelection = null;
    if (restoreFocus !== false && hadFocus && !action.classList.contains("hidden")) {
      noteButton.focus({ preventScroll: true });
    }
    return true;
  }

  function openNotePanel() {
    rememberSelection();
    if (!currentSelection) return;
    if (currentSelection.language === "en") {
      showToast("Sélectionnez le texte français pour créer une note.");
      return;
    }
    notePanelRevision += 1;
    var revision = notePanelRevision;
    noteSelection = currentSelection;
    noteSource.textContent = noteSelection.quote;
    noteBody.value = "";
    noteStatus.textContent = "";
    resetNoteFormState();
    notePanel.classList.remove("hidden");
    notePanel.focus({ preventScroll: true });
    window.setTimeout(function () {
      if (notePanelIsCurrent(revision)) {
        noteBody.focus({ preventScroll: true });
      }
    }, 0);
  }

  // Resolves to true only when clipboard text actually landed in the note,
  // so « Coller et fermer » never saves an unchanged note by surprise.
  function readClipboardIntoNote(revision) {
    if (!notePanelIsCurrent(revision)) return Promise.resolve(false);
    if (!navigator.clipboard || !navigator.clipboard.readText) {
      noteStatus.textContent =
        "Collage automatique indisponible. Utilisez ⌘V ou Ctrl+V.";
      return Promise.resolve(false);
    }
    noteStatus.textContent = "Lecture du presse-papiers…";
    var clipboardRead;
    try {
      clipboardRead = navigator.clipboard.readText();
    } catch (error) {
      clipboardRead = Promise.reject(error);
    }
    return Promise.resolve(clipboardRead)
      .then(function (text) {
        if (!notePanelIsCurrent(revision)) return false;
        if (!text) {
          noteStatus.textContent = "Le presse-papiers est vide.";
          return false;
        }
        var inserted = clipboard.insertText(noteBody, text);
        if (!inserted) {
          noteStatus.textContent = "La note a atteint sa longueur maximale.";
          return false;
        }
        noteStatus.textContent = inserted < text.length
          ? "Texte collé jusqu'à la limite de la note."
          : "Texte collé.";
        return true;
      })
      .catch(function () {
        if (notePanelIsCurrent(revision)) {
          noteStatus.textContent =
            "Impossible d'accéder au presse-papiers. Utilisez ⌘V ou Ctrl+V.";
        }
        return false;
      });
  }

  function pasteNote() {
    if (!notePaste || notePaste.disabled) return;
    var revision = notePanelRevision;
    notePaste.disabled = true;
    notePasteClose.disabled = true;
    noteSaveClose.disabled = true;
    noteSaveOnly.disabled = true;
    noteBody.readOnly = true;
    readClipboardIntoNote(revision).then(function () {
      if (!notePanelIsCurrent(revision)) return;
      resetNoteFormState();
      noteBody.focus({ preventScroll: true });
    });
  }

  function pasteAndCloseNote() {
    if (!noteSelection || notePasteClose.disabled) return;
    var revision = notePanelRevision;
    notePasteClose.disabled = true;
    noteSaveClose.disabled = true;
    noteSaveOnly.disabled = true;
    noteBody.readOnly = true;
    if (notePaste) notePaste.disabled = true;
    readClipboardIntoNote(revision).then(function (pasted) {
      if (!notePanelIsCurrent(revision)) return;
      if (!pasted) {
        resetNoteFormState();
        noteBody.focus({ preventScroll: true });
        return;
      }
      saveNote(revision);
    });
  }

  function createSelectionNote(details, body, alsoHighlight) {
    if (details.language === "en") {
      return Promise.reject(new Error("Sélectionnez le texte français pour créer une note."));
    }
    return createAnnotation("note", details, body).then(function () {
      if (!alsoHighlight) {
        return { highlighted: false, highlightFailed: false };
      }
      refreshSelectionCoverage(details);
      if (details.fullyHighlighted) {
        return { highlighted: true, highlightFailed: false };
      }
      return highlightSelection(details)
        .then(function () {
          return { highlighted: true, highlightFailed: false };
        })
        .catch(function () {
          return { highlighted: false, highlightFailed: true };
        });
    });
  }

  function showSelectionNoteSaved(result) {
    if (result.highlightFailed) {
      showToast("Note enregistrée. Surlignage impossible.");
    } else if (result.highlighted) {
      showToast("Note enregistrée et passage surligné.");
    } else {
      showToast("Note enregistrée.");
    }
  }

  function saveNote(expectedRevision, alsoHighlight) {
    var revision = expectedRevision === undefined
      ? notePanelRevision
      : expectedRevision;
    if (
      !noteSelection
      || !notePanelIsCurrent(revision)
      || (expectedRevision === undefined && noteSaveClose.disabled)
    ) {
      return;
    }
    var details = noteSelection;
    var body = noteBody.value;
    noteSaveClose.disabled = true;
    noteSaveOnly.disabled = true;
    notePasteClose.disabled = true;
    noteBody.readOnly = true;
    if (notePaste) notePaste.disabled = true;
    noteStatus.textContent = "Enregistrement…";
    createSelectionNote(details, body, alsoHighlight !== false)
      .then(function (result) {
        closeNotePanel(revision);
        showSelectionNoteSaved(result);
      })
      .catch(function (error) {
        if (!notePanelIsCurrent(revision)) {
          showToast(error.message);
          return;
        }
        resetNoteFormState();
        noteStatus.textContent = error.message;
      });
  }

  function normalizedContext(value) {
    return (value || "").replace(/\s+/g, " ").trim();
  }

  function commonPrefixLength(left, right) {
    var limit = Math.min(left.length, right.length);
    var index = 0;
    while (index < limit && left[index] === right[index]) index += 1;
    return index;
  }

  function commonSuffixLength(left, right) {
    var limit = Math.min(left.length, right.length);
    var count = 0;
    while (
      count < limit &&
      left[left.length - count - 1] === right[right.length - count - 1]
    ) {
      count += 1;
    }
    return count;
  }

  function normalizedTextMap(value) {
    var normalized = "";
    var starts = [];
    var ends = [];
    var whitespaceStart = -1;
    for (var index = 0; index < value.length; index += 1) {
      if (/\s/.test(value[index])) {
        if (normalized && whitespaceStart === -1) {
          whitespaceStart = index;
        }
        continue;
      }
      if (whitespaceStart !== -1) {
        normalized += " ";
        starts.push(whitespaceStart);
        ends.push(index);
        whitespaceStart = -1;
      }
      normalized += value[index];
      starts.push(index);
      ends.push(index + 1);
    }
    return {
      text: normalized,
      starts: starts,
      ends: ends
    };
  }

  function matchesSavedAnchor(item, text) {
    return (
      text.slice(item.start_offset, item.end_offset) === item.quote &&
      (!item.prefix || text.slice(0, item.start_offset).endsWith(item.prefix)) &&
      (!item.suffix || text.slice(item.end_offset).startsWith(item.suffix))
    );
  }

  function legacyCorrectionOffsets(item, root, text) {
    if (
      !root.querySelector("[data-annotation-legacy-text]") ||
      !Number.isInteger(item.start_offset) ||
      !Number.isInteger(item.end_offset) ||
      matchesSavedAnchor(item, text)
    ) return null;

    var walker = annotationTextWalker(root);
    var corrections = [];
    var seen = [];
    var offset = 0;
    var node;
    while ((node = walker.nextNode())) {
      var element = node.parentElement &&
        node.parentElement.closest("[data-annotation-legacy-text]");
      if (element && root.contains(element) && seen.indexOf(element) === -1) {
        seen.push(element);
        corrections.push({
          start: offset,
          before: element.dataset.annotationLegacyText,
          after: annotationText(element)
        });
      }
      offset += node.data.length;
    }
    if (!corrections.length) return null;

    var legacyText = "";
    var currentOffset = 0;
    corrections.forEach(function (correction) {
      legacyText += text.slice(currentOffset, correction.start);
      correction.legacyStart = legacyText.length;
      legacyText += correction.before;
      currentOffset = correction.start + correction.after.length;
    });
    legacyText += text.slice(currentOffset);
    // Project only anchors whose saved quote AND context match the old wording.
    if (!matchesSavedAnchor(item, legacyText)) return null;

    function project(position) {
      var shift = 0;
      for (var index = 0; index < corrections.length; index += 1) {
        var correction = corrections[index];
        var relative = position - correction.legacyStart;
        if (relative <= 0) return position + shift;
        if (relative < correction.before.length) {
          var prefix = commonPrefixLength(correction.before, correction.after);
          var suffix = commonSuffixLength(
            correction.before.slice(prefix), correction.after.slice(prefix)
          );
          if (relative <= prefix) return correction.start + relative;
          if (relative >= correction.before.length - suffix) {
            return correction.start + correction.after.length -
              (correction.before.length - relative);
          }
          return null;
        }
        shift += correction.after.length - correction.before.length;
      }
      return position + shift;
    }

    var start = project(item.start_offset);
    var end = project(item.end_offset);
    if (start === null || end === null || text.slice(start, end) !== item.quote) {
      return null;
    }
    return { start: start, end: end, score: Infinity };
  }

  function bestOffsets(item, root) {
    var language = highlightLanguage(item, root);
    var text = annotationText(root, language);
    var corrected = language === "en" ? null : legacyCorrectionOffsets(item, root, text);
    if (corrected) return corrected;
    var savedPrefix = normalizedContext(item.prefix);
    var savedSuffix = normalizedContext(item.suffix);
    var candidates = [];
    var candidateKeys = {};
    function addCandidate(start, end) {
      var key = start + ":" + end;
      if (candidateKeys[key]) return;
      candidateKeys[key] = true;
      candidates.push({ start: start, end: end });
    }

    var exactIndex = text.indexOf(item.quote);
    while (exactIndex !== -1) {
      addCandidate(exactIndex, exactIndex + item.quote.length);
      exactIndex = text.indexOf(item.quote, exactIndex + 1);
    }

    var normalizedQuote = normalizedContext(item.quote);
    if (normalizedQuote) {
      var mappedText = normalizedTextMap(text);
      var normalizedIndex = mappedText.text.indexOf(normalizedQuote);
      while (normalizedIndex !== -1) {
        var normalizedEnd = normalizedIndex + normalizedQuote.length;
        addCandidate(
          mappedText.starts[normalizedIndex],
          mappedText.ends[normalizedEnd - 1]
        );
        normalizedIndex = mappedText.text.indexOf(
          normalizedQuote,
          normalizedIndex + 1
        );
      }
    }

    var best = null;
    candidates.forEach(function (candidate) {
      var index = candidate.start;
      var end = candidate.end;
      var score = -Math.min(
        Math.abs(index - item.start_offset) / 10000,
        1
      );
      var currentPrefix = normalizedContext(
        text.slice(Math.max(0, index - 400), index)
      );
      var prefixMatch = commonSuffixLength(
        currentPrefix,
        savedPrefix
      );
      if (savedPrefix && currentPrefix.endsWith(savedPrefix)) {
        score += 200 + savedPrefix.length;
      } else if (prefixMatch >= 4) {
        score += prefixMatch;
      }
      var currentSuffix = normalizedContext(
        text.slice(end, end + 400)
      );
      var suffixMatch = commonPrefixLength(
        currentSuffix,
        savedSuffix
      );
      if (savedSuffix && currentSuffix.startsWith(savedSuffix)) {
        score += 200 + savedSuffix.length;
      } else if (suffixMatch >= 4) {
        score += suffixMatch;
      }
      if (!best || score > best.score) {
        best = { start: index, end: end, score: score };
      }
    });
    return best;
  }

  function highlightCoverage(root, start, end, language) {
    var intervals = [];
    highlights.forEach(function (item) {
      if (highlightRoot(item) !== root || highlightLanguage(item, root) !== language) return;
      var offsets = bestOffsets(item, root);
      if (!offsets || offsets.end <= start || offsets.start >= end) return;
      intervals.push({
        id: item.id,
        revision: item.revision,
        start: Math.max(start, offsets.start),
        end: Math.min(end, offsets.end),
        originalStart: offsets.start,
        originalEnd: offsets.end
      });
    });
    intervals.sort(function (left, right) {
      return left.start - right.start || right.end - left.end;
    });

    var coveredUntil = start;
    var hasGap = false;
    var ids = [];
    var revisions = {};
    intervals.forEach(function (interval) {
      if (interval.start > coveredUntil) hasGap = true;
      coveredUntil = Math.max(coveredUntil, interval.end);
      if (ids.indexOf(interval.id) === -1) {
        ids.push(interval.id);
        revisions[String(interval.id)] = interval.revision;
      }
    });
    return {
      ids: ids,
      revisions: revisions,
      fullyHighlighted: intervals.length > 0 && !hasGap && coveredUntil >= end,
      start: intervals.reduce(function (minimum, interval) {
        return Math.min(minimum, interval.originalStart);
      }, start),
      end: intervals.reduce(function (maximum, interval) {
        return Math.max(maximum, interval.originalEnd);
      }, end)
    };
  }

  function refreshSelectionCoverage(details) {
    if (!details || !details.root || !details.root.isConnected) return;
    var text = annotationText(details.root, details.language);
    if (
      annotationSourceKey(details.root, details.language) !== details.sourceKey ||
      text.slice(details.start, details.end) !== details.quote
    ) return;
    var coverage = highlightCoverage(details.root, details.start, details.end, details.language);
    details.fullyHighlighted = coverage.fullyHighlighted;
    details.highlightIds = coverage.ids;
    details.highlightRevisions = coverage.revisions;
    details.highlight = {
      quote: text.slice(coverage.start, coverage.end),
      start: coverage.start,
      end: coverage.end,
      prefix: text.slice(Math.max(0, coverage.start - 160), coverage.start),
      suffix: text.slice(coverage.end, coverage.end + 160)
    };
    if (currentSelection === details) {
      updateHighlightButton(details);
      updateTranslateNoteButtons(details);
    }
  }

  function selectionSourceIsCurrent(details) {
    return Boolean(
      details && details.root && details.root.isConnected &&
      main.contains(details.root) &&
      !annotationExcluded(details.root) &&
      details.sourcePath === window.location.pathname + window.location.search &&
      details.taskId === (document.body.dataset.annotationTaskId || "") &&
      annotationSourceKey(details.root, details.language) === details.sourceKey &&
      annotationText(details.root, details.language).slice(details.start, details.end) === details.quote
    );
  }

  function restoreSelectionRange(details) {
    if (!selectionSourceIsCurrent(details)) return;
    var walker = annotationTextWalker(details.root, details.language);
    var range = document.createRange();
    var offset = 0;
    var started = false;
    var node;
    while ((node = walker.nextNode())) {
      if (!started && details.start < offset + node.data.length) {
        range.setStart(node, details.start - offset);
        started = true;
      }
      if (started && details.end <= offset + node.data.length) {
        range.setEnd(node, details.end - offset);
        var selection = window.getSelection();
        selection.removeAllRanges();
        selection.addRange(range);
        return;
      }
      offset += node.data.length;
    }
  }

  function textSegments(root, start, end, includeNestedRoots, language) {
    var walker = annotationTextWalker(root, language);
    var segments = [];
    var offset = 0;
    var node;
    while ((node = walker.nextNode())) {
      var nodeStart = offset;
      var nodeEnd = offset + node.data.length;
      if (nodeEnd > start && nodeStart < end) {
        var parent = node.parentElement;
        var segmentStart = Math.max(0, start - nodeStart);
        var segmentEnd = Math.min(node.data.length, end - nodeStart);
        if (
          parent &&
          node.data.slice(segmentStart, segmentEnd).trim() &&
          !(
            root === main &&
            !includeNestedRoots &&
            parent.closest("[data-annotation-root]")
          ) &&
          !parent.closest(
            "script, style, button, textarea, select, option, " +
            "[data-user-highlight]"
          )
        ) {
          segments.push({
            node: node,
            start: segmentStart,
            end: segmentEnd
          });
        }
      }
      offset = nodeEnd;
      if (offset >= end) break;
    }
    return segments;
  }

  function wrapSegment(segment, highlightId) {
    var node = segment.node;
    if (!node.parentNode || segment.start >= segment.end) return;
    if (segment.end < node.data.length) node.splitText(segment.end);
    var selected = segment.start > 0 ? node.splitText(segment.start) : node;
    var mark = document.createElement("mark");
    mark.className = "user-highlight";
    mark.dataset.userHighlight = highlightId;
    mark.dataset.highlightId = highlightId;
    selected.parentNode.insertBefore(mark, selected);
    mark.appendChild(selected);
  }

  function highlightLanguage(item, root) {
    return item.source_key && item.source_key === root.dataset.annotationEnglishSourceKey
      ? "en" : "fr";
  }

  function highlightRoot(item) {
    if (!item.source_key) {
      var legacyMark = main.querySelector(
        '[data-highlight-id="' + String(item.id).replace(/"/g, "") + '"]'
      );
      return legacyMark
        ? legacyMark.closest("[data-annotation-root]") || main
        : main;
    }
    var englishRoots = main.querySelectorAll("[data-annotation-english-source-key]");
    for (var englishIndex = 0; englishIndex < englishRoots.length; englishIndex += 1) {
      if (englishRoots[englishIndex].dataset.annotationEnglishSourceKey === item.source_key &&
          !annotationExcluded(englishRoots[englishIndex])) {
        return englishRoots[englishIndex];
      }
    }
    var roots = Array.from(main.querySelectorAll(
      "[data-annotation-root][data-annotation-source-key]"
    )).filter(function (root) {
      return !annotationExcluded(root);
    });
    for (var index = 0; index < roots.length; index += 1) {
      if (roots[index].dataset.annotationSourceKey === item.source_key) {
        return roots[index];
      }
    }
    for (var legacyIndex = 0; legacyIndex < roots.length; legacyIndex += 1) {
      var root = roots[legacyIndex];
      var legacyKeys = root.dataset.annotationLegacySourceKeys;
      if (!legacyKeys || JSON.parse(legacyKeys).indexOf(item.source_key) === -1) continue;
      var text = annotationText(root);
      // Legacy namespaces have no model revision. Never relocate their offsets
      // onto a changed answer merely because it happens to reuse the same words.
      if (
        text.slice(item.start_offset, item.end_offset) === item.quote &&
        (!item.prefix || text.slice(0, item.start_offset).endsWith(item.prefix)) &&
        (!item.suffix || text.slice(item.end_offset).startsWith(item.suffix))
      ) {
        return root;
      }
    }
    return null;
  }

  function applyHighlight(item) {
    var root = highlightRoot(item);
    if (item.deferredRoot) {
      if (root === item.deferredRoot) return false;
      delete item.deferredRoot;
    }
    if (!root) return false;
    var offsets;
    if (item.pendingReplacedIds) {
      offsets = bestOffsets(item, root);
      if (!offsets) return false;
      removeHighlightMarks(item.pendingReplacedIds, root);
      delete item.pendingReplacedIds;
    }
    if (
      root.querySelector(
        '[data-highlight-id="' + String(item.id).replace(/"/g, "") + '"]'
      )
    ) {
      return true;
    }
    offsets = offsets || bestOffsets(item, root);
    if (!offsets) return false;
    var segments = textSegments(
      root,
      offsets.start,
      offsets.end,
      !item.source_key,
      highlightLanguage(item, root)
    );
    if (!segments.length) return false;
    segments.reverse().forEach(function (segment) {
      wrapSegment(segment, item.id);
    });
    return true;
  }

  function applySavedHighlights() {
    var selection = captureSelection(true);
    highlights.forEach(applyHighlight);
    restoreSelectionRange(selection);
  }

  function removeHighlightMarks(ids, root) {
    var selectedIds = ids.map(String);
    Array.from((root || main).querySelectorAll("[data-highlight-id]")).forEach(
      function (mark) {
        if (selectedIds.indexOf(mark.dataset.highlightId) === -1) return;
        var parent = mark.parentNode;
        if (!parent) return;
        while (mark.firstChild) parent.insertBefore(mark.firstChild, mark);
        parent.removeChild(mark);
        parent.normalize();
      }
    );
  }

  function replaceSavedHighlights(items) {
    var selection = captureSelection(true);
    removeHighlightMarks(
      Array.from(main.querySelectorAll("[data-highlight-id]")).map(function (mark) {
        return mark.dataset.highlightId;
      })
    );
    highlights = items;
    applySavedHighlights();
    restoreSelectionRange(selection);
    refreshSelectionCoverage(currentSelection);
    refreshSelectionCoverage(noteSelection);
    rememberSelection();
  }

  function fetchHighlights(mutationErrorMessage) {
    var request = ++highlightsRequest;
    var revision = highlightsRevision;
    var url = new URL(sourceUrl, window.location.origin);
    url.searchParams.set("source_path", sourcePath);
    return fetch(url.toString(), {
      headers: { "X-Requested-With": "fetch" }
    })
      .then(readJson)
      .then(function (data) {
        if (request !== highlightsRequest) return;
        if (revision !== highlightsRevision) return fetchHighlights(mutationErrorMessage);
        if (!Array.isArray(data.highlights)) {
          throw new Error("La réponse du serveur est invalide.");
        }
        replaceSavedHighlights(data.highlights);
      })
      .catch(function () {
        if (request === highlightsRequest) {
          showToast(mutationErrorMessage ||
            "Impossible de charger les surlignages. Actualisez la page pour réessayer.");
        }
      });
  }

  document.addEventListener("heureux:highlights-hidden", function (event) {
    var ids = event.detail.ids.map(String);
    highlightsRevision += 1;
    highlights = highlights.filter(function (item) {
      return ids.indexOf(String(item.id)) === -1;
    });
    removeHighlightMarks(ids);
    refreshSelectionCoverage(currentSelection);
    refreshSelectionCoverage(noteSelection);
    rememberSelection();
    fetchHighlights();
  });

  function deleteHighlight(item) {
    if (!item.delete_url) {
      return Promise.reject(new Error("Ce surlignage ne peut pas être supprimé."));
    }
    return fetch(item.delete_url, {
      method: "POST",
      headers: {
        "X-CSRFToken": csrfToken(),
        "X-Requested-With": "fetch"
      }
    }).then(readJson).then(function (data) {
      if (data.deleted !== true) {
        throw new Error("Ce surlignage n’a pas pu être supprimé.");
      }
      announceAnnotationProgress(data);
      return data;
    });
  }

  function removeHighlights(details) {
    var selectedIds = details.highlightIds.map(String);
    var selectedHighlights = highlights.filter(function (item) {
      return selectedIds.indexOf(String(item.id)) !== -1;
    });
    if (!selectedHighlights.length) return;

    highlightButton.disabled = true;
    // Keep progress snapshots in deletion order so an earlier "active" response
    // cannot arrive after the final "new" state.
    selectedHighlights.reduce(function (pending, item) {
      return pending.then(function (results) {
        return deleteHighlight(item).then(
          function (value) {
            results.push({ status: "fulfilled", value: value });
            return results;
          },
          function (reason) {
            results.push({ status: "rejected", reason: reason });
            return results;
          }
        );
      });
    }, Promise.resolve([]))
      .then(function (results) {
        var removedIds = selectedHighlights.filter(function (item, index) {
          return results[index].status === "fulfilled";
        }).map(function (item) { return String(item.id); });
        highlightsRevision += 1;
        highlights = highlights.filter(function (item) {
          return removedIds.indexOf(String(item.id)) === -1;
        });
        var selection = captureSelection(true);
        removeHighlightMarks(removedIds);
        restoreSelectionRange(selection);
        refreshSelectionCoverage(details);
        refreshSelectionCoverage(currentSelection);
        refreshSelectionCoverage(noteSelection);
        var failed = results.find(function (result) {
          return result.status === "rejected";
        });
        if (failed) {
          showToast(failed.reason.message);
          return fetchHighlights(failed.reason.message);
        }
        details.fullyHighlighted = false;
        details.highlightIds = [];
        details.highlightRevisions = {};
        if (currentSelection === details) {
          updateHighlightButton(details);
          updateTranslateNoteButtons(details);
        }
        showToast("Surlignage supprimé.");
      })
      .finally(function () {
        highlightButton.disabled = false;
      });
  }

  function recordSavedHighlights(items, removedIds, details) {
    highlightsRevision += 1;
    var canApply = selectionSourceIsCurrent(details);
    var selection = canApply ? captureSelection(true) : null;
    var replacedIds = removedIds.map(String).concat(
      items.map(function (item) { return String(item.id); })
    );
    highlights = highlights.filter(function (saved) {
      return replacedIds.indexOf(String(saved.id)) === -1;
    });
    items.forEach(function (item) {
      highlights.push(item);
      if (!canApply) {
        item.deferredRoot = highlightRoot(item);
        item.pendingReplacedIds = removedIds.concat(item.id);
      }
    });
    if (!canApply) return;
    removeHighlightMarks(replacedIds);
    items.forEach(function (item) {
      if (highlightRoot(item) === details.root) applyHighlight(item);
    });
    restoreSelectionRange(selection);
    refreshSelectionCoverage(details);
    refreshSelectionCoverage(currentSelection);
    refreshSelectionCoverage(noteSelection);
  }

  function highlightSelection(details) {
    var selected = details.highlight;
    return createAnnotation("highlight", details, "").then(function (data) {
      var item = {
        id: data.id,
        quote: selected.quote,
        start_offset: selected.start,
        end_offset: selected.end,
        prefix: selected.prefix,
        suffix: selected.suffix,
        source_key: details.sourceKey || "",
        revision: data.revision,
        delete_url: data.delete_url
      };
      recordSavedHighlights([item], data.removed_ids || [], details);
      return item;
    });
  }

  function toggleHighlight() {
    if (highlightButton.disabled) return;
    rememberSelection();
    var details = currentSelection;
    if (!details) return;
    if (details.fullyHighlighted) {
      removeHighlights(details);
      return;
    }
    highlightButton.disabled = true;
    highlightSelection(details)
      .then(function () {
        showToast("Passage surligné.");
        highlightButton.disabled = false;
      })
      .catch(function (error) {
        showToast(error.message);
        highlightButton.disabled = false;
        if (error.status === 409) fetchHighlights(error.message);
      });
  }

  function setupStudyDeck() {
    var deck = document.querySelector("[data-annotation-study]");
    if (!deck) return;
    var cards = Array.from(deck.querySelectorAll("[data-study-card]"));
    var progress = deck.querySelector("[data-study-progress]");
    var progressBar = deck.querySelector("[data-study-progress-bar]");
    var previous = deck.querySelector("[data-study-previous]");
    var next = deck.querySelector("[data-study-next]");
    var restart = deck.querySelector("[data-study-restart]");
    var done = deck.querySelector("[data-study-done]");
    var controls = deck.querySelector("[data-flashcard-controls]");
    var keyboardHint = deck.querySelector("[data-flashcard-keyboard-hint]");
    var summary = deck.querySelector("[data-study-summary]");
    var clearButton = deck.querySelector("[data-study-clear]");
    var clearLabel = deck.querySelector("[data-study-clear-label]");
    var knownCountEl = deck.querySelector("[data-study-known-count]");
    var index = 0;
    var interaction = null;
    var clearingStudy = false;
    var pendingCards = new Set();

    function setCardPending(card, pending) {
      if (pending) pendingCards.add(card);
      else pendingCards.delete(card);
      card.querySelectorAll("[data-study-flag], [data-study-delete], [data-annotation-edit]").forEach(
        function (control) { control.disabled = pending; }
      );
      if (clearButton) clearButton.disabled = clearingStudy || pendingCards.size > 0;
    }
    // Nothing leaves the « À étudier » pack mid-session: the end-of-run
    // button removes the cards the learner ticked off with the card's own
    // « Marquer comme terminé » control.
    function setFlagState(button, pressed) {
      var label = pressed
        ? button.dataset.studyFlagOn
        : button.dataset.studyFlagOff;
      button.setAttribute("aria-pressed", pressed ? "true" : "false");
      button.setAttribute("aria-label", label);
      button.setAttribute("title", label);
      var input = button.form && button.form.elements[button.dataset.studyFlag];
      if (input) input.value = pressed ? "0" : "1";
      var text = button.querySelector("[data-study-flag-label]");
      if (text) text.textContent = label;
    }

    function toggleFlag(button) {
      if (button.disabled) return;
      var card = button.closest("[data-study-card]");
      var field = button.dataset.studyFlag;
      var next = button.getAttribute("aria-pressed") !== "true";
      var feedback = window.HeureuxProgressFeedback?.(button.form);
      var formData = new FormData();
      formData.set(field, next ? "1" : "0");
      setCardPending(card, true);
      fetch(button.dataset.studyFlagUrl, {
        method: "POST",
        headers: {
          "X-CSRFToken": csrfToken(),
          "X-Requested-With": "fetch"
        },
        body: formData,
        credentials: "same-origin"
      })
        .then(readJson)
        .then(function (payload) {
          if (String(payload.id) !== card.dataset.studyId || typeof payload[field] !== "boolean") {
            throw new Error("Impossible de mettre à jour cet élément.");
          }
          var pressed = Boolean(payload[field]);
          setFlagState(button, pressed);
          if (pressed) feedback?.(field === "completed" ? "done" : "review");
          if (!done.classList.contains("hidden")) showDone();
          showToast(
            pressed
              ? button.dataset.studyFlagToastOn
              : button.dataset.studyFlagToastOff
          );
        })
        .catch(function (error) {
          showToast(error.message);
        })
        .finally(function () {
          setCardPending(card, false);
        });
    }

    deck.addEventListener("submit", function (event) {
      var form = event.target.closest("[data-study-action]");
      if (!form) return;
      event.preventDefault();
      var button = form.querySelector("[data-study-flag], [data-study-delete]");
      if (button.matches("[data-study-flag]")) toggleFlag(button);
      else deleteCard(button);
    });

    function removeCard(card) {
      var currentCard = cards[index];
      var hadFocus = card.contains(document.activeElement);
      var wasDone = !done.classList.contains("hidden");
      cards = cards.filter(function (other) {
        return other !== card;
      });
      if (card.parentNode) card.parentNode.removeChild(card);
      if (!cards.length) {
        showDone();
        if (restart) restart.disabled = true;
        if (hadFocus) {
          done.tabIndex = -1;
          done.focus({ preventScroll: true });
        }
        return;
      }
      index = currentCard === card
        ? Math.min(index, cards.length - 1)
        : cards.indexOf(currentCard);
      if (wasDone) {
        showDone();
        return;
      }
      render();
      if (hadFocus) cards[index].focus({ preventScroll: true });
    }

    function deleteCard(button) {
      var card = button.closest("[data-study-card]");
      if (!card || button.disabled || button.dataset.pending === "true") return;
      button.dataset.pending = "true";
      setCardPending(card, true);
      var ask = window.HeureuxConfirm
        ? window.HeureuxConfirm({
            message: button.dataset.studyDeleteConfirm,
            label: "Supprimer",
            tone: "danger"
          })
        : Promise.resolve(
            window.confirm(button.dataset.studyDeleteConfirm)
          );
      ask.then(function (ok) {
        if (!ok) {
          setCardPending(card, false);
          button.focus({ preventScroll: true });
          return;
        }
        button.disabled = true;
        return fetch(button.dataset.studyDeleteUrl, {
          method: "POST",
          headers: {
            "X-CSRFToken": csrfToken(),
            "X-Requested-With": "fetch"
          },
          credentials: "same-origin"
        })
          .then(readJson)
          .then(function (payload) {
            if (String(payload.id) !== card.dataset.studyId || payload.deleted !== true) {
              throw new Error("Impossible de supprimer cet élément.");
            }
            removeCard(card);
            showToast("Élément supprimé.");
          });
      }).catch(function (error) {
        showToast(error.message);
      }).finally(function () {
        delete button.dataset.pending;
        setCardPending(card, false);
        if (card.isConnected && !card.classList.contains("hidden") &&
            document.activeElement === document.body) {
          button.focus({ preventScroll: true });
        }
      });
    }

    function refreshCard(payload) {
      var card = deck.querySelector(
        '[data-study-card][data-study-id="' + payload.id + '"]'
      );
      if (!card) return false;
      card.dataset.annotationEditTitle = payload.title || "";
      card.dataset.annotationEditBody = payload.body || "";
      var titleTemplate = document.createElement("template");
      titleTemplate.innerHTML = payload.title_html;
      if (card.dataset.annotationEditHasQuote !== "1") {
        var frontHeading = card.querySelector("[data-study-front] h2");
        if (payload.title) frontHeading.replaceWith(titleTemplate.content.firstElementChild.cloneNode(true));
        else {
          frontHeading.textContent = "Retrouvez l'idée que vous aviez notée.";
          ["data-read-aloud-text", "data-speech-grant", "data-speech-text"].forEach(function (name) {
            frontHeading.removeAttribute(name);
          });
        }
      }
      var back = card.querySelector("[data-study-back]");
      if (back) {
        var heading = back.querySelector("h2");
        if (payload.title) {
          var updatedHeading = titleTemplate.content.firstElementChild.cloneNode(true);
          if (heading) heading.replaceWith(updatedHeading);
          else {
            var eyebrow = back.querySelector(".eyebrow");
            if (eyebrow && eyebrow.nextSibling) {
              back.insertBefore(updatedHeading, eyebrow.nextSibling);
            } else {
              back.insertBefore(updatedHeading, back.firstChild);
            }
          }
        } else if (heading) {
          heading.remove();
        }
        var body = back.querySelector(".annotation-study__body");
        if (payload.body_html) {
          if (!body) {
            body = document.createElement("div");
            body.className = "annotation-study__body annotation-markdown";
            var source = back.querySelector(".annotation-study__source");
            if (source) back.insertBefore(body, source);
            else back.appendChild(body);
          }
          body.innerHTML = payload.body_html;
        } else if (body) {
          body.remove();
        }
      }
      if (window.HeureuxReadAloud) {
        window.HeureuxReadAloud.refresh(card);
      }
      showToast("Note mise à jour.");
      return true;
    }

    document.addEventListener("heureux:annotation-updated", function (event) {
      if (refreshCard(event.detail)) event.preventDefault();
    });

    function pluralize(count) {
      return count > 1 ? "s" : "";
    }

    function render() {
      var focusedCard = document.activeElement.closest("[data-study-card]");
      cards.forEach(function (card, cardIndex) {
        card.classList.toggle("hidden", cardIndex !== index);
      });
      var card = cards[index];
      if (!card) return;
      interaction.reset();
      previous.disabled = index === 0;
      controls.classList.remove("hidden");
      if (keyboardHint) keyboardHint.classList.remove("hidden");
      done.classList.add("hidden");
      if (focusedCard && focusedCard !== card) {
        card.focus({ preventScroll: true });
      }
      progress.textContent = String(index + 1) + " / " + String(cards.length);
      if (progressBar) {
        progressBar.style.width =
          String(((index + 1) / cards.length) * 100) + "%";
      }
    }

    function knownCards() {
      return cards.filter(function (card) {
        var toggle = card.querySelector('[data-study-flag="completed"]');
        return Boolean(
          toggle && toggle.getAttribute("aria-pressed") === "true"
        );
      });
    }

    function showDone() {
      var hadFocus = cards.some(function (card) {
        return card.contains(document.activeElement);
      }) || controls.contains(document.activeElement);
      cards.forEach(function (card) {
        card.classList.add("hidden");
      });
      controls.classList.add("hidden");
      if (keyboardHint) keyboardHint.classList.add("hidden");
      done.classList.remove("hidden");
      if (window.HeureuxReadAloud) window.HeureuxReadAloud.stop();
      progress.textContent =
        String(cards.length) + " / " + String(cards.length);
      if (progressBar) progressBar.style.width = "100%";
      var known = knownCards().length;
      if (knownCountEl) knownCountEl.textContent = String(known);
      if (clearLabel) {
        clearLabel.textContent = clearingStudy ? "Retrait…" :
          "Retirer " +
          String(known) +
          " élément" +
          pluralize(known) +
          " connu" +
          pluralize(known);
      }
      if (clearButton) {
        clearButton.disabled = clearingStudy || pendingCards.size > 0;
        clearButton.classList.toggle("hidden", known === 0);
      }
      if (restart) restart.disabled = clearingStudy || cards.length === 0;
      if (summary) {
        summary.textContent =
          known > 0
            ? "Vous avez marqué " +
              String(known) +
              " élément" +
              pluralize(known) +
              " comme connu" +
              pluralize(known) +
              "."
            : "Aucun élément marqué « Je le connais » — votre sélection reste inchangée.";
      }
      if (hadFocus && restart && !restart.disabled) {
        restart.focus({ preventScroll: true });
      }
    }

    function goNext() {
      if (index < cards.length - 1) {
        index += 1;
        render();
        return;
      }
      showDone();
    }

    function goPrevious() {
      if (index > 0) {
        index -= 1;
        render();
      }
    }

    if (!window.HeureuxFlashcards) return;
    interaction = window.HeureuxFlashcards.create({
      root: deck,
      getCard: function () { return cards[index] || null; },
      isEnabled: function (action) {
        if (!done.classList.contains("hidden")) return false;
        if (action === "left" || action === "swipe-right") {
          return index > 0;
        }
        return cards.length > 0;
      },
      onLeft: goPrevious,
      onRight: goNext,
      onSwipeLeft: goNext,
      onSwipeRight: goPrevious
    });

    previous.addEventListener("click", goPrevious);
    if (next) next.addEventListener("click", goNext);
    if (clearButton) {
      clearButton.addEventListener("click", function () {
        if (clearButton.disabled) return;
        var toRemove = knownCards();
        if (!toRemove.length) return;
        clearingStudy = true;
        clearButton.disabled = true;
        if (restart) restart.disabled = true;
        if (clearLabel) clearLabel.textContent = "Retrait…";
        Promise.allSettled(
          toRemove.map(function (card) {
            var formData = new FormData();
            formData.set("study_later", "0");
            return fetch(card.dataset.studyToggleUrl, {
              method: "POST",
              headers: {
                "X-CSRFToken": csrfToken(),
                "X-Requested-With": "fetch"
              },
              body: formData,
              credentials: "same-origin"
            }).then(readJson).then(function (payload) {
              if (payload.study_later !== false) {
                throw new Error("Impossible de mettre à jour la sélection.");
              }
            });
          })
        )
          .then(function (results) {
            clearingStudy = false;
            var removed = toRemove.filter(function (card, index) {
              return results[index].status === "fulfilled";
            });
            var removedCount = removed.length;
            removed.forEach(function (card) {
              cards = cards.filter(function (other) {
                return other !== card;
              });
              if (card.parentNode) card.parentNode.removeChild(card);
            });
            if (restart) restart.disabled = cards.length === 0;
            var failed = results.find(function (result) {
              return result.status === "rejected";
            });
            if (failed) {
              showDone();
              showToast(failed.reason.message);
              return;
            }
            clearButton.classList.add("hidden");
            showToast(
              String(removedCount) +
                " élément" +
                pluralize(removedCount) +
                " retiré" +
                pluralize(removedCount) +
                " de « À étudier »."
            );
            if (summary) {
              summary.textContent =
                cards.length > 0
                  ? "Retiré de « À étudier ». Il reste " +
                    String(cards.length) +
                    " élément" +
                    pluralize(cards.length) +
                    " dans votre sélection."
                  : "Votre sélection « À étudier » est maintenant vide.";
            }
          });
      });
    }
    restart.addEventListener("click", function () {
      if (!cards.length) return;
      index = 0;
      render();
    });
    render();
  }

  action.querySelectorAll("button").forEach(function (button) {
    button.addEventListener("pointerdown", function () {
      rememberSelection();
    });
  });
  document.addEventListener("selectionchange", function () {
    window.setTimeout(rememberSelection, 0);
  });
  document.addEventListener("pointerup", rememberSelection);
  noteButton.addEventListener("click", openNotePanel);
  translateNoteButtons.forEach(function (button) {
    button.addEventListener("click", function () {
      saveTranslatedSelectionNote(button === translateNoteButton);
    });
  });
  var translateButton = action.querySelector("[data-translate-selection]");
  if (translateButton) {
    translateButton.addEventListener("click", function () {
      if (!notePanel.classList.contains("hidden")) {
        closeNotePanel(undefined, false);
      }
    });
  }
  if (notePaste) notePaste.addEventListener("click", pasteNote);
  highlightButton.addEventListener("click", toggleHighlight);
  noteSaveClose.addEventListener("click", function () {
    saveNote();
  });
  noteSaveOnly.addEventListener("click", function () {
    saveNote(undefined, false);
  });
  notePasteClose.addEventListener("click", pasteAndCloseNote);
  noteCloseButtons.forEach(function (button) {
    button.addEventListener("click", function () {
      closeNotePanel();
    });
  });
  document.addEventListener("pointerdown", function (event) {
    if (
      !notePanel.classList.contains("hidden") &&
      !notePanel.contains(event.target) &&
      !action.contains(event.target)
    ) {
      closeNotePanel(undefined, false);
    }
  });
  document.addEventListener("keydown", function (event) {
    if (event.key === "Escape" && !notePanel.classList.contains("hidden")) {
      closeNotePanel();
    }
  });

  var observer = new MutationObserver(function () {
    window.clearTimeout(mutationTimer);
    mutationTimer = window.setTimeout(applySavedHighlights, 80);
  });
  observer.observe(main, { childList: true, subtree: true });
  window.addEventListener("pagehide", function () {
    observer.disconnect();
    window.clearTimeout(mutationTimer);
  });
  window.addEventListener("pageshow", function (event) {
    if (!event.persisted) return;
    observer.observe(main, { childList: true, subtree: true });
    fetchHighlights();
  });
  setupStudyDeck();
  if (document.body.dataset.emptyHighlightSource !== sourcePath) fetchHighlights();

  // Lets the translation panel turn a translated passage into a note without
  // duplicating the selection capture logic that lives in this module.
  window.HeureuxNotes = {
    saveTranslatedSelectionNote: saveTranslatedSelectionNote,
    captureSelection: function () {
      rememberSelection();
      return currentSelection && currentSelection.language !== "en" ? currentSelection : null;
    },
    saveSelectionNote: function (quote, body, alsoHighlight, selection) {
      var details = selection === undefined ? currentSelection : selection;
      if (
        !details
        || normalizedContext(details.quote) !== normalizedContext(quote)
      ) {
        return Promise.reject(
          new Error("La sélection n’est plus disponible.")
        );
      }
      return createSelectionNote(details, body, alsoHighlight).then(
        function (result) {
          showSelectionNoteSaved(result);
        }
      );
    }
  };
})();
