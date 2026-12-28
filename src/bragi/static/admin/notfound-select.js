/* 404s list: "select all" and the number of selected rows. */
(function () {
  'use strict';
  var form = document.getElementById('notfound-bulk');
  var all = document.getElementById('notfound-select-all');
  if (!form || !all) return;
  var count = document.getElementById('notfound-selected');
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
  /* Enter on a checkbox would press the form's first button, Dismiss. */
  rows.concat(all).forEach(function (box) {
    box.addEventListener('keydown', function (event) {
      if (event.key === 'Enter') event.preventDefault();
    });
  });
})();
