(function () {
  "use strict";

  var toast = document.querySelector(
    "[data-comprehension-progress-toast]"
  );
  var progressStatusClasses = [
    "progress-status--new",
    "progress-status--active",
    "progress-status--done"
  ];

  function showError(message) {
    if (!toast) return;
    toast.textContent = message;
    toast.classList.remove("hidden");
  }

  function clearError() {
    if (!toast) return;
    toast.textContent = "";
    toast.classList.add("hidden");
  }

  function submitForm(form, fallback) {
    var csrf = form.querySelector("input[name='csrfmiddlewaretoken']");
    return fetch(form.getAttribute("action"), {
      method: "POST",
      body: new FormData(form),
      credentials: "same-origin",
      headers: {
        "Accept": "application/json",
        "X-CSRFToken": csrf ? csrf.value : "",
        "X-Requested-With": "fetch"
      }
    }).then(function (response) {
      return response.json().catch(function () {
        throw new Error("La réponse du serveur est inattendue.");
      }).then(function (data) {
        if (!response.ok) {
          throw new Error(data.error || fallback);
        }
        return data;
      });
    });
  }

  function initCompletionForms() {
    var completionError = "Impossible d’enregistrer cette progression.";

    function matchingForms(testId, questionId) {
      return document.querySelectorAll(questionId
        ? '[data-comprehension-question-completion="' + questionId + '"]'
        : '[data-comprehension-test-id="' + testId + '"], [data-comprehension-parent="' + testId + '"]'
      );
    }

    function setPending(forms, pending) {
      forms.forEach(function (form) {
        var button = form.querySelector("button");
        form.dataset.pending = pending ? "true" : "false";
        if (!button) return;
        button.disabled = pending;
        if (pending) {
          button.setAttribute("aria-busy", "true");
        } else {
          button.removeAttribute("aria-busy");
        }
      });
    }

    function setStatus(element, status, label) {
      element.classList.remove.apply(
        element.classList,
        progressStatusClasses
      );
      element.classList.add("progress-status--" + status);
      element.textContent = label;
    }

    function updatePage(data) {
      var testId = String(data.test_id);
      var completed = data.completed;
      matchingForms(testId, data.question_id).forEach(function (form) {
        var input = form.querySelector(
          "[data-comprehension-completed-input]"
        );
        if (!input) return;
        var button = form.querySelector("button");
        form.classList.toggle("is-complete", completed);
        input.value = completed ? "0" : "1";
        if (!button) return;
        var testLabel = button.dataset.comprehensionLabel || "ce test";
        button.setAttribute("aria-checked", completed ? "true" : "false");
        if (form.hasAttribute("data-comprehension-question-completion")) {
          button.title = completed ? "Question terminée" : "Marquer comme terminée";
          return;
        }
        button.setAttribute(
          "aria-label",
          (completed
            ? "Marquer ce test comme non terminé : "
            : "Marquer ce test comme terminé : ") + testLabel
        );
        button.title = completed
          ? "Test terminé"
          : "Marquer comme terminé";
      });

      if (data.question_id) return;
      document.querySelectorAll(
        '[data-comprehension-progress-status="' + testId + '"]'
      ).forEach(function (status) {
        setStatus(status, data.test.status, data.test.label);
      });
      document.querySelectorAll(
        '[data-comprehension-progress-control="' + testId + '"]'
      ).forEach(function (control) {
        control.classList.toggle("is-complete", completed);
      });
    }

    document.addEventListener("submit", function (event) {
      var form = event.target.closest(
        "[data-comprehension-completion-form], [data-comprehension-reset-form], [data-comprehension-question-completion]"
      );
      if (!form) return;
      event.preventDefault();
      if (form.dataset.pending === "true") return;

      var testId = form.dataset.comprehensionTestId || form.dataset.comprehensionParent;
      var questionId = form.dataset.comprehensionQuestionCompletion;
      var forms = matchingForms(testId, questionId);
      if (Array.from(forms).some(item => item.dataset.pending === "true")) return;
      var feedback = window.HeureuxProgressFeedback?.(form);
      clearError();
      setPending(forms, true);

      submitForm(form, completionError)
        .then(function (data) {
          updatePage(data);
          var matches = questionId ? String(data.question_id) === questionId : String(data.test_id) === testId;
          var cue = data.completed === true && matches && feedback?.("done");
          if (form.dataset.comprehensionCompletionRefresh === "true") {
            var batch = form.closest("[data-comprehension-batch-group]");
            if (batch && batch.id) {
              history.replaceState(history.state, "", "#" + batch.id);
            }
            return Promise.resolve(cue).then(function () { window.location.reload(); });
          }
        })
        .catch(function (error) {
          showError(error.message || completionError);
        })
        .finally(function () {
          setPending(forms, false);
        });
    });
  }

  function initQuestionStudyForms() {
    var studyError = "Impossible d’enregistrer cette question.";

    function matchingForms(questionId) {
      return document.querySelectorAll(
        '[data-question-study-form][data-question-study-question="' +
          questionId +
          '"]'
      );
    }

    function setPending(questionId, pending) {
      matchingForms(questionId).forEach(function (form) {
        var button = form.querySelector("[data-question-study-button]");
        form.dataset.pending = pending ? "true" : "false";
        if (!button) return;
        button.disabled = pending;
        if (pending) {
          button.setAttribute("aria-busy", "true");
        } else {
          button.removeAttribute("aria-busy");
        }
      });
    }

    function setCount(selector, value) {
      if (typeof value !== "number") return;
      document.querySelectorAll(selector).forEach(function (element) {
        element.textContent = String(value);
      });
    }

    function updateQuestion(questionId, marked) {
      var forms = matchingForms(questionId);
      forms.forEach(function (form) {
        var label = marked ? form.dataset.bookmarkRemove : form.dataset.bookmarkAdd;
        var input = form.querySelector("[data-question-study-input]");
        var button = form.querySelector("[data-question-study-button]");
        form.classList.toggle("is-marked", marked);
        if (input) input.value = marked ? "0" : "1";
        if (!button) return;
        var number = button.dataset.questionStudyNumber;
        var fullLabel = label + " : question " + number;
        button.setAttribute("aria-pressed", marked ? "true" : "false");
        button.setAttribute("aria-label", fullLabel);
        button.title = label;
        var text = button.querySelector("[data-question-study-text]");
        if (text) text.textContent = label;
      });

      document.querySelectorAll(
        '[data-question-study-row="' + questionId + '"]'
      ).forEach(function (row) {
        row.classList.toggle("is-to-study", marked);
      });
      document.querySelectorAll(
        '[data-question-study-map="' + questionId + '"]'
      ).forEach(function (item) {
        item.classList.toggle("is-to-study", marked);
        var baseLabel = item.dataset.questionStudyBaseLabel;
        if (baseLabel && forms.length) {
          item.setAttribute(
            "aria-label",
            baseLabel + (marked ? ", " + forms[0].dataset.bookmarkLabel : "")
          );
        }
      });
    }

    function updatePage(data) {
      if (data.marked_ids) {
        var markedIds = new Set(data.marked_ids);
        document.querySelectorAll('[data-question-study-test="' + CSS.escape(data.test_slug) + '"]').forEach(function (form) {
          var id = Number(form.dataset.questionStudyQuestion);
          updateQuestion(id, markedIds.has(id));
        });
      } else {
        updateQuestion(data.question_id, data.is_to_study);
      }
      var resultsMarkedCount = document.querySelectorAll(
        ".ce-results-map__grid [data-question-study-map].is-to-study"
      ).length;
      document.querySelectorAll(
        "[data-question-study-results-count]"
      ).forEach(function (counter) {
        counter.classList.toggle("hidden", resultsMarkedCount === 0);
        var value = counter.querySelector(
          "[data-question-study-results-value]"
        );
        if (value) value.textContent = String(resultsMarkedCount);
      });

      setCount(
        '[data-question-study-mode-count="' + data.mode + '"]',
        data.mode_marked_count
      );
      setCount(
        '[data-question-study-test-count="' + data.test_slug + '"]',
        data.marked_ids ? data.marked_ids.length : data.test_marked_count
      );
    }

    document.addEventListener("heureux:question-bookmarks", function (event) {
      updatePage(event.detail);
    });

    document.addEventListener("submit", function (event) {
      var form = event.target.closest("[data-question-study-form]");
      if (!form) return;
      event.preventDefault();
      if (form.dataset.pending === "true") return;

      var questionId = form.dataset.questionStudyQuestion;
      var feedback = window.HeureuxProgressFeedback?.(form);
      clearError();
      setPending(questionId, true);

      submitForm(form, studyError)
        .then(function (data) {
          updatePage(data);
          if (data.is_to_study === true && String(data.question_id) === questionId) feedback?.("review");
          if (
            !data.is_to_study
            && form.dataset.questionStudyRefresh === "true"
          ) {
            window.location.reload();
          }
        })
        .catch(function (error) {
          showError(error.message || studyError);
        })
        .finally(function () {
          setPending(questionId, false);
        });
    });
  }

  initCompletionForms();
  initQuestionStudyForms();
})();
