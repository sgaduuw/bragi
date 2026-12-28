/* Show the publication time only while the status is Scheduled. */
(function () {
  'use strict';
  var status = document.getElementById('status');
  var schedule = document.getElementById('post-schedule-fieldset');
  if (!status || !schedule) return;
  var time = document.getElementById('scheduled_for');
  var zone = schedule.querySelector('[name="schedule_timezone"]');
  function update() {
    schedule.hidden = status.value !== 'scheduled';
    /* A half-typed time in a hidden control would stop the browser from
       submitting, without telling the author why. Only that is disabled: the
       other values must be posted, so that a re-rendered form keeps them. */
    time.disabled = false; /* A disabled control always counts as valid. */
    time.disabled = schedule.hidden && !time.validity.valid;
    /* Browser recovery may have restored another timezone. */
    schedule.querySelector('[data-schedule-timezone]').textContent = zone.value;
  }
  status.addEventListener('change', update);
  /* Back restores the chosen status after this script ran, without an event. */
  window.addEventListener('pageshow', update, { once: true });
  update();
})();
