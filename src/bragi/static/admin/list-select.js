/* Lists with a .bulk-form: "select all" and the number of selected rows. */
(function () {
  'use strict';
  var form = document.querySelector('.bulk-form');
  if (!form) return;
  var all = form.querySelector('[data-select-all]');
  var count = form.querySelector('[data-selected]');
  var rows = Array.from(form.elements).filter(function (el) { return el.name === 'ids'; });
  function update() {
    var selected = rows.filter(function (row) { return row.checked; }).length;
    count.textContent = selected;
    all.checked = selected === rows.length;
    all.indeterminate = selected > 0 && !all.checked;
  }
  all.addEventListener('change', function () {
    rows.forEach(function (row) { row.checked = all.checked; });
    update();
  });
  rows.forEach(function (row) { row.addEventListener('change', update); });
  /* Enter on a checkbox would press the form's first button. */
  rows.concat(all).forEach(function (box) {
    box.addEventListener('keydown', function (event) {
      if (event.key === 'Enter') event.preventDefault();
    });
  });
})();
