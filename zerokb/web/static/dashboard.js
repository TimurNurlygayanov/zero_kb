// Live dashboard poller: refresh the stat boxes from /api/status every few
// seconds. Live server only (the static export never includes this file).
(function () {
  "use strict";
  var INTERVAL_MS = 5000;

  function text(sel, value) {
    var el = document.querySelector('[data-stat="' + sel + '"]');
    if (el) el.textContent = value;
  }

  function refresh() {
    fetch("/api/status").then(function (r) {
      if (!r.ok) throw new Error("status " + r.status);
      return r.json();
    }).then(function (s) {
      text("confirmed", (s.claims && s.claims.confirmed) || 0);
      text("unverified", (s.claims && s.claims.unverified) || 0);
      text("open_tasks", s.open_tasks);
      text("eta", s.eta_hours ? " · ~" + s.eta_hours + "h left" : "");
      text("tasks_per_hour", s.tasks_per_hour);
      var roles = s.tasks_per_hour_by_role || {};
      text("by_role", "(extractor " + (roles.extractor || 0) +
        " · judge " + (roles.judge || 0) +
        " · writer " + (roles.writer || 0) + ")");
      text("unexplored", s.unexplored_entities);
      text("stale", s.stale_claims || 0);
      if (s.citations) {
        text("cit_reject", s.citations.rejection_pct + "%");
        text("cit_detail", s.citations.rejected + "/" + s.citations.total);
      }
      if (s.canary && s.canary.total) {
        text("canary", s.canary.caught + "/" + s.canary.total);
      }
      var block = document.querySelector('[data-stat-block="refutations"]');
      var list = document.querySelector('[data-stat="refutations"]');
      if (block && list) {
        var refs = s.recent_refutations || [];
        block.hidden = refs.length === 0;
        list.textContent = "";
        refs.forEach(function (r) {
          var li = document.createElement("li");
          li.className = "muted";
          if (r.service) {
            var chip = document.createElement("span");
            chip.className = "chip";
            chip.textContent = r.service;
            li.appendChild(chip);
            li.appendChild(document.createTextNode(" "));
          }
          li.appendChild(document.createTextNode(r.text));
          list.appendChild(li);
        });
      }
    }).catch(function () { /* server briefly away — try again next tick */ });
  }

  setInterval(refresh, INTERVAL_MS);
})();
