// Agenten: Bericht als Markdown darstellen, laufende Läufe abfragen, Formularhilfen.
(function () {
  "use strict";

  var POLL_MS = 3000;

  function renderReports() {
    var markdown = window.ObhChatMarkdown;
    if (!markdown) return;
    document.querySelectorAll("[data-markdown]").forEach(function (element) {
      var text = element.textContent;
      element.textContent = "";
      element.appendChild(markdown.toDom(document, text));
    });
  }

  function watchRun() {
    var box = document.querySelector("[data-agent-run-status]");
    if (!box) return;
    var label = box.querySelector("[data-agent-progress]");
    function poll() {
      fetch(box.dataset.agentRunStatus, { headers: { Accept: "application/json" } })
        .then(function (response) {
          if (!response.ok) throw new Error(String(response.status));
          return response.json();
        })
        .then(function (state) {
          if (state.status !== "running") {
            window.location.reload();
            return;
          }
          if (state.progress && label.textContent !== state.progress) {
            label.textContent = state.progress;
          }
          window.setTimeout(poll, POLL_MS);
        })
        .catch(function () {
          // Netzfehler oder Neustart des Servers: seltener weiter versuchen.
          window.setTimeout(poll, POLL_MS * 5);
        });
    }
    window.setTimeout(poll, POLL_MS);
  }

  function scheduleFields() {
    var form = document.querySelector("[data-agent-schedule]");
    if (!form) return;
    var select = form.querySelector("[name=schedule]");
    function update() {
      form.querySelectorAll("[data-schedule-for]").forEach(function (field) {
        field.hidden = field.dataset.scheduleFor.split(" ").indexOf(select.value) === -1;
      });
    }
    select.addEventListener("change", update);
    update();
  }

  function selectAll() {
    var form = document.querySelector("[data-agent-proposals]");
    if (!form) return;
    var boxes = Array.prototype.slice.call(form.querySelectorAll("[name=proposal_id]"));
    var button = form.querySelector("[data-select-all]");
    // Vorschläge mit Prüfhinweis gehen nicht in der Sammelauswahl unter.
    var plain = boxes.filter(function (box) { return !box.hasAttribute("data-warned"); });
    var label = plain.length < boxes.length ? "Alle ohne Hinweis anhaken" : "Alle anhaken";
    if (plain.length < 2) return;
    function allChecked() {
      return plain.every(function (box) { return box.checked; });
    }
    function update() {
      button.textContent = allChecked() ? "Keinen anhaken" : label;
    }
    button.hidden = false;
    update();
    button.addEventListener("click", function () {
      if (allChecked()) boxes.forEach(function (box) { box.checked = false; });
      else plain.forEach(function (box) { box.checked = true; });
      update();
    });
    form.addEventListener("change", update);
  }

  renderReports();
  watchRun();
  scheduleFields();
  selectAll();
})();
