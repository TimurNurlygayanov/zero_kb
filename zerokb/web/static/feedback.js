// Select any text, press Shift twice: a feedback popup appears. It saves the
// selected text + page URL (+ an optional note) to POST /feedback.
// Live server only — the static export has no backend to receive it.
(function () {
  var lastShift = 0;
  var popup = null;

  document.addEventListener("keyup", function (e) {
    if (e.key !== "Shift") return;
    var now = Date.now();
    if (now - lastShift < 450) {
      lastShift = 0;
      maybeOpen();
    } else {
      lastShift = now;
    }
  });

  function maybeOpen() {
    var sel = window.getSelection();
    var text = sel ? sel.toString().trim() : "";
    if (!text || popup) return;
    openPopup(text, sel);
  }

  function openPopup(text, sel) {
    popup = document.createElement("div");
    popup.className = "fb-popup";
    popup.innerHTML =
      '<div class="fb-quote"></div>' +
      '<textarea rows="2" placeholder="What is wrong here? (optional — rephrase, remove, incorrect because ...)"></textarea>' +
      '<div class="fb-actions">' +
      '<button type="button" class="fb-send">Send feedback</button>' +
      '<button type="button" class="fb-cancel">cancel</button>' +
      '<span class="fb-status"></span></div>';
    popup.querySelector(".fb-quote").textContent =
      "“" + (text.length > 220 ? text.slice(0, 220) + "…" : text) + "”";
    document.body.appendChild(popup);

    var top = 90, left = 40;
    try {
      var rect = sel.getRangeAt(0).getBoundingClientRect();
      top = window.scrollY + rect.bottom + 8;
      left = Math.max(10, Math.min(window.scrollX + rect.left,
                                   window.scrollX + window.innerWidth - 400));
    } catch (err) { /* keep defaults */ }
    popup.style.top = top + "px";
    popup.style.left = left + "px";

    popup.querySelector("textarea").focus();
    popup.querySelector(".fb-cancel").addEventListener("click", closePopup);
    popup.querySelector(".fb-send").addEventListener("click", function () {
      send(text);
    });
    document.addEventListener("keydown", onEsc);
  }

  function onEsc(e) {
    if (e.key === "Escape") closePopup();
  }

  function closePopup() {
    if (!popup) return;
    popup.remove();
    popup = null;
    document.removeEventListener("keydown", onEsc);
  }

  function send(text) {
    var status = popup.querySelector(".fb-status");
    status.textContent = "saving…";
    fetch("/feedback", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        selected: text,
        instruction: popup.querySelector("textarea").value.trim(),
        url: window.location.pathname + window.location.search,
      }),
    })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        status.textContent =
          d.status === "applied" ? "applied — description rewritten" :
          d.status === "queued" ? "saved — applies on the next run" : "saved";
        setTimeout(closePopup, 1600);
      })
      .catch(function () { status.textContent = "failed to save"; });
  }
})();
