(function () {
  "use strict";

  function normalize(value) {
    return String(value || "")
      .replace(/`/g, "")
      .normalize("NFD")
      .replace(/[\u0300-\u036f]/g, "")
      .toLocaleLowerCase("fr");
  }

  function setPressed(buttons, activeButton) {
    buttons.forEach(function (button) {
      var active = button === activeButton;
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-pressed", active ? "true" : "false");
    });
  }

  function setProgressStatus(element, status) {
    element.classList.remove(
      "progress-status--new",
      "progress-status--active",
      "progress-status--done"
    );
    element.classList.add("progress-status--" + status);
  }

  function preserveAuthentication(response) {
    if (response.redirected) {
      window.location.assign(response.url);
      throw new Error("Redirection vers la connexion…");
    }
    return response;
  }

  function readJson(response) {
    return response.json().catch(function () {
      throw new Error("La réponse du serveur est inattendue.");
    }).then(function (data) {
      if (!data || typeof data !== "object" || Array.isArray(data)) {
        throw new Error("La réponse du serveur est inattendue.");
      }
      if (!response.ok) {
        throw new Error(
          data.error || "Impossible d’enregistrer la progression."
        );
      }
      return data;
    });
  }

  function readProgress(response) {
    return readJson(response).then(function (data) {
      if (
        typeof data.completed !== "boolean"
        || !Number.isInteger(data.completed_count) || data.completed_count < 0
        || !Number.isInteger(data.total) || data.total < 1
        || data.completed_count > data.total
        || !Number.isInteger(data.percent) || data.percent < 0 || data.percent > 100
      ) {
        throw new Error("La réponse du serveur est inattendue.");
      }
      return data;
    });
  }

  function setupCatalog(root) {
    var search = root.querySelector("[data-learning-search]");
    var levelSelect = root.querySelector("[data-learning-level-filter]");
    var lessonCards = Array.from(
      root.querySelectorAll("[data-learning-lesson]")
    );
    var modules = Array.from(
      root.querySelectorAll("[data-learning-module]")
    );
    var moduleDetails = Array.from(
      root.querySelectorAll("[data-learning-module-details]")
    );
    var viewButtons = Array.from(
      root.querySelectorAll("[data-collection-view-option]")
    );
    var moduleButtons = Array.from(
      root.querySelectorAll("[data-learning-module-filter]")
    );
    var statusButtons = Array.from(
      root.querySelectorAll("[data-learning-status-filter]")
    );
    var result = root.querySelector("[data-learning-result]");
    var empty = root.querySelector("[data-learning-empty]");
    var reset = root.querySelector("[data-learning-reset]");
    var progressError = root.querySelector("[data-learning-progress-error]");
    var completedTotal = root.querySelector(
      "[data-learning-completed-total]"
    );
    var progressForms = Array.from(
      root.querySelectorAll("[data-learning-card-progress]")
    );
    if (!search || !lessonCards.length) return;

    var query = "";
    var moduleFilter = "all";
    var statusFilter = "all";
    var levelFilter = "all";

    function tableMode() {
      return (
        document.documentElement.getAttribute("data-collection-view-mode")
        === "table"
      );
    }

    function syncModuleDisclosure(resetTable) {
      if (!resetTable) return;
      moduleDetails.forEach(function (module) {
        module.open = false;
      });
    }

    function revealHashTarget() {
      if (!tableMode() || !window.location.hash) return;
      var targetId = window.location.hash.slice(1);
      try {
        targetId = decodeURIComponent(targetId);
      } catch (error) {
        console.warn("Invalid lesson anchor encoding", error);
      }
      var target = document.getElementById(targetId);
      if (!target || !target.matches("[data-learning-lesson]")) return;
      var module = target.closest("[data-learning-module]");
      if (!module) return;
      module.open = true;
      window.requestAnimationFrame(function () {
        target.scrollIntoView({ block: "center" });
      });
    }

    function showProgressError(message) {
      if (!progressError) return;
      progressError.textContent = message;
      progressError.classList.remove("hidden");
    }

    function clearProgressError() {
      if (!progressError) return;
      progressError.textContent = "";
      progressError.classList.add("hidden");
    }

    function matchesStatus(card) {
      if (statusFilter === "all") return true;
      if (statusFilter === "done") {
        return card.dataset.learningStatus === "done";
      }
      return card.dataset.learningStatus !== "done";
    }

    function applyFilters(updateUrl) {
      var visible = 0;
      lessonCards.forEach(function (card) {
        var searchable = normalize(card.dataset.learningSearchText);
        var matches =
          (!query || searchable.indexOf(query) !== -1)
          && (moduleFilter === "all"
            || card.dataset.learningModuleName === moduleFilter)
          && (levelFilter === "all" || card.dataset.learningLevel === levelFilter)
          && matchesStatus(card);
        card.hidden = !matches;
        if (matches) visible += 1;
      });
      modules.forEach(function (module) {
        var hasVisibleLesson = Array.from(
          module.querySelectorAll("[data-learning-lesson]")
        ).some(function (card) {
          return !card.hidden;
        });
        module.hidden = !hasVisibleLesson;
        if (
          hasVisibleLesson
          && (query || moduleFilter !== "all" || statusFilter !== "all" || levelFilter !== "all")
        ) {
          module.open = true;
        }
      });
      if (result) {
        result.textContent =
          String(visible) + " leçon" + (visible === 1 ? "" : "s") + " affichée"
          + (visible === 1 ? "" : "s");
      }
      if (empty) empty.classList.toggle("hidden", visible !== 0);

      if (updateUrl && window.history && window.history.replaceState) {
        var url = new URL(window.location.href);
        query ? url.searchParams.set("q", search.value.trim()) : url.searchParams.delete("q");
        moduleFilter === "all"
          ? url.searchParams.delete("parcours")
          : url.searchParams.set("parcours", moduleFilter);
        statusFilter === "all"
          ? url.searchParams.delete("statut")
          : url.searchParams.set("statut", statusFilter);
        levelFilter === "all"
          ? url.searchParams.delete("level")
          : url.searchParams.set("level", levelFilter);
        window.history.replaceState({}, "", url);
      }
      if (levelSelect) {
        lessonCards.forEach(function (card) {
          var link = card.querySelector(".learn-lesson-card__body strong a");
          if (!link) return;
          var lessonUrl = new URL(link.href);
          levelFilter === "all"
            ? lessonUrl.searchParams.delete("level")
            : lessonUrl.searchParams.set("level", levelFilter);
          link.href = lessonUrl.href;
        });
      }
      root.querySelectorAll("[aria-label='Collection Apprendre'] a").forEach(function (link) {
        var scopeUrl = new URL(link.href);
        query ? scopeUrl.searchParams.set("q", search.value.trim()) : scopeUrl.searchParams.delete("q");
        link.href = scopeUrl.href;
      });
    }

    function renderCardProgress(card, form, data) {
      var completed = data.completed;
      var input = form.querySelector("[data-learning-card-completed-input]");
      var button = form.querySelector("[data-learning-card-check]");
      var status = card.querySelector("[data-learning-card-status]");
      card.classList.toggle("is-completed", completed);
      form.classList.toggle("is-complete", completed);
      card.dataset.learningStatus = completed ? "done" : "active";
      if (input) input.value = completed ? "0" : "1";
      if (button) {
        var lessonLink = card.querySelector(
          ".learn-lesson-card__body > strong > a"
        );
        var lessonTitle = lessonLink ? lessonLink.textContent.trim() : "";
        button.setAttribute("aria-checked", completed ? "true" : "false");
        button.setAttribute(
          "aria-label",
          (completed ? "Marquer la lecture à faire : " : "Marquer la lecture terminée : ")
          + lessonTitle
        );
        button.setAttribute(
          "title",
          completed ? "Lecture terminée" : "Marquer la lecture terminée"
        );
      }
      if (status) {
        status.textContent = completed ? "Terminée" : "En cours";
        setProgressStatus(status, completed ? "done" : "active");
      }
      if (completedTotal) {
        completedTotal.textContent = String(data.completed_count);
      }
      var module = card.closest("[data-learning-module]");
      if (module) {
        var moduleCards = Array.from(
          module.querySelectorAll("[data-learning-lesson]")
        );
        var completeCount = moduleCards.filter(function (lessonCard) {
          return lessonCard.classList.contains("is-completed");
        }).length;
        var moduleStatus = module.querySelector(
          "[data-learning-module-status]"
        );
        if (moduleStatus) {
          moduleStatus.textContent = String(completeCount) + "/" + moduleCards.length;
          var hasStarted = moduleCards.some(function (lessonCard) {
            return lessonCard.dataset.learningStatus !== "new";
          });
          setProgressStatus(
            moduleStatus,
            completeCount === moduleCards.length
              ? "done" : hasStarted ? "active" : "new"
          );
        }
      }
      applyFilters(false);
    }

    function selectModule(value) {
      var active = moduleButtons.find(function (button) {
        return button.dataset.learningModuleFilter === value;
      }) || moduleButtons[0];
      moduleFilter = active.dataset.learningModuleFilter;
      setPressed(moduleButtons, active);
    }

    function selectStatus(value) {
      var active = statusButtons.find(function (button) {
        return button.dataset.learningStatusFilter === value;
      }) || statusButtons[0];
      statusFilter = active.dataset.learningStatusFilter;
      setPressed(statusButtons, active);
    }

    moduleButtons.forEach(function (button) {
      button.addEventListener("click", function () {
        selectModule(button.dataset.learningModuleFilter);
        applyFilters(true);
      });
    });
    statusButtons.forEach(function (button) {
      button.addEventListener("click", function () {
        selectStatus(button.dataset.learningStatusFilter);
        applyFilters(true);
      });
    });
    viewButtons.forEach(function (button) {
      button.addEventListener("click", function () {
        window.requestAnimationFrame(function () {
          syncModuleDisclosure(true);
          applyFilters(false);
        });
      });
    });
    progressForms.forEach(function (form) {
      form.addEventListener("submit", function (event) {
        event.preventDefault();
        if (form.dataset.pending === "true") return;
        var card = form.closest("[data-learning-lesson]");
        var button = form.querySelector("[data-learning-card-check]");
        var feedback = window.HeureuxProgressFeedback?.(form);
        var restoreFocus = document.activeElement === button;
        var csrf = form.querySelector("input[name='csrfmiddlewaretoken']");
        form.dataset.pending = "true";
        if (button) button.disabled = true;
        clearProgressError();
        fetch(form.action, {
          method: "POST",
          body: new FormData(form),
          credentials: "same-origin",
          headers: {
            "Accept": "application/json",
            "X-CSRFToken": csrf ? csrf.value : "",
            "X-Requested-With": "fetch"
          }
        })
          .then(preserveAuthentication)
          .then(readProgress)
          .then(function (data) {
            renderCardProgress(card, form, data);
            if (data.completed) feedback?.("done");
          })
          .catch(function (error) {
            showProgressError(error.message);
          })
          .finally(function () {
            delete form.dataset.pending;
            if (button) button.disabled = false;
            if (
              restoreFocus
              && (document.activeElement === document.body || document.activeElement === button)
            ) {
              if (button && button.getClientRects().length) {
                button.focus();
              } else {
                var activeFilter = statusButtons.find(function (filter) {
                  return filter.dataset.learningStatusFilter === statusFilter;
                });
                (activeFilter || search).focus();
              }
            }
          });
      });
    });
    search.addEventListener("input", function () {
      query = normalize(search.value.trim());
      applyFilters(true);
    });
    if (levelSelect) {
      levelSelect.addEventListener("change", function () {
        levelFilter = levelSelect.value;
        applyFilters(true);
      });
    }
    if (reset) {
      reset.addEventListener("click", function () {
        search.value = "";
        query = "";
        selectModule("all");
        selectStatus("all");
        levelFilter = "all";
        if (levelSelect) levelSelect.value = "all";
        syncModuleDisclosure(true);
        applyFilters(true);
        search.focus();
      });
    }

    var params = new URLSearchParams(window.location.search);
    search.value = params.get("q") || "";
    query = normalize(search.value.trim());
    selectModule(params.get("parcours") || "all");
    selectStatus(params.get("statut") || "all");
    if (levelSelect) {
      levelSelect.value = params.get("level") || "all";
      if (!levelSelect.value) levelSelect.value = "all";
      levelFilter = levelSelect.value;
    }
    syncModuleDisclosure(true);
    applyFilters(false);
    revealHashTarget();
    window.addEventListener("hashchange", revealHashTarget);
  }

  function setupLesson(root) {
    var startForm = root.querySelector("[data-learning-start-form]");
    var form = root.querySelector("[data-learning-progress-form]");
    if (!form) return;
    var input = form.querySelector("[data-learning-completed-input]");
    var button = form.querySelector("[data-learning-completion-button]");
    var label = form.querySelector("[data-learning-completion-label]");
    var lessonStatus = root.querySelector("[data-learning-lesson-status]");
    var count = root.querySelector("[data-learning-completed-count]");
    var bar = root.querySelector("[data-learning-progress-bar]");
    var fill = root.querySelector("[data-learning-progress-fill]");
    var title = root.querySelector("[data-learning-completion-title]");
    var copy = root.querySelector("[data-learning-completion-copy]");
    var status = root.querySelector("[data-learning-progress-status]");
    var pending = false;

    if (startForm) {
      var startCsrf = startForm.querySelector(
        "input[name='csrfmiddlewaretoken']"
      );
      fetch(startForm.action, {
        method: "POST",
        body: new FormData(startForm),
        credentials: "same-origin",
        headers: {
          "Accept": "application/json",
          "X-CSRFToken": startCsrf ? startCsrf.value : "",
          "X-Requested-With": "fetch"
        }
      })
        .then(preserveAuthentication)
        .then(readJson)
        .then(function (data) {
          if (data.started !== true) {
            throw new Error("La réponse du serveur est inattendue.");
          }
        })
        .catch(function (error) {
          if (status) status.textContent = error.message;
        });
    }

    function render(data) {
      var completed = data.completed;
      root.classList.toggle("is-completed", completed);
      input.value = completed ? "0" : "1";
      button.setAttribute("aria-pressed", completed ? "true" : "false");
      button.classList.toggle("btn--primary", !completed);
      label.textContent = completed
        ? "Marquer à revoir"
        : "Marquer la lecture terminée";
      if (lessonStatus) {
        lessonStatus.textContent = completed ? "Terminée" : "En cours";
        lessonStatus.classList.toggle("progress-status--done", completed);
        lessonStatus.classList.toggle("progress-status--active", !completed);
      }
      if (count) count.textContent = String(data.completed_count);
      if (bar) {
        bar.setAttribute("aria-valuenow", String(data.percent));
        bar.setAttribute(
          "aria-label",
          String(data.percent) + " % des leçons terminées"
        );
      }
      if (fill) fill.style.width = String(data.percent) + "%";
      if (title) {
        title.textContent = completed
          ? "Lecture terminée"
          : "Lecture terminée ?";
      }
      if (copy) {
        copy.textContent = "Un repère personnel de lecture, distinct des résultats de pratique.";
      }
      if (status) {
        status.textContent = completed
          ? "Progression enregistrée."
          : "La leçon a été replacée dans ton parcours.";
      }
    }

    form.addEventListener("submit", function (event) {
      event.preventDefault();
      if (pending) return;
      var feedback = window.HeureuxProgressFeedback?.(form);
      pending = true;
      button.disabled = true;
      if (status) status.textContent = "";
      var csrf = form.querySelector("input[name='csrfmiddlewaretoken']");
      fetch(form.action, {
        method: "POST",
        body: new FormData(form),
        credentials: "same-origin",
        headers: {
          "Accept": "application/json",
          "X-CSRFToken": csrf ? csrf.value : "",
          "X-Requested-With": "fetch"
        }
      })
        .then(preserveAuthentication)
        .then(readProgress)
        .then(function (data) {
          render(data);
          feedback?.(data.completed ? "done" : "review");
        })
        .catch(function (error) {
          if (status) status.textContent = error.message;
        })
        .finally(function () {
          pending = false;
          button.disabled = false;
        });
    });
  }

  document.querySelectorAll("[data-learning-catalog]").forEach(setupCatalog);
  document.querySelectorAll("[data-learning-lesson-page]").forEach(setupLesson);
})();
