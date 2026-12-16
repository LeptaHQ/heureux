(function () {
  "use strict";

  function countLabel(count, noun) {
    return String(count) + " " + noun + (count === 1 ? "" : "s") + " affiché"
      + (noun === "fiche" ? "e" : "") + (count === 1 ? "" : "s");
  }

  function setPressed(buttons, activeValue, attribute) {
    buttons.forEach(function (button) {
      var active = button.getAttribute(attribute) === activeValue;
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-pressed", active ? "true" : "false");
    });
  }

  function setupDirectory(directory) {
    var items = Array.from(
      directory.querySelectorAll("[data-theme-vocabulary-directory-item]")
    );
    var buttons = Array.from(
      directory.querySelectorAll("[data-theme-vocabulary-directory-filter]")
    );
    var result = directory.querySelector(
      "[data-theme-vocabulary-directory-result]"
    );
    var empty = directory.querySelector(
      "[data-theme-vocabulary-directory-empty]"
    );
    var reset = directory.querySelector(
      "[data-theme-vocabulary-directory-reset]"
    );
    var grid = directory.querySelector(
      "[data-theme-vocabulary-directory-grid], "
      + ".memory-library__grid"
    );
    if (!items.length || !buttons.length) return;

    function applyFilter(value) {
      var visible = 0;
      items.forEach(function (item) {
        var matches =
          value === "all" || item.dataset.themeVocabularyStatus === value;
        item.classList.toggle("theme-vocabulary-filtered-out", !matches);
        if (matches) visible += 1;
      });
      setPressed(
        buttons,
        value,
        "data-theme-vocabulary-directory-filter"
      );
      if (result) result.textContent = countLabel(visible, "thème");
      if (empty) empty.classList.toggle("hidden", visible !== 0);
      if (grid) grid.classList.toggle("theme-vocabulary-filtered-out", visible === 0);
    }

    buttons.forEach(function (button) {
      button.addEventListener("click", function () {
        applyFilter(button.dataset.themeVocabularyDirectoryFilter);
      });
    });
    if (reset) {
      reset.addEventListener("click", function () {
        applyFilter("all");
        buttons[0].focus();
      });
    }
    applyFilter("all");
  }

  document.querySelectorAll("[data-theme-vocabulary-directory]").forEach(
    setupDirectory
  );
})();
