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
      var forms = matchingForms(testId, form.dataset.comprehensionQuestionCompletion);
      if (Array.from(forms).some(item => item.dataset.pending === "true")) return;
      clearError();
      setPending(forms, true);

      submitForm(form, completionError)
        .then(function (data) {
          updatePage(data);
          if (form.dataset.comprehensionCompletionRefresh === "true") {
            var batch = form.closest("[data-comprehension-batch-group]");
            if (batch && batch.id) {
              history.replaceState(history.state, "", "#" + batch.id);
            }
            window.location.reload();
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
    var studyError = "Impossible d’enregistrer cette question à étudier.";
    var addLabel = "Ajouter à étudier";
    var removeLabel = "Retirer de l’étude";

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

    function updatePage(data) {
      var questionId = String(data.question_id);
      var marked = Boolean(data.is_to_study);
      var label = marked ? removeLabel : addLabel;

      matchingForms(questionId).forEach(function (form) {
        var input = form.querySelector("[data-question-study-input]");
        var button = form.querySelector("[data-question-study-button]");
        form.classList.toggle("is-marked", marked);
        if (input) input.value = marked ? "0" : "1";
        if (!button) return;
        var number =
          button.dataset.questionStudyNumber || data.question_number;
        var fullLabel = label + " : question " + number;
        button.setAttribute("aria-pressed", marked ? "true" : "false");
        button.setAttribute("aria-label", fullLabel);
        button.title = label;
        var text = button.querySelector("[data-question-study-text]");
        if (text) text.textContent = label;
        var srLabel = button.querySelector("[data-question-study-label]");
        if (srLabel) srLabel.textContent = fullLabel;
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
        if (baseLabel) {
          item.setAttribute(
            "aria-label",
            baseLabel + (marked ? ", à étudier" : "")
          );
        }
      });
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
        data.test_marked_count
      );
    }

    document.addEventListener("submit", function (event) {
      var form = event.target.closest("[data-question-study-form]");
      if (!form) return;
      event.preventDefault();
      if (form.dataset.pending === "true") return;

      var questionId = form.dataset.questionStudyQuestion;
      clearError();
      setPending(questionId, true);

      submitForm(form, studyError)
        .then(function (data) {
          updatePage(data);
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
