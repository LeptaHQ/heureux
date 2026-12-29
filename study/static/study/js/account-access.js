(function () {
  "use strict";
  document.querySelectorAll(".access-matrix .access-area input").forEach(function (parent) {
    var group = parent.closest("tbody");
    var column = parent.closest("td").cellIndex + 1;
    var children = group.querySelectorAll(".access-task td:nth-child(" + column + ") input");
    function sync() {
      children.forEach(function (child) {
        // Inert switches still submit their saved choices, unlike disabled inputs.
        child.inert = !parent.checked;
      });
    }
    parent.addEventListener("change", sync);
    sync();
  });
})();
