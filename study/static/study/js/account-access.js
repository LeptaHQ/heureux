(function () {
  "use strict";
  document.querySelectorAll(".access-matrix").forEach(function (matrix) {
    var children = matrix.querySelectorAll("input[data-parent]");
    function sync() {
      // Parents precede their tasks. Inert switches still submit their saved choices.
      children.forEach(function (child) {
        var parent = document.getElementById(child.dataset.parent);
        child.inert = parent.inert || !parent.checked;
      });
    }
    matrix.addEventListener("change", sync);
    sync();
  });
})();
