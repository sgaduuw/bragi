/* Show the publication time only while the status is Scheduled. Disabled as
   well as hidden: a half-typed date in a hidden control would otherwise stop
   the browser from submitting, without telling the author why. */
(function () {
  'use strict';
  var status = document.getElementById('status');
  var schedule = document.getElementById('post-schedule-fieldset');
  if (!status || !schedule) return;
  function update() {
    schedule.hidden = schedule.disabled = status.value !== 'scheduled';
  }
  status.addEventListener('change', update);
  update();
})();
