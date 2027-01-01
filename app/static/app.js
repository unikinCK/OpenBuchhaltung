/* Gemeinsames UI-Verhalten — ersetzt Inline-Skripte und -Handler,
 * damit die CSP ohne script-src 'unsafe-inline' auskommt. */
(function () {
  "use strict";

  document.addEventListener("DOMContentLoaded", function () {
    // Zeilen-Vorlage anfügen (Buchungszeilen, Rechnungspositionen):
    // <button data-add-row="#container" data-template="#template">
    document.querySelectorAll("[data-add-row]").forEach(function (button) {
      var container = document.querySelector(button.dataset.addRow);
      var template = document.querySelector(button.dataset.template);
      if (!container || !template) return;
      button.addEventListener("click", function () {
        var fragment = template.content.cloneNode(true);
        var added = Array.prototype.slice.call(fragment.children);
        container.appendChild(fragment);
        added.forEach(function (element) {
          element.querySelectorAll("[data-subledger-account]").forEach(syncPartnerSelect);
        });
        var first = added.length && added[0].querySelector("select, input, textarea");
        if (first) first.focus();
      });
    });

    // Links/Knöpfe, die eine aufklappbare Karte öffnen und dorthin springen:
    // <a href="#neue-buchung" data-open-details="#neue-buchung">
    document.querySelectorAll("[data-open-details]").forEach(function (trigger) {
      trigger.addEventListener("click", function () {
        var target = document.querySelector(trigger.dataset.openDetails);
        if (target && target.tagName === "DETAILS") target.open = true;
      });
    });
    openDetailsForHash();
    window.addEventListener("hashchange", openDetailsForHash);

    setupTabs();
    setupToggleAll();
    setupQuickSearch();
    setupPartnerPanel();
    setupPartnerFill();
    setupLineTotals();
    setupInvoiceLines();
    setupMatchJobs();

    // Auswahlfelder mit data-autosubmit senden ihr Formular bei Änderung ab.
    document.querySelectorAll("[data-autosubmit]").forEach(function (element) {
      element.addEventListener("change", function () {
        if (element.form) element.form.submit();
      });
    });

    document.querySelectorAll("[data-subledger-account]").forEach(syncPartnerSelect);

    // Felder nur für einen bestimmten Auswahlwert einblenden:
    // <select data-show-when="custom" data-show-target="#feld">
    document.querySelectorAll("[data-show-when]").forEach(function (select) {
      var target = document.querySelector(select.dataset.showTarget);
      if (!target) return;
      var sync = function () {
        target.hidden = select.value !== select.dataset.showWhen;
      };
      select.addEventListener("change", sync);
      sync();
    });

    // Mehrere Feldgruppen je Auswahlwert einblenden:
    // <select data-toggle-group="g"> + <div data-toggle-of="g" data-toggle-values="a b">
    document.querySelectorAll("select[data-toggle-group]").forEach(function (select) {
      var targets = document.querySelectorAll(
        '[data-toggle-of="' + select.dataset.toggleGroup + '"]'
      );
      var sync = function () {
        targets.forEach(function (target) {
          target.hidden = target.dataset.toggleValues.split(" ").indexOf(select.value) < 0;
        });
      };
      select.addEventListener("change", sync);
      sync();
    });

    // Weiterleitung zur Anmeldung bei einem fremden Anbieter (OAuth): Ein Formular
    // darf wegen CSP form-action nicht dorthin umleiten, ein Link schon.
    // <a data-auto-follow href="…">
    var autoFollow = document.querySelector("a[data-auto-follow]");
    if (autoFollow) window.location.assign(autoFollow.href);

    document.querySelectorAll("[data-fints-lookup]").forEach(setupFintsLookup);
    document.querySelectorAll("[data-mailbox-form]").forEach(setupMailboxCheck);

    document.querySelectorAll("table").forEach(setupTableSort);
  });

  // Tabellen nach jeder Spalte sortieren (Klick auf den Spaltenkopf).
  // Standard: im Browser, Reihenfolge aufsteigend → absteigend → ursprünglich.
  // Reiter ohne Neuladen: <nav data-tabs><a data-tab="guv" href="?tab=guv">…</a></nav>
  // und <section data-tab-panel="guv" hidden>. Ohne JavaScript lädt der Link die Seite
  // mit dem gewählten Reiter. Formulare (<input data-tab-input>) und Links
  // (<a data-carry-tab>) merken sich den Reiter.
  function setupTabs() {
    document.querySelectorAll("[data-tabs]").forEach(function (nav) {
      var tabs = Array.prototype.slice.call(nav.querySelectorAll("[data-tab]"));
      function show(name, focus) {
        tabs.forEach(function (tab) {
          var active = tab.dataset.tab === name;
          tab.classList.toggle("active", active);
          tab.setAttribute("aria-selected", active ? "true" : "false");
          tab.tabIndex = active ? 0 : -1;
          if (active && focus) tab.focus();
        });
        document.querySelectorAll("[data-tab-panel]").forEach(function (panel) {
          panel.hidden = panel.dataset.tabPanel !== name;
        });
        document.querySelectorAll("[data-tab-input]").forEach(function (input) {
          input.value = name;
        });
        document.querySelectorAll("a[data-carry-tab]").forEach(function (link) {
          var url = new URL(link.href, window.location.href);
          url.searchParams.set("tab", name);
          link.href = url.pathname + url.search;
        });
        var here = new URL(window.location.href);
        here.searchParams.set("tab", name);
        window.history.replaceState(null, "", here.pathname + here.search + here.hash);
      }
      tabs.forEach(function (tab, index) {
        tab.tabIndex = tab.classList.contains("active") ? 0 : -1;
        tab.addEventListener("click", function (event) {
          if (event.metaKey || event.ctrlKey || event.shiftKey || event.button) return;
          event.preventDefault();
          show(tab.dataset.tab, false);
        });
        tab.addEventListener("keydown", function (event) {
          var step = event.key === "ArrowRight" ? 1 : event.key === "ArrowLeft" ? -1 : 0;
          if (!step) return;
          event.preventDefault();
          show(tabs[(index + step + tabs.length) % tabs.length].dataset.tab, true);
        });
      });
    });
  }

  // Schnellsuche: <button data-search-open data-search-url="/suche?company_id=1"> öffnet
  // einen Dialog, ebenso ⌘K / Strg+K. Treffer kommen als JSON ({results: [{kind, label,
  // detail, url}]}); Pfeiltasten wählen, Enter öffnet.
  function setupQuickSearch() {
    var opener = document.querySelector("[data-search-open]");
    if (!opener || typeof HTMLDialogElement === "undefined") return;
    var dialog = document.createElement("dialog");
    dialog.className = "search-dialog";
    dialog.setAttribute("aria-label", "Suche");
    var input = document.createElement("input");
    input.type = "search";
    input.placeholder = "Seite, Konto, Partner oder Buchung suchen …";
    input.setAttribute("aria-label", "Suchbegriff");
    input.setAttribute("autocomplete", "off");
    var list = document.createElement("ul");
    list.className = "search-results";
    list.setAttribute("role", "listbox");
    var note = document.createElement("p");
    note.className = "search-empty";
    note.setAttribute("aria-live", "polite");
    dialog.appendChild(input);
    dialog.appendChild(list);
    dialog.appendChild(note);
    document.body.appendChild(dialog);

    var hint = "Tippen, um zu suchen. Mit den Pfeiltasten wählen, mit Enter öffnen.";
    var selected = 0;
    var timer = null;
    var latest = 0;

    function mark() {
      Array.prototype.forEach.call(list.children, function (item, index) {
        item.setAttribute("aria-selected", index === selected ? "true" : "false");
        if (index === selected) item.scrollIntoView({ block: "nearest" });
      });
    }

    function show(results, query) {
      list.textContent = "";
      results.forEach(function (result) {
        var item = document.createElement("li");
        item.setAttribute("role", "option");
        var link = document.createElement("a");
        link.href = result.url;
        var text = document.createElement("span");
        text.textContent = result.label;
        if (result.detail) {
          var detail = document.createElement("span");
          detail.className = "search-detail";
          detail.textContent = result.detail;
          text.appendChild(detail);
        }
        var kind = document.createElement("span");
        kind.className = "search-kind";
        kind.textContent = result.kind;
        link.appendChild(text);
        link.appendChild(kind);
        item.appendChild(link);
        list.appendChild(item);
      });
      selected = 0;
      mark();
      note.hidden = results.length > 0;
      note.textContent = query ? "Keine Treffer für „" + query + "“." : hint;
    }

    function search() {
      var query = input.value.trim();
      var request = ++latest;
      if (!query) {
        show([], "");
        return;
      }
      var url = new URL(opener.dataset.searchUrl, window.location.href);
      url.searchParams.set("q", query);
      fetch(url.pathname + url.search, { headers: { Accept: "application/json" } })
        .then(function (response) {
          return response.ok ? response.json() : { results: [] };
        })
        .then(function (data) {
          // Eine ältere Antwort darf die jüngere nicht überschreiben.
          if (request === latest) show(data.results || [], query);
        })
        .catch(function () {
          if (request === latest) show([], query);
        });
    }

    function open() {
      if (dialog.open) return;
      input.value = "";
      show([], "");
      dialog.showModal();
      input.focus();
    }

    opener.addEventListener("click", open);
    document.addEventListener("keydown", function (event) {
      if ((event.metaKey || event.ctrlKey) && !event.altKey && event.key.toLowerCase() === "k") {
        event.preventDefault();
        open();
      }
    });
    input.addEventListener("input", function () {
      window.clearTimeout(timer);
      timer = window.setTimeout(search, 150);
    });
    input.addEventListener("keydown", function (event) {
      var count = list.children.length;
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        if (!count) return;
        selected = (selected + (event.key === "ArrowDown" ? 1 : -1) + count) % count;
        mark();
      } else if (event.key === "Enter") {
        var link = list.children[selected] && list.children[selected].querySelector("a");
        if (link) {
          event.preventDefault();
          window.location.href = link.href;
        }
      }
    });
    // Klick neben den Dialog schließt ihn.
    dialog.addEventListener("click", function (event) {
      if (event.target === dialog) dialog.close();
    });
    if (!/Mac|iPhone|iPad/.test(window.navigator.platform || "")) {
      var key = opener.querySelector("kbd");
      if (key) key.textContent = "Strg K";
    }
  }

  // <button data-toggle-all="#bereich" data-label-open="…" data-label-close="…">:
  // klappt alle <details> im Bereich auf oder zu.
  function setupToggleAll() {
    document.querySelectorAll("[data-toggle-all]").forEach(function (button) {
      button.addEventListener("click", function () {
        var area = document.querySelector(button.dataset.toggleAll);
        if (!area) return;
        var items = Array.prototype.slice.call(area.querySelectorAll("details"));
        var open = items.some(function (item) {
          return !item.open;
        });
        items.forEach(function (item) {
          item.open = open;
        });
        button.textContent = open ? button.dataset.labelClose : button.dataset.labelOpen;
      });
    });
  }

  // <table data-sort-server data-sort="date" data-sort-dir="desc">: paginierte
  // Listen sortiert der Server über ?sort=<data-sort-key>&dir=asc|desc.
  // <table data-no-sort>, <th data-no-sort>: nicht sortierbar.
  // <tr data-sort-child>: gehört zur Zeile davor; <tr data-sort-fixed>: bleibt
  // stehen (vor den übrigen Zeilen oben, sonst unten – z. B. Anfangssaldo, Summe).
  // <td data-sort-value="…">: Sortierwert statt des angezeigten Texts.
  var collator = new Intl.Collator("de", { numeric: true, sensitivity: "base" });

  function setupTableSort(table) {
    if (table.hasAttribute("data-no-sort") || !table.tHead || !table.tBodies.length) return;
    if (table.tBodies.length > 1) return; // Zeilengruppen (Buchungszeilen-Eingabe)
    var headerRow = table.tHead.rows[table.tHead.rows.length - 1];
    if (!headerRow) return;
    var server = table.hasAttribute("data-sort-server");
    var column = 0;
    Array.prototype.forEach.call(headerRow.cells, function (th) {
      var index = column;
      column += th.colSpan || 1;
      var key = th.dataset.sortKey;
      if (th.hasAttribute("data-no-sort") || !th.textContent.trim()) return;
      if (server ? !key : th.colSpan > 1) return;
      var button = document.createElement("button");
      button.type = "button";
      button.className = "th-sort";
      while (th.firstChild) button.appendChild(th.firstChild);
      th.appendChild(button);
      th.classList.add("sortable");
      if (server) {
        if (table.dataset.sort === key) {
          th.setAttribute("aria-sort", table.dataset.sortDir === "desc" ? "descending" : "ascending");
        }
        button.addEventListener("click", function () {
          var url = new URL(window.location.href);
          var current = th.getAttribute("aria-sort");
          url.searchParams.set("sort", key);
          url.searchParams.set("dir", current === "ascending" ? "desc" : "asc");
          url.searchParams.delete("offset");
          url.hash = "";
          window.location.assign(url.toString());
        });
      } else {
        button.addEventListener("click", function () {
          sortTableBy(table, headerRow, th, index);
        });
      }
    });
  }

  function sortTableBy(table, headerRow, th, index) {
    var tbody = table.tBodies[0];
    var groups = rowGroups(tbody);
    if (!groups.rows.length) return;
    var state = th.getAttribute("aria-sort");
    var next = state === "ascending" ? "descending" : state === "descending" ? null : "ascending";
    Array.prototype.forEach.call(headerRow.cells, function (cell) {
      cell.removeAttribute("aria-sort");
    });
    var ordered = groups.rows.slice();
    if (next) {
      var keys = columnKeys(ordered, index);
      var direction = next === "ascending" ? 1 : -1;
      ordered.sort(function (a, b) {
        var ka = keys.get(a);
        var kb = keys.get(b);
        // Leere Zellen stehen immer am Ende.
        if (ka === null || kb === null) {
          return ka === kb ? a.position - b.position : ka === null ? 1 : -1;
        }
        var result = typeof ka === "number" ? ka - kb : collator.compare(ka, kb);
        return result * direction || a.position - b.position;
      });
      th.setAttribute("aria-sort", next);
    } else {
      ordered.sort(function (a, b) {
        return a.position - b.position;
      });
    }
    var fragment = document.createDocumentFragment();
    groups.top.concat(ordered, groups.bottom).forEach(function (group) {
      group.rows.forEach(function (row) {
        fragment.appendChild(row);
      });
    });
    tbody.appendChild(fragment);
  }

  // Zeilengruppen in Ursprungsreihenfolge (beim ersten Sortieren gemerkt).
  function rowGroups(tbody) {
    var rows = Array.prototype.slice.call(tbody.rows);
    if (rows.length && !rows[0].dataset.sortPosition) {
      rows.forEach(function (row, position) {
        row.dataset.sortPosition = String(position);
      });
    }
    rows.sort(function (a, b) {
      return a.dataset.sortPosition - b.dataset.sortPosition;
    });
    var result = { top: [], rows: [], bottom: [] };
    var current = null;
    rows.forEach(function (row) {
      if (row.hasAttribute("data-sort-child") && current) {
        current.rows.push(row);
        return;
      }
      current = { rows: [row], position: Number(row.dataset.sortPosition) };
      var lone = row.cells.length === 1 && row.cells[0].colSpan > 1;
      if (row.hasAttribute("data-sort-fixed") || lone) {
        (result.rows.length ? result.bottom : result.top).push(current);
      } else {
        result.rows.push(current);
      }
    });
    return result;
  }

  function cellAt(row, index) {
    var column = 0;
    for (var i = 0; i < row.cells.length; i++) {
      var cell = row.cells[i];
      if (index < column + (cell.colSpan || 1)) return column === index ? cell : null;
      column += cell.colSpan || 1;
    }
    return null;
  }

  // Sortierschlüssel je Gruppe: Zahl (Datum, Betrag) oder Text, leer = null.
  // Eine Spalte gilt nur als numerisch, wenn alle nichtleeren Werte es sind.
  function columnKeys(groups, index) {
    var raw = groups.map(function (group) {
      var cell = cellAt(group.rows[0], index);
      if (!cell) return "";
      if (cell.dataset.sortValue !== undefined) return cell.dataset.sortValue.trim();
      return cell.textContent.replace(/\s+/g, " ").trim();
    });
    var parsed = raw.map(parseSortValue);
    var numeric = parsed.every(function (value, i) {
      return value !== null || isEmptyText(raw[i]);
    });
    var keys = new Map();
    groups.forEach(function (group, i) {
      if (isEmptyText(raw[i])) keys.set(group, null);
      else keys.set(group, numeric ? parsed[i] : raw[i]);
    });
    return keys;
  }

  function isEmptyText(text) {
    return text === "" || text === "–" || text === "-" || text === "—";
  }

  function parseSortValue(text) {
    // Datum (TT.MM.JJJJ [HH:MM]) oder ISO-Datum am Anfang der Zelle.
    var match = /^(\d{2})\.(\d{2})\.(\d{4})(?:,? (\d{2}):(\d{2}))?/.exec(text);
    if (match) {
      return Number(match[3] + match[2] + match[1] + (match[4] || "00") + (match[5] || "00"));
    }
    match = /^(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{2}):(\d{2}))?/.exec(text);
    if (match) {
      return Number(match[1] + match[2] + match[3] + (match[4] || "00") + (match[5] || "00"));
    }
    // Betrag/Zahl mit optionaler Einheit: 1.234,56 € · -12,5 % · 30 Tage · 19.00
    match = /^([+\-−]?)\s*([\d.]+(?:,\d+)?)\s*(?:€|EUR|%|Tage?)?$/.exec(text);
    if (!match) return null;
    var digits = match[2];
    if (digits.indexOf(",") >= 0 || /^\d{1,3}(\.\d{3})+$/.test(digits)) {
      digits = digits.replace(/\./g, "").replace(",", ".");
    }
    var number = Number(digits);
    if (isNaN(number)) return null;
    return match[1] && match[1] !== "+" ? -number : number;
  }

  // FinTS-Bankzugang: BLZ in der importierten Bankenliste nachschlagen und die
  // PIN/TAN-URL vorschlagen (überschreibt keine von Hand eingetragene URL).
  // <input data-fints-lookup="/bank/fints/institut" data-fints-url-target="#url"
  //        data-fints-info="#info">
  function setupFintsLookup(input) {
    var urlField = document.querySelector(input.dataset.fintsUrlTarget);
    var info = document.querySelector(input.dataset.fintsInfo);
    var options = urlField && urlField.list;
    var autoFilled = "";
    var lastBlz = "";
    if (!urlField || !info) return;

    function show(text) {
      info.textContent = text;
    }

    function lookup() {
      var blz = input.value.replace(/\s+/g, "");
      if (blz === lastBlz) return;
      lastBlz = blz;
      if (!/^[0-9]{8}$/.test(blz)) {
        show("");
        return;
      }
      fetch(input.dataset.fintsLookup + "?blz=" + encodeURIComponent(blz), {
        credentials: "same-origin",
        headers: { Accept: "application/json" },
      })
        .then(function (response) {
          return response.json();
        })
        .then(function (data) {
          if (blz !== lastBlz) return;
          var institutes = data.institutes || [];
          var urls = data.fints_urls || [];
          if (options) {
            options.textContent = "";
            urls.forEach(function (url) {
              var option = document.createElement("option");
              option.value = url;
              options.appendChild(option);
            });
          }
          if (!institutes.length) {
            show("BLZ nicht in der FinTS-Bankenliste.");
          } else {
            var first = institutes[0];
            var label = first.name + (first.city ? ", " + first.city : "") +
              (first.bic ? " (BIC " + first.bic + ")" : "");
            if (!urls.length) {
              show(label + " — laut Bankenliste kein PIN/TAN-Zugang.");
            } else if (urls.length > 1) {
              show(label + " — mehrere FinTS-URLs, bitte eine auswählen.");
            } else {
              show(label);
            }
          }
          if (!urlField.value || urlField.value === autoFilled) {
            autoFilled = urls.length === 1 ? urls[0] : "";
            urlField.value = autoFilled;
          }
        })
        .catch(function () {
          show("");
        });
    }

    input.addEventListener("change", lookup);
    input.addEventListener("input", function () {
      if (input.value.replace(/\s+/g, "").length === 8) lookup();
    });
  }

  // Belegpostfach: prüft die Anmeldung, ohne zu speichern, und bietet die Ordner zur Auswahl an.
  // <form data-mailbox-form="/belegpostfach/pruefen"> mit [data-mailbox-check] (Knopf),
  // [data-mailbox-result] (Meldung) und <select data-mailbox-folders>.
  function setupMailboxCheck(form) {
    var button = form.querySelector("[data-mailbox-check]");
    var result = form.querySelector("[data-mailbox-result]");
    var folders = form.querySelector("[data-mailbox-folders]");
    var folder = form.elements.folder;
    if (!button || !result || !folders || !folder) return;

    function show(text, failed) {
      result.textContent = text;
      result.className = failed ? "negative" : "";
    }

    function option(value, label) {
      var element = document.createElement("option");
      element.value = value;
      element.textContent = label;
      return element;
    }

    button.hidden = false;
    button.addEventListener("click", function () {
      button.disabled = true;
      show("Verbindung wird geprüft …");
      fetch(form.dataset.mailboxForm, {
        method: "POST",
        body: new FormData(form),
        credentials: "same-origin",
        headers: { Accept: "application/json" },
      })
        .then(function (response) {
          return response.json();
        })
        .then(function (data) {
          if (data.error) {
            show(data.error, true);
            return;
          }
          folders.textContent = "";
          folders.appendChild(option("", "Ordner wählen …"));
          data.folders.forEach(function (name) {
            folders.appendChild(option(name, name));
          });
          if (data.folder_exists) folders.value = data.folder;
          folders.hidden = false;
          if (data.folder && !data.folder_exists) {
            show("Anmeldung gelungen, aber den Ordner „" + data.folder + "“ gibt es nicht.", true);
          } else if (data.folder) {
            show("Anmeldung gelungen. E-Mails im Ordner: " + data.messages + ".");
          } else {
            show("Anmeldung gelungen. Bitte unten den Ordner wählen.");
          }
        })
        .catch(function () {
          show("Die Prüfung ist fehlgeschlagen. Bitte die Seite neu laden.", true);
        })
        .then(function () {
          button.disabled = false;
        });
    });
    folders.addEventListener("change", function () {
      if (folders.value) folder.value = folders.value;
    });
  }

  // Ein Anker (#id) öffnet die aufklappbare Karte, in der er liegt oder die er meint.
  function openDetailsForHash() {
    if (!window.location.hash || window.location.hash.length < 2) return;
    var target;
    try {
      target = document.querySelector(window.location.hash);
    } catch (error) {
      return;
    }
    if (!target) return;
    var details = target.tagName === "DETAILS" ? target : target.closest("details");
    while (details) {
      details.open = true;
      details = details.parentElement && details.parentElement.closest("details");
    }
  }

  // Geschäftspartner einer Buchungszeile: Auf Debitoren-/Kreditoren-Sammelkonten
  // (Nebenbuch) zeigt die Auswahl nur Kunden bzw. Lieferanten, auf allen anderen
  // Konten alle Partner (Partnerbezug). Das Feld bleibt aktiv (sonst verschieben
  // sich die Zeilenwerte beim Absenden).
  function syncPartnerSelect(accountSelect) {
    var line = accountSelect.closest(".line-group, .journal-line");
    var partnerSelect = line && line.querySelector("[data-partner-select]");
    if (!partnerSelect) return;
    var selected = accountSelect.options[accountSelect.selectedIndex];
    var subledger = selected ? selected.dataset.subledger : "";
    Array.prototype.forEach.call(partnerSelect.options, function (option) {
      if (!option.value) return;
      var allowed = !subledger ||
        (subledger === "debtor" && option.hasAttribute("data-debtor")) ||
        (subledger === "creditor" && option.hasAttribute("data-creditor"));
      option.hidden = !allowed;
      option.disabled = !allowed;
    });
    var current = partnerSelect.options[partnerSelect.selectedIndex];
    if (current && current.disabled) partnerSelect.value = "";
  }

  // Buchungsmaske: Summe Soll/Haben inklusive automatischer Steuerzeilen live
  // anzeigen und Zeilen entfernen (mindestens zwei bleiben stehen).
  function parseAmount(raw) {
    var text = (raw || "").replace(/[\s€]/g, "");
    // „300.000“ ohne Komma: Tausenderpunkte, wie plain_number auf dem Server.
    if (text.indexOf(",") >= 0 || /^[+\-−]?[1-9]\d{0,2}(\.\d{3})+$/.test(text)) {
      text = text.replace(/\./g, "").replace(",", ".");
    }
    var value = parseFloat(text);
    return isNaN(value) ? 0 : value;
  }

  function formatAmount(value) {
    return value.toLocaleString("de-DE", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function setupLineTotals() {
    var output = document.querySelector("[data-line-totals]");
    var table = output && document.querySelector("#journal-lines");
    if (!output || !table) return;

    function update() {
      var debit = 0;
      var credit = 0;
      table.querySelectorAll("tbody.line-group").forEach(function (group) {
        var amount = parseAmount((group.querySelector("[name=line_amount]") || {}).value);
        var side = (group.querySelector("[name=line_side]") || {}).value;
        var tax = group.querySelector("[name=line_tax_code_id]");
        var option = tax && tax.options[tax.selectedIndex];
        var rate = option && option.dataset.rate ? parseFloat(option.dataset.rate) : 0;
        var total = amount + Math.round(amount * rate) / 100;
        if (side === "credit") credit += total; else debit += total;
      });
      var difference = Math.round((debit - credit) * 100) / 100;
      output.textContent = "Soll " + formatAmount(debit) + " · Haben " + formatAmount(credit) +
        (difference === 0 ? " · ausgeglichen" : " · Differenz " + formatAmount(difference));
      output.classList.toggle("negative", difference !== 0);
    }

    table.addEventListener("input", update);
    table.addEventListener("change", update);
    table.addEventListener("click", function (event) {
      var button = event.target.closest && event.target.closest("[data-remove-line]");
      if (!button) return;
      var groups = table.querySelectorAll("tbody.line-group");
      var group = button.closest("tbody.line-group");
      if (group && groups.length > 2) {
        group.remove();
        update();
      }
    });
    var addButton = document.querySelector('[data-add-row="#journal-lines"]');
    if (addButton) addButton.addEventListener("click", update);
    update();
  }

  // Rechnungsentwurf: Positionen entfernen und Summen live anzeigen. Die Steuer wird wie auf dem
  // Server je Steuersatz aus der Summe gerundet; ohne Regelbesteuerung gibt es keine Steuer.
  function setupInvoiceLines() {
    var body = document.querySelector("#invoice-lines");
    var output = document.querySelector("[data-invoice-totals]");
    if (!body || !output) return;
    var treatment = document.querySelector("[name=tax_treatment]");

    function update() {
      var netByRate = {};
      var net = 0;
      body.querySelectorAll("tr.invoice-line").forEach(function (row) {
        var quantity = parseAmount(row.querySelector("[name=line_quantity]").value);
        var price = parseAmount(row.querySelector("[name=line_unit_price]").value);
        var amount = Math.round(quantity * price * 100) / 100;
        var tax = row.querySelector("[name=line_tax_code_id]");
        var option = tax.options[tax.selectedIndex];
        var rate = option && option.dataset.rate ? option.dataset.rate : "0";
        row.querySelector("[data-line-net]").textContent = formatAmount(amount);
        net += amount;
        netByRate[rate] = (netByRate[rate] || 0) + amount;
      });
      var tax = 0;
      if (!treatment || treatment.value === "standard") {
        Object.keys(netByRate).forEach(function (rate) {
          tax += Math.round(netByRate[rate] * parseFloat(rate)) / 100;
        });
      }
      output.textContent = "Netto " + formatAmount(net) + " · Umsatzsteuer " + formatAmount(tax) +
        " · Gesamt " + formatAmount(net + tax);
    }

    body.addEventListener("input", update);
    body.addEventListener("change", update);
    body.addEventListener("click", function (event) {
      var button = event.target.closest && event.target.closest("[data-remove-invoice-line]");
      if (!button || body.querySelectorAll("tr.invoice-line").length < 2) return;
      button.closest("tr.invoice-line").remove();
      update();
    });
    var addButton = document.querySelector('[data-add-row="#invoice-lines"]');
    if (addButton) addButton.addEventListener("click", update);
    if (treatment) treatment.addEventListener("change", update);
    update();
  }

  // Journal: „Partner zuordnen“ öffnet einen gemeinsamen Dialog und setzt das
  // Formularziel auf die gewählte Buchung. Ohne Popover-API bleibt der Link zur
  // Detailseite.
  function setupPartnerPanel() {
    var panel = document.querySelector("[data-partner-panel]");
    if (!panel || typeof panel.showPopover !== "function") return;
    var form = panel.querySelector("[data-partner-panel-form]");
    var title = panel.querySelector("[data-partner-panel-title]");
    var select = form && form.querySelector("select[name=partner_id]");
    document.querySelectorAll("[data-assign-partner]").forEach(function (link) {
      link.addEventListener("click", function (event) {
        if (!form) return;
        event.preventDefault();
        form.action = link.dataset.assignPartner;
        if (title) {
          title.textContent = link.dataset.postingNumber + " · " + (link.dataset.description || "");
        }
        if (select) select.value = "";
        panel.showPopover();
        if (select) select.focus();
      });
    });
  }

  // Buchungsdetail: einen Partner in alle Zeilenauswahlen übernehmen, soweit er
  // dort zulässig ist (Sammelkonten nur mit passender Rolle).
  function setupPartnerFill() {
    var container = document.querySelector("[data-partner-fill]");
    if (!container) return;
    var source = container.querySelector("select");
    var button = container.querySelector("[data-partner-fill-apply]");
    if (!source || !button) return;
    button.addEventListener("click", function () {
      if (!source.value) return;
      var skipped = 0;
      document.querySelectorAll("select[data-line-partner]").forEach(function (select) {
        var option = select.querySelector('option[value="' + source.value + '"]');
        if (option && !option.disabled) {
          select.value = source.value;
        } else {
          skipped += 1;
        }
      });
      if (skipped) {
        window.alert(
          skipped + " Zeile(n) nicht übernommen: Auf Sammelkonten muss die Rolle passen."
        );
      }
    });
  }

  // Hintergrundaufträge (Belegabgleich, Firmenwissen-Upload): laufende Aufträge auf jeder
  // Seite verfolgen und bei Abschluss Bescheid geben (Browser-Benachrichtigung, sonst
  // Hinweis oben). Die Status-URL kann notice_title, notice_detail und page_label liefern.
  // <form data-match-start>: fragt vor dem Absenden nach der Erlaubnis für
  // Benachrichtigungen (geht nur bei einer Nutzeraktion).
  // <span data-match-job="<Status-URL>" data-match-job-file="…">: laufender Auftrag;
  // er wird in localStorage gemerkt, damit auch andere Seiten und Tabs melden.
  var MATCH_JOBS_KEY = "obh.matchJobs";
  var MATCH_JOB_POLL_MS = 5000;
  // Danach nicht mehr nachfragen (z. B. abgemeldet: Status-URL liefert die Anmeldung).
  var MATCH_JOB_MAX_AGE_MS = 30 * 60 * 1000;

  function loadMatchJobs() {
    try {
      return JSON.parse(window.localStorage.getItem(MATCH_JOBS_KEY)) || {};
    } catch (error) {
      return {};
    }
  }

  function saveMatchJobs(jobs) {
    try {
      window.localStorage.setItem(MATCH_JOBS_KEY, JSON.stringify(jobs));
    } catch (error) {
      // Ohne Speicher meldet nur die Abgleichsseite selbst.
    }
  }

  function setupMatchJobs() {
    document.querySelectorAll("form[data-match-start]").forEach(function (form) {
      form.addEventListener("submit", function (event) {
        if (!("Notification" in window) || Notification.permission !== "default") return;
        event.preventDefault();
        var send = function () {
          form.submit();
        };
        try {
          Notification.requestPermission().then(send, send);
        } catch (error) {
          send();
        }
      });
    });

    var jobs = loadMatchJobs();
    document.querySelectorAll("[data-match-job]").forEach(function (element) {
      var url = element.dataset.matchJob;
      if (!jobs[url]) jobs[url] = { file: element.dataset.matchJobFile || "", since: Date.now() };
    });
    saveMatchJobs(jobs);
    scheduleMatchJobPoll();
  }

  function scheduleMatchJobPoll() {
    var jobs = loadMatchJobs();
    var now = Date.now();
    Object.keys(jobs).forEach(function (url) {
      if (now - (jobs[url].since || 0) > MATCH_JOB_MAX_AGE_MS) delete jobs[url];
    });
    saveMatchJobs(jobs);
    if (Object.keys(jobs).length) window.setTimeout(pollMatchJobs, MATCH_JOB_POLL_MS);
  }

  function pollMatchJobs() {
    var requests = Object.keys(loadMatchJobs()).map(function (url) {
      return fetch(url, { headers: { Accept: "application/json" }, credentials: "same-origin" })
        .then(function (response) {
          if (response.status === 403 || response.status === 404) return { status: "gone" };
          var type = response.headers.get("Content-Type") || "";
          if (!response.ok || type.indexOf("application/json") === -1) return null;
          return response.json();
        })
        .then(function (job) {
          if (!job) return;
          if (job.status === "running") showMatchJobProgress(url, job);
          else finishMatchJob(url, job);
        })
        .catch(function () {
          // Netzfehler: beim nächsten Durchlauf erneut versuchen.
        });
    });
    Promise.all(requests).then(scheduleMatchJobPoll);
  }

  function findMatchJobBadge(url) {
    var badge = null;
    document.querySelectorAll("[data-match-job]").forEach(function (element) {
      if (element.dataset.matchJob === url) badge = element;
    });
    return badge;
  }

  function showMatchJobProgress(url, job) {
    var badge = findMatchJobBadge(url);
    var note = badge && badge.nextElementSibling;
    if (note && job.progress) note.textContent = job.progress;
  }

  function finishMatchJob(url, job) {
    var jobs = loadMatchJobs();
    var known = jobs[url];
    delete jobs[url];
    saveMatchJobs(jobs);
    // Fehlt der Eintrag, hat ein anderer Tab den Abschluss schon gemeldet.
    if (!known || job.status === "gone") return;

    var done = job.status === "done";
    var title = job.notice_title || (done ? "Belegabgleich fertig" : "Belegabgleich fehlgeschlagen");
    var detail = done
      ? job.notice_detail
        ? job.notice_detail
        : job.suggestion_type === "match"
        ? "Passende Buchung gefunden – bitte prüfen und freigeben."
        : "Vorschlag für eine neue Buchung liegt zur Freigabe bereit."
      : job.error || "Unbekannter Fehler.";
    var body = (job.file_name || known.file) + ": " + detail;
    showMatchJobResult(url, job, title, body);

    if (!("Notification" in window) || Notification.permission !== "granted") return;
    try {
      var notification = new Notification(title, { body: body, tag: "obh-job-" + url });
      notification.onclick = function () {
        window.focus();
        window.location.href = job.page_url;
        notification.close();
      };
    } catch (error) {
      // Manche Mobilbrowser erlauben Benachrichtigungen nur über einen Service Worker.
    }
  }

  // Auf der Abgleichsseite die Zeile aktualisieren, sonst einen Hinweis oben einblenden.
  function showMatchJobResult(url, job, title, body) {
    var link = document.createElement("a");
    link.href = job.page_url;
    var badge = findMatchJobBadge(url);
    if (badge) {
      badge.className = job.status === "done" ? "badge badge-success" : "badge badge-danger";
      badge.textContent = job.status === "done" ? "Fertig" : "Fehlgeschlagen";
      link.textContent = job.page_label || "Seite neu laden";
      var note = badge.nextElementSibling;
      if (note) note.replaceChildren(link);
      return;
    }
    var list = document.querySelector(".flash-list");
    if (!list) {
      list = document.createElement("ul");
      list.className = "flash-list";
      document.body.insertBefore(list, document.querySelector("main"));
    }
    var item = document.createElement("li");
    item.className = job.status === "done" ? "success" : "error";
    item.textContent = title + " – " + body + " ";
    link.textContent = job.page_label || "Zum Belegabgleich";
    item.appendChild(link);
    list.appendChild(item);
  }

  document.addEventListener("change", function (event) {
    if (event.target.matches && event.target.matches("[data-subledger-account]")) {
      syncPartnerSelect(event.target);
    }
  });

  // Partnererkennung: Vorschlag übernehmen, Lieferant anlegen, E-Rechnung prüfen.
  // Die Prüfung ersetzt den Bereich in der Maske, deshalb per Delegation.
  function partnerSelect(element) {
    var field = element.closest("[data-partner-field]");
    return field ? field.querySelector("[data-partner-select]") : null;
  }

  function createPartner(button) {
    var panel = button.closest("[data-partner-create]");
    var message = panel.querySelector("[data-partner-create-message]");
    var body = new FormData();
    body.append("_csrf_token", panel.dataset.csrf);
    body.append("company_id", panel.dataset.companyId);
    panel.querySelectorAll("[data-field]").forEach(function (input) {
      body.append(input.dataset.field, input.value.trim());
    });
    button.disabled = true;
    fetch(panel.dataset.url, {
      method: "POST",
      body: body,
      credentials: "same-origin",
      headers: { Accept: "application/json" },
    })
      .then(function (response) {
        return response.json().then(function (data) {
          return { ok: response.ok, data: data };
        });
      })
      .then(function (result) {
        if (!result.ok) {
          message.textContent = result.data.error || "Der Lieferant konnte nicht angelegt werden.";
          button.disabled = false;
          return;
        }
        var label = result.data.number + " " + result.data.name;
        var select = partnerSelect(panel);
        if (select) {
          var option = document.createElement("option");
          option.value = result.data.id;
          option.textContent = label;
          select.appendChild(option);
          select.value = String(result.data.id);
        }
        message.textContent = ["Angelegt: " + label + "."]
          .concat(result.data.hints || [])
          .join(" ");
      })
      .catch(function () {
        message.textContent = "Der Lieferant konnte nicht angelegt werden.";
        button.disabled = false;
      });
  }

  document.addEventListener("click", function (event) {
    var pick = event.target.closest("[data-partner-pick]");
    if (pick) {
      var select = partnerSelect(pick);
      if (select) select.value = pick.dataset.partnerPick;
      return;
    }
    var submit = event.target.closest("[data-partner-create-submit]");
    if (submit) createPartner(submit);
  });

  document.querySelectorAll("input[data-einvoice-preview]").forEach(function (input) {
    var latest = 0;
    var target = document.querySelector(input.dataset.einvoiceTarget);
    var initial = target ? target.innerHTML : "";
    input.addEventListener("change", function () {
      if (!target) return;
      // Die Prüfung der vorigen Datei gilt nicht für die neue, auch wenn diese scheitert.
      target.innerHTML = initial;
      if (!input.files.length) return;
      var request = ++latest;
      fetch(input.dataset.einvoicePreview, {
        method: "POST",
        body: new FormData(input.form),
        credentials: "same-origin",
      })
        .then(function (response) {
          // Sonst (Sitzung abgelaufen, CSRF) bleibt die Auswahl „Automatisch“ stehen.
          if (response.redirected) return null;
          return response.ok || response.status === 422 ? response.text() : null;
        })
        .then(function (html) {
          if (html !== null && request === latest) target.innerHTML = html;
        })
        .catch(function () {});
    });
  });

  // Sicherheitsabfrage (data-confirm am Formular oder Submit-Button) und
  // Doppel-Submit-Schutz für alle Formulare.
  document.addEventListener("submit", function (event) {
    var form = event.target;
    var source = null;
    if (form.dataset && form.dataset.confirm) {
      source = form;
    } else if (event.submitter && event.submitter.dataset.confirm) {
      source = event.submitter;
    }
    if (source && !window.confirm(source.dataset.confirm)) {
      event.preventDefault();
      return;
    }
    // Buttons erst nach dem Tick deaktivieren, damit ein Button-Wert
    // noch mitgesendet wird.
    window.setTimeout(function () {
      form
        .querySelectorAll("button[type=submit], input[type=submit]")
        .forEach(function (button) {
          button.disabled = true;
        });
    }, 0);
  });
})();
