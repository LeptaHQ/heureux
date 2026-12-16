/* Heureux — front-end behaviour: navigation, collections, and the review session. */
(function () {
  "use strict";
  var root = document.documentElement;

  function legacyCopy(text) {
    return new Promise(function (resolve, reject) {
      var focused = document.activeElement;
      var selection = window.getSelection();
      var ranges = [];
      for (var index = 0; selection && index < selection.rangeCount; index += 1) {
        ranges.push(selection.getRangeAt(index).cloneRange());
      }
      var input = document.createElement("textarea");
      input.value = text;
      input.setAttribute("readonly", "");
      input.style.position = "fixed";
      input.style.opacity = "0";
      input.style.pointerEvents = "none";
      document.body.appendChild(input);
      try {
        input.select();
        input.setSelectionRange(0, input.value.length);
        if (!document.execCommand("copy")) {
          throw new Error("The browser rejected the copy command.");
        }
        resolve();
      } catch (error) {
        reject(error);
      } finally {
        input.remove();
        if (focused && focused.isConnected) focused.focus({ preventScroll: true });
        if (selection) {
          selection.removeAllRanges();
          ranges.forEach(function (range) { selection.addRange(range); });
        }
      }
    });
  }

  function writeClipboard(text) {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      try {
        return Promise.resolve(navigator.clipboard.writeText(text)).catch(
          function () { return legacyCopy(text); }
        );
      } catch (error) {
        return legacyCopy(text);
      }
    }
    return legacyCopy(text);
  }

  function insertText(textarea, text) {
    var start = textarea.selectionStart;
    var end = textarea.selectionEnd;
    var retainedLength = textarea.value.length - (end - start);
    var available = textarea.maxLength < 0
      ? text.length
      : Math.max(textarea.maxLength - retainedLength, 0);
    var insertion = text.slice(0, available);
    if (!insertion) return 0;
    textarea.value =
      textarea.value.slice(0, start)
      + insertion
      + textarea.value.slice(end);
    var cursor = start + insertion.length;
    textarea.setSelectionRange(cursor, cursor);
    textarea.dispatchEvent(new Event("input", { bubbles: true }));
    return insertion.length;
  }

  var clipboard = {
    insertText: insertText,
    writeText: writeClipboard
  };
  window.HeureuxClipboard = clipboard;

  function currentCsrfToken() {
    var match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
    return match ? decodeURIComponent(match[1]) : "";
  }
  window.HeureuxCsrfToken = currentCsrfToken;

  function syncCsrfTokens(scope) {
    var token = currentCsrfToken();
    if (!token) return;
    (scope || document).querySelectorAll(
      "input[name='csrfmiddlewaretoken']"
    ).forEach(function (input) {
      input.value = token;
    });
  }

  syncCsrfTokens();
  window.addEventListener("pageshow", function () {
    syncCsrfTokens();
  });
  document.addEventListener("submit", function (event) {
    syncCsrfTokens(event.target);
    var githubReturn = event.target.querySelector("[data-github-copilot-next]");
    if (githubReturn) {
      githubReturn.value = location.pathname + location.search + location.hash;
    }
  }, true);

  /* ---------- Collection view toggle ---------- */
  (function () {
    var toggles = Array.from(
      document.querySelectorAll("[data-collection-view-toggle]")
    );
    var collections = document.querySelectorAll("[data-collection-view]");
    if (!toggles.length || !collections.length) return;

    var subjectGroups = Array.from(
      document.querySelectorAll("[data-subject-collection] details[data-t1-table-theme]")
    ).map(function (element) {
      return {
        element: element,
        cards: element.open,
        table: false
      };
    });
    var currentMode = null;

    function scrollActiveCollectionAnchor(revealGroups) {
      var anchorId = window.location.hash.slice(1);
      if (!anchorId) return;
      try { anchorId = decodeURIComponent(anchorId); } catch (e) {}

      document.querySelectorAll(".is-annotation-anchor").forEach(
        function (element) {
          element.classList.remove("is-annotation-anchor");
        }
      );
      // Collection targets use the same DOM nodes in either view mode.
      var target = document.getElementById(anchorId);
      if (!target) return;
      var isSubjectGroup = target.matches(
        "[data-t1-table-theme], [data-subject-family-group]"
      );
      if (isSubjectGroup && revealGroups) {
        var disclosure = target.closest("details");
        while (disclosure) {
          disclosure.open = true;
          disclosure = disclosure.parentElement.closest("details");
        }
      }
      if (target.offsetParent === null) return;

      if (!isSubjectGroup) target.classList.add("is-annotation-anchor");
      window.requestAnimationFrame(function () {
        var heading = target.matches("[data-subject-family-group]")
          ? target.querySelector("th[scope='rowgroup']") : null;
        (heading || target).scrollIntoView({ block: "center" });
      });
    }

    function setCollectionView(mode, persist) {
      var initialView = currentMode === null;
      if (mode !== "cards" && mode !== "table") mode = "cards";
      if (mode !== currentMode) {
        // Remember each view's disclosures without rendering a second collection.
        subjectGroups.forEach(function (group) {
          if (currentMode) group[currentMode] = group.element.open;
          group.element.open = group[mode];
        });
        currentMode = mode;
      }
      root.setAttribute("data-collection-view-mode", mode);
      toggles.forEach(function (toggle) {
        toggle.querySelectorAll("[data-collection-view-option]").forEach(
          function (button) {
            button.setAttribute(
              "aria-pressed",
              button.dataset.collectionViewOption === mode ? "true" : "false"
            );
          }
        );
      });
      if (persist) {
        var preference = root.getAttribute("data-collection-view-preference")
          || "collectionViewMode";
        try { localStorage.setItem(preference, mode); } catch (e) {}
      }
      scrollActiveCollectionAnchor(initialView);
    }

    var initial =
      root.getAttribute("data-collection-view-mode") === "table"
        ? "table"
        : "cards";
    setCollectionView(initial, false);

    toggles.forEach(function (toggle) {
      toggle.addEventListener("click", function (event) {
        var button = event.target.closest("[data-collection-view-option]");
        if (!button || !toggle.contains(button)) return;
        setCollectionView(button.dataset.collectionViewOption, true);
      });
    });
    window.addEventListener("hashchange", function () {
      scrollActiveCollectionAnchor(true);
    });
  })();

  /* ---------- Vocabulary recall ---------- */
  (function () {
    function setupRecall(controls) {
      var catalog = document.getElementById(
        controls.getAttribute("data-recall-controls")
      );
      if (!catalog) return;

    var buttons = Array.from(
      controls.querySelectorAll("[data-recall-column]")
    );
    var interactiveSelector =
      "a, button, input, select, textarea, [contenteditable='true']";
    var activeColumn = "";

    function currentCells() {
      return Array.from(catalog.querySelectorAll("[data-recall-cell]"));
    }

    function cellColumns(cell) {
      return (cell.dataset.recallCell || "").match(/\S+/g) || [];
    }

    function isActiveCell(cell) {
      return cellColumns(cell).includes(activeColumn);
    }

    function buttonForColumn(column) {
      return (
        buttons.find(function (button) {
          return button.dataset.recallColumn === column;
        }) || null
      );
    }

    function columnLabel(column) {
      var button = buttonForColumn(column);
      return button ? button.dataset.recallLabel : "le contenu";
    }

    function entryCells(cell) {
      var entry = cell.dataset.recallEntry;
      if (!entry) return [cell];
      return currentCells().filter(function (candidate) {
        return candidate.dataset.recallEntry === entry;
      });
    }

    function entryText(cell) {
      var values = [];
      entryCells(cell).forEach(function (candidate) {
        var content = candidate.querySelector("[data-recall-content]");
        var value = (content || candidate).textContent.trim();
        if (value && !values.includes(value)) values.push(value);
      });
      var value = values.join(" — ");
      return value.length > 180 ? value.slice(0, 177) + "…" : value;
    }

    function setContentHidden(cell, hidden) {
      var content = cell.querySelector("[data-recall-content]");
      if (!content) return;
      content.toggleAttribute("inert", hidden);
      if (hidden) {
        content.setAttribute("aria-hidden", "true");
      } else {
        content.removeAttribute("aria-hidden");
      }
    }

    function syncCell(cell) {
      var interactive = isActiveCell(cell);
      var revealed =
        interactive &&
        entryCells(cell).some(function (candidate) {
          return candidate.classList.contains("is-revealed");
        });

      cell.classList.toggle("is-recall-target", interactive);
      cell.classList.toggle("is-revealed", revealed);
      if (!interactive) {
        cell.removeAttribute("role");
        cell.removeAttribute("tabindex");
        cell.removeAttribute("aria-pressed");
        cell.removeAttribute("aria-label");
        cell.removeAttribute("title");
        setContentHidden(cell, false);
        return;
      }

      cell.setAttribute("role", "button");
      cell.setAttribute("tabindex", "0");
      cell.setAttribute("aria-pressed", revealed ? "true" : "false");
      cell.setAttribute(
        "aria-label",
        revealed
          ? "Masquer " + columnLabel(activeColumn) + " : " + entryText(cell)
          : "Révéler " + columnLabel(activeColumn) + " de cette fiche"
      );
      cell.setAttribute(
        "title",
        revealed ? "Cliquer pour masquer" : "Cliquer pour révéler"
      );
      setContentHidden(cell, !revealed);
    }

    function syncRecallMode() {
      var cells = currentCells();
      var availableColumns = new Set(cells.flatMap(cellColumns));

      if (activeColumn && !availableColumns.has(activeColumn) &&
          !catalog.matches("[data-annotation-list]")) {
        activeColumn = "";
      }
      if (activeColumn) {
        catalog.setAttribute("data-recall-column", activeColumn);
      } else {
        catalog.removeAttribute("data-recall-column");
      }

      buttons.forEach(function (button) {
        var column = button.dataset.recallColumn;
        var available = availableColumns.has(column);
        var active = available && column === activeColumn;
        var label = button.dataset.recallLabel;
        button.hidden = !available;
        button.setAttribute("aria-pressed", active ? "true" : "false");
        button.setAttribute("aria-label", "Flouter " + label);
        button.title = (active ? "Afficher " : "Flouter ") + label;
      });
      controls.hidden = !buttons.some(function (button) {
        return !button.hidden;
      });
      cells.forEach(syncCell);
      if (window.HeureuxReadAloud) {
        window.HeureuxReadAloud.refresh(catalog);
      }
    }

    function setRecallColumn(column) {
      activeColumn = column === activeColumn ? "" : column;
      currentCells().forEach(function (cell) {
        cell.classList.remove("is-revealed");
      });
      syncRecallMode();
    }

    function hasInteractiveOrigin(target, cell) {
      if (!target || !target.closest) return false;
      var control = target.closest(interactiveSelector);
      return Boolean(control && control !== cell && cell.contains(control));
    }

    function toggleCell(cell) {
      if (!isActiveCell(cell)) return;
      var reveal = !cell.classList.contains("is-revealed");
      entryCells(cell).forEach(function (candidate) {
        candidate.classList.toggle("is-revealed", reveal);
      });
      syncRecallMode();
    }

    buttons.forEach(function (button) {
      button.addEventListener("click", function () {
        setRecallColumn(button.dataset.recallColumn);
      });
    });
    catalog.addEventListener("click", function (event) {
      var cell = event.target.closest("[data-recall-cell]");
      if (!cell || !catalog.contains(cell)) return;
      if (hasInteractiveOrigin(event.target, cell)) return;
      var selection = window.getSelection();
      if (selection && !selection.isCollapsed) return;
      toggleCell(cell);
    });
    catalog.addEventListener("keydown", function (event) {
      if (event.key !== "Enter" && event.key !== " ") return;
      var cell = event.target.closest("[data-recall-cell]");
      if (!cell || !catalog.contains(cell)) return;
      if (hasInteractiveOrigin(event.target, cell)) return;
      event.preventDefault();
      toggleCell(cell);
    });

      syncRecallMode();
      new MutationObserver(syncRecallMode).observe(catalog, {
        childList: true,
        subtree: true,
      });
    }

    document
      .querySelectorAll("[data-recall-controls]")
      .forEach(setupRecall);
  })();

  /* ---------- Active Notes scope ---------- */
  (function () {
    var scopeNav = document.querySelector(".notes-scope-nav");
    if (scopeNav) {
      var activeScope = scopeNav.querySelector(".is-active");
      if (activeScope) {
        window.requestAnimationFrame(function () {
          var navBox = scopeNav.getBoundingClientRect();
          var activeBox = activeScope.getBoundingClientRect();
          if (
            activeBox.left >= navBox.left &&
            activeBox.right <= navBox.right
          ) {
            return;
          }

          var target = scopeNav.scrollLeft + activeBox.left - navBox.left -
            (navBox.width - activeBox.width) / 2;
          scopeNav.scrollTo({
            left: Math.max(0, target),
            behavior: "auto"
          });
        });
      }
    }

    var mobileScope = document.querySelector(".notes-mobile-scope");
    if (!mobileScope) return;
    mobileScope.addEventListener("toggle", function () {
      if (!mobileScope.open) return;
      var activeMobileScope = mobileScope.querySelector(
        ".notes-mobile-scope__menu .is-active"
      );
      if (!activeMobileScope) return;
      window.requestAnimationFrame(function () {
        activeMobileScope.scrollIntoView({
          block: "nearest",
          behavior: "auto"
        });
      });
    });
  })();

  /* ---------- Nested subject-table sorting ---------- */
  (function () {
    var tables = Array.from(
      document.querySelectorAll("[data-nested-sort-table]")
    );
    if (!tables.length) return;

    var collator = new Intl.Collator("fr", {
      sensitivity: "base",
      numeric: true,
    });

    function subjectText(row) {
      var link = row.querySelector(".subject-table-row-link");
      return (link ? link.textContent : row.textContent).trim();
    }

    function accessibleSortLabel(button) {
      var label = button.dataset.sortLabel;
      if (button.dataset.sortCompactLabel) {
        label += " (" + button.dataset.sortCompactLabel + ")";
      }
      return label;
    }

    function progressRank(row) {
      var status = row.querySelector(
        "[data-subject-progress-status], [data-writing-sujet-progress-status], " +
        "[data-vocabulary-progress-status]"
      );
      if (!status) return 0;
      if (status.classList.contains("progress-status--done")) return 2;
      if (status.classList.contains("progress-status--active")) return 1;
      return 0;
    }

    function resetButton(button) {
      delete button.dataset.sortDirection;
      button.closest("th").setAttribute("aria-sort", "none");
      button.querySelector(".t1-table__sort-indicator").textContent = "↕";
      button.setAttribute(
        "aria-label",
        "Trier par " + accessibleSortLabel(button).toLowerCase()
      );
    }

    tables.forEach(function (table) {
      var groups = Array.from(table.tBodies, function (body) {
        return {body: body, rows: Array.from(body.querySelectorAll(":scope > [data-nested-sort-row]"))};
      });
      var buttons = Array.from(
        table.querySelectorAll("[data-nested-table-sort]")
      );
      if (!buttons.length || !groups.some(function (group) { return group.rows.length > 1; })) return;

      var originalOrder = new Map();
      groups.forEach(function (group) {
        group.rows.forEach(function (row, index) { originalOrder.set(row, index); });
      });

      buttons.forEach(function (button) {
        resetButton(button);
        button.addEventListener("click", function () {
          var current = button.dataset.sortDirection;
          var firstDirection = button.dataset.sortFirstDirection;
          var direction = !current
            ? firstDirection
            : current === firstDirection
              ? firstDirection === "ascending"
                ? "descending"
                : "ascending"
              : null;
          applySort(direction);
        });
        table.addEventListener("heureux:subject-rows-changed", function () {
          if (button.dataset.nestedTableSort === "progress" && button.dataset.sortDirection) {
            applySort(button.dataset.sortDirection);
          }
        });
        function applySort(direction) {
          var multiplier = direction === "ascending" ? 1 : -1;
          var key = button.dataset.nestedTableSort;

          function compare(left, right) {
            if (!direction) {
              return originalOrder.get(left) - originalOrder.get(right);
            }
            var subjectComparison = collator.compare(
              subjectText(left),
              subjectText(right)
            );
            if (key === "subject" && subjectComparison) {
              return multiplier * subjectComparison;
            }
            if (key === "progress") {
              var progressComparison =
                progressRank(left) - progressRank(right);
              if (progressComparison) {
                return multiplier * progressComparison;
              }
              if (subjectComparison) return subjectComparison;
            }
            return originalOrder.get(left) - originalOrder.get(right);
          }

          buttons.forEach(resetButton);
          if (direction) {
            button.dataset.sortDirection = direction;
            button.closest("th").setAttribute("aria-sort", direction);
            button.querySelector(".t1-table__sort-indicator").textContent =
              direction === "ascending" ? "↑" : "↓";
            button.setAttribute(
              "aria-label",
              accessibleSortLabel(button)
                + " : tri "
                + (direction === "ascending" ? "croissant" : "décroissant")
            );
          }

          groups.forEach(function (group) {
            var current = Array.from(group.body.querySelectorAll(":scope > [data-nested-sort-row]"));
            var sorted = current.slice().sort(compare);
            var next = current[0];
            sorted.forEach(function (row) {
              if (row === next) next = next.nextElementSibling;
              else group.body.insertBefore(row, next);
            });
          });
        }
      });
    });
  })();

  /* ---------- Form dialogs ---------- */
  (function () {
    var dialogs = Array.from(document.querySelectorAll(".form-dialog"));
    if (!dialogs.length) return;

    function openDialog(dialog, trigger) {
      if (!dialog || dialog.open) return;
      dialog._returnFocus = trigger || document.activeElement;
      if (typeof dialog.showModal === "function") {
        dialog.showModal();
      } else {
        dialog.setAttribute("open", "");
      }
      window.requestAnimationFrame(function () {
        var firstField = dialog.querySelector("input:not([type='hidden']), textarea");
        if (firstField) firstField.focus();
      });
    }

    function closeDialog(dialog) {
      if (!dialog || !dialog.open || dialog.dataset.pending === "true") return;
      if (typeof dialog.close === "function") {
        dialog.close();
      } else {
        dialog.removeAttribute("open");
      }
    }

    document.querySelectorAll("[data-dialog-open]").forEach(function (trigger) {
      trigger.addEventListener("click", function () {
        var returnFocus = trigger;
        if (trigger.closest("[data-nav-more]")) {
          setNavOpen(false, false);
          returnFocus = mobileNavQuery.matches ? toggle : utilityMenu.querySelector("summary");
        }
        openDialog(document.getElementById(trigger.dataset.dialogOpen), returnFocus);
      });
    });

    dialogs.forEach(function (dialog) {
      dialog.addEventListener("cancel", function (event) {
        if (dialog.dataset.pending === "true") event.preventDefault();
      });
      dialog.querySelectorAll("[data-dialog-close]").forEach(function (button) {
        button.addEventListener("click", function () {
          closeDialog(dialog);
        });
      });
      dialog.addEventListener("click", function (event) {
        if (event.target === dialog) closeDialog(dialog);
      });
      dialog.addEventListener("close", function () {
        if (
          dialog._returnFocus &&
          dialog._returnFocus.isConnected
        ) {
          dialog._returnFocus.focus();
        }
      });
    });

    var createDialog = document.getElementById("note-create-dialog");
    var createForm = createDialog
      ? createDialog.querySelector(".form-dialog__form")
      : null;
    var createBody = createForm
      ? createForm.querySelector("textarea[name='body']")
      : null;
    var createSubmit = createForm
      ? createForm.querySelector("button[type='submit']")
      : null;
    var createPasteClose = createForm
      ? createForm.querySelector("[data-note-dialog-paste-close]")
      : null;
    var createPasteStatus = createForm
      ? createForm.querySelector("[data-note-dialog-paste-status]")
      : null;
    var createPasteOperation = 0;
    var createError = createForm && createForm.querySelector("[data-annotation-create-error]");

    function setCreatePending(pending) {
      createDialog.dataset.pending = pending ? "true" : "false";
      createForm.setAttribute("aria-busy", pending ? "true" : "false");
      createDialog.querySelectorAll("button, select").forEach(function (field) {
        field.disabled = pending;
      });
      createForm.querySelectorAll("input:not([type='hidden']), textarea").forEach(function (field) {
        field.readOnly = pending;
      });
    }

    if (createForm && window.fetch) {
      createForm.addEventListener("submit", function (event) {
        if (!window.HeureuxAnnotationList) return;
        event.preventDefault();
        if (createDialog.dataset.pending === "true") return;
        var body = new FormData(createForm);
        setCreatePending(true);
        createError.hidden = true;
        window.HeureuxAnnotationList.mutate(function () {
          return fetch(createForm.action, {
            method: "POST",
            body: body,
            credentials: "same-origin",
            headers: { "Accept": "application/json", "X-Requested-With": "fetch" }
          }).then(function (response) {
            return response.json().catch(function () {
              throw new Error("Impossible de lire la réponse d’enregistrement.");
            }).then(function (payload) {
              if (!response.ok) {
                var errors = Object.values(payload.errors || {}).flat();
                throw new Error(errors.join(" ") || payload.error || "Impossible de créer cette note.");
              }
              if (payload.created !== true || !payload.id || typeof payload.scope_label !== "string") {
                throw new Error("La réponse du serveur est incomplète.");
              }
              return payload;
            });
          });
        }).then(function (payload) {
          setCreatePending(false);
          createForm.reset();
          closeDialog(createDialog);
          window.HeureuxAnnotationList.notify(
            payload.refreshError || "Note enregistrée · " + payload.scope_label + "."
          );
        }).catch(function (error) {
          createError.textContent = error.message || "Impossible de créer cette note.";
          createError.hidden = false;
          setCreatePasteStatus("", false);
        }).finally(function () {
          setCreatePending(false);
        });
      });
    }

    function setCreatePasteStatus(message, isError) {
      if (!createPasteStatus) return;
      createPasteStatus.textContent = message || "";
      createPasteStatus.hidden = !message;
      createPasteStatus.classList.toggle("is-error", Boolean(isError));
    }

    function resetCreatePasteState() {
      createPasteOperation += 1;
      createPasteClose.disabled = false;
      createSubmit.disabled = false;
      setCreatePasteStatus("", false);
    }

    if (
      createForm &&
      createBody &&
      createSubmit &&
      createPasteClose &&
      createPasteStatus
    ) {
      createDialog.addEventListener("close", resetCreatePasteState);
      createPasteClose.addEventListener("click", function () {
        if (createPasteClose.disabled) return;
        if (!navigator.clipboard || !navigator.clipboard.readText) {
          setCreatePasteStatus(
            "Collage automatique indisponible. Utilisez ⌘V ou Ctrl+V.",
            true
          );
          createBody.focus({ preventScroll: true });
          return;
        }

        var operation = ++createPasteOperation;
        createPasteClose.disabled = true;
        createSubmit.disabled = true;
        setCreatePasteStatus("Lecture du presse-papiers…", false);
        Promise.resolve()
          .then(function () {
            return navigator.clipboard.readText();
          })
          .then(function (text) {
            if (
              !createDialog.open ||
              operation !== createPasteOperation
            ) {
              return;
            }
            if (!text) {
              throw new Error("Le presse-papiers est vide.");
            }
            var inserted = clipboard.insertText(createBody, text);
            if (!inserted) {
              throw new Error(
                "La note a atteint sa longueur maximale."
              );
            }
            setCreatePasteStatus(
              inserted < text.length
                ? "Texte collé jusqu’à la limite. Enregistrement…"
                : "Texte collé. Enregistrement…",
              false
            );
            createForm.requestSubmit(createSubmit);
          })
          .catch(function (error) {
            if (
              !createDialog.open ||
              operation !== createPasteOperation
            ) {
              return;
            }
            createPasteClose.disabled = false;
            createSubmit.disabled = false;
            var knownMessages = [
              "Le presse-papiers est vide.",
              "La note a atteint sa longueur maximale.",
            ];
            setCreatePasteStatus(
              error && knownMessages.includes(error.message)
                ? error.message
                : "Impossible d’accéder au presse-papiers. "
                  + "Utilisez ⌘V ou Ctrl+V.",
              true
            );
            createBody.focus({ preventScroll: true });
          });
      });
    }

    var editDialog = document.getElementById("note-edit-dialog");
    var editForm = editDialog
      ? editDialog.querySelector("[data-annotation-edit-form]")
      : null;
    var editError = editDialog
      ? editDialog.querySelector("[data-annotation-edit-error]")
      : null;
    function setEditError(message) {
      if (!editError) return;
      editError.textContent = message || "";
      editError.hidden = !message;
    }
    function setEditPending(pending) {
      editDialog.dataset.pending = pending ? "true" : "false";
      editForm.setAttribute("aria-busy", pending ? "true" : "false");
      editDialog.querySelectorAll("button").forEach(function (button) {
        button.disabled = pending;
      });
      editForm.querySelectorAll("input:not([type='hidden']), textarea").forEach(
        function (field) { field.readOnly = pending; }
      );
    }
    document.addEventListener("click", function (event) {
      var button = event.target.closest("[data-annotation-edit]");
      if (!button) return;
      if (!editDialog || !editForm) return;
      if (editDialog.open || editDialog.dataset.pending === "true") return;
      var annotationId = button.dataset.annotationEdit;
      var source = Array.from(
        document.querySelectorAll("[data-annotation-edit-source]")
      ).find(function (candidate) {
        return candidate.dataset.annotationEditSource === annotationId;
      });
      if (!source) return;
      editForm.action = button.dataset.annotationUpdateUrl;
      editForm.dataset.annotationId = annotationId;
      editForm.querySelector("[data-annotation-edit-title]").value =
        source.dataset.annotationEditTitle || "";
      editForm.querySelector("[data-annotation-edit-body]").value =
        source.dataset.annotationEditBody || "";
      editForm.dataset.annotationHasQuote =
        source.dataset.annotationEditHasQuote || "0";
      setEditError("");
      openDialog(editDialog, button);
    });
    if (editForm && window.fetch) {
      editForm.addEventListener("submit", function (event) {
        event.preventDefault();
        if (editDialog.dataset.pending === "true") return;
        var bodyInput = editForm.querySelector("[data-annotation-edit-body]");
        if (
          !bodyInput.value.trim()
          && editForm.dataset.annotationHasQuote !== "1"
        ) {
          setEditError("Corrigez la note avant de l'enregistrer.");
          bodyInput.focus({ preventScroll: true });
          return;
        }
        setEditPending(true);
        setEditError("");
        var save = function () { return fetch(editForm.action, {
          method: "POST",
          body: new FormData(editForm),
          credentials: "same-origin",
          headers: {
            "Accept": "application/json",
            "X-Requested-With": "fetch"
          }
        })
          .then(function (response) {
            return response.json().then(
              function (payload) {
                return { response: response, payload: payload };
              },
              function () {
                throw new Error(
                  "Impossible de lire la réponse d’enregistrement."
                );
              }
            );
          })
          .then(function (result) {
            if (!result.response.ok) {
              throw new Error(
                result.payload.error ||
                "Impossible d’enregistrer cette note."
              );
            }
            if (!result.payload.redirect_url ||
                String(result.payload.id) !== editForm.dataset.annotationId ||
                !["title", "body", "body_html", "title_html"].every(function (field) {
                  return typeof result.payload[field] === "string";
                })) {
              throw new Error("La réponse d’enregistrement est incomplète.");
            }
            return result.payload;
          });
        };
        var controller = window.HeureuxAnnotationList;
        (controller ? controller.mutate(save, true) : save())
          .then(function (payload) {
            if (controller) {
              setEditPending(false);
              closeDialog(editDialog);
              controller.notify(payload.refreshError || "Note mise à jour.");
              return;
            }
            // Let an in-page view (the study deck) refresh just this card so
            // a save never reloads away from the learner's place in the queue.
            var handled = document.dispatchEvent(
              new CustomEvent("heureux:annotation-updated", {
                cancelable: true,
                detail: payload
              })
            ) === false;
            if (handled) {
              setEditPending(false);
              closeDialog(editDialog);
              return;
            }
            var target = new URL(
              payload.redirect_url,
              window.location.origin
            );
            if (
              target.pathname === window.location.pathname &&
              target.search === window.location.search
            ) {
              window.location.hash = target.hash;
              window.location.reload();
            } else {
              window.location.assign(target.href);
            }
          })
          .catch(function (error) {
            setEditError(error.message);
          })
          .finally(function () {
            setEditPending(false);
          });
      });
    }

    dialogs.forEach(function (dialog) {
      if (dialog.hasAttribute("data-dialog-open-on-load")) {
        openDialog(dialog);
      }
    });
  })();

  /* ---------- Mobile nav ---------- */
  var toggle = document.querySelector("[data-nav-toggle]");
  var links = document.querySelector("[data-nav-links]");
  var utilityMenu = document.querySelector("[data-nav-more]");
  var mobileNavQuery = window.matchMedia("(max-width: 760px)");

  function setNavOpen(open, returnFocus) {
    if (!toggle || !links) return;
    links.classList.toggle("is-open", open);
    toggle.setAttribute("aria-expanded", open ? "true" : "false");
    toggle.setAttribute("aria-label", open ? "Fermer le menu" : "Ouvrir le menu");
    root.classList.toggle("nav-open", open && mobileNavQuery.matches);
    if (!open && utilityMenu) utilityMenu.removeAttribute("open");
    if (!open && returnFocus) toggle.focus();
  }

  if (toggle && links) {
    toggle.addEventListener("click", function () {
      setNavOpen(!links.classList.contains("is-open"), false);
    });
    links.querySelectorAll("a").forEach(function (link) {
      link.addEventListener("click", function () {
        setNavOpen(false, false);
      });
    });
  }

  if (utilityMenu) {
    utilityMenu.addEventListener("toggle", function () {
      if (utilityMenu.open && mobileNavQuery.matches) {
        window.setTimeout(function () {
          utilityMenu.scrollIntoView({ block: "nearest" });
        }, 0);
      }
    });
  }

  document.addEventListener("click", function (event) {
    if (utilityMenu && !utilityMenu.contains(event.target)) {
      utilityMenu.removeAttribute("open");
    }
    if (
      toggle &&
      links &&
      links.classList.contains("is-open") &&
      !links.contains(event.target) &&
      !toggle.contains(event.target)
    ) {
      setNavOpen(false, false);
    } else if (
      links &&
      links.classList.contains("is-open") &&
      event.target === links
    ) {
      setNavOpen(false, false);
    }
  });

  document.addEventListener("keydown", function (event) {
    if (event.key !== "Escape") return;
    if (links && links.classList.contains("is-open")) {
      setNavOpen(false, true);
    } else if (utilityMenu && utilityMenu.open) {
      utilityMenu.removeAttribute("open");
      utilityMenu.querySelector("summary").focus();
    }
  });

  function closeNavAboveMobile() {
    if (!mobileNavQuery.matches) setNavOpen(false, false);
  }

  if (mobileNavQuery.addEventListener) {
    mobileNavQuery.addEventListener("change", closeNavAboveMobile);
  } else {
    mobileNavQuery.addListener(closeNavAboveMobile);
  }

  /* ---------- Subject vocabulary search ---------- */
  (function () {
    var input = document.querySelector("[data-subject-vocabulary-search]");
    var directory = document.querySelector("[data-subject-vocabulary-directory]");
    if (!input || !directory) return;

    var groups = Array.from(directory.querySelectorAll("[data-subject-theme]"));
    var rows = Array.from(directory.querySelectorAll("[data-subject-vocabulary-row]"));
    var status = document.querySelector("[data-subject-vocabulary-status]");
    var empty = document.querySelector("[data-subject-vocabulary-empty]");
    var searching = false;

    function normalized(value) {
      return value
        .normalize("NFD")
        .replace(/[\u0300-\u036f]/g, "")
        .toLowerCase()
        .trim();
    }

    function updateDirectory() {
      var query = normalized(input.value);
      if (query && !searching) {
        groups.forEach(function (group) {
          group.dataset.wasOpen = group.open ? "true" : "false";
        });
      }

      var visibleCount = 0;
      groups.forEach(function (group) {
        var groupRows = Array.from(
          group.querySelectorAll("[data-subject-vocabulary-row]")
        );
        var groupCount = 0;
        groupRows.forEach(function (row) {
          var matches = !query || normalized(row.textContent).includes(query);
          row.hidden = !matches;
          if (matches) {
            groupCount += 1;
            visibleCount += 1;
          }
        });
        group.hidden = groupCount === 0;
        if (query && groupCount) group.open = true;
      });

      if (!query && searching) {
        groups.forEach(function (group) {
          group.hidden = false;
          group.open = group.dataset.wasOpen === "true";
          delete group.dataset.wasOpen;
        });
      }
      searching = Boolean(query);

      if (status) {
        if (query) {
          var plural = visibleCount === 1 ? "" : "s";
          status.textContent =
            visibleCount + " sujet" + plural + " trouvé" + plural;
        } else {
          status.textContent = rows.length + " sujets";
        }
      }
      if (empty) empty.hidden = visibleCount !== 0;
    }

    input.addEventListener("input", updateDirectory);
  })();

  /* ---------- Confirmation dialog ---------- */
  var openConfirm = function (opts) {
    opts = opts || {};
    return Promise.resolve(
      window.confirm(opts.message || "Confirmer cette action ?")
    );
  };
  (function () {
    var dialog = document.querySelector("[data-confirm-dialog]");
    var canUseDialog = dialog && typeof dialog.showModal === "function";
    var messageEl = dialog && dialog.querySelector("[data-confirm-message]");
    var acceptBtn = dialog && dialog.querySelector("[data-confirm-accept]");
    var cancelBtn = dialog && dialog.querySelector("[data-confirm-cancel]");
    var titleEl = dialog && dialog.querySelector("#app-confirm-title");

    if (canUseDialog) {
      openConfirm = function (opts) {
        opts = opts || {};
        return new Promise(function (resolve) {
          if (messageEl) {
            messageEl.textContent =
              opts.message || "Confirmer cette action ?";
          }
          if (acceptBtn) {
            var label = opts.label || "Confirmer";
            var danger = opts.tone !== "safe";
            var iconName = danger ? "danger" : opts.icon === "download" ? "download" : "safe";
            acceptBtn.setAttribute("aria-label", label);
            acceptBtn.title = label;
            acceptBtn.classList.toggle("confirm-dialog__action--danger", danger);
            acceptBtn.querySelectorAll("[data-confirm-icon]").forEach(function (icon) {
              icon.toggleAttribute("hidden", icon.getAttribute("data-confirm-icon") !== iconName);
            });
          }
          if (cancelBtn) cancelBtn.hidden = !!opts.notice;
          if (titleEl) titleEl.textContent = opts.title || "Êtes-vous sûr\u00a0?";
          var settled = false;
          function cleanup() {
            if (acceptBtn) acceptBtn.removeEventListener("click", onAccept);
            dialog.removeEventListener("close", onClose);
          }
          function onAccept() {
            if (settled) return;
            settled = true;
            cleanup();
            if (dialog.open) dialog.close();
            resolve(true);
          }
          function onClose() {
            if (settled) return;
            settled = true;
            cleanup();
            resolve(false);
          }
          if (acceptBtn) acceptBtn.addEventListener("click", onAccept);
          dialog.addEventListener("close", onClose);
          dialog._returnFocus = document.activeElement;
          dialog.showModal();
          window.requestAnimationFrame(function () {
            if (acceptBtn) acceptBtn.focus();
          });
        });
      };
    }

    Array.from(document.querySelectorAll("form[data-confirm]")).forEach(
      function (form) {
        if (form.closest("[data-annotation-list]")) return;
        form.addEventListener("submit", function (event) {
          if (form.dataset.confirmed === "1") {
            form.removeAttribute("data-confirmed");
            return;
          }
          event.preventDefault();
          openConfirm({
            message: form.dataset.confirm,
            label: form.dataset.confirmLabel,
            tone: form.dataset.confirmTone,
          }).then(function (ok) {
            if (!ok) return;
            form.dataset.confirmed = "1";
            if (typeof form.requestSubmit === "function") {
              form.requestSubmit();
            } else {
              form.submit();
            }
          });
        });
      }
    );
  })();

  document.querySelectorAll("[data-auto-submit]").forEach(function (control) {
    control.addEventListener("change", function () {
      var form = control.form;
      if (!form) return;
      if (typeof form.requestSubmit === "function") {
        form.requestSubmit();
      } else {
        form.submit();
      }
    });
  });

  /* ---------- Custom select (accessible listbox) ---------- */
  (function () {
    var selects = Array.from(
      document.querySelectorAll("select[data-custom-select]")
    );
    if (!selects.length) return;
    var uid = 0;

    selects.forEach(function (select) {
      if (select.dataset.customSelectReady === "1") return;
      select.dataset.customSelectReady = "1";
      uid += 1;
      var base = "custom-select-" + uid;
      var options = Array.from(select.options);

      var wrapper = document.createElement("div");
      wrapper.className = "custom-select";

      var button = document.createElement("button");
      button.type = "button";
      button.className = "custom-select__button";
      button.setAttribute("aria-haspopup", "listbox");
      button.setAttribute("aria-expanded", "false");
      button.id = base + "-button";
      var labelIds = select.getAttribute("aria-labelledby") || "";
      var labels = Array.from(select.labels || []);
      if (!labelIds) {
        labelIds = labels.map(function (label, index) {
          if (!label.id) label.id = base + "-label-" + index;
          return label.id;
        }).join(" ");
      }
      var valueEl = document.createElement("span");
      valueEl.className = "custom-select__value";
      valueEl.id = base + "-value";
      if (labelIds) {
        button.setAttribute("aria-labelledby", labelIds + " " + valueEl.id);
      } else if (select.getAttribute("aria-label")) {
        button.setAttribute("aria-label", select.getAttribute("aria-label"));
      }
      var chevron = document.createElement("span");
      chevron.className = "custom-select__chevron";
      chevron.setAttribute("aria-hidden", "true");
      chevron.innerHTML =
        '<svg viewBox="0 0 24 24" focusable="false"><path d="m6 9 6 6 6-6"></path></svg>';
      button.appendChild(valueEl);
      button.appendChild(chevron);

      var list = document.createElement("ul");
      list.className = "custom-select__list";
      list.setAttribute("role", "listbox");
      if (labelIds) {
        list.setAttribute("aria-labelledby", labelIds);
      } else if (select.getAttribute("aria-label")) {
        list.setAttribute("aria-label", select.getAttribute("aria-label"));
      }
      list.id = base + "-list";
      list.tabIndex = -1;
      list.hidden = true;
      button.setAttribute("aria-controls", list.id);

      var groups = new Map();
      var optionEls = options.map(function (option, optionIndex) {
        var parent = list;
        var group = option.parentElement;
        if (group.tagName === "OPTGROUP") {
          if (!groups.has(group)) {
            var groupEl = document.createElement("li");
            groupEl.className = "custom-select__group";
            groupEl.setAttribute("role", "group");
            groupEl.setAttribute("aria-label", group.label);
            var heading = document.createElement("span");
            heading.className = "custom-select__group-label";
            heading.setAttribute("aria-hidden", "true");
            heading.textContent = group.label;
            var groupList = document.createElement("ul");
            groupList.className = "custom-select__group-options";
            groupList.setAttribute("role", "presentation");
            groupEl.appendChild(heading);
            groupEl.appendChild(groupList);
            list.appendChild(groupEl);
            groups.set(group, groupList);
          }
          parent = groups.get(group);
        }
        var item = document.createElement("li");
        item.className = "custom-select__option";
        item.setAttribute("role", "option");
        item.id = base + "-option-" + optionIndex;
        item.dataset.value = option.value;
        item.textContent = option.textContent;
        item.setAttribute(
          "aria-selected",
          option.selected ? "true" : "false"
        );
        parent.appendChild(item);
        return item;
      });

      select.classList.add("custom-select__native");
      select.setAttribute("tabindex", "-1");
      select.setAttribute("aria-hidden", "true");
      select.parentNode.insertBefore(wrapper, select);
      wrapper.appendChild(select);
      wrapper.appendChild(button);
      wrapper.appendChild(list);
      labels.forEach(function (label) {
        if (label.htmlFor && label.htmlFor === select.id) label.htmlFor = button.id;
      });

      var activeIndex = Math.max(0, select.selectedIndex);

      function syncButton() {
        var selected = options[select.selectedIndex] || options[0];
        valueEl.textContent = selected
          ? selected.dataset.shortLabel || selected.textContent
          : "";
      }

      function syncSelection() {
        optionEls.forEach(function (item, itemIndex) {
          item.setAttribute(
            "aria-selected",
            itemIndex === select.selectedIndex ? "true" : "false"
          );
        });
        syncButton();
      }

      function setActive(nextIndex) {
        activeIndex = Math.max(0, Math.min(nextIndex, optionEls.length - 1));
        optionEls.forEach(function (item, itemIndex) {
          item.classList.toggle(
            "is-active",
            itemIndex === activeIndex
          );
        });
        var current = optionEls[activeIndex];
        if (current) {
          list.setAttribute("aria-activedescendant", current.id);
          current.scrollIntoView({ block: "nearest" });
        }
      }

      function openList() {
        if (!list.hidden) return;
        list.hidden = false;
        wrapper.classList.add("is-open");
        button.setAttribute("aria-expanded", "true");
        setActive(select.selectedIndex);
        list.focus();
      }

      function closeList(focusButton) {
        if (list.hidden) return;
        list.hidden = true;
        wrapper.classList.remove("is-open");
        button.setAttribute("aria-expanded", "false");
        if (focusButton) button.focus();
      }

      function choose(optionIndex) {
        var option = options[optionIndex];
        if (!option) return;
        var changed = select.selectedIndex !== optionIndex;
        select.selectedIndex = optionIndex;
        syncSelection();
        closeList(true);
        if (changed) {
          select.dispatchEvent(new Event("change", { bubbles: true }));
        }
      }

      button.addEventListener("click", function () {
        if (list.hidden) {
          openList();
        } else {
          closeList(true);
        }
      });

      button.addEventListener("keydown", function (event) {
        if (
          event.key === "ArrowDown" ||
          event.key === "ArrowUp" ||
          event.key === "Enter" ||
          event.key === " "
        ) {
          event.preventDefault();
          openList();
        }
      });

      list.addEventListener("keydown", function (event) {
        if (event.key === "ArrowDown") {
          event.preventDefault();
          setActive(activeIndex + 1);
        } else if (event.key === "ArrowUp") {
          event.preventDefault();
          setActive(activeIndex - 1);
        } else if (event.key === "Home") {
          event.preventDefault();
          setActive(0);
        } else if (event.key === "End") {
          event.preventDefault();
          setActive(optionEls.length - 1);
        } else if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          choose(activeIndex);
        } else if (event.key === "Escape") {
          event.preventDefault();
          closeList(true);
        } else if (event.key === "Tab") {
          // Continue native tab order from the trigger, not a hidden listbox.
          closeList(true);
        }
      });

      optionEls.forEach(function (item, optionIndex) {
        item.addEventListener("click", function () {
          choose(optionIndex);
        });
        item.addEventListener("mousemove", function () {
          setActive(optionIndex);
        });
      });

      document.addEventListener("click", function (event) {
        if (!wrapper.contains(event.target)) closeList(false);
      });

      if (select.hasAttribute("data-subject-select")) {
        var currentIndex = options.findIndex(function (option) {
          return option.defaultSelected;
        });
        function restoreSubjectSelection() {
          select.selectedIndex = currentIndex;
          closeList(false);
          syncSelection();
          setActive(currentIndex);
        }
        select.addEventListener("change", function () {
          var destination = select.value;
          restoreSubjectSelection();
          window.location.assign(destination);
        });
        window.addEventListener("pageshow", restoreSubjectSelection);
        restoreSubjectSelection();
      }

      syncButton();
    });
  })();

  /* ---------- In-place note & highlight actions ---------- */
  (function () {
    var list = document.querySelector("[data-annotation-list], [data-annotation-search-results]");
    if (!list || !window.fetch) return;

    var searchResults = list.hasAttribute("data-annotation-search-results");
    var status = list.dataset.status || ""; // "", "todo", "done", "study"
    var panelKind =
      list.dataset.activeTab === "highlights" ? "highlights" : "notes";
    var toast = document.querySelector("[data-annotation-toast]");
    var toastTimer = null;
    var pendingItems = new Set();
    var pendingWrites = 0;
    var revision = 0;
    var refreshing = false;
    var refreshWaiters = [];
    var replacedItems = new Set();

    var STUDY_LABEL = { on: "Retirer de l’étude", off: "Ajouter à étudier" };
    var DONE_LABEL = {
      on: "Marquer comme à faire",
      off: "Marquer comme terminé",
    };

    function flashToast(message) {
      if (!toast) return;
      window.clearTimeout(toastTimer);
      toast.textContent = message;
      toast.classList.remove("hidden");
      toastTimer = window.setTimeout(function () {
        toast.classList.add("hidden");
      }, 2200);
    }

    function itemNode(id) {
      return list.querySelector('[data-annotation-item="' + id + '"]');
    }

    function readNumber(el) {
      var value = parseInt((el.textContent || "").replace(/[^0-9]/g, ""), 10);
      return isNaN(value) ? 0 : value;
    }

    function adjustCount(el, delta) {
      if (!el) return;
      el.textContent = Math.max(0, readNumber(el) + delta);
    }

    function heroEl(name) {
      return document.querySelector('[data-hero-count="' + name + '"]');
    }
    function tabCount(name) {
      return document.querySelector('[data-tab-count="' + name + '"]');
    }

    function bumpHero(name, delta) {
      var el = heroEl(name);
      if (!el) return;
      var next = Math.max(0, readNumber(el) + delta);
      el.textContent = next;
      if (name === "study") {
        var queueCount = list.querySelector("[data-study-queue-count]");
        if (queueCount) {
          queueCount.textContent = next;
          queueCount.closest("a").hidden = next === 0;
        }
      }
      if (name === "notes" || name === "highlights") {
        var span = el.parentNode;
        if (!span) return;
        while (el.nextSibling) span.removeChild(el.nextSibling);
        var word = name === "notes" ? "note" : "surlignage";
        span.appendChild(
          document.createTextNode(" " + word + (next === 1 ? "" : "s"))
        );
      }
    }

    function postForm(form) {
      return fetch(form.action, {
        method: "POST",
        headers: {
          "Accept": "application/json",
          "X-Requested-With": "fetch"
        },
        body: new FormData(form),
        credentials: "same-origin",
      }).then(function (response) {
        return response.json().catch(function () {
          throw new Error("La réponse du serveur est inattendue.");
        }).then(function (data) {
          if (!response.ok) {
            throw new Error(
              (data && data.error) || "Impossible d’enregistrer cette action."
            );
          }
          var action = form.dataset.annotationAction;
          var field = action === "pin" ? "is_pinned" :
            action === "study" ? "study_later" : "completed";
          if (
            !data || String(data.id) !== form.dataset.annotationId ||
            (action === "delete" ? data.deleted !== true : typeof data[field] !== "boolean")
          ) {
            throw new Error("La réponse du serveur est incomplète.");
          }
          return data;
        });
      });
    }

    function setButtonBusy(form, busy) {
      var id = form.dataset.annotationId;
      if (busy) form._hadFocus = form.contains(document.activeElement);
      if (busy) pendingItems.add(id);
      else pendingItems.delete(id);
      list.setAttribute("aria-busy", pendingItems.size ? "true" : "false");
      form.dataset.pending = busy ? "true" : "false";
      var node = itemNode(id);
      if (node) {
        node.querySelectorAll("form[data-annotation-action] button, [data-annotation-edit]").forEach(
          function (control) { control.disabled = busy; }
        );
        if (!busy && form._hadFocus && document.activeElement === document.body) {
          var action = node.querySelector('[data-annotation-action="' +
            form.dataset.annotationAction + '"] button');
          if (action) action.focus({ preventScroll: true });
        }
      }
    }

    function recountSection(section) {
      if (!section) return;
      var items = section.querySelectorAll("[data-annotation-item]");
      if (!items.length) {
        section.remove();
        return;
      }
      var countEl = section.querySelector(".notes-date-section__count");
      if (countEl) countEl.textContent = items.length;
    }

    function refreshEmptyState() {
      if (list.querySelector("[data-annotation-item]")) return;
      var panel = list.querySelector(".notes-tab-panel");
      var section = panel && panel.querySelector(".annotations-section");
      var sections = list.querySelector(".notes-date-sections");
      if (sections) sections.remove();
      var toolbar = list.querySelector(".collection-view-toolbar");
      if (toolbar) toolbar.style.display = "none";
      if (section && !section.querySelector(".empty, .notes-empty-hint")) {
        var empty = document.createElement("div");
        if (panelKind === "notes") {
          empty.className = "empty annotation-empty";
          var paragraph = document.createElement("p");
          paragraph.textContent =
            "Aucune note ici. Écrivez-en une ou sélectionnez du texte " +
            "ailleurs dans l'application.";
          empty.appendChild(paragraph);
        } else {
          empty.className = "notes-empty-hint";
          empty.textContent =
            "Sélectionnez un passage, puis choisissez l'icône de surlignage.";
        }
        section.appendChild(empty);
      }
    }

    function detachItem(id) {
      if (searchResults || list.dataset.paginated === "true") return;
      var node = itemNode(id);
      if (node) {
        var section = node.closest(".notes-date-section");
        node.remove();
        recountSection(section);
      }
      refreshEmptyState();
    }

    function removeFromView(id) {
      bumpHero(panelKind, -1);
      adjustCount(tabCount(panelKind), -1);
      return detachItem(id);
    }

    function refreshPage() {
      return fetch(window.location.href, {
        headers: { "Accept": "text/html", "X-Requested-With": "fetch" },
        credentials: "same-origin",
        cache: "no-store",
      }).then(function (response) {
        if (!response.ok) throw new Error("Unable to refresh notes.");
        return response.text().then(function (html) {
          var page = new DOMParser().parseFromString(html, "text/html");
          var fresh = page.querySelector(searchResults
            ? "[data-annotation-search-results]" : "[data-annotation-list]");
          var sectionSelector = searchResults ? ".annotations-grid" : ".annotations-section";
          var section = list.querySelector(sectionSelector);
          var freshSection = fresh && fresh.querySelector(sectionSelector);
          var pager = list.querySelector("[data-annotation-pagination]");
          var freshPager = fresh && fresh.querySelector("[data-annotation-pagination]");
          if (!freshSection || !section || (!searchResults && (!pager || !freshPager))) {
            throw new Error("Incomplete notes page.");
          }
          return { page: page, fresh: fresh, section: section, freshSection: freshSection,
            pager: pager, freshPager: freshPager, url: response.url };
        });
      });
    }

    function applyPage(result) {
      var page = result.page, fresh = result.fresh, section = result.section;
      var freshSection = result.freshSection, pager = result.pager, freshPager = result.freshPager;
      var scrollX = window.scrollX;
      var scrollY = window.scrollY;
      var focused = document.activeElement;
      var focusedItem = focused.closest("[data-annotation-item]");
      var focusedAction = focused.closest("[data-annotation-action]");
      var replacementFocus = null;
      var anchor = Array.from(list.querySelectorAll("[data-annotation-item]"))
        .find(function (node) {
          return !replacedItems.has(node.dataset.annotationItem) &&
            node.getBoundingClientRect().bottom > 0 &&
            freshSection.querySelector('[data-annotation-item="' + node.dataset.annotationItem + '"]');
        });
      var anchorTop = anchor ? anchor.getBoundingClientRect().top : null;
      // Reuse surviving cards: individual reveals and focused controls
      // belong to the learner, not to the refreshed server slice.
      freshSection.querySelectorAll("[data-annotation-item]").forEach(function (node) {
        var existing = itemNode(node.dataset.annotationItem);
        if (!existing) return;
        if (!replacedItems.has(node.dataset.annotationItem)) {
          node.replaceWith(existing);
          return;
        }
        existing.querySelectorAll("[data-recall-cell].is-revealed").forEach(function (cell) {
          node.querySelectorAll('[data-recall-entry="' + cell.dataset.recallEntry + '"]').forEach(
            function (updated) { updated.classList.add("is-revealed"); }
          );
        });
        if (focusedItem === existing && focusedAction) {
          replacementFocus = node.querySelector(
            '[data-annotation-action="' + focusedAction.dataset.annotationAction + '"] button'
          );
        }
      });
      section.replaceChildren.apply(section, Array.from(freshSection.childNodes));
      if (pager) pager.replaceChildren.apply(pager, Array.from(freshPager.childNodes));
      list.dataset.paginated = fresh.dataset.paginated;
      if (searchResults) {
        ["[data-annotation-result-count]", "[data-annotation-result-limit]"].forEach(function (selector) {
          var current = list.querySelector(selector), updated = fresh.querySelector(selector);
          current.textContent = updated.textContent;
          current.hidden = updated.hidden;
        });
      }
      ["notes", "highlights", "study"].forEach(function (name) {
        var count = heroEl(name);
        var updated = page.querySelector('[data-hero-count="' + name + '"]');
        if (count && updated) count.parentNode.innerHTML = updated.parentNode.innerHTML;
        var tab = tabCount(name);
        var freshTab = fresh.querySelector('[data-tab-count="' + name + '"]');
        if (tab && freshTab) tab.textContent = freshTab.textContent;
      });
      document.querySelectorAll("[data-scope-count]").forEach(function (count) {
        var updated = page.querySelector(
          '[data-scope-count="' + count.dataset.scopeCount + '"]'
        );
        if (updated) count.textContent = updated.textContent;
      });
      [".notes-toolbar__action--flashcards", ".notes-toolbar__action--study"].forEach(
        function (selector) {
          var link = list.querySelector(selector);
          var updated = fresh.querySelector(selector);
          if (!link || !updated) return;
          link.href = updated.href;
          link.hidden = updated.hidden;
          var count = link.querySelector("[data-study-queue-count]");
          var updatedCount = updated.querySelector("[data-study-queue-count]");
          if (count && updatedCount) count.textContent = updatedCount.textContent;
        }
      );
      var toolbar = list.querySelector(".collection-view-toolbar");
      if (toolbar) toolbar.style.display = itemNodeCount() ? "" : "none";
      var target = new URL(result.url);
      var hash = window.location.hash;
      target.hash = hash && document.getElementById(hash.slice(1)) ? hash : "";
      window.history.replaceState(window.history.state, "", target.href);
      list.querySelectorAll('input[name="next"]').forEach(function (input) {
        input.value = target.pathname + target.search;
      });
      if (anchor && anchor.isConnected) {
        scrollY += anchor.getBoundingClientRect().top - anchorTop;
      }
      if (focused !== document.body && focused.isConnected) focused.focus({ preventScroll: true });
      else if (replacementFocus) replacementFocus.focus({ preventScroll: true });
      window.scrollTo(scrollX, scrollY);
    }

    function itemNodeCount() {
      return list.querySelectorAll("[data-annotation-item]").length;
    }

    // Coalesce completed writes, and never install an older page over a newer
    // action. Dialogs and search fields live outside the replaced result slice.
    function flushRefresh() {
      if (pendingWrites || refreshing || !refreshWaiters.length) return;
      refreshing = true;
      var startedAt = revision;
      refreshPage().then(function (result) {
        if (startedAt !== revision || pendingWrites) return;
        applyPage(result);
        replacedItems.clear();
        refreshWaiters.splice(0).forEach(function (resolve) { resolve(""); });
      }).catch(function () {
        if (startedAt !== revision || pendingWrites) return;
        refreshWaiters.splice(0).forEach(function (resolve) {
          resolve("Action enregistrée, mais la liste n’a pas pu être actualisée. " +
            "Actualisez la page pour afficher les derniers résultats.");
        });
      }).finally(function () {
        refreshing = false;
        flushRefresh();
      });
    }

    function mutate(save, replaceItem) {
      pendingWrites += 1;
      revision += 1;
      return Promise.resolve().then(save).then(function (payload) {
        if (replaceItem) replacedItems.add(String(payload.id));
        pendingWrites -= 1;
        return new Promise(function (resolve) {
          refreshWaiters.push(function (message) {
            payload.refreshError = message;
            resolve(payload);
          });
          flushRefresh();
        });
      }, function (error) {
        pendingWrites -= 1;
        flushRefresh();
        throw error;
      });
    }

    window.HeureuxAnnotationList = { mutate: mutate, notify: flashToast };
    var viewToolbar = list.querySelector(".collection-view-toolbar");
    if (viewToolbar && !itemNodeCount()) viewToolbar.style.display = "none";

    function badgeText(type, annKind) {
      if (type === "study") return "À étudier";
      return annKind === "highlight" ? "Terminé" : "Terminée";
    }

    function setBadge(node, type, on, annKind) {
      var container = node.querySelector(".annotation-card__head");
      if (!container) return;
      var cls =
        type === "study" ? "annotation-card__study" : "annotation-card__done";
      var existing = container.querySelector("." + cls);
      if (on && !existing) {
        var span = document.createElement("span");
        span.className = cls;
        span.textContent = badgeText(type, annKind);
        var before =
          type === "study"
            ? container.querySelector(".annotation-card__done") ||
              container.querySelector("time")
            : container.querySelector("time");
        container.insertBefore(span, before || null);
      } else if (!on && existing) {
        existing.remove();
      }
    }

    function updateToggleForm(node, action, active, labels) {
      var form = node.querySelector(
        'form[data-annotation-action="' + action + '"]'
      );
      if (!form) return;
      var field = action === "study" ? "study_later" : "completed";
      var input = form.querySelector('input[name="' + field + '"]');
      if (input) input.value = active ? "0" : "1";
      var button = form.querySelector("button");
      if (button) {
        var label = active ? labels.on : labels.off;
        button.setAttribute("aria-pressed", active ? "true" : "false");
        button.setAttribute("aria-label", label);
        button.setAttribute("title", label);
        var sr = button.querySelector(".sr-only");
        if (sr) sr.textContent = label;
      }
    }

    function handleStudy(id, studyLater) {
      var node = itemNode(id);
      if (!node) return;
      var wasStudy = node.querySelector('form[data-annotation-action="study"] button')
        .getAttribute("aria-pressed") === "true";
      bumpHero("study", Number(studyLater) - Number(wasStudy));
      updateToggleForm(node, "study", studyLater, STUDY_LABEL);
      setBadge(node, "study", studyLater, node.dataset.annotationKind);
      if (
        (status === "study" && !studyLater) ||
        (status === "todo" && studyLater)
      ) {
        return removeFromView(id);
      }
    }

    function handleComplete(id, completed) {
      var node = itemNode(id);
      if (!node) return;
      updateToggleForm(node, "complete", completed, DONE_LABEL);
      setBadge(node, "done", completed, node.dataset.annotationKind);
      if (
        (status === "todo" && completed) ||
        (status === "done" && !completed)
      ) {
        return removeFromView(id);
      }
    }

    function handleDelete(id, data) {
      bumpHero(panelKind, -1);
      adjustCount(tabCount(panelKind), -1);
      if (data && data.scope) {
        document.querySelectorAll(
          '[data-scope-count="' + data.scope + '"]'
        ).forEach(function (count) { adjustCount(count, -1); });
      }
      if (data && data.was_study) bumpHero("study", -1);
      flashToast(
        panelKind === "highlights" ? "Surlignage supprimé." : "Note supprimée."
      );
      return detachItem(id);
    }

    function runToggle(form, action) {
      var id = form.dataset.annotationId;
      setButtonBusy(form, true);
      mutate(function () {
        return postForm(form).then(function (data) {
          if (action === "study") {
            handleStudy(id, data.study_later);
          } else if (action === "complete") {
            handleComplete(id, data.completed);
          }
          return data;
        });
      }, action === "pin")
        .then(function (data) {
          if (data.refreshError) flashToast(data.refreshError);
        })
        .catch(function (error) {
          flashToast(error.message || "Impossible d’enregistrer cette action.");
        })
        .finally(function () {
          setButtonBusy(form, false);
        });
    }

    function runDelete(form) {
      setButtonBusy(form, true);
      mutate(function () {
        return postForm(form).then(function (data) {
          handleDelete(form.dataset.annotationId, data);
          return data;
        });
      })
        .then(function (data) {
          if (data.refreshError) flashToast(data.refreshError);
        })
        .catch(function (error) {
          flashToast(error.message || "Impossible de supprimer cette note.");
        })
        .finally(function () {
          setButtonBusy(form, false);
        });
    }

    list.addEventListener("submit", function (event) {
      var form = event.target.closest("form[data-annotation-action]");
      if (!form || !list.contains(form)) return;
      event.preventDefault();
      if (pendingItems.has(form.dataset.annotationId) || form.dataset.pending === "true") return;
      if (form.dataset.annotationAction === "delete") {
        setButtonBusy(form, true);
        openConfirm({
          message: form.dataset.confirm,
          label: form.dataset.confirmLabel,
          tone: form.dataset.confirmTone,
        }).then(function (ok) {
          if (ok) runDelete(form);
          else setButtonBusy(form, false);
        });
      } else {
        runToggle(form, form.dataset.annotationAction);
      }
    });
  })();

  /* ---------- Connection status and actions that need the server ---------- */
  var localShell = document.body.hasAttribute("data-offline-shell");
  var badge = document.querySelector("[data-offline-badge]");
  var connectionLabel = document.querySelector("[data-connection-label]");
  var connectionNotice = document.querySelector("[data-connection-notice]");
  var noticeTimer;
  // A failed navigation can return the local shell even on connected Wi-Fi.
  var connected = !localShell && navigator.onLine;

  function connectionChanged(event) {
    if (event) connected = event.type === "online";
    if (badge) badge.hidden = connected;
    if (connectionLabel) connectionLabel.textContent = connected ? (localShell ? "En ligne" : "Connecté") : "Hors ligne";
    if (connectionNotice) connectionNotice.classList.add("hidden");
  }

  function notifyConnection(message) {
    if (!connectionNotice) return;
    window.clearTimeout(noticeTimer);
    connectionNotice.textContent = message || "Une connexion Internet est nécessaire pour cette action.";
    connectionNotice.classList.remove("hidden");
    noticeTimer = window.setTimeout(function () { connectionNotice.classList.add("hidden"); }, 4500);
  }

  window.HeureuxConnection = {
    get online() { return connected && navigator.onLine; },
    notify: notifyConnection
  };
  connectionChanged();
  window.addEventListener("online", connectionChanged);
  window.addEventListener("offline", connectionChanged);
  window.addEventListener("pageshow", function (event) {
    if (event.persisted && !localShell) {
      connected = navigator.onLine;
      connectionChanged();
    }
  });

  document.addEventListener("click", function (event) {
    var control = event.target.closest("a, button");
    if (!control) return;
    var online = window.HeureuxConnection.online;
    var message;
    if (control.matches("[data-note-selection], [data-highlight-selection], [data-translate-note-selection], " +
        "[data-translate-note-only-selection], [data-translation-note], [data-translation-note-only]") &&
        (!online || localShell || document.querySelector("[data-offline-reading]:not([hidden])"))) {
      message = "Ouvrez la fiche en ligne pour enregistrer des notes ou des surlignages.";
    } else if (online) {
      return;
    } else if (control.matches("[data-eo3-prepare], [data-timed-download], [data-eo3-series-toggle]:not([aria-pressed=true])")) {
      message = "Une connexion Internet est nécessaire pour obtenir un nouvel audio.";
    } else if (control.matches("[data-translation-fallback], [data-translation-deepl]")) {
      message = "Une connexion Internet est nécessaire pour ouvrir ce traducteur.";
    } else if (!localShell && control.matches("a[href]") && control.origin === location.origin &&
               control.pathname !== location.pathname && control.pathname !== "/" &&
               control.pathname !== badge.pathname && !control.pathname.startsWith("/expression/")) {
      message = "Cet espace nécessite une connexion Internet.";
    } else {
      return;
    }
    event.preventDefault();
    event.stopImmediatePropagation();
    notifyConnection(message);
  }, true);

  document.addEventListener("submit", function (event) {
    if (event.defaultPrevented || window.HeureuxConnection.online) return;
    if (event.target.method === "dialog" || event.target.matches("[data-offline-access]")) return;
    event.preventDefault();
    notifyConnection();
  });

  /* ---------- Service worker (PWA) ---------- */
  if (!localShell && "serviceWorker" in navigator) {
    var updateBanner = document.querySelector("[data-pwa-update-banner]");
    var updateButton = document.querySelector("[data-pwa-update]");
    var waitingRegistration = null;
    var reloadingForUpdate = false;
    var reloadOnControllerChange = false;
    var currentController = navigator.serviceWorker.controller;
    var updateMessage = updateBanner && updateBanner.querySelector("span");
    var updateTimer = null;
    var updateAttempt = 0;
    var updateDeadline = 0;

    function readyWorkerUpdate(message) {
      updateAttempt += 1;
      window.clearTimeout(updateTimer);
      updateDeadline = 0;
      reloadOnControllerChange = false;
      if (updateButton) {
        updateButton.disabled = false;
        updateButton.removeAttribute("aria-busy");
      }
      if (updateMessage) updateMessage.textContent = message;
      if (updateBanner) updateBanner.classList.remove("hidden");
    }

    function reloadWorkerUpdate() {
      if (reloadingForUpdate) return;
      reloadingForUpdate = true;
      updateAttempt += 1;
      window.clearTimeout(updateTimer);
      window.location.reload();
    }

    function showWorkerUpdate(registration) {
      if (!navigator.serviceWorker.controller || !registration.waiting) return;
      waitingRegistration = registration;
      if (!reloadOnControllerChange) readyWorkerUpdate("Une nouvelle version de Heureux est prête.");
    }

    function recoverWorkerUpdate() {
      if (!reloadingForUpdate && updateDeadline && Date.now() >= updateDeadline) {
        readyWorkerUpdate("La mise à jour prend du temps. Vous pouvez réessayer.");
      }
    }

    if (updateButton) {
      updateButton.addEventListener("click", function () {
        if (reloadingForUpdate) return;
        var attempt = ++updateAttempt;
        updateButton.disabled = true;
        updateButton.setAttribute("aria-busy", "true");
        if (updateMessage) updateMessage.textContent = "Mise à jour en cours…";
        reloadOnControllerChange = true;
        updateDeadline = Date.now() + 15000;
        window.clearTimeout(updateTimer);
        updateTimer = window.setTimeout(function () {
          if (attempt === updateAttempt) {
            readyWorkerUpdate("La mise à jour prend du temps. Vous pouvez réessayer.");
          }
        }, 15000);
        Promise.resolve().then(function () {
          return navigator.serviceWorker.getRegistration
            ? navigator.serviceWorker.getRegistration() : waitingRegistration;
        }).then(function (fresh) {
          if (attempt !== updateAttempt || reloadingForUpdate) return;
          waitingRegistration = fresh || null;
          var worker = fresh && fresh.waiting;
          if (!worker || worker.state !== "installed") {
            reloadWorkerUpdate();
            return;
          }
          worker.postMessage({ type: "SKIP_WAITING" });
        }).catch(function (error) {
          if (attempt !== updateAttempt || reloadingForUpdate) return;
          readyWorkerUpdate("La mise à jour n’a pas abouti. Vous pouvez réessayer.");
          console.warn("Mise à jour de Heureux indisponible.", error);
        });
      });
    }
    navigator.serviceWorker.addEventListener("controllerchange", function () {
      var controller = navigator.serviceWorker.controller;
      if (!controller || controller === currentController) return;
      var wasControlled = Boolean(currentController);
      currentController = controller;
      if (reloadOnControllerChange) {
        reloadWorkerUpdate();
      } else if (wasControlled && !reloadingForUpdate) {
        readyWorkerUpdate("La nouvelle version est active. Rechargez pour l’utiliser.");
      }
    });
    window.addEventListener("focus", recoverWorkerUpdate);
    window.addEventListener("pageshow", recoverWorkerUpdate);
    document.addEventListener("visibilitychange", function () {
      if (!document.hidden) recoverWorkerUpdate();
    });
    window.addEventListener("load", function () {
      navigator.serviceWorker.register("/sw.js", { updateViaCache: "none" })
        .then(function (registration) {
          showWorkerUpdate(registration);
          registration.addEventListener("updatefound", function () {
            var worker = registration.installing;
            if (!worker) return;
            worker.addEventListener("statechange", function () {
              if (worker.state === "installed") {
                showWorkerUpdate(registration);
              }
            });
          });
          registration.update().catch(function (error) {
            console.warn("Vérification des mises à jour indisponible.", error);
          });
        })
        .catch(function (error) {
          console.warn("Service worker de Heureux indisponible.", error);
        });
    });
  }

  /* ---------- Install prompt (PWA) ---------- */
  (function () {
    var installBtn = document.querySelector("[data-install-app]");
    if (!installBtn) return;
    function isStandalone() {
      return window.matchMedia("(display-mode: standalone)").matches ||
        navigator.standalone === true;
    }
    function isIOS() {
      return /iphone|ipad|ipod/i.test(navigator.userAgent) ||
        (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
    }
    if (isStandalone()) { return; } // already installed — nothing to offer

    var deferred = null;
    window.addEventListener("beforeinstallprompt", function (e) {
      e.preventDefault();
      deferred = e;
      installBtn.hidden = false;
    });
    window.addEventListener("appinstalled", function () {
      deferred = null;
      installBtn.hidden = true;
    });
    installBtn.addEventListener("click", function () {
      if (deferred) {
        deferred.prompt();
        deferred.userChoice.then(function () {
          deferred = null;
          installBtn.hidden = true;
        });
      } else if (isIOS()) {
        alert("Pour installer Heureux : appuyez sur le bouton Partager, puis « Sur l'écran d'accueil ».");
      }
    });
    // iOS Safari never fires beforeinstallprompt — surface manual instructions.
    if (isIOS()) { installBtn.hidden = false; }
  })();

  var frenchSpeech = window.HeureuxFrenchSpeech;
  // Exposed so other bundles reuse the styled dialog instead of window.confirm.
  window.HeureuxConfirm = function (opts) {
    return openConfirm(opts);
  };

  /* ---------- CO French audio ---------- */
  (function () {
    var readers = Array.from(
      document.querySelectorAll("[data-co-audio-reader]")
    );
    if (!readers.length) return;

    var narrator = window.HeureuxNarrator;
    var active = null;
    var playbackId = 0;

    function setStatus(reader, message) {
      var status = reader.querySelector("[data-co-audio-status]");
      if (status) status.textContent = message;
    }

    function setButtonLabel(button, label) {
      var node = button.querySelector("[data-co-audio-button-label]");
      if (node) node.textContent = label;
    }

    var PLAY_ICON = '<path d="M9 7.5 L17 12 L9 16.5 Z"></path>';
    var PAUSE_ICON =
      '<rect x="8.6" y="7" width="2.6" height="10" rx="1"></rect>' +
      '<rect x="12.8" y="7" width="2.6" height="10" rx="1"></rect>';

    function setButtonIcon(button, kind) {
      var svg = button.querySelector("svg");
      if (svg) svg.innerHTML = kind === "pause" ? PAUSE_ICON : PLAY_ICON;
    }

    function resetReader(reader, message) {
      reader.classList.remove("is-playing", "is-paused");
      reader.querySelectorAll("[data-co-audio-play]").forEach(function (button) {
        setButtonLabel(button, button.dataset.coAudioName === "question"
          ? "Question"
          : "Dialogue");
        setButtonIcon(button, "play");
        button.classList.remove("is-active");
        button.setAttribute("aria-pressed", "false");
        button.setAttribute(
          "aria-label",
          "Écouter " + (button.dataset.coAudioName === "question"
            ? "la question"
            : "le dialogue") + " en français"
        );
      });
      var stop = reader.querySelector("[data-co-audio-stop]");
      if (stop) stop.disabled = true;
      setStatus(reader, message || readyVoiceStatus());
    }

    function cancelPlayback(message) {
      var previous = active;
      active = null;
      playbackId += 1;
      if (previous && previous.handle) previous.handle.stop();
      if (previous) resetReader(previous.reader, message);
    }

    function refreshVoiceStatus() {
      frenchSpeech.refreshVoices();
      readers.forEach(function (reader) {
        if (!active || active.reader !== reader) {
          setStatus(reader, readyVoiceStatus());
        }
      });
    }

    function readyVoiceStatus() {
      var voice = frenchSpeech.preferredVoice();
      return "Voix du navigateur ou de l’appareil" + (voice ? " · " + voice.name : "");
    }

    function finishPlayback(message) {
      if (!active) return;
      var reader = active.reader;
      active = null;
      resetReader(reader, message || "Lecture terminée · cliquez pour réécouter");
    }

    function startPlayback(reader, button) {
      var target = button.dataset.coAudioTarget;
      var textNode = reader.querySelector(
        '[data-co-audio-text="' + target + '"]'
      );
      var chunks = frenchSpeech.chunks(textNode ? textNode.textContent : "");
      if (!chunks.length) {
        setStatus(reader, "Aucun texte français à lire.");
        return;
      }

      cancelPlayback();
      frenchSpeech.refreshVoices();
      var rateControl = reader.querySelector("[data-co-audio-rate]");
      var rate = rateControl ? parseFloat(rateControl.value) : 0.85;
      var id = playbackId + 1;
      playbackId = id;
      active = {
        id: id,
        reader: reader,
        button: button,
        chunks: chunks,
        index: 0,
        rate: rate,
        state: "playing",
        utteranceId: 0
      };

      reader.classList.add("is-playing");
      button.classList.add("is-active");
      button.setAttribute("aria-pressed", "true");
      button.setAttribute(
        "aria-label",
        "Mettre en pause " + (target === "question"
          ? "la question"
          : "le dialogue")
      );
      setButtonLabel(button, "Pause");
      setButtonIcon(button, "pause");
      var stop = reader.querySelector("[data-co-audio-stop]");
      if (stop) stop.disabled = false;
      setStatus(
        reader,
        "Lecture de " + (target === "question" ? "la question" : "du dialogue")
          + " en français…"
      );
      var item = active;
      item.handle = narrator.start({
        source: "comprehension-audio", text: textNode.textContent, nodes: [textNode], rate: rate,
        onstate: function (value) {
          active = item;
          item.state = value;
          button.setAttribute("aria-pressed", ["playing", "paused", "ready", "loading"].indexOf(value) !== -1 ? "true" : "false");
          reader.classList.toggle("is-playing", value === "playing");
          reader.classList.toggle("is-paused", value === "paused");
          setButtonLabel(button, value === "playing" ? "Pause" : (value === "loading" ? "Chargement…" : "Reprendre"));
          setButtonIcon(button, value === "playing" ? "pause" : "play");
          button.setAttribute("aria-label", value === "playing" ? "Mettre la lecture en pause" : "Reprendre la lecture");
        },
        onstatus: function (text) { if (active === item) setStatus(reader, text); },
        onend: function () { if (active === item) finishPlayback(); },
        onerror: function () {
          if (active === item) finishPlayback(reader.querySelector("[data-co-audio-status]").textContent);
        },
        onstop: function () { if (active === item) cancelPlayback("Lecture arrêtée."); }
      });
    }

    function pausePlayback() {
      if (!active || active.state !== "playing") return;
      active.handle.pause();
    }

    function resumePlayback() {
      if (!active || !active.handle) return;
      active.handle.resume();
    }

    if (!narrator || !narrator.supported) {
      readers.forEach(function (reader) {
        reader.classList.add("is-unavailable");
        setStatus(reader, "Audio français indisponible dans ce navigateur.");
      });
      return;
    }

    refreshVoiceStatus();
    if (frenchSpeech.synthesis && frenchSpeech.synthesis.addEventListener) {
      frenchSpeech.synthesis.addEventListener("voiceschanged", refreshVoiceStatus);
    }
    document.addEventListener("heureux:speech-start", function (event) {
      if (
        active &&
        (!event.detail || event.detail.source !== "comprehension-audio")
      ) {
        cancelPlayback("Lecture remplacée par une autre lecture.");
      }
    });

    readers.forEach(function (reader) {
      reader.querySelectorAll("[data-co-audio-play]").forEach(function (button) {
        button.disabled = false;
        button.addEventListener("click", function () {
          if (active && active.reader === reader && active.button === button) {
            if (active.state === "playing") pausePlayback();
            else resumePlayback();
            return;
          }
          startPlayback(reader, button);
        });
      });

      var stop = reader.querySelector("[data-co-audio-stop]");
      if (stop) {
        stop.addEventListener("click", function () {
          if (active && active.reader === reader) {
            cancelPlayback("Lecture arrêtée.");
          }
        });
      }

      var rate = reader.querySelector("[data-co-audio-rate]");
      if (rate) {
        rate.disabled = false;
        rate.addEventListener("change", function () {
          narrator.setRate(rate.value);
          setStatus(reader, "Vitesse réglée sur " + rate.options[rate.selectedIndex].text + ".");
        });
      }
      resetReader(reader);
    });
    document.addEventListener("heureux:narration-rate", function (event) {
      readers.forEach(function (reader) {
        reader.querySelector("[data-co-audio-rate]").value = String(event.detail.rate);
      });
    });

    window.addEventListener("pagehide", function () {
      if (active) cancelPlayback();
    });
  })();

  /* ---------- Tâche 2 personal question editor ---------- */
  (function () {
    var editor = document.querySelector("[data-tache-two-question-editor]");
    if (!editor) return;

    var list = editor.querySelector("[data-question-list]");
    var template = editor.querySelector("[data-question-template]");
    var addButton = editor.querySelector("[data-question-add]");
    var status = editor.querySelector("[data-question-status]");
    var form = editor.closest("form");
    var totalForms = form && form.querySelector("[name$='-TOTAL_FORMS']");
    var maxQuestions = parseInt(
      editor.getAttribute("data-max-questions") || "30",
      10
    );
    if (!list || !template || !addButton || !totalForms) return;

    function rows() {
      return Array.from(list.querySelectorAll("[data-question-form]"));
    }

    function isDeleted(row) {
      var field = row.querySelector("[name$='-DELETE']");
      return Boolean(
        row.hidden
        || row.classList.contains("is-deleted")
        || (field && field.checked)
      );
    }

    function activeRows() {
      return rows().filter(function (row) { return !isDeleted(row); });
    }

    function refresh() {
      var active = activeRows();
      active.forEach(function (row, index) {
        row.querySelectorAll("[data-question-number]").forEach(
          function (number) { number.textContent = String(index + 1); }
        );
        var removeButton = row.querySelector("[data-question-remove]");
        if (removeButton) {
          removeButton.disabled = active.length === 1;
          removeButton.setAttribute(
            "aria-label",
            "Supprimer la question " + String(index + 1)
          );
          removeButton.setAttribute(
            "title",
            "Supprimer la question " + String(index + 1)
          );
          removeButton.setAttribute(
            "aria-disabled",
            active.length === 1 ? "true" : "false"
          );
        }
      });
      addButton.disabled = active.length >= maxQuestions;
    }

    list.addEventListener("click", function (event) {
      var target = event.target;
      var removeButton = target.closest
        ? target.closest("[data-question-remove]")
        : null;
      if (!removeButton || removeButton.disabled) return;
      var row = removeButton.closest("[data-question-form]");
      var deleteField = row && row.querySelector("[name$='-DELETE']");
      if (!row || !deleteField) return;
      var before = activeRows();
      var removedIndex = before.indexOf(row);
      deleteField.checked = true;
      row.classList.add("is-deleted");
      row.hidden = true;
      refresh();
      var remaining = activeRows();
      var focusRow = remaining[Math.min(removedIndex, remaining.length - 1)];
      var focusTarget = focusRow
        ? focusRow.querySelector("[data-question-remove]:not(:disabled), textarea")
        : addButton;
      if (focusTarget) focusTarget.focus();
      if (status) {
        status.textContent =
          "Question supprimée. "
          + String(remaining.length)
          + " question"
          + (remaining.length > 1 ? "s" : "")
          + " restante"
          + (remaining.length > 1 ? "s." : ".");
      }
    });

    addButton.addEventListener("click", function () {
      if (activeRows().length >= maxQuestions) return;
      var index = parseInt(totalForms.value || "0", 10);
      list.insertAdjacentHTML(
        "beforeend",
        template.innerHTML.replace(/__prefix__/g, String(index))
      );
      totalForms.value = String(index + 1);
      var allRows = rows();
      var added = allRows[allRows.length - 1];
      refresh();
      var question = added && added.querySelector("textarea");
      if (question) question.focus({ preventScroll: false });
      if (status) {
        status.textContent =
          "Question " + String(activeRows().length) + " ajoutée.";
      }
    });

    refresh();
  })();

  /* ---------- Review session ---------- */
  var app = document.getElementById("review-app");
  if (!app) return;

  var nextUrl = app.dataset.nextUrl;
  var previousUrl = app.dataset.previousUrl;
  var answerUrl = app.dataset.answerUrl;
  var csrf = app.dataset.csrf;
  var scope = {};
  try { scope = JSON.parse(app.dataset.scope || "{}"); } catch (e) {}

  var frontEl = document.getElementById("card-front");
  var backEl = document.getElementById("card-back");
  var cardEl = app.querySelector("[data-review-card]");
  var revealBtn = document.getElementById("reveal");
  var gradesEl = document.getElementById("grades");
  var kbdHint = document.getElementById("kbd-hint");
  var cardZone = document.getElementById("card-zone");
  var doneZone = document.getElementById("done-zone");
  var progressEl = document.getElementById("progress");
  var summaryEl = document.getElementById("session-summary");
  var previousButton = document.getElementById("previous-card");
  var currentButton = document.getElementById("current-card");
  var currentButtonLabel = document.getElementById("current-card-label");
  var previousLabel = document.getElementById("previous-card-label");
  var forwardLocked = document.getElementById("forward-locked");
  var progressLabel = document.getElementById("review-progress");
  var counters = {
    new: document.getElementById("c-new"),
    learn: document.getElementById("c-learn"),
    review: document.getElementById("c-review"),
    revisit: document.getElementById("c-revisit")
  };

  var currentId = null;
  var presentationToken = "";
  var revealed = false;
  var startTime = 0;
  var reviewed = 0;
  var revisited = 0;
  var sumElapsed = 0;
  var busy = false;
  var currentData = null;
  var currentView = null;
  var viewingPrevious = false;
  var canPrevious = false;
  var finished = false;
  var interaction = null;

  function params(extra) {
    var p = new URLSearchParams();
    Object.keys(scope).forEach(function (k) { p.append(k, scope[k]); });
    if (extra) Object.keys(extra).forEach(function (k) { p.append(k, extra[k]); });
    return p;
  }

  function updateCounters(c) {
    if (!c) return;
    if (counters.new) counters.new.textContent = c.new_available;
    if (counters.learn) counters.learn.textContent = c.learning_due;
    if (counters.review) counters.review.textContent = c.review_due;
    if (counters.revisit) counters.revisit.textContent = c.revisit_total;
    var remaining = c.total_due;
    var total = reviewed + remaining;
    var pct = total > 0 ? Math.round((reviewed / total) * 100) : 100;
    if (progressEl) progressEl.style.width = pct + "%";
    if (progressLabel) {
      progressLabel.textContent =
        String(reviewed) + " / " + String(total || reviewed);
    }
  }

  function fmtTime(ms) {
    var s = Math.round(ms / 1000);
    if (s < 60) return s + " s";
    var m = Math.round(s / 60);
    return m + " min";
  }

  function setAnnotationRoots(sourceKey) {
    frontEl.dataset.annotationRoot = "";
    backEl.dataset.annotationRoot = "";
    frontEl.dataset.annotationSourceKey = sourceKey + ":front";
    backEl.dataset.annotationSourceKey = sourceKey + ":back";
  }

  function setHidden(element, hidden) {
    if (element) element.classList.toggle("hidden", Boolean(hidden));
  }

  /* One three-slot row: history · flip · forward, swapped for grading. */
  function updateCardControls() {
    var grading = revealed && !viewingPrevious && !finished;
    setHidden(gradesEl, !grading);
    setHidden(revealBtn, finished);
    setHidden(previousButton, grading || viewingPrevious);
    setHidden(currentButton, !viewingPrevious);
    setHidden(forwardLocked, grading || viewingPrevious || finished);
    setHidden(previousLabel, !viewingPrevious);
    if (previousButton) previousButton.disabled = !canPrevious;
    if (app) app.classList.toggle("review--done", finished);
    if (!kbdHint) return;
    if (finished) {
      kbdHint.innerHTML = "";
      return;
    }
    if (viewingPrevious) {
      kbdHint.innerHTML =
        "Consultation uniquement · " +
        "<kbd>↑</kbd><kbd>↓</kbd> retourner · " +
        "<kbd>→</kbd> carte actuelle";
      return;
    }
    kbdHint.innerHTML = grading
      ? "<kbd>1</kbd> Revoir &nbsp; <kbd>2</kbd>/<kbd>→</kbd> Correct"
      : "<kbd>←</kbd> précédente · " +
        "<kbd>↑</kbd><kbd>↓</kbd> retourner";
  }

  function resetCardFace() {
    interaction.reset();
  }

  function readJson(r) {
    return r.json().catch(function () {
      throw new Error("La réponse du serveur est inattendue.");
    }).then(function (data) {
      if (r.status === 401 && data.login_url) {
        window.location.assign(data.login_url);
      }
      if (!r.ok) {
        var error = new Error(data.error || "Erreur de révision.");
        error.status = r.status;
        error.data = data;
        throw error;
      }
      return data;
    });
  }

  function showDone(data) {
    var c = data.counts;
    cardZone.classList.add("hidden");
    doneZone.classList.remove("hidden");
    currentId = null;
    presentationToken = "";
    currentData = null;
    viewingPrevious = false;
    revealed = false;
    finished = true;
    canPrevious = Boolean(data.can_previous);
    if (window.HeureuxReadAloud) window.HeureuxReadAloud.stop();
    updateCardControls();
    if (summaryEl) {
      if (reviewed === 0) {
        summaryEl.textContent = "Aucune carte révisée dans cette session.";
      } else {
        var correct = reviewed - revisited;
        var pct = Math.round((100 * correct) / reviewed);
        summaryEl.innerHTML =
          "<strong>" + reviewed + "</strong> carte" + (reviewed > 1 ? "s" : "") +
          " · <strong>" + pct + "&nbsp;%</strong> correct" +
          (revisited ? " · <strong>" + revisited + "</strong> à revoir" : "") +
          " · " + fmtTime(sumElapsed);
      }
    }
    updateCounters(c);
    if (progressEl) progressEl.style.width = "100%";
  }

  function renderCard(data) {
    currentData = data;
    currentId = data.card_id;
    presentationToken = data.presentation_token;
    viewingPrevious = false;
    frontEl.innerHTML = data.front_html;
    backEl.innerHTML = data.back_html;
    setAnnotationRoots(data.annotation_source_key);
    finished = false;
    canPrevious = Boolean(data.can_previous);
    resetCardFace();
    updateCounters(data.counts);
    startTime = Date.now();
  }

  function handleState(data) {
    if (data.done) { showDone(data); return; }
    cardZone.classList.remove("hidden");
    doneZone.classList.add("hidden");
    renderCard(data);
  }

  function reveal() {
    if (revealed || busy || (!currentData && !viewingPrevious)) return;
    interaction.reveal();
  }

  function gradeError(error) {
    busy = false;
    kbdHint.textContent = error.message + " Rechargez la page.";
  }

  function fetchCurrentState() {
    return fetch(nextUrl + "?" + params().toString(), {
      headers: { "X-Requested-With": "fetch" }
    }).then(readJson);
  }

  function recoverGradeConflict(
    action,
    cardId,
    attemptedToken,
    elapsed,
    error,
    canRetry
  ) {
    var conflict = error.data || {};
    var replacementToken = conflict.presentation_token || "";
    if (
      canRetry &&
      conflict.current_card_id === cardId &&
      replacementToken &&
      replacementToken !== attemptedToken
    ) {
      presentationToken = replacementToken;
      submitGrade(action, cardId, replacementToken, elapsed, false);
      return;
    }

    fetchCurrentState()
      .then(function (data) {
        if (
          canRetry &&
          !data.done &&
          data.card_id === cardId &&
          data.presentation_token &&
          data.presentation_token !== attemptedToken
        ) {
          presentationToken = data.presentation_token;
          submitGrade(
            action,
            cardId,
            data.presentation_token,
            elapsed,
            false
          );
          return;
        }
        busy = false;
        handleState(data);
      })
      .catch(gradeError);
  }

  function submitGrade(action, cardId, token, elapsed, canRetry) {
    var body = params({
      card_id: cardId,
      action: action,
      elapsed_ms: elapsed,
      presentation_token: token
    });
    fetch(answerUrl, {
      method: "POST",
      headers: {
        "X-CSRFToken": csrf,
        "X-Requested-With": "fetch",
        "Content-Type": "application/x-www-form-urlencoded"
      },
      body: body.toString()
    })
      .then(readJson)
      .then(function (data) {
        reviewed += 1;
        if (action === "revisit") revisited += 1;
        sumElapsed += elapsed;
        busy = false;
        handleState(data);
      })
      .catch(function (error) {
        if (error.status === 409) {
          recoverGradeConflict(
            action,
            cardId,
            token,
            elapsed,
            error,
            canRetry
          );
          return;
        }
        gradeError(error);
      });
  }

  function grade(action) {
    if (!revealed || viewingPrevious || busy || currentId === null) return;
    busy = true;
    submitGrade(
      action,
      currentId,
      presentationToken,
      Date.now() - startTime,
      true
    );
  }

  function loadNext() {
    fetchCurrentState()
      .then(handleState)
      .catch(function (error) {
        kbdHint.textContent = error.message;
      });
  }

  function viewPrevious() {
    var fromDone = !doneZone.classList.contains("hidden");
    if (
      busy ||
      viewingPrevious ||
      !previousUrl ||
      (!currentData && !fromDone) ||
      !canPrevious
    ) {
      return;
    }
    busy = true;
    fetch(previousUrl + "?" + params().toString(), {
      headers: { "X-Requested-With": "fetch" }
    })
      .then(readJson)
      .then(function (data) {
        currentView = {
          done: fromDone,
          revealed: revealed,
          startTime: startTime,
          pausedAt: Date.now()
        };
        viewingPrevious = true;
        if (fromDone) {
          doneZone.classList.add("hidden");
          cardZone.classList.remove("hidden");
        }
        frontEl.innerHTML = data.front_html;
        backEl.innerHTML = data.back_html;
        setAnnotationRoots(data.annotation_source_key);
        finished = false;
        interaction.reset();
        currentButtonLabel.textContent = fromDone
          ? "Retour au résumé"
          : "Retour à la carte actuelle";
        updateCardControls();
        busy = false;
      })
      .catch(function (error) {
        busy = false;
        kbdHint.textContent = error.message;
      });
  }

  function returnToCurrent() {
    if (!viewingPrevious || !currentView) return;
    if (currentView.done) {
      cardZone.classList.add("hidden");
      doneZone.classList.remove("hidden");
      if (window.HeureuxReadAloud) window.HeureuxReadAloud.stop();
      currentButtonLabel.textContent = "Retour à la carte actuelle";
      viewingPrevious = false;
      finished = true;
      currentView = null;
      updateCardControls();
      return;
    }
    if (!currentData) return;
    frontEl.innerHTML = currentData.front_html;
    backEl.innerHTML = currentData.back_html;
    setAnnotationRoots(currentData.annotation_source_key);
    viewingPrevious = false;
    startTime = currentView.startTime + (Date.now() - currentView.pausedAt);
    interaction.setRevealed(currentView.revealed);
    currentView = null;
    updateCardControls();
  }

  if (!window.HeureuxFlashcards) return;
  interaction = window.HeureuxFlashcards.create({
    root: app,
    getCard: function () { return cardEl; },
    isEnabled: function (action) {
      if (busy) return false;
      var cardVisible = !cardZone.classList.contains("hidden");
      if (action === "flip" || action === "swipe") return cardVisible;
      if (action === "left") {
        return !viewingPrevious && canPrevious;
      }
      if (action === "right") {
        return cardVisible && (viewingPrevious || revealed);
      }
      if (action === "swipe-left") return cardVisible;
      if (action === "swipe-right") {
        return cardVisible && !viewingPrevious && canPrevious;
      }
      return cardVisible;
    },
    onFaceChange: function (state) {
      revealed = state.revealed;
      updateCardControls();
    },
    onLeft: function () {
      if (!viewingPrevious) viewPrevious();
    },
    onRight: function () {
      if (viewingPrevious) returnToCurrent();
      else if (revealed) grade("correct");
    },
    onSwipeLeft: function () {
      if (viewingPrevious) returnToCurrent();
      else if (revealed) grade("correct");
      else reveal();
    },
    onSwipeRight: function () {
      if (!viewingPrevious) viewPrevious();
    }
  });
  gradesEl.querySelectorAll(".grade").forEach(function (btn) {
    btn.addEventListener("click", function () {
      grade(btn.dataset.action);
    });
  });
  if (revealBtn && cardEl) {
    // Hand focus back to the card so the grading and selection shortcuts
    // stay live after flipping with the pointer.
    revealBtn.addEventListener("click", function () {
      cardEl.focus({ preventScroll: true });
    });
  }
  if (previousButton) previousButton.addEventListener("click", viewPrevious);
  if (currentButton) currentButton.addEventListener("click", returnToCurrent);

  document.addEventListener("keydown", function (e) {
    if (!window.HeureuxFlashcards.canHandleKeydown(e, app)) return;
    if (
      e.target &&
      e.target.closest &&
      e.target.closest(
        "input, textarea, select, button, a, summary, " +
        "[contenteditable]:not([contenteditable='false']), " +
        "[data-translation-panel], [data-note-panel]"
      )
    ) {
      return;
    }
    if (viewingPrevious) {
      return;
    }
    if (revealed && (e.key === "1" || e.key.toLowerCase() === "r")) {
      e.preventDefault();
      grade("revisit");
    } else if (revealed && (e.key === "2" || e.key.toLowerCase() === "c")) {
      e.preventDefault();
      grade("correct");
    }
  });

  loadNext();
  window.addEventListener("pageshow", function (event) {
    if (!event.persisted) return;
    busy = false;
    loadNext();
  });
})();
