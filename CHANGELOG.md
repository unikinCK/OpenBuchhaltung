# Changelog

Alle nennenswerten Änderungen an OpenBuchhaltung werden hier festgehalten.
Das Format folgt [Keep a Changelog](https://keepachangelog.com/de/1.1.0/), die
Versionierung [SemVer](https://semver.org/lang/de/). Releases tragen den Git-Tag
`v<Version>`; die Version steht in `pyproject.toml` (`[project] version`) und wird
über `GET /api/v1/health` sowie im Prüferexport-Manifest ausgegeben.

## [Unreleased]

### Lohn: Korrekturen beim Firmenwagen
- **Behoben:** Ob ein Elektrofahrzeug mit einem Viertel oder der Hälfte zählt, richtet sich jetzt nach der ersten
  Überlassung an einen Arbeitnehmer statt nach der Anschaffung (BMF-Schreiben vom 05.11.2021, Rn. 22).
- **Behoben:** Wechselt der Firmenwagen im Monat, wird nur der länger überlassene versteuert, bisher beide
  (BMF-Schreiben vom 03.03.2022, Rn. 15). Gleichzeitig überlassene Wagen zählen weiterhin alle.
- **Behoben:** Die Umsatzsteuer-Voranmeldung meldet die Ausgleichszeile eines besteuerten Elektrofahrzeugs nicht mehr als
  „Ertragszeile ohne Umsatzsteuer“. Die Kennzahlen ändern sich nicht.
- **Geändert (API/MCP):** Das Feld `acquisition_date` der Sachbezüge heißt `first_provided_on` und darf nicht nach
  `valid_from` liegen.
- **Betrieb:** Migration 0093 benennt das Feld um. Steht dort schon ein Anschaffungsdatum, bitte prüfen, ob es auch der Tag
  der ersten Überlassung ist.

### Lohn: Lohnsteuerbescheinigung als PDF
- **Neu:** Zu jedem Mitarbeiter gibt es die Lohnsteuerbescheinigung als PDF, für ein Jahr aus den gebuchten Lohnläufen
  („Lohn → Mitarbeiter“) und für einen Lohnmonat mit den Jahreswerten daneben („Lohnläufe“). Die Zeilen folgen dem
  amtlichen Muster: Bruttoarbeitslohn samt Sachbezügen, Lohnsteuer, Solidaritätszuschlag, Kirchensteuer.
- **Neu (API/MCP):** `GET /api/v1/payroll/employees/<id>/wage-tax-certificates/<JJJJ oder JJJJ-MM>` (mit `/content` als
  Base64) und `download_wage_tax_certificate`.
- Übermittelt wird nichts. Die Abgabe bis Ende Februar des Folgejahres läuft weiter über Mein ELSTER, das PDF liefert die
  Werte dafür. Was OpenBuchhaltung nicht führt, etwa die Sozialversicherung nach Zweigen, steht als Hinweis darauf.

### Lohn: Sachbezüge und Firmenwagen
- **Neu:** Beim Mitarbeiter lassen sich laufende Sachbezüge hinterlegen. Ein Firmenwagen wird nach der 1-%-Regelung samt
  0,03 % je Entfernungskilometer bewertet, bei Elektro- und begünstigten Hybridfahrzeugen mit einem Viertel oder der
  Hälfte des Listenpreises. Andere Sachbezüge haben einen festen Monatswert, auf Wunsch mit der Freigrenze von 50 €.
- **Neu:** Der Lohnlauf rechnet Steuer und Beiträge auf Gehalt und Sachbezüge, zahlt die Sachbezüge aber nicht aus. Die
  Gehaltsabrechnung zeigt beides getrennt und nennt den Rechenweg.
- **Neu:** Die Buchung stellt den Sachbezug in den Personalaufwand und gegen verrechnete Sachbezüge. Mit hinterlegtem
  Umsatzsteuercode wird die Umsatzsteuer herausgerechnet, beim Firmenwagen immer vom vollen Listenpreis.
- **Neu (API/MCP):** `/api/v1/payroll/employees/<id>/benefits` und `/api/v1/payroll/benefits/<id>`, Werkzeuge
  `list_payroll_benefits`, `create_payroll_benefit`, `update_payroll_benefit` und `delete_payroll_benefit`. Lohnläufe
  liefern je Mitarbeiter `benefits_in_kind`; `gross_pay` enthält die Sachbezüge.
- Nicht enthalten: Fahrtenbuch, Einzelbewertung der Fahrten (0,002 %), Familienheimfahrten, Zuzahlungen des Mitarbeiters,
  Begrenzung auf die Gesamtkosten und Pauschalversteuerung.
- **Betrieb:** Migration 0092. Bestehende Entwürfe bleiben unverändert; zum Übernehmen löschen und neu erstellen.

### Lohn: Entwurf eines Lohnlaufs ändern oder löschen
- **Neu:** Solange ein Lohnlauf nicht gebucht ist, lassen sich unter „Lohn → Lohnläufe“ sein Zahlungsdatum ändern und der
  Entwurf löschen, per REST (`PATCH /api/v1/payroll/runs/<id>` mit `payment_date`, `DELETE` oder `POST …/delete`) und per
  MCP (`update_payroll_run`, `delete_payroll_run`). Beides steht im Änderungsprotokoll.
- Die Beträge bleiben beim neuen Datum unverändert. Gehören dann andere Mitarbeiter in den Lauf oder hat ein externer PAP
  mit dem Datum gerechnet, verlangt OpenBuchhaltung, den Entwurf zu löschen und neu zu erstellen.

### Buchungsprüfung: Erledigtes erkennen, Vorsteuer genauer (ADR-017)
- **Neu:** Einkäufe im Ausland, deren Steuer nach § 13b UStG eine spätere Buchung nachholt, stehen getrennt mit „durch
  <Nummer> nachgeholt“ statt als offener Treffer. Voraussetzung: Die spätere Buchung nennt die Buchungsnummer des Einkaufs,
  und Konten und Beträge passen. Holen mehrere Buchungen denselben Einkauf nach, sagt der Treffer das.
- **Geändert:** Der Hinweis zu deutscher Vorsteuer bei Anbietern im Ausland nennt die Voraussetzung, dass die Steuer
  gesetzlich geschuldet ist, und rät zu prüfen, ob die eigene USt-IdNr. auf der Rechnung steht. Fehlt sie, kann wie an
  Privatkunden abgerechnet sein (One-Stop-Shop, Marktplatz).
- **Behoben:** Umbuchungen zwischen Anlagekonten stehen nicht mehr unter den fehlenden Belegen, wenn ihr Text die
  Zugangsbuchung mit Beleg nennt, und nicht mehr unter den Einkäufen im Ausland. Dasselbe gilt für eine Buchung, die nur
  § 13b nachholt, wenn alle genannten Einkäufe Belege haben.
- **Neu:** Zu Stornos eines Anlageguts, das unter neuer Nummer angelegt wurde, nennt die Prüfung den Nachfolger samt dessen
  Abschreibung, wenn Bezeichnung, Anschaffungskosten und Anschaffungsdatum eindeutig übereinstimmen.
- **Neu (API/MCP):** `GET /api/v1/booking-review` und `get_booking_review` liefern zusätzlich die Liste
  `foreign_partners_caught_up` und die Felder `caught_up_by`, `document_entries` und `successor_asset`. Bestehende Felder
  bleiben unverändert.

### Lohn: Gehaltsabrechnung als PDF
- **Neu:** Zu jedem Mitarbeiter eines Lohnlaufs gibt es eine Gehaltsabrechnung als PDF: Brutto, Lohnsteuer,
  Solidaritätszuschlag, Kirchensteuer, Sozialversicherung, Auszahlungsbetrag und die Jahressummen der gebuchten
  Lohnmonate. Herunterladen unter „Lohn → Lohnläufe“, per REST
  (`GET /api/v1/payroll/runs/<id>/employees/<id>/payslip`, mit `/content` als Base64) und per MCP (`download_payslip`).
- Ungebuchte Lohnläufe sind als Entwurf gekennzeichnet; die Übergangsregelung 2027 steht als Hinweis auf der Abrechnung.
- **Geändert:** Ein Lohnlauf hält die Lohnsteuermerkmale fest, damit spätere Änderungen am Mitarbeiter alte
  Abrechnungen nicht verändern. Ältere Läufe zeigen, was die Lohnsteuerberechnung festgehalten hat.
- Die Sozialversicherung steht in einer Summe auf der Abrechnung, weil der Lohnlauf sie nicht nach Zweigen aufteilt.

### Buchungstext offener Buchungen berichtigen
- **Neu:** Der Buchungstext lässt sich ändern, solange die Buchung nicht festgeschrieben ist: auf der Detailseite der
  Buchung, per REST (`PATCH /api/v1/journal-entries/<id>` mit `description`) und per MCP (`amend_journal_entry`). Alter
  und neuer Text stehen im Änderungsprotokoll, Beträge, Konten und Datum bleiben unverändert.
- Gesperrt bleibt der Text bei Ausgangsrechnungen und im Kassenbuch, wo er am Eintrag steht, sowie bei importierten
  E-Rechnungen: Daran erkennt der Import, dass eine Rechnung schon gebucht ist.

### Lohn: Umfang der Lohnabrechnung statt „Payroll-Compliance“
- **Geändert:** Die Seite „Lohn“ zeigt oben, was OpenBuchhaltung übernimmt (Lohnsteuer, Lohnsteuer-Anmeldung,
  SV-Beiträge nach hinterlegten Prozentsätzen) und was außerhalb zu erledigen ist (ELStAM, DEÜV-Meldungen,
  Lohnsteuerbescheinigung). Der Stand von ERiC und die Übergangsregelung 2027 stehen dabei; ein externer PAP wird nur
  genannt, wenn er eingerichtet ist.
- **Entfernt:** `PAYROLL_ELSTAM_COMMAND`, `PAYROLL_DEUEV_COMMAND` und `PAYROLL_PARAMETER_VERSION`. Sie hatten außer der
  Anzeige keine Wirkung, konnten aber „vollständig bereit“ melden. Noch gesetzte Werte werden ignoriert.
- **Geändert (API/MCP):** `GET /api/v1/payroll/readiness` und `get_payroll_readiness` liefern dieselben Listen als
  `covered` und `external`. Die Felder `full_payroll_ready`, `missing_requirements`, `parameter_version` und `checks`
  entfallen.

### Belegpostfach: Belege aus E-Mails übernehmen (ADR-018)
- **Neu:** Unter „Belegpostfach“ (Belege) richtet ein Administrator je Gesellschaft einen IMAP-Ordner ein. PDF-, JPG- und
  PNG-Anhänge sowie XML-Rechnungen daraus werden Belege ohne Buchung, von Hand abgerufen oder automatisch. „Verbindung
  prüfen“ zeigt die Ordner zur Auswahl, gespeichert wird erst nach gelungener Anmeldung.
- **Neu:** Zu jedem Beleg aus einer E-Mail stehen Absender, Betreff, Datum und Message-ID im Protokoll des
  Belegpostfachs, dort auch jeder nicht übernommene Anhang mit Grund. Dieselbe E-Mail und dieselbe Datei werden nur
  einmal übernommen.
- **Sicherheit:** Der Abruf liest nur und lässt E-Mails ungelesen. TLS ist Pflicht, das Passwort liegt verschlüsselt und
  wird nie ausgegeben. Links in E-Mails werden nicht abgerufen; Obi sieht weder Absender noch Betreff.
- **Neu:** REST `/api/v1/companies/<id>/document-mailbox` (mit `/check`, `/auto-fetch`, `/fetch`, `/messages`, `/delete`)
  und sieben MCP-Werkzeuge (`get_document_mailbox`, `set_document_mailbox` …). Belege tragen `capture_source` `email`.
- **Betrieb:** Migration 0091. Neuer Compose-Dienst `document-mailbox` (`flask document-mailbox-fetch --loop`), neue
  Variablen `DOCUMENT_MAILBOX_INTERVAL_MINUTES` (Standard 60) und `DOCUMENT_MAILBOX_ALLOWED_HOSTS` (Mailserver mit interner
  Adresse oder anderem Port).

### Documenso in der Verwaltung einrichten (ADR-014)
- **Neu:** Unter **Verwaltung → Documenso** trägt der globale Administrator interne und öffentliche Adresse, API-Token
  und Webhook-Geheimnis ein, prüft die Verbindung und entfernt die Anbindung wieder. Die Seite zeigt die fertige
  Webhook-Adresse und die Ereignisse zum Übernehmen in Documenso. Änderungen gelten sofort, ohne Neustart.
- **Neu:** Das Webhook-Geheimnis lässt sich erzeugen und wird genau einmal angezeigt. Token und Geheimnis liegen
  verschlüsselt in der Datenbank und werden nie wieder ausgegeben; eine andere interne Adresse verlangt den Token neu.
- **Neu:** REST `GET`/`PATCH /api/v1/documenso-settings`, `POST …/check`, `POST …/delete`; MCP
  `get_documenso_settings`, `update_documenso_settings`, `check_documenso_connection`, `clear_documenso_settings`. Im
  KI-Chat und in der Demo-Instanz sind sie gesperrt. Änderungen stehen ohne Geheimnisse im Audit-Log jedes Mandanten.
- **Unverändert:** Gesetzte `DOCUMENSO_*`-Umgebungsvariablen gehen vor; die Seite zeigt die betroffenen Felder gesperrt
  an. `DOCUMENSO_API_TOKEN` zählt wie bisher nur zusammen mit `DOCUMENSO_URL`.
- **Behoben:** Externe MCP-Server unter `localhost` wurden abgelehnt, wenn der Name auf die IPv6-Adresse `::1` zeigt.
- **Betrieb:** Migration 0090 (`documenso_settings`).

### Buchungsprüfung über alle Buchungen (ADR-017)
- **Neu:** Seite „Buchen → Buchungsprüfung“. Das Programm prüft alle Buchungen eines Zeitraums (Standard: die letzten
  60 Tage) auf mögliche Doppelbuchungen, fehlende Belege, Einkäufe und Verkäufe mit Partnern im Ausland ohne passende
  steuerliche Behandlung und Stornos samt Neubuchung zum selben Anlagegut. Zahlungen, Umbuchungen, Abschreibungen, Stornos
  und automatische Buchungen ohne Beleg stehen getrennt, denn sie brauchen keinen eigenen. REST
  `GET /api/v1/booking-review`, MCP `get_booking_review`.
- **Geändert:** Der Agent „Buchungsprüfung“ bekommt diese Ergebnisse vom Programm, sie stehen in jedem seiner Berichte. Er
  beurteilt die Treffer und sieht die Buchungen selbst durch, statt Doppelbuchungen in Listen zu suchen.
- **Neu:** REST `GET /api/v1/journal-entries` und MCP `list_journal_entries` liefern `total` und `next_offset` und blättern
  mit `offset`. Mit `compact=true` kommen die Buchungen in Kurzform, und jede Seite ist so groß, dass ein Sprachmodell sie
  ungekürzt bekommt. Ohne diese Angaben bleibt das Format wie bisher.
- **Behoben:** Agenten berichteten über den ganzen Zeitraum, obwohl sie von langen Listen nur den Anfang gesehen hatten.
  OpenBuchhaltung zählt jetzt mit: Fehlen Einträge, geht der Bericht einmal zurück. Liest der Agent sie nicht nach, steht am
  Anfang des Berichts „Unvollständige Datenbasis“ mit den Zahlen, zum Beispiel „20 von 150 Buchungen“. Dieselbe gekürzte
  Abfrage ein zweites Mal zu stellen, bringt dem Agenten nur noch den Hinweis, wie er weiterblättert.

### Entwicklung: schnellere CI
- **Geändert:** Die Testsuite spielt die Migrationen nicht mehr für jeden Test neu ein, sondern einmal je Testprozess, und
  kopiert danach die fertige Datenbank (`tests/conftest.py`). Tests, die den Migrationsweg selbst prüfen, tragen den
  Marker `real_migrations`. Die CI verteilt die Tests auf alle Kerne (`pytest -n auto`, neu: `pytest-xdist`).
- **Geändert:** Die CI läuft je Pull Request und auf `main`, nicht mehr zusätzlich bei jedem Push auf einen Branch. Ein
  neuer Commit im Pull Request bricht den überholten Lauf ab.

### Backup: Datenbank von Documenso
- **Neu:** `backup.sh` sichert mit dem Overlay `docker-compose.documenso.yml` auch die Datenbank von Documenso
  (`documenso.dump`), also offene Unterschriften, Konten und Protokoll. `meta.txt` nennt den Stand und die Version von
  Documenso. Ohne das Overlay ändert sich am Umfang der Sicherung nichts.
- **Betrieb:** Läuft `documenso-db` nicht, warnt das Skript und sichert den Rest. Schlägt der Dump fehl, endet es mit
  Fehler; `redeploy.sh` bricht dann vor dem Stoppen der Anwendung ab. `.env` und Zertifikat sind weiter getrennt zu
  sichern. Das Restore-Runbook ist ergänzt (`docs/compliance/produktionsbetrieb.md`, Abschnitt 6.2).

### Berichte: Schnellauswahl für den Auswertungszeitraum
- **Neu:** Unter „Berichte“ lässt sich der Zeitraum mit einem Klick auf letzten Monat, letztes Quartal, letztes Jahr oder
  YTD (laufendes Wirtschaftsjahr bis heute) stellen. Jahr und YTD richten sich nach dem Wirtschaftsjahr der
  Gesellschaft, auch wenn es abweicht. Das Häkchen „inkl. Abschlussbuchungen“, der Reiter und die Sicht
  Handels-/Steuerbilanz bleiben dabei erhalten.

### ELSTER: Voranmeldung und Lohnsteuer-Anmeldung 2027 (ADR-011)
- **Neu:** Umsatzsteuer-Voranmeldung und Lohnsteuer-Anmeldung lassen sich auch für Zeiträume 2027 mit ERiC prüfen und
  senden. Der Datensatz der Lohnsteuer-Anmeldung ist ab 2027 amtlich anders gegliedert; Kennzahlen und Bedienung
  bleiben gleich. Bis 2026 ändert sich an den Datensätzen nichts.
- **Betrieb:** Für 2027 braucht die Instanz ERiC 45 oder neuer (geprüft mit 45.2.6.0). Betreiber laden die Bibliothek im
  ELSTER-Entwicklerbereich und stellen `ELSTER_ERIC_HOST_DIR` bzw. `ELSTER_ERIC_LIBRARY_PATH` auf das neue
  `lib`-Verzeichnis um. Mit ERiC 44 gehen Zeiträume bis 2026 weiter.
- **Geändert:** Fehlt der eingebundenen ERiC-Bibliothek das Prüfmodul für das Jahr, nennt die Fehlermeldung das Modul und
  die nötige ERiC-Version.

### KI-Chat: Überlegungen bleiben beim Nachschlagen erhalten
- **Geändert:** Schlägt Obi für eine Frage etwas nach, bekommt das Modell danach auch seine eigenen Überlegungen wieder.
  Bisher sah es nur das Ergebnis und überlegte nach jedem Werkzeugaufruf von vorn. Das gilt für Chat und Agenten,
  solange die Frage bearbeitet wird; gespeichert oder angezeigt werden die Überlegungen nicht.
- Die Rückgabe greift nur, wenn der KI-Server die Überlegungen im Klartext liefert (LM Studio). Lehnt ein Server sie ab,
  läuft die Frage ohne sie weiter. Ihr Umfang ist auf etwa ein Reasoning-Budget (`CHAT_LLM_MAX_REASONING_TOKENS`) begrenzt.
- **Neu:** `tools/fachpruefung.py` lässt ein Modell eine Fachprüfung schreiben, wahlweise ohne Hilfe, mit Obis Wissen
  oder zusätzlich mit einer eigenen Gesetzessammlung. Klausuren und Lösungen gehören nicht ins Repo.

### Lohnsteuer 2027: Übergangsregelung des BMF (ADR-013)
- **Neu:** Lohnmonate 2027 rechnet OpenBuchhaltung übergangsweise nach dem amtlichen PAP 2026, bis der PAP 2027
  hinterlegt ist (BMF-Schreiben vom 04.12.2026, IV C 5 - S 2361/00025/017/034). Bisher brach die Berechnung für 2027
  ab. Die Regel gilt ausdrücklich nur für 2027; für andere Jahre ohne PAP gibt es weiter eine Fehlermeldung.
- **Neu:** Lohnsteuer-Rechner, Lohnläufe und die Vorschau der Lohnsteuer-Anmeldung weisen darauf hin, dass nach dem
  PAP 2026 gerechnet wurde und der Abzug später in der Regel zu korrigieren ist (§ 41c Abs. 1 EStG). Der Hinweis steht
  auch in der Berechnung jeder Lohnlaufzeile und im Änderungsprotokoll.
- **Neu:** REST und MCP liefern dazu `pap_year` und `transition` in den PAP-Angaben, `notices` am Lohnlauf und
  `pap_transitions` in der Payroll-Readiness. Die bisherigen Felder bleiben unverändert.
- Senden lässt sich die Lohnsteuer-Anmeldung für Zeiträume ab 2027 mit ERiC 45 (siehe oben).

### Navigation neu gruppiert, Dashboard umgebaut, Schnellsuche
- **Geändert:** Das Hauptmenü hat sieben Gruppen statt zwei überfüllter: Buchen, Belege, Zahlungen, Anlagen & Lohn,
  Abschluss, Steuern und KI. Aus „Bank & OPOS“ wurden „Zahlungen“ und „Anlagen & Lohn“, aus „Steuern & Berichte“
  wurden „Abschluss“ (Berichte, Jahresabschluss, Steuerbilanz, E-Bilanz, Konsolidierung), „Steuern“ und „KI“
  (KI-Chat, Agenten, Wissen, Firmenwissen). Die Verwaltung liegt hinter dem Zahnrad, die Auswahl der Gesellschaft
  steht in der Kopfzeile statt in einer eigenen Leiste. Adressen der Seiten ändern sich nicht.
- **Neu:** Schnellsuche mit ⌘K bzw. Strg+K oder über die Lupe: springt zu Seiten, Konten, Partnern und Buchungen
  (Belegnummer oder Buchungstext) der angezeigten Gesellschaft.
- **Geändert:** Das Dashboard zeigt Umsatz, Aufwand und Ergebnis des laufenden Wirtschaftsjahres mit Vergleich zum
  selben Abschnitt des Vorjahres, die liquiden Mittel statt der Bilanzsumme, Erträge und Aufwendungen je Monat, die
  nächsten Fristen der Steueranmeldungen und die Stände von Bank und Kasse. Unter „Offene Aufgaben“ stehen nur noch
  Bereiche mit offenen Punkten. Bisher lief das Ergebnis über alle Jahre.
- **Neu:** REST `GET /api/v1/dashboard` und MCP `get_dashboard` liefern zusätzlich `previous_income_statement`,
  `monthly`, `liquid_funds` und `deadlines`. Die bisherigen Felder bleiben unverändert.
- **Behoben:** In Bilanz und GuV bleibt der Pfeil zum Aufklappen vor der ersten Zeile, auch wenn die Bezeichnung
  einer Position umbricht.
- Webseite: Die Aufnahmen der Oberfläche zeigen das neue Menü, das neue Dashboard und die Bilanz als T-Konto.

### Berichte: Reiter, Bilanz als T-Konto, GuV in Staffelform
- **Neu:** Die Seite „Berichte“ hat Reiter für Bilanz, GuV, Summen und Salden und Exporte. Die Bilanz steht als
  T-Konto mit Aktiva links und Passiva rechts, gegliedert nach Gruppen und Positionen (Anlagevermögen → Sachanlagen …);
  jede Position klappt bis auf die Konten auf, von dort führt der Link ins Kontoblatt. Die GuV steht in Staffelform mit
  Rohergebnis, Betriebsergebnis, Ergebnis nach Steuern und Jahresergebnis.
- **Neu:** Bilanz und GuV lassen sich zwischen Handels- und Steuerbilanz umschalten. Die Steuerbilanz zeigt das ganze
  Wirtschaftsjahr des Stichtags samt Abschlussbuchungen (Hauptbuch plus Steuerbuch) mit dem steuerlichen Ausgleichsposten;
  Abweichungen zur Handelsbilanz sind an Gruppe, Position und Konto markiert. Ohne Steuerbuch sind beide gleich.
- **Neu:** REST `GET /api/v1/balance-sheet` und `GET /api/v1/income-statement` liefern mit `structured=true` zusätzlich
  das Feld `structure` mit dieser Gliederung, mit `basis=tax` als Steuerbilanz; MCP `get_balance_sheet` und
  `get_income_statement` kennen dieselben Angaben. Die bisherigen Felder bleiben unverändert.
- Die Gliederung nutzt die Zuordnung der Kontenrahmen SKR03 und SKR04 zur E-Bilanz samt eigener Zuordnungen. Ein Konto
  bleibt auf der Seite seiner Kontoart, die Summen stimmen deshalb mit den bisherigen Berichten überein. Ist der
  Kontenrahmen nicht erkennbar, wird nach Kontoart gegliedert.

### ELSTER-Postfach: täglicher automatischer Abruf mit Einspruchsfrist (ADR-011)
- **Neu:** Unter Steuern & Berichte → „ELSTER-Postfach“ lässt sich je Gesellschaft ein täglicher automatischer Abruf
  einschalten. Ab 2027 gilt ein elektronisch bereitgestellter Bescheid am vierten Tag nach der Bereitstellung als bekannt
  gegeben, auch ohne Abruf (§ 122a Abs. 4 AO); der Abruf auf Knopfdruck reicht dafür nicht. Der Lauf nutzt denselben
  Abruf wie der Knopf: Dokumente werden als Belege abgelegt, erst danach bestätigt OpenBuchhaltung den Empfang. Ein
  gescheiterter Lauf bestätigt nichts, steht mit Grund auf der Seite und im Dashboard und wird nach drei Stunden
  wiederholt.
- **Neu:** Zu jedem Bescheid stehen Bekanntgabe und Ende der Einspruchsfrist, am Postfach-Eintrag und unter „Fristen“
  mit verbleibenden Tagen und Verweis auf einen vorhandenen Einspruch. Gerechnet wird ab dem Bescheiddatum, das ELSTER
  mitliefert, mit derselben Fristberechnung wie beim Einspruch. Die Angabe ist eine Orientierung ohne Gewähr.
- **Neu:** Dokumente aus dem Postfach gelten als neu, bis sie jemand als gelesen markiert. Das Dashboard zählt sie; die
  iOS-App bekommt nach dem automatischen Abruf die Push-Mitteilung `elster_postbox`.
- **Neu:** REST `GET`/`POST /api/v1/companies/<id>/elster-postbox/auto-fetch` und `POST …/elster-postbox/seen`,
  `notice_deadlines` in `GET /api/v1/tax-deadlines`, `deadline` je Bescheid in `GET …/elster-postbox`; MCP
  `get_elster_postbox_auto_fetch`, `set_elster_postbox_auto_fetch`, `mark_elster_postbox_seen`.
- **Betrieb:** Migration 0089. Neuer Compose-Dienst `elster-postbox` im Overlay `docker-compose.eric.yml`
  (`flask elster-postbox-fetch --loop`), neue Variable `ELSTER_POSTBOX_FETCH_TIME` (Standard 07:00). Der Abruf läuft im
  Namen des Benutzers, der ihn einschaltet, und braucht dessen bestätigte ELSTER-Hinweise.

### Steuerkonto: Ablehnung der Zertifikatsdatei erklärt (ADR-011)
- **Behoben:** Lehnt ELSTER den Abruf des Steuerkontos mit Code 130025001 ab, riet OpenBuchhaltung zu einem späteren
  Versuch. Jetzt steht dort der Grund: ELSTER lässt die Zertifikatsdatei eines Organisationskontos für diese Abfrage im
  Echtbetrieb nicht zu, nur ElsterSecure, Sicherheitsstick oder Signaturkarte. Der Hinweis nennt den Weg über Mein ELSTER
  und gilt in Oberfläche, REST und MCP.
- **Geändert:** Die Voraussetzungen auf der Seite „Steuerkonto“, in README und ADR-011 nennen die Login-Option. Der
  bisher offene Punkt „Echtbetrieb mit Zertifikatsdatei“ ist geklärt.
- **Neu:** `docs/review/elster-portal-bestandsaufnahme-2026-12-30.md` beschreibt, was Mein ELSTER einem Unternehmen
  bietet (Formulare, Postfach, Vollmachten, Login-Optionen, Hilfe), was OpenBuchhaltung davon abdeckt und was als
  Nächstes sinnvoll ist.

### Stornodatum und Zahlen mit Komma in der Oberfläche
- **Geändert:** Neben „Stornieren“ steht auf der Buchungsseite jetzt das Stornodatum und lässt sich ändern. Vorgeschlagen ist
  das Buchungsdatum, bei gesperrter Periode oder abgeschlossenem Geschäftsjahr das heutige. Bisher galt unsichtbar immer
  heute: Buchungen mit späterem Datum ließen sich nicht stornieren, Buchungen des Vorjahres landeten im neuen Jahr.
- **Behoben:** Degressiver Satz, Gesamtleistung und Jahresleistung unter Anlagen nehmen Komma und Punkt an. Beim Bearbeiten
  ging ein Satz wie `23,0769` verloren, obwohl die Seite das Speichern bestätigte. Unlesbare Zahlen ergeben jetzt eine
  Fehlermeldung.
- **Geändert:** `100.000` als Gesamt- oder Jahresleistung sind hunderttausend Einheiten wie in der Anzeige, nicht mehr hundert.

### Umstellung und E-Bilanz nach einer Bereinigung des Kontenrahmens (ADR-016)
- **Behoben:** „Auf zwei Bilanzen umstellen“ scheiterte bei Gütern, deren Abschreibungskonto inzwischen inaktiv ist, zeigte
  sie aber als umstellbar. Der Assistent fragt jetzt nach einem neuen Aufwandskonto (REST und MCP:
  `depreciation_account_code`, dazu `needs_depreciation_account` in der Liste). Wurde die Abschreibung schon von Hand
  umgebucht, nennt er die Umbuchung, die vorher zu stornieren ist.
- **Geändert:** Buchungen lassen sich auch dann stornieren, wenn eines ihrer Konten inzwischen inaktiv ist. Neue Buchungen
  auf inaktive Konten bleiben gesperrt.
- **Behoben:** Der Vorschlag zur E-Bilanz hielt eine Umbuchung von einem Eigenkapitalkonto, das der Kontenrahmen nicht kennt,
  für eine Einlage oder Ausschüttung und setzte das Eigenkapital des Vorjahres falsch an.

### Agenten: geprüfte Fakten, Fristen und Liquidität (ADR-017)
- **Neu:** Seite „Liquidität“ mit dem voraussichtlichen Kontostand je Woche aus Buchsaldo, noch nicht gebuchten Umsätzen,
  offenen Posten, Löhnen samt Abgaben, Umsatzsteuer und monatlich wiederkehrenden Zahlungen. REST
  `GET /liquidity-forecast`, MCP `get_liquidity_forecast`.
- **Neu:** Seite „Fristen“ mit den laufenden Anmeldungen (UStVA, ZM, Lohnsteuer), Zahllast und Stand. REST
  `GET /tax-deadlines`, MCP `list_tax_deadlines`.
- **Neu:** Firmendaten nennen den Voranmeldungszeitraum, die Dauerfristverlängerung und den Zeitraum der
  Lohnsteuer-Anmeldung. Fehlt die Angabe, gilt der Zeitraum der letzten festgehaltenen Meldung, sonst monatlich.
- **Neu:** OpenBuchhaltung prüft Vorschläge der Agenten: abweichender Betrag, geratenes Konto, deutsche Vorsteuer bei
  ausländischen Lieferanten, Vorsteuer auf Versicherungsbeiträge, Anweisungen an die KI im Verwendungszweck, Zuordnung zu
  einer unpassenden Buchung, überflüssige ZM, doppelte oder überholte Vorschläge. Der Agent kann nachbessern; bleibt er
  dabei, steht der Hinweis an der Freigabe und nach der Entscheidung im Audit-Protokoll. „Alle anhaken“ lässt Vorschläge
  mit Hinweis aus.
- **Geändert:** Agenten verweisen im Bericht auf Datensätze. Nummer, Datum, Partner, Betrag und Link setzt OpenBuchhaltung
  ein; Verweise auf nicht vorhandene Datensätze gehen an den Agenten zurück, interne Nummern und Feldnamen im Text auch.
- **Geändert:** Die Frist der Lohnsteuer-Anmeldung berücksichtigt bundesweite Feiertage.
- **Behoben:** Antwortet das Sprachmodell leer, wird nachgefragt, statt den Zug mit leerem Text zu beenden. Scheitert ein
  Agentenlauf, bleiben seine Arbeitsschritte sichtbar.
- **Migration 0088:** drei Spalten an `company`.

### Steuerbuch festschreiben und Checkliste zum Jahresabschluss (ADR-016)
- **Neu:** Ein Administrator schreibt das Steuerbuch eines abgeschlossenen Wirtschaftsjahres fest. Jeder Satz und das ganze
  Jahr bekommen ein Siegel; Überleitungsrechnung, Steuerbilanz und Verzeichnis landen als PDF bei den Belegen. Danach lassen
  sich Sätze nur noch stornieren (Steuern & Berichte → „Jahresabschluss“, REST `/tax-ledger/close`, MCP
  `close_tax_ledger_year`).
- **Neu:** Wieder öffnen geht mit Begründung, solange für das Jahr nichts verbindlich abgegeben ist. Die Siegel bleiben. Das
  abgeschlossene Wirtschaftsjahr im Hauptbuch öffnet sich dadurch nicht.
- **Neu:** Checkliste mit acht Schritten vom Buchen bis zur Offenlegung (REST `/year-end-checklist`, MCP
  `get_year_end_checklist`), auch für Gesellschaften ohne Steuerbuch.
- **Geändert:** E-Bilanz, Körperschaft- und Gewerbesteuer lassen sich in Jahren mit Steuerbuch jetzt prüfen und senden, aber
  nur, wenn das Steuerbuch festgeschrieben, jedes Siegel unversehrt und die Fassung aus genau diesem Stand gerechnet ist. Der
  Server prüft das für alle drei gleich. Hinweise, Bestätigungen und die Grenzen von ERiC (Körperschaft- und Gewerbesteuer
  nur bis 2025) bleiben.
- **Geändert:** Über REST und MCP brauchen E-Bilanz, Körperschaft- und Gewerbesteuer für `environment=production` jetzt
  `confirmed: true`, auch beim Wiederholen eines gescheiterten Versuchs. Ohne Bestätigung lehnt der Server ab.
- **Geändert:** Stammdaten eines Anlageguts lassen sich nicht mehr so ändern, dass ein festgeschriebenes Steuerjahr nicht mehr
  dazu passt.
- **Neu:** Die Integritätsprüfung erkennt geänderte, fehlende und untergeschobene Sätze; die Datenbank lehnt Änderungen an
  festgeschriebenen Sätzen ab. Der Prüferexport enthält die Festschreibungen (`tax_ledger_closings`).
- **Behoben:** Mit Unterschieden im Steuerbuch hätte das Senden von Körperschaft- und Gewerbesteuer immer ein geändertes
  Jahresergebnis gemeldet.
- **Behoben:** Auf PostgreSQL konnten sich zwei gleichzeitige Vorgänge desselben Mandanten beim Schreiben des Audit-Logs
  gegenseitig blockieren; einer brach dann ab.
- **Migration:** `20261230_0087`.

### E-Bilanz aus der Steuerbilanz (ADR-016)
- **Neu:** In Jahren mit Steuerbuch ist die E-Bilanz nicht mehr gesperrt. Gibt es Unterschiede zur Handelsbilanz, meldet sie
  die Steuerbilanz (Standard „deutsches Steuerrecht“) mit steuerlichen Werten in Bilanz, GuV, Betriebsvermögensvergleich,
  Kontennachweis und Anlagenspiegel, dazu den Ausgleichsposten aus Vorjahren und laufendem Jahr. Ohne Unterschiede bleibt es
  bei der Einheitsbilanz.
- **Neu:** Sonderabschreibung und Kürzung nach § 7g EStG stehen im Anlagenspiegel in eigenen Spalten und müssen zur GuV passen.
- **Neu:** OpenBuchhaltung stimmt jede Steuerbilanz vor dem Festhalten und vor dem Erzeugen des Datensatzes selbst ab.
  Unterschiede unter dem Standard „Einheitsbilanz“ werden abgelehnt, weil ERiC sie nicht beanstandet.
- **Neu:** Ändern sich Hauptbuch, Steuerbuch oder Zuordnung nach dem Festhalten, ist die Fassung veraltet und gesperrt.
- **Unverändert:** Prüfen mit ERiC und Senden bleiben für Jahre mit Steuerbuch gesperrt, auch als Testfall. Ohne Steuerbuch
  bleibt der Datensatz gleich.
- **Behoben:** Der Hinweis zur Abschreibung in GuV und Anlagenspiegel zählte die Kürzung nach § 7g Abs. 2 EStG doppelt.

### Projekt-Webseite auf aktuellem Stand
- **Geändert:** Die Webseite beschreibt jetzt die Abgabe über ELSTER samt E-Bilanz, Körperschaft- und Gewerbesteuer,
  Post vom Finanzamt, Steuerbuch, Lohnsteuer nach amtlichem Programmablaufplan, Zahlungsavise, täglichen Bankabruf,
  Konsolidierung, Firmenwissen und externe MCP-Server. Projektstand und Roadmap sind nachgezogen.
- **Behoben:** Überholte Aussagen zur Istversteuerung, zur Speicherung der FinTS-PIN und zur Zahl der MCP-Tools und Tests.
- **Neu:** Aktuelle Aufnahmen der Oberfläche, dazu eine Ansicht der E-Bilanz. Quellcode und README sind wieder verlinkt, da
  das Repository öffentlich ist.

### Agenten (ADR-017)
- **Neu:** Agenten arbeiten Aufträge im Hintergrund ab und liefern Bericht und Vorschläge. Vordefiniert sind Belege, Buchungen,
  Konto; Steueranmeldungen; Lohnzahlungen; Offene Posten und Mahnungen; Monatsabschluss; Buchungsprüfung;
  Liquiditätsvorschau; Ideen. Eigene Agenten legt man in der Oberfläche, per REST `/agents` oder MCP `create_agent` an.
- **Neu:** Agenten ändern nichts selbst. Schreibende Schritte erscheinen als Vorschläge und werden erst nach Freigabe mit den
  Rechten des Freigebenden ausgeführt. Offene Vorschläge stehen auch im Dashboard.
- **Neu:** Zeitplan je Agent (täglich, wöchentlich, monatlich) über den neuen Compose-Dienst `agents`
  (`flask agents --loop`). Grenze je Lauf: `AGENT_MAX_TOOL_CALLS` (Standard 40).
- **Migration 0086:** Tabellen `agent`, `agent_run` und `agent_proposal`.

### Körperschaftsteuer, Gewerbesteuer und Steuerrückstellung aus der Steuerbilanz (ADR-016)
- **Geändert:** In Jahren mit Steuerbuch rechnen beide Erklärungen und die Schätzung mit dem Jahresergebnis laut
  Steuerbilanz, statt gesperrt zu sein. Ein abweichendes Jahresergebnis wird abgelehnt. Prüfen mit ERiC und Senden bleiben
  für diese Jahre gesperrt.
- **Neu:** Das Eigenkapital laut Steuerbilanz zum Vorjahresende wird berechnet.
- **Neu:** Kürzt das Steuerbuch Anschaffungskosten nach § 7g Abs. 2 EStG, verlangen beide Erklärungen eine Hinzurechnung in
  mindestens gleicher Höhe. Die Gewerbesteuererklärung hat dafür die Felder `investment_deduction` und
  `investment_deduction_reversal`.
- **Neu:** Jede Fassung trägt eine Prüfsumme über Hauptbuch und Steuerbuch (`tax_basis`). Ändert sich eines davon, ist die
  Fassung veraltet und lässt sich nicht verwenden.
- **Neu:** Die Schätzung nennt in Jahren mit Steuerbuch die Höhe der Steuerrückstellung und rundet dort Körperschaftsteuer
  und Solidaritätszuschlag wie die Erklärung ab.
- **Geändert:** Schätzung und Probeberechnung runden den Gewerbesteuer-Messbetrag auf volle Euro ab (R 14.1 Satz 3 GewStR
  2009), auch ohne Steuerbuch. Die Gewerbesteuer kann dadurch um wenige Euro sinken. Festgehaltene Fassungen und die an
  ELSTER gesendeten Angaben ändern sich nicht.
- **Behoben:** Der Körperschaftsteuersatz sinkt ab 2028 jährlich um einen Punkt bis auf 10 % ab 2032 (§ 23 Abs. 1 KStG);
  bisher rechnete die Schätzung immer mit 15 %. Das gilt auch ohne Steuerbuch.

### Steuerliche Werte je Anlagegut (ADR-016)
- **Neu:** Anlagegüter können in der Steuerbilanz anders abgeschrieben werden als in der Handelsbilanz, auch mit
  Sonderabschreibung und Kürzung nach § 7g EStG (Anlagen → „Steuerrecht“, REST `/fixed-assets/<id>/tax-valuation`, MCP
  `set_fixed_asset_tax_valuation`, `get_fixed_asset_tax_schedule`, `delete_fixed_asset_tax_valuation`). Die Vorschau zeigt
  beide Pläne nebeneinander. Hauptbuch und handelsrechtliche Abschreibung bleiben unverändert.
- **Neu:** Die steuerliche Abschreibung eines Jahres bildet je Gut einen Satz im Steuerbuch (REST
  `/tax-ledger/depreciation`, MCP `post_tax_depreciation`). Ist er veraltet oder fehlt er, sind Überleitungsrechnung und
  Steuerbilanz gesperrt, bis neu gebucht ist.
- **Neu:** Verzeichnis nach § 5 Abs. 1 Satz 2 und § 7a Abs. 8 EStG mit Abstimmung zur Steuerbilanz als Seite, CSV und PDF
  (REST `/tax-ledger/asset-register`, MCP `get_tax_asset_register`).
- **Geändert:** Von Hand erfasste Sätze auf Konten der Anlagenbuchhaltung verlangen das betroffene Anlagegut oder die
  Bestätigung, dass keines betroffen ist, damit kein Unterschied doppelt zählt.
- **Neu:** Der Abgang eines solchen Guts bucht in beiden Bilanzen die Abschreibung bis zum Abgangsmonat und den eigenen
  Restbuchwert aus. Er warnt, wenn § 7g EStG genutzt ist und das Gut vor Ende des Folgejahres abgeht.
- **Neu:** Ein Abgang lässt sich zurücknehmen (REST `/fixed-assets/<id>/reverse-disposal`, MCP
  `reverse_fixed_asset_disposal`), auch wenn kein Restbuchwert gebucht war. Storno von Abschreibung und Abgang nimmt den
  Satz im Steuerbuch mit zurück; frühere Jahre bleiben stehen.
- **Neu:** Außergewöhnliche Abnutzung, niedrigerer Teilwert und Zuschreibung für die Steuerbilanz (REST
  `/fixed-assets/<id>/tax-value-change`, MCP `set_fixed_asset_tax_value_change`).
- **Neu:** Die planmäßige Abschreibung nimmt ein Buchungsdatum an (`depreciation_date`), um sie nach einem Storno in einem
  späteren Jahr nachzuholen.
- **Neu:** Assistent, der vorhandene Anlagegüter auf getrennte Handels- und Steuerbilanz umstellt (Anlagen → „Auf zwei
  Bilanzen umstellen“, REST `/fixed-assets/conversion` und `/fixed-assets/conversion/preview`, MCP
  `list_fixed_asset_conversions`, `preview_fixed_asset_conversion`, `convert_fixed_assets`). Die Vorschau liefert eine
  Prüfsumme; ausgeführt wird nur, was sie gezeigt hat, alles oder nichts. Der steuerliche Buchwert bleibt auf den Cent
  gleich, abgeschlossene Jahre bleiben unberührt.
- **Behoben:** Steht unter der üblichen Nummer für Zuschreibung, Sonderabschreibung oder Kürzung nach § 7g EStG ein Konto
  mit anderer Bezeichnung, wird es nicht mehr stillschweigend verwendet. Das Programm nennt es und verlangt die Kontonummer.
- **Migration 0084:** Tabellen `asset_tax_valuation`, `asset_tax_movement` und `tax_adjustment_asset`.
- **Migration 0085:** Tabellen `asset_tax_value_change` und `depreciation_reversal`.

### Bank-MCP-Abruf: unvollständige Werkzeugliste
- **Behoben:** Lieferte der MCP-Server der Bank seine Werkzeugliste einmal unvollständig, scheiterte der tägliche Abruf, bis
  jemand sie von Hand neu abrief. Hand- und Tagesabruf holen die Liste jetzt einmal neu, wenn die Werkzeuge für den
  Umsatzabruf fehlen. Gespeichert wird sie nur bei zentralem Zugang oder durch Administratoren, sonst gilt sie nur für
  diesen Abruf. Nicht für Obi freigegebene Werkzeuge bleiben gesperrt.
- **Behoben:** Ein bekannter Bank-MCP-Server mit unvollständiger Werkzeugliste verschwindet nicht mehr aus Bankseite,
  Abrufseite, REST `/mcp-bank-sources` und MCP `list_mcp_bank_sources`, sondern erscheint mit Hinweis (`tools_complete`,
  `hint`).
- **Geändert:** Bleibt der Abruf erfolglos, nennt die Meldung die fehlenden Werkzeuge und ob die Liste gerade neu
  abgerufen wurde oder der Neuabruf fehlschlug.

### Beträge mit Tausenderpunkt
- **Behoben:** „300.000“ ohne Komma galt in Formularen als 300,00 € und gilt jetzt als dreihunderttausend. Betroffen waren
  Buchungen samt Live-Summe, Kassenbuch, Belegbuchung, offene Posten, Anlagen, Lohn, Rechnungen, Konsolidierung,
  Umsatzsteuer-Jahreserklärung und Stundungsantrag. REST und MCP erwarten weiter technische Zahlen (`1234.56`).
- **Behoben:** Offene Posten, Belegbuchung, Anlagen, E-Rechnung und Konsolidierung nehmen Beträge auch als „1.234,56“ an.
- **Behoben:** Ein unlesbarer Erlös beim Anlagenabgang wird abgelehnt, statt den Abgang ohne Erlös zu buchen.

### Fachwissen: digitale Wirtschaftsgüter und Sonderabschreibung
- **Behoben:** Obi rät nicht mehr dazu, eine Sonderabschreibung nach § 7g EStG als eigene oder außerplanmäßige Abschreibung
  zu buchen. Sie gilt nur steuerlich; getrennte Werte für Handels- und Steuerbilanz folgen (ADR-016).
- **Behoben:** Die einjährige Nutzungsdauer digitaler Wirtschaftsgüter ist als steuerliche Annahme beschrieben, nicht als
  Wahlrecht und nicht als Regel für die Handelsbilanz. Bei Smartphones zählt der tatsächliche Einsatz.

### Steuerbuch: getrennte Handels- und Steuerbilanz
- **Neu:** Unter Steuern & Berichte → „Steuerbilanz“ schalten Sie je Gesellschaft ab einem Wirtschaftsjahr das Steuerbuch
  ein und erfassen die Unterschiede der Steuerbilanz zur Handelsbilanz mit Rechtsgrundlage und Begründung. Das Hauptbuch
  bleibt unverändert. Überleitungsrechnung und Steuerbilanz gibt es am Bildschirm, als CSV und PDF; den steuerlichen
  Ausgleichsposten rechnet OpenBuchhaltung. REST `/tax-ledger…`, MCP `get_tax_reconciliation`, `create_tax_adjustment`
  und weitere. ADR-016, Migration 0083.
- **Wichtig:** Ist das Steuerbuch eingeschaltet, sind E-Bilanz, Körperschaftsteuer, Gewerbesteuer und die Schätzung der
  Ertragsteuern ab diesem Jahr gesperrt, bis sie die Unterschiede berücksichtigen. Ohne Steuerbuch ändert sich nichts.
- **Hinweis:** Abweichende Abschreibungen je Anlagegut lassen sich noch nicht erfassen; sie folgen.
- **Neu:** Der Prüferexport enthält das Steuerbuch samt Änderungshistorie, die Integritätsprüfung prüft seine Sätze.

### Vorbereitung getrennter Handels- und Steuerbilanz
- **Hinweis:** Der Rechenkern für steuerliche Abschreibung ist da (Sonderabschreibung und Kürzung nach § 7g EStG,
  degressive AfA mit gesetzlichen Grenzen, Abgang). Er ist noch nicht angebunden; Anlagen rechnen wie bisher (ADR-016).

### ELSTER: Nachrichten ans Finanzamt
- **Neu:** Unter Steuern & Berichte → „Finanzamt schreiben“ stellen Sie Anträge auf Fristverlängerung, Anpassung der
  Vorauszahlungen und Verrechnungsstundung, legen Einspruch ein (auch mit Aussetzung der Vollziehung), nehmen ihn
  zurück, reichen Belege nach und schreiben allgemeine Nachrichten (REST `/tax-office-messages` und
  `/elster/nachrichten/…`, MCP `create_tax_office_message`, `submit_tax_office_message_elster` und weitere).
  Migration 0082.
- **Neu:** Entwürfe lassen sich speichern, ändern und löschen. Die Vorschau zeigt Inhalt und Dateien, die das Haus
  verlassen. Verbindlich gesendet wird nur mit Bestätigung genau dieser Vorschau und nur einmal; danach ist die
  Nachricht samt Transferticket und Anhangsliste unveränderlich.
- **Neu:** Belege im PDF-Format lassen sich anhängen. Beim Einspruch rechnet OpenBuchhaltung das Ende der Frist als
  Orientierung aus und übernimmt Angaben aus einem abgerufenen Bescheid.
- **Hinweis:** Anhänge wahren laut Finanzverwaltung keine Frist; der Antrag oder Einspruch muss im Text stehen. Stundung
  ohne erwartete Erstattung, neue Bankverbindung oder Anschrift und Selbstanzeigen gehören in Mein ELSTER.

### ELSTER: Steuerkonto
- **Neu:** Unter Steuern & Berichte → „Steuerkonto“ rufen Sie ab, was laut Finanzamt offen, bald fällig, überfällig und
  gezahlt ist, dazu die Sollstellungen je Steuer (REST `/companies/<id>/elster-tax-account`, MCP
  `get_elster_tax_account`, `fetch_elster_tax_account`). Der Abruf liest nur und startet nur auf Klick oder Aufruf.
  Zeitpunkt, Umgebung und Antwort werden gespeichert. Migration 0081.
- **Neu:** Zahlungen im Steuerkonto stehen neben passenden Bankumsätzen, Sollstellungen neben den festgehaltenen
  Umsatzsteuer-Voranmeldungen und Lohnsteuer-Anmeldungen. Gebucht oder ausgeglichen wird nichts.
- **Neu:** Lehnt ELSTER den Abruf mangels Freischaltung ab, nennt OpenBuchhaltung die Schritte in Mein ELSTER.
- **Hinweis:** Die Steuernummer muss vorher als Abrufvollmacht in Mein ELSTER aktiv sein. Laut ERiC-Handbuch verlangt die
  Abfrage eine Signaturkarte; ob der Echtbetrieb eine Zertifikatsdatei annimmt, ist nicht bestätigt.

### ELSTER: E-Bilanz
- **Neu:** GmbH, UG, AG und SE können die E-Bilanz (§ 5b EStG) für Wirtschaftsjahre mit Beginn 2025 (Taxonomie 6.8) und
  2026 (Taxonomie 6.9) erstellen, festhalten, mit ERiC prüfen, als Test senden und verbindlich an das Finanzamt
  übermitteln (Steuern & Berichte → „E-Bilanz“, REST `/e-balance-sheets` und `/elster/ebilanz/…`, MCP
  `get_e_balance_sheet_proposal`, `preview_e_balance_sheet`, `create_e_balance_sheet`, `list_e_balance_sheets`,
  `get_e_balance_sheet`, `list_e_balance_positions`, `set_e_balance_account_position`,
  `preflight_e_balance_sheet_elster`, `submit_e_balance_sheet_elster`). Transferticket und Protokoll werden gespeichert.
  Migration 0080, ADR-015.
- **Neu:** Zuordnung aller Konten des SKR03 und SKR04 zu den Positionen der E-Bilanz, je Gesellschaft änderbar. Konten mit
  Saldo ohne Position werden einzeln genannt und verhindern das Festhalten.
- **Neu:** Die E-Bilanz enthält Bilanz, Gewinn- und Verlustrechnung, Ergebnisverwendung, Betriebsvermögensvergleich,
  Anlagenspiegel und Kontennachweis. Sie muss auf den Cent mit Bilanz und GuV der Buchhaltung übereinstimmen.
- **Hinweis:** Verbindlich senden geht erst nach dem Jahresabschluss. Abweichende Steuerbilanz, Umsatzkostenverfahren,
  Branchentaxonomien, Berichtigungen und Eröffnungsbilanzen sind nicht abgebildet.

### ELSTER: Körperschaftsteuererklärung
- **Neu:** GmbH, UG, AG und SE können die Körperschaftsteuererklärung (2022 bis 2025) mit den Anlagen GK, ZVE, Z,
  Verluste und WA sowie KSt 1 F ausfüllen, berechnen, festhalten, mit ERiC prüfen, als Test senden und verbindlich an
  das Finanzamt übermitteln (Ertragsteuern → „Körperschaftsteuererklärung ausfüllen“, REST
  `/income-tax-returns/corporate-tax-declaration` und `/elster/kst/…`, MCP `get_corporate_tax_declaration_proposal`,
  `preview_corporate_tax_declaration`, `create_corporate_tax_declaration`, `preflight_corporate_tax_return_elster`,
  `submit_corporate_tax_return_elster`). Transferticket und Protokoll werden gespeichert. Migration 0079.
- **Neu:** Die Rechnung umfasst Spendenhöchstbetrag, Verlustrücktrag und Mindestbesteuerung, die Anrechnung der Steuer auf
  Bankzinsen, Gewinnausschüttungen und das steuerliche Einlagekonto.
- **Neu:** Der Vorschlag übernimmt Endbestände der Vorjahreserklärung und gemeinsame Angaben der
  Gewerbesteuererklärung. Weichen beide Erklärungen voneinander ab, zeigt OpenBuchhaltung die Unterschiede.
- **Neu:** Organschaft, Beteiligungserträge, ausländische Einkünfte, schädlicher Anteilserwerb, Umwandlung und andere
  nicht abgebildete Fälle lehnt OpenBuchhaltung vor dem Festhalten ab.
- **Hinweis:** Berichtigungen gehören in Mein ELSTER. Für 2026 braucht es ERiC 45.

### ELSTER: Gewerbesteuererklärung
- **Neu:** Kapitalgesellschaften mit einer Betriebsstättengemeinde können die Gewerbesteuererklärung (2022 bis 2025)
  ausfüllen, zur Probe berechnen, festhalten, mit ERiC prüfen, als Test senden und verbindlich an das Finanzamt
  übermitteln (Ertragsteuern → „Gewerbesteuererklärung ausfüllen“, REST `/income-tax-returns/trade-tax-declaration` und
  `/elster/gewst/…`, MCP `get_trade_tax_declaration_proposal`, `preview_trade_tax_declaration`,
  `create_trade_tax_declaration`, `preflight_trade_tax_return_elster`, `submit_trade_tax_return_elster`).
  Transferticket und Protokoll werden gespeichert. Migration 0078.
- **Neu:** Die Probeberechnung kennt den Freibetrag nach § 8 Nr. 1 GewStG, den Spendenhöchstbetrag und die
  Mindestbesteuerung beim Verlustabzug. Steuern im Aufwand rechnet sie dem Gewinn hinzu.
- **Neu:** Zerlegung, Organschaft, Personengesellschaften und andere nicht abgebildete Fälle lehnt OpenBuchhaltung vor
  dem Festhalten ab.
- **Unverändert:** Die bisherige Schätzung samt REST und MCP. Sie lässt sich nicht über ELSTER senden.
- **Hinweis:** Berichtigungen und Grundbesitz bis 2024 gehören in Mein ELSTER. Für 2026 braucht es ERiC 45.

### ELSTER: Lohnsteuer-Anmeldung
- **Neu:** Die festgehaltene Lohnsteuer-Anmeldung (2021 bis 2026) lässt sich mit ERiC prüfen, als Test senden und
  verbindlich an das Finanzamt übermitteln, auch als Nullmeldung oder Berichtigung (Lohn → „Prüfen und senden“, REST
  `/elster/lsta/preflight` und `/elster/lsta/submit`, MCP `preflight_wage_tax_return_elster` und
  `submit_wage_tax_return_elster`). Transferticket und Protokoll werden gespeichert. Migration 0077.
- **Neu:** Ungebuchte Lohnläufe, geänderte Werte, überschneidende Zeiträume und Fälle, die OpenBuchhaltung nicht
  berechnet, meldet die Prüfung vor dem Senden.
- **Geändert:** Eine weitere Fassung ist nur noch dann eine Berichtigung (Kennzahl 10), wenn sie so festgehalten wird. Vor der
  Abgabe ersetzt eine neue Fassung die alte. Schon festgehaltene Berichtigungen bleiben Berichtigungen.
- **Hinweis:** Pauschale Lohnsteuer, sonstige Bezüge, Kammerbeiträge und negative Beträge gehören weiter in Mein ELSTER.

### ELSTER: Zusammenfassende Meldung
- **Neu:** Die Zusammenfassende Meldung lässt sich je Monat, Quartal oder Jahr festhalten, mit ERiC prüfen, als Test
  senden und verbindlich an das Bundeszentralamt für Steuern übermitteln (Umsatzsteuer → „Mit ELSTER prüfen und
  senden“, REST `/zm-returns` und `/elster/zm/…`, MCP `create_zm_return`, `list_zm_returns`,
  `preflight_zm_return_elster`, `submit_zm_return_elster`). Transferticket und Protokoll werden gespeichert, der
  Prüferexport enthält die Meldungen. Migration 0076.
- **Neu:** Fehlende oder falsch aufgebaute USt-IdNrn. nennt OpenBuchhaltung vor dem Festhalten, unschlüssige zeigt die
  Prüfung als Hinweis. Bis zur Abgabe ersetzt eine neue Fassung die alte.
- **Geändert:** Die ZM meldet griechische Kunden mit dem Länderkennzeichen `EL`.
- **Hinweis:** Berichtigte Meldungen und die Anzeige der monatlichen Abgabe gehören weiter in Mein ELSTER.

### ELSTER: Testversand im Echtbetrieb
- **Neu:** Auf der Seite „Mit ELSTER prüfen und senden“ gibt es im Echtbetrieb zusätzlich „Als Test senden“. Die Meldung
  geht mit Testmerker und dem Zertifikat der Gesellschaft an ELSTER, wird dort sofort gelöscht und zählt nicht als
  Abgabe. Der Zeitraum bleibt danach abgabefähig.

### ELSTER-Einrichtung: drei Korrekturen
- **Behoben:** Lehnt OpenBuchhaltung eine Angabe in den Firmendaten ab, bleiben alle Eingaben im Formular stehen.
- **Behoben:** Nach der Bestätigung der ELSTER-Hinweise geht es mit derselben Gesellschaft weiter, auch wenn mehrere
  Tabs mit verschiedenen Gesellschaften offen sind.
- **Geändert:** Die ELSTER-Konfiguration unter „Umsatzsteuer“ nennt die geprüfte Gesellschaft und verweist bei fehlendem
  Zertifikat auf deren Firmendaten.

### Gewählte Gesellschaft bleibt erhalten
- **Behoben:** Die Oberfläche sprang auf die alphabetisch erste Gesellschaft, sobald ein Aufruf keine Gesellschaft
  mitgab (Klick aufs Logo, Audit, MCP-Server, nach dem Anmelden, manche Weiterleitungen). Sie merkt sich jetzt je
  Browser die zuletzt angezeigte Gesellschaft, auch über Abmeldung und Sitzungsablauf hinweg.
- **Behoben:** Nach dem Hochladen unter „Beleg-OCR“ zeigte die Seite Konten und Partner der ersten statt der gewählten
  Gesellschaft.
- **Behoben:** Der Lohnsteuer-Rechner prüft die mitgesendete Gesellschaft jetzt gegen die Zugriffsrechte des Benutzers.

### ELSTER: Bescheide und Schreiben abrufen
- **Neu:** Steuern & Berichte → „ELSTER-Postfach“ ruft Bescheide und Schreiben der Finanzverwaltung ab und legt sie als
  Belege mit der Kategorie „Steuerbescheid / Finanzamt“ ab (wird beim ersten Dokument angelegt). Danach bestätigt
  OpenBuchhaltung ELSTER den Empfang; fehlgeschlagene Bestätigungen holt der nächste Abruf nach. Auch per REST
  (`/companies/<id>/elster-postbox`) und MCP (`fetch_elster_postbox`), im KI-Chat gesperrt. Migration 0075.
- **Neu:** Übernommen wird nur, was die Steuernummer der Gesellschaft trägt. Dokumente anderer Steuernummern werden nicht
  geladen; ohne vergleichbare Steuernummer (z. B. Bescheide der Gemeinde) entscheidet der Benutzer.
- **Hinweis:** Bescheide kommen nur elektronisch, wenn in Mein ELSTER zugestimmt wurde. Mit `ELSTER_ENVIRONMENT=test`
  fragt der Abruf nur das Testpostfach ab.

### ELSTER: USt-Jahreserklärung
- **Neu:** Die festgehaltene USt-Jahreserklärung lässt sich mit ERiC prüfen und an ELSTER senden (Jahre 2023 bis 2026),
  in der Oberfläche, per REST und MCP. Die Seite zeigt alle Werte, die ELSTER erhält, und schlägt das Vorauszahlungssoll
  aus den festgehaltenen Voranmeldungen vor; bestätigen muss es der Benutzer. Migration 0074.
- **Neu:** Zu den Kennziffern 43 und 48 fragt die Seite nach den Ausfuhrlieferungen und der Befreiungsvorschrift.
- **Hinweis:** Dreiecksgeschäfte, Kleinunternehmer und ein Wechsel der Besteuerungsart im Jahr gehören weiter in
  Mein ELSTER. Echte Jahreserklärungen gehen erst nach Ablauf des Jahres.

### ELSTER: Prüfen und Senden in der Oberfläche
- **Neu:** Festgehaltene UStVA lassen sich in der Oberfläche mit ERiC prüfen und nach Bestätigung an ELSTER senden
  (Umsatzsteuer → „Mit ELSTER prüfen und senden“). Die Seite zeigt Werte, Prüfergebnis, Umgebung und alle Versuche mit
  Protokoll. Ohne ERiC bleibt die Simulation.
- **Geändert:** Echte Meldungen sendet nur eine Instanz mit `ELSTER_ENVIRONMENT=production`, und jede festgehaltene
  UStVA nur einmal. Das gilt auch für REST und MCP.
- **Geändert:** Ein ERiC-Testfall setzt die UStVA nicht mehr auf „übermittelt“; die Übersicht zeigt „nur getestet“.

### ELSTER: Pflichthinweise mit Bestätigung
- **Neu:** Jeder Benutzer bestätigt vor der ersten Nutzung von ERiC die Hinweise zu Datenschutz, Protokolldateien und
  Datensicherung sowie das Datenschutzschreiben der Steuerverwaltung (Umsatzsteuer → ELSTER-Hinweise, REST
  `/elster/notices`, MCP `get_elster_notices`/`acknowledge_elster_notices`). Vorher sind Prüfung und Übermittlung mit
  ERiC für ihn gesperrt; die Testübermittlung ohne ERiC bleibt frei. Migration 0073.
- **Neu:** Overlay `docker-compose.eric.yml` bindet die ERiC-Bibliothek vom Host nur lesend in den App-Container ein.

### ELSTER: Produktname zur Hersteller-ID
- **Geändert:** Der ELSTER-Datensatz nennt als Produkt „unikin OpenBuchhaltung“; unter diesem Namen ist die
  Hersteller-ID zugeteilt. Eine UStVA mit Testmerker und Testzertifikat hat der ELSTER-Server angenommen.

### Belege unterschreiben lassen (Documenso)
- **Neu:** PDF-Belege lassen sich über eine selbst betriebene [Documenso](https://documenso.com)-Instanz elektronisch
  unterschreiben (UI, REST, MCP; ADR-014). OpenBuchhaltung hängt ein Unterschriftenblatt an, Documenso verschickt die
  Einladungen, das unterschriebene PDF wird eine neue Version des Belegs; das Original bleibt erhalten. Wahlweise
  entsteht nur ein Entwurf, dessen Felder man in Documenso platziert. Verlauf unter **Belege → Unterschriften**.
- Abgeschaltet, solange `DOCUMENSO_URL` und `DOCUMENSO_API_TOKEN` fehlen. Overlay `docker-compose.documenso.yml`,
  Einrichtung im README. Migration 0072.
- **Geändert:** Ein Beleg, der zur Unterschrift versandt ist, lässt sich nicht ersetzen. UI und API nutzen zum Ersetzen
  jetzt denselben Dienst und sperren die bisherige Version, damit nicht zwei Nachfolger entstehen.

### Mitarbeiter ohne Gehalt
- **Neu:** Mitarbeiter lassen sich mit 0 € Bruttogehalt anlegen und ändern, z. B. Gesellschafter-Geschäftsführer ohne
  Gehalt (UI, REST, MCP). Lohnläufe lassen sie aus. Ein leeres Gehaltsfeld wird weiterhin abgelehnt, negative Beträge
  ebenso.

### SKR04-Kontonummern in Obis Wissensbasis nach DATEV 2026
- **Behoben:** Die SKR04-Wissensdateien nannten reservierte, nicht vergebene oder anders belegte Nummern. Sie folgen
  jetzt dem DATEV-Kontenrahmen SKR04 2026 (Art.-Nr. 11175), u. a. 3035 (Gewerbesteuerrückstellung), 1486
  (Verrechnungskonto EÜR), 2001/2011 (Kapital des Einzelunternehmers), 2150 (Privatsteuern), 2200–2350 (Sonderausgaben,
  Spenden, Grundstücke), 3510 (Verbindlichkeiten gegenüber Gesellschaftern), 4960 (periodenfremde Erträge), 4800/4810
  (Bestandsveränderungen fertige/unfertige Erzeugnisse), 6672–6680 (Reisekosten des Unternehmers) und 7603/7604/7641
  (Steuern für Vorjahre).
- **Behoben:** Falsche SKR04-Hälften in Zahlenpaaren SKR03/SKR04: 1810/2150 (Privatsteuern), 2735/4930 (Auflösung von
  Rückstellungen), 4145/6060 (Betriebsveranstaltungen) und 4149/6069 (pauschale Steuer auf sonstige Bezüge).
- **Geändert:** `tools/datev_kontonummern.py` erkennt auch Konten, vor denen im PDF-Text ein Spaltenrest steht (im SKR03
  zusätzlich 0819 und 2375). Tests prüfen Vorlage und Wissensdateien jetzt auch gegen die SKR04-Nummernliste.
  Vorlagen, Konten und Buchungen bleiben unverändert.

### SKR03-Kontonummern nach DATEV 2026
- **Behoben:** `data/kontenrahmen/skr03.csv` enthielt reservierte, nicht vergebene oder anders belegte Nummern.
  Neue Importe legen jetzt die Konten des DATEV-Kontenrahmens SKR03 2026 (Art.-Nr. 11174) an: 0300 statt 2000
  (Anlagen), 8603 statt 2600 (sonstige betriebliche Erträge), 3100 statt 3400/6000 (Fremdleistungen), 4130 statt 4120
  (soziale Aufwendungen), 4240 statt 4300 (Strom), 4360 statt 4400 (Versicherungen), 4830 statt 6200 (Abschreibungen).
- **Behoben:** Obis Wissensdateien nannten zahlreiche falsche SKR03-Nummern, u. a. für Rückstellungen, Steuern für
  Vorjahre, periodenfremde Erträge, Reisekosten des Unternehmers, Geschenke, Minijobs und Bestandsveränderungen.
  In den betroffenen Zahlenpaaren ist auch die SKR04-Hälfte korrigiert.
- **Geändert:** Die Kontenrahmen-Prüfung (Seite Konten, `GET /account-chart/check`, MCP `check_account_chart`) weist
  auf Konten der alten SKR03-Vorlage hin, auch ohne SKR04-Import. Bestehende Konten und Buchungen bleiben
  unverändert; ein erneuter Import ergänzt nur fehlende Nummern.
- **Neu:** `tools/datev_kontonummern.py` erzeugt aus dem DATEV-PDF eine reine Nummernliste ohne Bezeichnungen. Tests
  prüfen Vorlage und Wissensdateien dagegen.

### Abschreibungsplan mit Sonder- und außerplanmäßiger AfA
- **Behoben:** Der Abschreibungsplan und die planmäßige AfA ließen gebuchte Sonder- und außerplanmäßige
  Abschreibungen außer Acht. Bei degressiver AfA wurde der Prozentsatz deshalb ab dem Folgejahr auf einen zu hohen
  Buchwert angewendet. Er wirkt jetzt auf den tatsächlichen Restbuchwert (§ 7 Abs. 2 EStG).
- **Geändert:** Der Plan zeigt die gebuchte Zusatzabschreibung je Jahr (UI-Spalte „Sonder-/außerpl. AfA“, Feld
  `extraordinary` in `GET /fixed-assets/<id>/schedule` und MCP `get_depreciation_schedule`). Bei linearer AfA bleibt
  der Jahresbetrag unverändert, der Plan endet mit Erreichen der Untergrenze.

### Lohnsteuer nach amtlichem PAP und Lohnsteuer-Anmeldung
- **Neu:** Lohnsteuer, Solidaritätszuschlag und Kirchensteuer für laufenden Monatslohn nach dem amtlichen
  Programmablaufplan (PAP) 2026 des BMF. `tools/pap_codegen.py` erzeugt das Rechenmodul aus dem veröffentlichten
  XML (`data/pap/Lohnsteuer2026.xml`); 207 Prüfwerte der BMF-Schnittstelle stimmen auf den Cent (ADR-013).
  Kirchensteuer 8 % (BY, BW) bzw. 9 % der Bemessungsgrundlage des PAP.
- **Neu:** Mitarbeiter mit Berechnungsart (`pap`/`manual`) und PAP-Merkmalen: Kirchensteuermerkmal, KV-Zusatzbeitrag,
  PKV, Kinder für die Pflegeversicherung, RV-/ALV-Pflicht, Frei- und Hinzurechnungsbetrag, Faktor. Mitarbeiter lassen
  sich jetzt ändern (UI „Bearbeiten“, `PATCH /payroll/employees/<id>`, MCP `update_payroll_employee`, mit
  Audit-Eintrag). Bestehende Mitarbeiter bleiben bei den Raten.
- **Neu:** Lohnsteuer-Rechner ohne Speichern (UI, `POST /payroll/wage-tax/calculate`, MCP `calculate_wage_tax`).
- **Neu:** Lohnsteuer-Anmeldung je Monat, Quartal oder Jahr aus gebuchten Lohnläufen nach Zahlungsdatum: Kz 86, 42,
  48, 49, 61–64, 83 mit Einzelaufstellung Vorjahr/laufendes Jahr/Folgejahr, Fälligkeit, Abgleich mit dem
  Lohnsteuer-Verbindlichkeitskonto, Hinweise auf ungebuchte Läufe. Festhalten als Snapshot, Änderungen als
  Berichtigung (Kz 10). REST `GET /payroll/wage-tax-returns/preview`, `POST|GET /payroll/wage-tax-returns`, MCP
  `preview_wage_tax_return`, `create_wage_tax_return`, `list_wage_tax_returns`; Prüferexport-Tabelle
  `wage_tax_returns`. Noch ohne ELSTER-Übermittlung.
- Migration `20261122_0071` (Spalten an `payroll_employee` und `payroll_run_line`, Tabelle `wage_tax_return`).

### Zahlungsavise
- **Neu:** Zahlungsavise von Kunden und Zentralregulierern auswerten (Bank & OPOS → Zahlungsavise): Die KI schreibt
  die Positionen je Seite wörtlich ab, das Programm prüft die Abschrift gegen den Seitentext (zweiter Versuch mit
  den Fehlern), ordnet die Positionen offenen Forderungen zu, erklärt Skonto, Delkredere, Bonus,
  Konventionalstrafe, Reklamation und Gebühren und vergibt eine Ampel (ADR-012). Läuft im Hintergrund.
- **Neu:** Ausgleich mit einem Klick: eine Buchung Bank an die Forderungen, Skonto mit Umsatzsteuerkorrektur über
  den Steuercode, übrige Abzüge auf ein wählbares Konto; die Posten sind danach ausgeglichen, das Avis ist als Beleg
  verknüpft, ein Storno lässt alles wieder aufleben.
- **Neu:** REST `/api/v1/payment-advices` (anlegen, listen, abrufen, neu zuordnen, ausgleichen, löschen) und
  MCP-Tools `start_payment_advice`, `list_payment_advices`, `get_payment_advice`, `rematch_payment_advice`,
  `apply_payment_advice`, `delete_payment_advice`; für Obi als Werkzeuggruppe „zahlungsavise“. Migration 0070.
- **Neu:** Standardkonto „Gewährte Skonti“ (SKR03 8736/8730, SKR04 4736/4730) als Vorbelegung.
### ELSTER-Zertifikat je Gesellschaft
- **Neu:** Jede Gesellschaft kann ihr ELSTER-Zertifikat (.pfx) mit PIN in den Firmendaten hinterlegen (UI, REST
  `GET/POST /companies/<id>/elster-certificate`, `POST …/elster-certificate/delete`, MCP
  `get_/set_/clear_company_elster_certificate`; im KI-Chat gesperrt). Falsche PIN, unlesbare oder abgelaufene
  Dateien werden beim Hochladen abgewiesen. Datei und PIN liegen verschlüsselt vor (Schlüssel aus `SECRET_KEY`) und
  werden nie ausgegeben; das Audit-Log hält Inhaber, Gültigkeit und Fingerabdruck fest (Migration 0069, ADR-011).
- **Geändert:** ERiC-Übermittlung und Bereitschaftsprüfung nutzen das Zertifikat der Gesellschaft vor dem der Instanz
  (`ELSTER_CERTIFICATE_PATH`/`ELSTER_CERTIFICATE_PIN` bleiben Rückfall). `GET /elster/readiness` und das MCP-Tool
  nehmen optional `company_id`; die UStVA-Seite zeigt die Bereitschaft der gewählten Gesellschaft.

### ELSTER: UStVA als amtlicher Datensatz über ERiC
- **Neu:** Der ERiC-Transport übermittelt die UStVA als ElsterXML-Datensatz nach amtlichem Schema (Schnittstelle
  Version 11, Datenart `UStVA_<Jahr>`) statt der internen Nutzlast; gespeichert und gehasht wird genau dieser
  Datensatz. Bemessungsgrundlagen in vollen Euro, Steuerbeträge auf Cent, Testmerker in der Testumgebung (ADR-011).
- **Neu:** ERiC wird per `ctypes` in einem eigenen Prozess geladen (`python -m app.services.eric_runner`);
  `ELSTER_ERIC_COMMAND` ist nicht mehr nötig. Der Preflight prüft den Datensatz mit ERiC und meldet Fehler
  feldgenau (REST/MCP `elster_xml`, `eric_validation`).
- **Neu:** Firmendaten um die Bundesfinanzamtsnummer ergänzt (UI, REST, MCP; Migration 0068). Daraus und aus der
  Steuernummer laut Bescheid entsteht die 13-stellige ELSTER-Steuernummer.
- **Neu:** `ELSTER_HERSTELLER_ID`, `ELSTER_CERTIFICATE_PIN`, `ELSTER_ERIC_LOG_DIR`; die Bereitschaftsprüfung zeigt
  Hersteller-ID und PIN (ohne Wert).
- **Geändert:** Die USt-Jahreserklärung wird über ERiC abgewiesen, bis ihr Datensatz gebaut ist; der Mock bleibt.

### Täglicher automatischer Bankabruf
- **Neu:** Eingerichtete Bankzugänge lassen sich täglich automatisch abrufen – FinTS, Open Banking und Wallets eines
  Bank-MCP-Servers (z. B. Finom). Eingeschaltet wird je Zugang auf der Bankseite (FinTS mit PIN, Open Banking nach der
  Bank-Zustimmung) bzw. auf der Abrufseite der Wallet; die Bankseite zeigt Stand und Meldung des letzten Laufs, „Jetzt
  abrufen“ und „Ausschalten“. REST: `GET /bank-auto-syncs`, `POST /fints-connections/<id>/auto-sync`,
  `POST /open-banking-connections/<id>/auto-sync`, `POST /bank-accounts/<id>/mcp-auto-sync`,
  `POST /bank-auto-syncs/<id>/disable`, `POST /bank-auto-syncs/run`; MCP-Tools gleichen Namens (Obi nur für MCP-Wallets
  und Anzeige, FinTS/Open Banking bleiben im Chat gesperrt).
- **Neu:** Compose-Dienst `bank-sync` (`flask bank-auto-sync --loop`) ruft ab `BANK_AUTO_SYNC_TIME` (Standard 06:00,
  Europe/Berlin) einmal täglich ab und holt verpasste Läufe nach einem Neustart nach; `flask bank-auto-sync` ruft sofort
  ab. In der Demo-Instanz läuft er nicht.
- **Sicherheit:** Für den FinTS-Abruf ohne Benutzer wird die PIN nur auf ausdrücklichen Wunsch gespeichert,
  Fernet-verschlüsselt mit einem aus `SECRET_KEY` abgeleiteten Schlüssel, und nie ausgegeben. Verlangt die Bank eine
  TAN oder meldet einen Fehler, hält der Abruf sofort an (keine wiederholten Fehlversuche bis zur Sperre, kein
  täglicher pushTAN-Auftrag); ein erfolgreicher Handabruf setzt ihn fort und übernimmt die eingegebene PIN. Ausschalten
  oder Deaktivieren des Zugangs löscht die PIN. Migration `20261122_0067` (Tabelle `bank_auto_sync`).

### Bankabruf per MCP: Umsätze über 0,00 € überspringen
- **Behoben:** Finom liefert Kartenprüfungen als abgeschlossene Umsätze über 0,00 €. Der Abruf meldete sie als
  Importfehler („Betrag darf nicht 0 sein“) – bei jedem Lauf wieder, weil sie nie importiert werden. Sie werden jetzt
  übersprungen und getrennt gezählt (Vorschau, Meldung, REST/MCP `skipped_zero_amount`, Audit-Eintrag).
- **Geändert:** Die Meldung nach dem Abruf nennt bei Importfehlern Zeile und Grund; REST und MCP liefern sie unter
  `report.row_errors`.

### Belege per Link von einem Tailnet-Dienst auf demselben Host
- **Behoben:** Seit Tailscale 1.104 bindet Tailscale Serve seine Listener an `tailscale0` und weist Verbindungen aus
  Docker-Netzen ab. Liegt die Quelle von `source_url` (z. B. mcp-imap) auf demselben Host hinter Tailscale Serve,
  scheiterte der Abruf mit `unreachable`. Das neue Overlay `docker-compose.tailnet-forward.yml` leitet genau einen
  Host:Port über einen nginx im Host-Netz weiter; der Tailnet-Name bleibt gleich (Netzwerk-Alias, TLS Ende-zu-Ende),
  nur App und MCP-Server des Compose-Projekts sehen ihn (`TAILNET_FORWARD_HOST`, `TAILNET_FORWARD_PORT`).

### Restsalden auf ehemaligen Bankkonten: Saldenabgleich, Zuordnen, Umhängen
- **Behoben:** Der Saldenabgleich zeigte nur Konten mit Kontoauszugszeilen. Wurden die Umsätze eines Sammelkontos
  „Bank“ umgehängt oder verworfen, verschwand es aus dem Abgleich, auch wenn dort noch ein Saldo stand. Konten, die
  früher Bankumsätze trugen (Geldseite einer zugeordneten Buchung), erscheinen jetzt mit Restsaldo als „keine Auszüge
  mehr“; REST und MCP liefern dazu `has_statements=false`. Konten ohne je einen Umsatz (z. B. Festgeld) bleiben
  außen vor.
- **Behoben:** Beim Zuordnen eines Umsatzes zu einer Buchung, die die Zahlung auf einem anderen Bankkonto erfasst hat
  (etwa ein Beleg, der vor dem Kontoauszug auf das Sammelkonto gebucht wurde), blieb der Betrag dort stehen. Jetzt
  gliedert eine automatische Buchung ihn auf das Bankkonto des Umsatzes um, datiert auf die Buchung (bzw. den ersten
  offenen Tag danach); UI-Meldung, REST und MCP nennen sie (`reclassification_entry`). Bebucht die Buchung gar kein
  Bankkonto oder mehrere andere, wird die Zuordnung abgelehnt.
- **Neu:** Die Zuordnungsvorschläge enthalten auch Buchungen auf einem übergeordneten oder ehemaligen Bankkonto ohne
  eigene Auszüge (z. B. Sammelkonto „Bank“ über „Bank Geschäftskonto“), gekennzeichnet in der UI und per `reclassifies` in
  REST/MCP. Bisher ließen sich solche Belegbuchungen nur über API oder Chat zuordnen.
- **Behoben:** Die Umgliederung beim Umhängen verbuchter Umsätze nahm den Umsatzbetrag statt des gebuchten Betrags.
  Wich die Buchung ab (z. B. Trinkgeld nicht mitgebucht), blieb die Differenz auf dem alten Konto hängen. Jetzt wird
  der gebuchte Betrag umgegliedert; das alte Konto wird glatt, die Differenz zeigt sich beim Kontoauszug.

### Bankabruf auf das falsche Konto: Vorschlag nach IBAN, Dublettenwarnung, Verwerfen
- **Behoben:** Der Bank-MCP-Abruf schlug beim ersten Mal das Standard-Bankkonto vor, oft das Sammelkonto „Bank“,
  und merkte sich diese Wahl. Lagen dieselben Umsätze schon aus dem Datei-Import auf dem Unterkonto, standen sie danach
  doppelt da. Jetzt kommt zuerst das Konto zur IBAN der Wallet (FinTS- oder Open-Banking-Zugang mit dieser IBAN, sonst
  ein Bankkonto mit der IBAN im Namen); REST und MCP liefern es je Wallet als `suggested_bank_account_id`.
- **Neu:** Vorschau und Ergebnis des Abrufs warnen, wenn neue Umsätze mit gleichem Datum, Betrag und Gegenpartei oder
  Verwendungszweck schon auf einem anderen Bankkonto stehen (`on_other_bank_accounts`, je Zeile
  `on_other_bank_account`).
- **Neu:** Irrtümlich importierte Umsätze lassen sich verwerfen: nur offene ohne Buchung und ohne offenen Posten, mit
  Pflicht-Grund, alle oder keiner. Es entsteht keine Buchung; Inhalt und Grund stehen im Audit-Protokoll. Gilt in UI
  (Bank → Buchen … → Verwerfen), REST (`POST /api/v1/bank-transactions/discard`) und MCP
  (`discard_bank_transactions`).

### Offene Posten: Ausgleich mit ungebuchtem Bankumsatz bucht die Zahlung
- **Behoben:** Wurde ein Posten unter Offene Posten mit einem noch nicht gebuchten Bankumsatz ausgeglichen, stand er als
  ausgeglichen da, die Zahlung kam aber nie ins Hauptbuch: Forderung oder Verbindlichkeit blieben offen, der Umsatz
  hing als „zugeordnet“ ohne Buchung fest und ließ sich nicht mehr buchen. Bezahlt der Umsatz genau diesen Posten mit
  seinem vollen Betrag, bucht der Ausgleich ihn jetzt auf das Sammelkonto des Postens mit (wie „Offenen Posten
  ausgleichen“ in der Bankansicht). Gibt es schon eine passende Zahlungsbuchung, verweist die Meldung auf sie.
- **Neu:** Ein Umsatz, der Posten ohne Buchung ausgeglichen hat (etwa Teilbeträge einer Sammelzahlung oder Altfälle),
  erscheint in der Bankansicht als „ausgeglichen, nicht gebucht“ und lässt sich gegen das Sammelkonto der Posten
  nachbuchen (vorausgewählt, ohne Steuercode, mit deren Partner). Die Ausgleiche hängen danach an der Buchung, ein
  Storno lässt die Posten wieder aufleben. Gilt in UI, REST (`/bank-transactions/<id>/book`) und MCP.

### Bankumsätze über den MCP-Server der Bank abrufen (z. B. Finom)
- **Neu:** Unter Bank → Online-Abruf → Bank-MCP-Server zeigt OpenBuchhaltung die Wallets beim Anbieter und
  übernimmt deren abgeschlossene Umsätze in ein Bank-Sachkonto, mit Vorschau. Der Abruf nutzt den Zugang des
  Benutzers aus den Obi-Verbindungen und läuft ohne KI. Gibt die Transaktions-ID als Bankreferenz weiter, sortiert
  bereits importierte vorab aus und merkt sich die Wallet je Bankkonto. Ohne Datum beginnt er 7 Tage vor dem Ende des
  letzten Abrufs, nie vor dem Tag nach dem letzten Umsatz ohne UUID-Referenz, beim ersten Mal nach dem letzten
  vorhandenen Umsatz. Gilt in UI, REST
  (`/api/v1/mcp-bank-sources`, `/api/v1/mcp-servers/<id>/bank-wallets`, `/api/v1/bank-accounts/<id>/mcp-sync`) und
  MCP; Obi bekommt die Werkzeuge als Gruppe `bankabruf`, statt Umsätze selbst abzuschreiben.

### Obi-MCP-Server: eigener User-Agent für ausgehende Anfragen
- **Behoben:** MCP-Server hinter Cloudflare, die den urllib-Standard `Python-urllib/…` sperren (Error 1010), ließen
  sich nicht anbinden: Die OAuth-Metadaten kamen nicht an, die Client-Registrierung lief deshalb an eine geratene
  Adresse und scheiterte mit HTTP 403. Discovery, Registrierung, Token-Abruf und Werkzeugaufrufe schicken jetzt
  `OpenBuchhaltung/<Version> (MCP-Client; +https://openbuchhaltung.de)`.

### Offene Posten in Fremdwährung: Euro-Zahlungsbuchung nur bis zu ihrem Betrag
- **Behoben:** Eine Euro-Zahlungsbuchung ohne Bankumsatz und ohne Zeile auf dem Sammelkonto ließ sich beliebig oft
  zum Ausgleich von Posten in Fremdwährung nutzen. Jetzt trägt sie zusammen höchstens, was sie neben dem Sammelkonto
  als Zahlung bewegt (Eingang im Soll, Ausgang im Haben), abzüglich nicht stornierter Ausgleiche. Das gilt auch, wenn
  mehrere Bankumsätze an der Buchung hängen und nur über sie zugeordnet wird. Gilt in UI, REST und MCP.
- **Verhalten geändert:** Eine Buchung ohne Zahlung für den Posten, etwa die Rechnung selbst, gleicht auch einen
  Posten in Fremdwährung nicht mehr aus; im Euro-Pfad gilt das schon. Zahlungen, die die Währung des Postens nennen,
  begrenzt weiter ihr Fremdbetrag.

### Offene Posten in Fremdwährung: Euro-Bankumsatz nur bis zu seinem Betrag
- **Behoben:** Ein Euro-Bankumsatz, der nicht auf das Sammelkonto des Postens gebucht ist, ließ sich beliebig oft
  zum Ausgleich von Posten in Fremdwährung nutzen. Jetzt belegt jeder nicht stornierte Ausgleich seinen gezahlten
  Eurobetrag, zusammen höchstens bis zum Betrag des Umsatzes, auch gemeinsam mit Euro-Posten am selben Umsatz. Ein
  höherer Betrag wird mit „von ihm sind noch … frei“ abgewiesen, ein ganz zugeordneter Umsatz mit „schon vollständig
  offenen Posten zugeordnet“. Dieselbe Zahlung zählt nur einmal, ob über den Umsatz oder nur über dessen Buchung
  zugeordnet; stornierte Ausgleiche geben ihren Teil wieder frei. Gilt in UI, REST und MCP. Umsätze in Fremdwährung
  begrenzt weiter ihr Fremdbetrag.

### Offene Posten: Zahlungsbuchung nur bis zu ihrem Betrag
- **Behoben:** Ein Ausgleich nur mit Ausgleichsbuchung (ohne Bankumsatz) hatte keine Obergrenze: Ohne Betrag galt der
  ganze offene Betrag, und dieselbe Buchung ließ sich auf beliebig viele Posten verteilen. Jetzt ist frei, was ihre
  Zahlungszeilen auf dem Konto des Postens hergeben (bei Partnern nur die Zeilen dieses Partners oder ohne Partner),
  abzüglich nicht stornierter Ausgleiche mit ihr. Ohne Betrag nimmt der Posten den Rest, ein höherer Betrag und eine
  voll belegte Buchung werden abgewiesen.
- **Verhalten geändert:** Ohne Bankumsatz muss die Ausgleichsbuchung die Zahlung auf dem Konto des Postens buchen
  (Forderung im Haben, Verbindlichkeit im Soll); eine Rechnung oder eine Zahlung auf ein anderes Konto wird
  abgewiesen. Mit Bankumsatz bleibt sie wie bisher frei wählbar.
- Dieselbe Zahlung zählt nur einmal, ob über den Bankumsatz oder über seine Buchung zugeordnet, auch für ältere
  Ausgleichszeilen, die nur den Umsatz kennen. Bisher ließ sich ein gebuchter Umsatz einmal über sich und einmal
  über seine Buchung voll verwenden. Rundungscents einer Sammelzahlung bleiben dadurch als offener Rest stehen, so
  wie auf dem Sammelkonto, statt doppelt zugeordnet zu werden.
- Gleichzeitige Ausgleiche und Storno derselben Zahlung laufen nacheinander. Der Storno sperrt die Zahlung jetzt
  zuerst: Ein Ausgleich, der während eines Stornos lief, blieb sonst an der stornierten Buchung hängen, und ein
  Ausgleich über den Umsatz konnte sich mit dem Storno gegenseitig blockieren (seit dem vorigen Abschnitt). Ebenso
  sperren Buchen und Umhängen von Bankumsätzen den Umsatz, bevor sie ins Audit-Protokoll schreiben; beide konnten
  sich sonst mit einem gleichzeitigen Ausgleich desselben Umsatzes blockieren.

### Offene Posten: Bankumsatz nur bis zu seinem Betrag
- **Behoben:** Derselbe Bankumsatz ließ sich beliebig oft zum Ausgleich offener Posten nutzen; jeder Aufruf ohne
  Betrag zog erneut den vollen Umsatz ab. Jetzt verteilt sich ein Umsatz auf mehrere Posten (Sammelzahlung) nur bis
  zu seinem Betrag: Ohne Betrag nimmt der Posten den Rest, ein höherer Betrag wird abgewiesen, ein ganz
  zugeordneter Umsatz ebenso. Stornierte Ausgleiche geben ihren Teil wieder frei; Ausgleiche von Posten in
  Fremdwährung belegen ihren gezahlten Euro-Betrag. Gilt in UI, REST und MCP. Zwei gleichzeitige Ausgleiche mit
  demselben Umsatz laufen nacheinander.

### Partnererkennung in automatischen Quellen
- E-Rechnung, Beleg-OCR, Belegabgleich und Bankumsätze erkennen den Geschäftspartner über
  USt-IdNr., Steuernummer, IBAN, Partnernummer und Namen (`partner_recognition`, Sprint 5a,
  Schritt 5). Ergebnis: `unique`, `uncertain`, `ambiguous` oder `none`. Nur `unique` ordnet zu.
  Name, Nummer aus Freitext, fehlende Rolle oder widersprüchliche Kennungen bleiben ein Vorschlag
  zum Bestätigen. Gesucht wird nur in der eigenen Gesellschaft; inaktive Partner und die eigene
  USt-IdNr. oder IBAN zählen nie.
- **Verhalten geändert:** Der Belegvorschlag trug bisher auch reine Namenstreffer als
  `partner_id`, die Maske schickte sie unsichtbar mit. Jetzt ist `booking_proposal.partner_id` nur
  bei eindeutiger Erkennung gesetzt, Kandidaten stehen in `partner_match`. Die Masken zeigen den
  Partner sichtbar und auswählbar.
- E-Rechnung: `einvoice_import` liest USt-IdNr., Steuernummer, Anschrift, IBAN, BIC, Fälligkeit und
  Zahlbetrag des Verkäufers. Neu `POST /api/v1/einvoices/preview` (MCP `preview_einvoice`), in der
  Oberfläche als Prüfung nach der Dateiauswahl. `POST /api/v1/einvoices/import` nimmt `partner_id`,
  `partner_number`, `auto_partner`, `create_open_item` und meldet `partner_match`, `open_item_id`,
  `warnings`.
- Eingangsrechnung → OPOS (Review #5): Auf einem Kreditoren-Sammelkonto legen E-Rechnung, Beleg-OCR
  und Belegabgleich einen offenen Posten mit Fälligkeit an, abschaltbar für schon bezahlte Belege
  (`create_open_item`, in der Oberfläche „Schon bezahlt“). Die IBAN im Partnerstamm geht vor, eine
  abweichende IBAN des Belegs erzeugt eine Warnung und ändert den Stamm nie. Ohne bestätigten Partner
  gelangt sie nur auf den Posten, wenn kein bekannter Partner infrage kommt. Der Posten nennt
  höchstens den Bruttobetrag; Belege in fremder Währung bekommen keinen.
- **Verhalten geändert:** Das Storno einer Buchung schließt ihre offenen Verbindlichkeiten
  (`journal_entry_id`), auch bei einem von Hand verknüpften Posten. Sonst stünden sie weiter im
  Zahllauf. Eine Zahlungszeile entsteht dabei nicht, und das spätere Storno einer Zahlung öffnet den
  Posten nicht wieder.
- Bank: `bank_transaction.counterparty_iban` aus CAMT, MT940, FinTS, Open Banking und CSV, nicht Teil
  des Dedup-Hashs (Migration `20261104_0065`). Bereits importierte Umsätze bleiben ohne IBAN.
  `include_suggestions=1` liefert `partner_match` und `open_item_suggestions`. Neu
  `POST /api/v1/bank-transactions/<id>/book-open-item` (MCP `book_bank_transaction_to_open_item`) und
  „Offenen Posten ausgleichen“ im Buchungsdialog, Buchung und Ausgleich in einer Transaktion. Posten in
  Fremdwährung bleiben davon ausgenommen. Der Partner „wie zuletzt“ entfällt, wenn die Erkennung ihm
  widerspricht.
- Kontierungsregeln können einen Partner setzen (`partner_id` in UI, REST, MCP). Nennt die IBAN
  eindeutig einen anderen, bucht der Regel-Lauf nicht und meldet den Umsatz.
- **Verhalten geändert:** Dieselbe E-Rechnung im selben Kalenderjahr (gleiche Nummer vom selben
  Absender oder bei demselben Partner) sowie derselbe Beleg und dieselbe Datei in der
  Beleg-OCR lassen sich nur nach dem Storno der ersten Buchung erneut buchen. Sonst stünde die Schuld
  doppelt im Zahllauf.
- **Verhalten geändert:** Der Vorschlag „wie zuletzt“ auf ein Sammelkonto entfällt, solange dort ein
  offener Posten des Partners oder ein Posten ohne Partner wartet.
- Offene Belegvorschläge verlieren beim Update ihren Partner (Migration `20261104_0065`), denn er
  stammte aus der alten Suche; die Maske bietet ihn weiter zur Auswahl an.
- Neu `POST /api/v1/partners/recognize` (MCP `recognize_partner`) und „Lieferant anlegen“ mit
  vorbefüllten Daten in den Buchungsmasken. Die neuen Werkzeuge stehen im Chat in der Gruppe
  `partnererkennung`; Bankdaten des Stamms bleiben dort gesperrt.
- E-Rechnungs-Export: Der Käufer kommt auf Wunsch aus dem Partnerstamm (`buyer_partner_id`).

### Fremdwährung
- Wechselkurse je Mandant (EZB-Abruf und manuell), UI „Fremdwährung“, `GET`/`POST /api/v1/exchange-rates`,
  `POST /api/v1/exchange-rates/fetch`, MCP und CLI `flask fetch-exchange-rates`. Migration `20261103_0064`.
- Buchungszeilen tragen Fremdwährung, Fremdbetrag und Kurs. Sie sind mit festgeschrieben: **Hashversion 5**;
  ältere Siegel bleiben unverändert gültig.
- Offene Posten in Fremdwährung; der Ausgleich hält die Kursdifferenz fest und bucht sie, wenn die Zahlung auf dem
  Sammelkonto steht. Eine Zahlung in Euro nennt Fremd- und Eurobetrag selbst, eine Zahlung in der Währung des
  Postens liefert beides anteilig, auch bei Sammel- und Überzahlungen.
- Ausgleich allgemein, auch in Euro: Der Ausgleich über einen gebuchten Bankumsatz hängt jetzt an dessen Buchung, ihr
  Storno öffnet den Posten wieder. Stornierte Buchungen und Stornobuchungen gleichen nichts mehr aus, und einem
  Umsatz lässt sich keine stornierte Buchung mehr zuordnen. Wird dieselbe Zahlung nach einem Storno neu zugeordnet,
  liegt der Ausgleich nie vor dem Storno, damit sie nicht rückwirkend doppelt zählt. Bei Istversteuerung warnt die UStVA,
  wenn eine Zahlung erst nach der Meldung ihres Zeitraums zugeordnet wurde.
- Bankumsätze in Fremdwährung lassen sich zum Tageskurs oder einem angegebenen Kurs buchen; vor dem Ausgleich eines
  Postens in Fremdwährung muss ein Umsatz gebucht sein.
- Ausgangsrechnungen in Fremdwährung mit Kurs und Umsatzsteuer in Euro auf PDF und XRechnung; ohne erfassten Kurs
  gilt der Kurs am Leistungsdatum. E-Rechnungen in Fremdwährung werden nicht mehr als Euro gebucht.
- **Umsatzsteuer zum Monatskurs bei Istversteuerung** (§ 16 Abs. 6 Satz 2 UStG, ADR-010): Die UStVA rechnet Rechnungen
  in Fremdwährung je Zahlung zum Durchschnittskurs des Monats, in dem das Geld einging; ein Storno nimmt genau den
  gemeldeten Betrag zurück. Beim Festhalten wird das Steuerkonto gegen die Kursdifferenz-Konten an die gemeldete Steuer
  angeglichen und der Kurs an der Zahlung festgeschrieben. Ohne Monatskurs rechnet die Vorschau vorläufig zum
  Rechnungskurs, festhalten lässt sich der Zeitraum dann nicht. `GET /api/v1/vat-return` nennt die Zahlungen unter
  `foreign_payments`. **Vor dem Produktiveinsatz von einem Steuerberater zu bestätigen.**
- Istversteuerung allgemein, auch in Euro: Der Storno einer gemeldeten Zahlung oder die Neuzuordnung derselben Zahlung,
  die in einen festgehaltenen Zeitraum fielen, zählen für die UStVA am ersten Tag dahinter; der Storno einer nie
  gemeldeten Zahlung hebt sie an ihrem Tag auf. Jede Zahlung deckt einen festen Teil der Rechnung, eine rückdatierte
  Zahlung verschiebt also keinen gemeldeten Monat mehr. Eine Direktbuchung als Rechnung mit gebuchter Zahlung lässt
  sich erst nach deren Storno stornieren, ein Ausgleich ohne Buchung fällt mit ihr, und ihr Posten schließt. Festhalten,
  Ausgleich und Storno laufen bei Istversteuerung je Gesellschaft nacheinander.
  `GET /api/v1/vat-annual-return` nennt jetzt auch `warnings`, `unassigned` und `foreign_payments`, und
  `POST /api/v1/vat-annual-returns` meldet Fachfehler als 422 statt als „year must be an integer“. Kursdifferenzen und
  ihre Stornos erscheinen nicht mehr als Ertrag ohne Umsatzsteuer.
- **Monatskurse des BMF:** eigene Quelle neben EZB und manuell, Abruf aus dem Datenportal
  (`POST /api/v1/vat-exchange-rates/fetch`, MCP `fetch_vat_exchange_rates`, CLI `flask fetch-vat-exchange-rates`),
  Erfassung von Hand und Liste (`GET`/`POST /api/v1/vat-exchange-rates`, MCP `list_vat_exchange_rates`,
  `set_vat_exchange_rate`), UI „Fremdwährung“. Migration `20261108_0066`.
- Stichtagsbewertung offener Posten nach § 256a HGB mit automatischer Auflösung am Folgetag
  (`GET`/`POST /api/v1/fx-valuation`, MCP `get_fx_valuation`, `post_fx_valuation`).
- Die Kontenrahmen enthalten die Konten für Kursdifferenzen (SKR03 2150/2660, SKR04 6880/4840).
- Der Saldenabgleich der Bank vergleicht nur noch Umsätze in Firmenwährung. Die Journal-CSV hat drei neue
  Spalten am Ende.

### Firmenstammdaten und Ausgangsrechnungen
- Firmenstammdaten an der Gesellschaft (Anschrift, USt-IdNr, Steuernummer, Kontakt, Register,
  Bank, Rechnungspräfix, Kleinunternehmer): Verwaltung → Firmendaten,
  `GET`/`PATCH /api/v1/companies/<id>/master-data`, MCP `get_company_master_data`,
  `update_company_master_data`, Audit mit Vorher/Nachher. `SELLER_*` bleibt Rückfallwert; der
  E-Rechnungs-Export und das Mahnschreiben nutzen die Stammdaten.
- Ausgangsrechnungen unter Belege → Rechnungen (`/rechnungen`, `/api/v1/sales-invoices`, MCP
  `list_`, `get_`, `create_`, `update_`, `delete_`, `issue_`, `cancel_`, `download_sales_invoice`):
  Entwurf ohne Nummer, atomares Ausstellen mit lückenlosem Nummernkreis, Buchung, offenem Posten,
  XRechnung und PDF als Belegen. Ausgestellte Rechnungen sind unveränderlich (Service und
  DB-Trigger, Migration `20261103_0063`, ADR-006).
- Steuerbehandlung am Rechnungskopf: Regelsteuer, § 13b, innergemeinschaftliche Lieferung, Ausfuhr,
  steuerfrei, Kleinunternehmer, jeweils mit Steuerkategorie und Pflichthinweis.
- Storno per Stornorechnung mit eigener Nummer (E-Rechnung Typ 381), nur solange der Posten unbezahlt
  ist. Die Buchung einer Rechnung lässt sich nicht mehr direkt stornieren.
- `einvoice_export`: XRechnung-3.0-Kennung, Fälligkeit, Leistungsdatum und -zeitraum, Zahlungsart mit
  IBAN, Kontakt, Steuernummer, Befreiungsgrund und Rechnungsbezug; CII enthält nun Positionen und
  Anschriften, Gutschriften sind in UBL ein `CreditNote`. Nicht gegen den KoSIT-Validator geprüft.
- `einvoice_import` liest auch UBL-`CreditNote` und den Rechnungstyp; `book_einvoice` weist Gutschriften
  ab, statt sie als Rechnung zu buchen (auch CII mit Typ 381).
- Prüferexport: `sales_invoices`, `sales_invoice_lines`. Dezimalwerte mit mehr als zwei Nachkommastellen
  werden dort nicht mehr gerundet.
- Neue Abhängigkeiten: `reportlab`, `pillow`, `chardet`.
- Der Storno einer Rechnung schließt ihren Posten, ohne eine Zahlung zu erzeugen; bei Istversteuerung löst er
  keine Umsatzsteuer aus. Ab 2028 trägt die Rechnung eines Istversteuerers den Hinweis „Versteuerung nach
  vereinnahmten Entgelten“.

### Kassenbuch
- Neues Kassenbuch unter **Bank & OPOS → Kassenbuch**, per REST (`/api/v1/cash-books…`) und MCP
  (`list_cash_books`, `create_cash_book`, `update_cash_book`, `list_cash_entries`,
  `create_cash_entry`, `reverse_cash_entry`, `list_cash_closings`, `create_cash_closing`,
  `get_cash_report`, `export_cash_report_csv`, `verify_cash_book`). Neue Tabellen `cash_book`,
  `cash_entry` und `cash_closing` (Migration `20261103_0059`, ADR-007), auch im Prüferexport.
- Einträge sind fortlaufend nummeriert, je Kasse per SHA-256 verkettet und per DB-Trigger
  unveränderbar; jeder Eintrag erzeugt in derselben Transaktion genau eine Buchung, die Steuer
  entsteht wie bei der Bankbuchung aus dem Bruttobetrag. Der Bestand darf nie negativ werden,
  Korrekturen laufen nur über Storno-Einträge. Die Buchung eines Eintrags lässt sich nicht mehr
  über das Journal stornieren.
- Tagesabschluss (Kassensturz) mit Soll-Bestand, gezähltem Bestand und gebuchter Differenz, der die
  Tage bis zum Datum sperrt; Kassenbericht als druckbare Seite und CSV; Prüfung von Hashkette,
  Nummern, Bestand und Kontensaldo.
- Manuell geführt: ersetzt keine TSE und keinen DSFinV-K-Export für elektronische Kassensysteme
  und ist nicht zertifiziert.

### Konsolidierte Auswertung mehrerer Gesellschaften
- Unter **Steuern & Berichte → Konsolidierung** fasst eine Gruppe Gesellschaften desselben Mandanten
  und derselben Währung zusammen: SuSa, GuV und Bilanz mit Spalten je Gesellschaft, Summe, Eliminierung,
  manueller Buchung und konsolidiertem Wert, dazu Eliminierungsliste und CSV. Kein Konzernabschluss nach
  §§ 290 ff. HGB; die Grenzen stehen im Bericht, in der README und in ADR-008.
- Am Geschäftspartner lässt sich eine verbundene Gesellschaft hinterlegen
  (`intercompany_company_id`, UI/REST/MCP, mit Historie). Salden auf Sammelkonten und Erfolgszeilen
  solcher Buchungen werden berechnet eliminiert; Differenzen zwischen den Gesellschaften stehen je Paar und
  auf einer eigenen Zeile „Aufrechnungsdifferenz“.
- Manuelle Konsolidierungsbuchungen (Kapitalkonsolidierung, Sonstige) gehören der Gruppe und stehen nie in den
  Büchern einer Gesellschaft; Korrektur durch Löschen und neu Erfassen mit Audit-Eintrag.
- Neue Tabellen `consolidation_group`, `consolidation_member`, `consolidation_adjustment`,
  `consolidation_adjustment_line` (Migration `20261103_0061`), im Prüferexport bei der Muttergesellschaft.
  Neue Endpunkte unter `/api/v1/consolidation-groups` und `/api/v1/exports/consolidation-report.csv`, neue
  MCP-Tools `*_consolidation_*`.

### KI-Chat: Werkzeuge seltener Fachgebiete auf Anforderung
- Lohn, Anlagen, Ertragsteuern, Controlling, Abschluss und Einrichtung sind im Chat nicht mehr von Anfang an
  sichtbar. Obi lädt sie bei Bedarf mit dem Chat-Werkzeug `load_tools`; das spart rund ein Viertel der
  Tool-Definitionen je Anfrage und schafft Platz für neue Fachfunktionen. Sperren und Bestätigungspflicht
  gelten unverändert, MCP-Clients sehen weiter alle Tools.

### Istversteuerung (§ 20 UStG)
- Versteuerungsart je Gesellschaft mit Wechsel zum Monatsersten (`company.vat_cash_basis_from`/`_until`,
  Migration `20261103_0062`, UI auf der Seite Umsatzsteuer, `GET`/`POST /api/v1/companies/<id>/vat-method`,
  MCP `get_company_vat_method`, `set_company_vat_method`; im KI-Chat gesperrt).
- UStVA und Jahreserklärung: Rechnungen mit Umsatzsteuer und verknüpftem offenen Posten zählen im
  Ist-Zeitraum anteilig mit der Zahlung. Warnungen nennen noch nicht fällige Umsatzsteuer und Rechnungen ohne
  verknüpften Posten.
- Neue Tabelle `open_item_settlement`: jeder Ausgleich mit Datum und Betrag, auch im Prüferexport.
  Bestehende Ausgleiche werden übernommen. `settle_open_item` nimmt das Zahlungsdatum aus Buchung
  oder Bankumsatz.
- Behoben: Der Storno einer Ausgleichsbuchung stellte nur den zuletzt verbuchten Ausgleich wieder her. Jetzt
  leben alle Ausgleiche dieser Buchung wieder auf, auch wenn dieselbe Buchung mehrere Posten ausgleicht.

### Zwei-Faktor-Anmeldung (TOTP)
- Der Browser-Login lässt sich mit einer Authenticator-App absichern (RFC 6238): Einrichtung im
  Benutzermenü mit QR-Code, zehn einmal verwendbare Wiederherstellungscodes, Abschalten und neue
  Codes nur mit Passwort plus Code. Neue Felder am Benutzer und Tabelle
  `two_factor_recovery_code` (Migration `20261103_0060`), neue Abhängigkeit `segno`.
- Nach dem richtigen Passwort gibt es nur einen 5 Minuten gültigen Zwischenstand; angemeldet ist
  erst, wer den zweiten Schritt besteht. Das gilt auch für OAuth-Zugriffe und die iOS-App.
  Fehlversuche zählen im Login-Rate-Limit, zusätzlich je Benutzername über alle Adressen.
- `TWO_FACTOR_REQUIRED_ROLES` schreibt die Einrichtung je Rolle vor. Administratoren setzen zurück
  über Verwaltung, `POST /api/v1/users/<id>/two-factor/reset`, MCP `reset_user_two_factor` und
  `flask reset-2fa`. REST: `/api/v1/users/me/two-factor` mit `setup`, `confirm`, `disable` und
  `recovery-codes`; MCP zusätzlich `get_user_two_factor_status`.
- API-Tokens bleiben ein eigener Zugang ohne zweiten Faktor. Einrichten und Abschalten gibt es
  bewusst nicht per MCP, damit das Secret durch keinen KI-Kontext läuft.
### DATEV-Personenkonten, Stammdatenexport und Altdatenübernahme
- DATEV-Buchungsstapel: Zeilen auf Debitoren-/Kreditoren-Sammelkonten mit Geschäftspartner stehen
  unter der Personenkontonummer. Abschaltbar über `personal_accounts=false` bzw. das Häkchen „auf
  Sammelkonten“ auf der Berichte-Seite.
- Neuer Export der Stammdaten Debitoren/Kreditoren im DATEV-Format (EXTF, Datenkategorie 16,
  Formatversion 5): `GET /api/v1/exports/datev-partners.csv`, MCP `export_datev_partners_csv`.
- Altdatenübernahme: Vorschlagsliste aus den Freitexten offener Posten, Verknüpfung mit einem
  bestehenden oder neuen Partner (`/partner/uebernahme`, `GET /api/v1/partners/takeover-proposals`,
  `POST /api/v1/partners/takeover`, MCP `list_partner_takeover_proposals`,
  `apply_partner_takeover`; im KI-Chat gesperrt).

### Geschäftspartner in offenen Posten, Zahllauf und Mahnwesen; Partnerkonto und Saldenliste
- Offene Posten tragen einen Geschäftspartner (`open_item.partner_id`, Migration `20261103_0057`).
  Fehlender Name, IBAN/BIC und die Fälligkeit (Belegdatum plus Zahlungsziel) kommen als Snapshot
  aus dem Partner; Rolle und Sammelkonto werden geprüft. Bestehende Posten lassen sich nachträglich
  zuordnen (UI, `POST /api/v1/open-items/<id>/partner`, MCP `set_open_item_partner`). Filter
  `partner_id`, die Suche findet auch Partnername und -nummer.
- Der Ausgleich eines Postens wird abgewiesen, wenn die verknüpfte Zahlung auf dem Sammelkonto
  einen anderen Partner bebucht.
- Zahllauf: IBAN am Posten, ersatzweise am Partner; Empfängername aus dem Partner. Weicht die IBAN
  vom Partnerstamm ab, ist der Posten nicht vorausgewählt und die Abweichung wird gemeldet
  (`iban_mismatch`, `warnings`, Audit-Log).
- Mahnschreiben: Die Empfängeranschrift kommt aus dem Partner, die Mahnvorschläge nennen ihn.
- Partnerkonto auf der Partnerseite: Sammelkontozeilen mit Anfangssaldo und laufendem Saldo je Rolle
  und offene Posten (`GET /api/v1/partners/<id>/statement`, MCP `get_partner_statement`).
- Saldenliste Debitoren/Kreditoren zum Stichtag mit Abstimmung je Sammelkonto und Abweichung zu den
  offenen Posten (`/partner/saldenliste`, `GET /api/v1/reports/partner-balances`,
  `GET /api/v1/exports/partner-balances.csv`, MCP `get_partner_balances`,
  `export_partner_balances_csv`).

### Firmenwissen: Unterlagen hochladen mit KI-Zusammenfassung
- Unterlagen (PDF, Word `.docx`, TXT, Markdown, JPG, PNG) lassen sich über **Verwaltung →
  Firmenwissen → Hochladen**, die REST-API (`POST /api/v1/companies/<id>/knowledge/uploads`)
  und MCP (`upload_company_knowledge_document`) ins Firmenwissen laden. Im Hintergrund entstehen
  eine Quelle mit Auszügen je Seite bzw. Überschrift und eine KI-Zusammenfassung als Entwurf,
  der wie jeder Eintrag geprüft und freigegeben wird. Neue Tabelle `company_knowledge_upload`
  (Migration `20261102_0056`); das Original liegt im Upload-Verzeichnis der Instanz.
- Scans werden seitenweise per Texterkennung gelesen, lange Dokumente abschnittsweise
  zusammengefasst. Was die Zusammenfassung nicht abdeckt (leere Seiten, Grenzen bei sehr langen
  Dokumenten und Scans), steht im Prüfhinweis des Entwurfs.
- Jeder KI-Aufruf eines Uploads bekommt im Hintergrund mindestens 300 s, auch wenn
  `LLM_TIMEOUT_SECONDS` kleiner ist: Mit einem Modell, das nur einen Aufruf gleichzeitig abarbeitet,
  brach ein paralleler Upload sonst wegen der Wartezeit ab.
- Das Modell übernimmt Fundstellen nur noch wörtlich, statt Seiten weiterzuzählen. Nennt es trotzdem
  eine Seite, die in den Auszügen nicht vorkommt, steht das im Prüfhinweis des Entwurfs.
- Neue Endpunkte und Tools für Stand, Wiederholung und Original (`list_/get_/retry_…`).
  Angaben hochgeladener Quellen lassen sich ändern (UI, `PATCH /api/v1/knowledge-sources/<id>`,
  `update_company_knowledge_source`). Hochladen und Quellen ändern sind im KI-Chat gesperrt.
- Neue Variablen `KNOWLEDGE_LLM_ENDPOINT_URL` und `KNOWLEDGE_LLM_MODEL` (Fallback `CHAT_LLM_*`).

### OpenBuchhaltung als MCP-Proxy, Firmenwissen über MCP sperrbar
- Je MCP-Server wählbar, ob der MCP-Server von OpenBuchhaltung dessen Werkzeuge an seine
  Clients weiterreicht (`proxy_mode`: aus, nur lesende, alle freigegebenen): ChatGPT-,
  Claude- oder andere MCP-Clients erreichen so Belegablage oder CRM über OpenBuchhaltung,
  mit dem Zugang des angemeldeten Benutzers. Antworten gehen unverändert durch, nicht
  lesende Aufrufe landen mit Kanal `mcp` im Audit-Log. Neue Endpunkte
  `/api/v1/mcp-proxy/tools[/call]`, Migration `20261031_0055`.
- Administratoren können das Firmenwissen einer Gesellschaft für MCP-Clients sperren
  (Verwaltung → Firmenwissen, `POST /api/v1/companies/<id>/knowledge/mcp`); Obi im KI-Chat,
  Oberfläche und REST-API bleiben unberührt. Aufrufe über den MCP-Server tragen dafür den
  Header `X-OpenBuchhaltung-Channel: mcp`.

### Obi greift auf externe MCP-Server zu
- Administratoren binden unter **Verwaltung → MCP-Server** externe MCP-Server ein (z. B.
  Belegablagen anderer Hersteller, CRM, Wissensdatenbanken): URL (Streamable HTTP), Präfix
  der Werkzeuge, Hinweise für Obi, Freigabe einzelner Werkzeuge, Bestätigungsregel und
  Zeitlimit; instanzweit oder je Mandant. Neue Tabellen `mcp_server` und `mcp_credential`
  (Migration `20261031_0054`).
- Anmeldung per Token (frei wählbarer Header) oder OAuth 2.1 (Discovery nach RFC 9728/8414,
  Dynamic Client Registration, PKCE, `resource`, automatischer Refresh). Je Server wählbar:
  **zentraler Zugang**, den der Administrator pflegt, oder **Zugang je Benutzer**, den jeder
  unter **Obi-Verbindungen** (Benutzermenü) selbst anlegt – Obi arbeitet dann mit dessen
  Rechten. Geheimnisse liegen verschlüsselt vor und werden nie ausgegeben.
- Im KI-Chat erscheinen die Werkzeuge als `präfix__werkzeug`: lesende (`readOnlyHint`) laufen
  sofort, alle anderen erst nach Bestätigung; Ergebnisse gelten als Fremddaten, nicht lesende
  Aufrufe landen im Audit-Log. Fehlt eine Anmeldung, weist Obi darauf hin.
- Schutz bei fremden Servern: HTTPS-Pflicht für Server mit Anmeldung (außer localhost),
  keine Weiterleitungen, Cloud-Metadaten-Adressen gesperrt, Frist je Aufruf, Prüfung von
  Resource-/Server-Metadaten und `iss` (RFC 9728/8414/9207); interne Adressen trägt nur ein
  globaler Administrator ein, die Werkzeugliste legt nur ein Administrator- oder zentraler
  Zugang fest, die URL sehen nur Administratoren.
- REST-API `/api/v1/mcp-servers…` und MCP-Tools `list_mcp_servers`, `create_mcp_server`,
  `update_mcp_server`, `delete_mcp_server`, `refresh_mcp_server_tools`, `set_mcp_server_token`,
  `clear_mcp_server_credential`, `start_mcp_server_oauth`; im KI-Chat gesperrt. Entscheidung
  in ADR-005.

### Firmenwissen je Gesellschaft (ADR-004)
- Neue Tabellen `company_knowledge_source`, `company_knowledge_excerpt` und
  `company_knowledge_entry` (Migration `20261031_0053`): Quellen mit Verbindlichkeit, Stand und
  Gültigkeit, Quellenauszüge mit Fundstelle, Wissenseinträge mit Status Entwurf → freigegeben →
  ausgemustert, Wiedervorlage und Prüfgrund; alle Änderungen in der Audit-Hashkette.
- Import von Wissenspaketen (`format: openbuchhaltung-firmenwissen`, Version 1) mit Vorschau und
  Abgleich je Paket über stabile Schlüssel: neue Einträge als Entwurf, geänderte freigegebene
  zurück auf Entwurf, Einträge geänderter oder entfallener Quellen mit Prüfgrund, entfallene
  ausgemustert; von Hand Ausgemustertes bleibt es.
- `search_knowledge` (MCP, `GET /api/v1/knowledge`, Seite **Wissen**) durchsucht mit
  `company_id` auch das Firmenwissen der Gesellschaft (BM25 je Gesellschaft, freigegebene
  Einträge höher gewichtet, Entwürfe gekennzeichnet); der Systemprompt nennt nur die Kennzahlen.
- UI **Verwaltung → Firmenwissen**, REST unter `/api/v1/companies/<id>/knowledge/…`,
  `/api/v1/knowledge-entries/<id>` und `/api/v1/knowledge-sources/<id>`, neun MCP-Tools.
  Freigabe, Quellen schalten und Paketimport sind im KI-Chat gesperrt; Obi darf Einträge nur
  als Entwurf vorschlagen.
- ADR-004 beschreibt zusätzlich Stufe 2 (durchsetzbare Unternehmensrichtlinien).

### Wissensbasis: Rechnungseingang, Freigabe und Kontierung
- Neue Wissensdatei `rechnungseingang-kontrolle.md`: Prüfschritte im Rechnungseingang
  (Dubletten, formelle/sachliche/rechnerische Prüfung, Belegstatus), Freigabe mit
  Vier-Augen-Prinzip, Funktionstrennung und Wertgrenzen-Staffeln, Vertretungsmacht
  (Geschäftsführung, Prokura, Handlungsvollmacht), Kostenstellen/Kostenträger und DATEV
  KOST1/KOST2, Kontierung mehrerer Positionen und Nebenkosten, Firmenkreditkarten,
  Auslagen und Eigenbelege (Vorsteuer bei Rechnungen auf Mitarbeiter) sowie die Rangfolge
  von Gesetz, Unternehmensrichtlinie, Anleitung und Entwurf.
- Kompaktwissen im Systemprompt um eine Arbeitsregel für Unternehmensunterlagen ergänzt.

### Kostenstellen im DATEV-Export (KOST1/KOST2)
- Der DATEV-Buchungsstapel füllt KOST1 (Feld 37) mit dem Code der Kostenstelle und
  KOST2 (Feld 38) mit dem Code des Profitcenters der Buchungszeile, sofern sie auf einem
  Erfolgskonto steht; bisher gingen die Kostenstellen im Export verloren. Der Satz trägt
  die Einheiten der Zeile, auch im Brutto-Satz mit Steuer und im Korrektursatz für
  Steuer-Rundungsdifferenzen; tragen Konto und Gegenkonto verschiedene Einheiten, gilt
  die des Gegenkontos.
- Mit Kostenstellen oder Profitcentern wird der Stapel bis Feld 38 erweitert (mit
  Leistungsdatum wie bisher auf 116 Felder). Zeichen, die DATEV in KOST1/KOST2 nicht
  zulässt (erlaubt sind Buchstaben, Ziffern, Unterstrich und Leerzeichen, höchstens 36),
  werden zu `_`; die Länge muss in den KOST-Stammdaten von DATEV eingestellt sein.
- Zeilen mit verschiedenen Kostenstellen auf demselben Konto werden nicht mehr
  miteinander verrechnet, sondern ergeben eigene Sätze.

### Fachwissen für Obi (Wissensbasis und Tool `search_knowledge`)
- Neue Wissensbasis `data/wissen/*.md` (Rechtsstand 2026-10): Umsatzsteuer (Kleinunternehmer
  25.000/100.000 €, UStVA-Schwellen 9.000/2.000 €, § 13b, ig. Handel, E-Rechnung bis 2028,
  Rechnungspflichtangaben), Buchführung/GoBD/Aufbewahrung (8 Jahre Belege), Anlagevermögen
  und AfA (GWG 800 €, Sammelposten, degressive AfA 30 % 2025–2027, § 7g, digitale
  Wirtschaftsgüter, Firmenwagen 0,25 % bis 100.000 €), Betriebsausgaben (Bewirtung 70 %,
  Geschenke 50 €, Reisekosten, Entfernungspauschale 0,38 € ab 2026, Homeoffice), Lohn und
  Sozialversicherung 2026 (Mindestlohn 13,90 €, Minijob 603 €, Beitragssätze, BBG),
  Ertragsteuern und Fristen, Kontenrahmen SKR03/SKR04 (gegen die DATEV-Kontenfunktionen
  geprüft), Buchungsmuster und die Arbeitsweise mit den OpenBuchhaltung-Tools.
- Der Systemprompt des KI-Chats enthält das Kompaktwissen (`kompakt.md`) und die
  Kernkonten des erkannten Kontenrahmens (`kompakt-skr03.md`/`kompakt-skr04.md`); Prompt
  plus Tool-Definitionen bleiben unter rund 50.000 Token.
- Neues lesendes Tool `search_knowledge` (MCP), `GET /api/v1/knowledge` (API) und Seite
  **Wissen** (UI): BM25-Suche über die Abschnitte der Wissensbasis mit Rechtsstand je
  Treffer, ohne Suchbegriff das Inhaltsverzeichnis. `KNOWLEDGE_EXTRA_DIR` nimmt
  instanzeigene Wissensdateien auf.

### Weitere Instanz über den nginx einer Instanz
- Neues Overlay `docker-compose.instance-proxy.yml`: Der nginx einer öffentlichen
  Instanz liefert zusätzlich eine weitere Produktions-Instanz auf demselben Host (eigener
  Checkout und Compose-Projekt) unter `INSTANCE_PROXY_DOMAIN` mit eigenem
  Let's-Encrypt-Zertifikat aus. Aus `INSTANCE_PROXY_PROJECT` ergeben sich App, MCP-Server
  und Netz; nginx löst sie zur Laufzeit auf, eine gestoppte Instanz legt nur ihre eigene
  Domain lahm.
- certbot und der Reload-Hook von nginx berücksichtigen `INSTANCE_PROXY_DOMAIN`.

### Demo-MCP nach dem täglichen Reset
- **Behoben:** Nach dem ersten nächtlichen Reset der Demo-Instanz ließ sich ein
  MCP-Connector (Claude, ChatGPT) nicht mehr anmelden: Der Reset leerte auch die
  Tabelle `oauth_client`, der Connector schickte aber weiter seine gespeicherte
  `client_id` und bekam `invalid_client`. Registrierte OAuth-Clients bleiben jetzt
  beim Reset erhalten; Freigaben, Codes und Tokens werden weiter gelöscht, der
  Connector meldet sich also wie vorgesehen neu mit `demo`/`demo1234` an.

### Belegabgleich im Hintergrund mit Benachrichtigung
- **Behoben:** Mit lokalen KI-Modellen dauerte „Abgleich starten“ teils über drei
  Minuten; nginx brach dann mit 504 ab, obwohl der Vorschlag später entstand. Der
  Abgleich läuft jetzt als Hintergrundauftrag (neue Tabelle `receipt_match_job`,
  Migration 0052): Der Klick kehrt sofort zurück, der Beleg zeigt „In Bearbeitung“.
- Ist der Abgleich fertig oder fehlgeschlagen, meldet sich der Browser mit einer
  Benachrichtigung, auch auf anderen Seiten und Tabs von OpenBuchhaltung, ohne
  Erlaubnis mit einem Hinweis auf der Seite. Fehler stehen danach am Beleg.
- REST-API `POST /api/v1/receipt-matching/jobs` (202) und
  `GET /api/v1/receipt-matching/jobs/<id>`, MCP-Tools `start_receipt_match_job` und
  `get_receipt_match_job`. Der direkte Abgleich (`create_receipt_match_suggestion`)
  bleibt.

### Beleg-OCR: PDFs ohne Textebene auch mit lokalen KI-Servern
- **Behoben:** Belegabgleich und Beleg-OCR brachen bei manchen PDFs ohne brauchbare
  Textebene mit „OCR-Endpoint antwortete mit HTTP 400“ ab. Lokale Server wie LM Studio
  nehmen keine PDF-Dateien an; der Ausweg über Seitenbilder fand bisher nur JPEG- und
  8-Bit-Bilder, die direkt auf der Seite liegen. Jetzt werden die Seiten mit pdfium
  (neue Abhängigkeit `pypdfium2`) als Graustufenbilder gerendert. Das erfasst auch
  Scans in Form-XObjects, 1-Bit-Scans (CCITT/JBIG2) und Vektor-PDFs ohne Text.
- Lässt sich ein PDF gar nicht rendern, nennt die Meldung jetzt den Grund statt nur
  den HTTP-Status.

### Dateien per Download-Link für KI-Chats und MCP
- Belege und Exporte passten als Base64 oft nicht durch den Chat, und von Modellen
  selbst gebaute Links zeigten ins Leere (interne Adresse des MCP-Containers, fehlende
  Anmeldung). Die API stellt jetzt signierte, 15 Minuten gültige Links
  `GET /api/v1/downloads/<token>` aus, die ohne Anmeldung funktionieren; beim Abruf
  gelten weiter Mandant, Rolle und Sperre des anfordernden Benutzers.
- Neu: `GET /api/v1/documents/<id>/download-link` und MCP-Tool
  `get_document_download_link` (Beleg ohne Base64). `download_document` liefert wie
  bisher `content_base64` und zusätzlich `download_url`.
- Datei-Exporte (Journal, SuSa, Controlling, DATEV, Prüferpaket, ELSTER-Nutzlast)
  liefern mit `download_link=1` bzw. dem MCP-Parameter `download_link` einen Link statt
  der Datei; Fehler kommen weiterhin sofort zurück.
- Der MCP-HTTP-Server setzt in `download_url` seine öffentliche Adresse ein und reicht
  `/api/v1/downloads/…` an die App durch, wenn unter seiner Adresse nur er erreichbar ist
  (Tailscale Serve, Caddy). Der KI-Chat erzeugt Links mit der Adresse der Seite und macht
  absolute Links auf die eigene App klickbar.
- Neue Variable `DOWNLOAD_LINK_TTL_SECONDS` (Standard 900).

### Zahlen und Datumsangaben überall im deutschen Format
- **Behoben:** Kostenstellenrechnung und Profitcenter-GuV zeigten Beträge technisch
  (`12345.67` statt `12.345,67`). Dasselbe galt für Anlagen (Abschreibungsplan, verbuchte
  AfA, AHK, Restwert, Erlös), Umsatzsteuer (UStVA-Kennzahlen, nicht zugeordnete Erträge,
  ZM, Snapshots), Ertragsteuern, Lohn (Mitarbeiter, Lohnläufe), Mahnwesen, Mahnschreiben,
  Zahllauf, Kontenrahmen-Prüfung (Saldo) sowie Beleg-Analyse und Belegabgleich. Alle
  Beträge laufen jetzt über den Filter `betrag`, Steuer- und AfA-Sätze über `satz`.
- Neuer Anzeigefilter `zahl` für Mengen mit Tausenderpunkt ohne überflüssige
  Nachkommastellen (Leistungs-AfA: „100.000 Einheiten“ statt „100000.00 Einheiten“).
- Sichtbare Datumsangaben in ISO-Schreibweise (`2026-07-01`) erscheinen auf diesen Seiten
  sowie in Perioden und Berichten (Wirtschaftsjahr-Auswahl) als `01.07.2026`.
- Erfolgsmeldungen nach Teilzahlung, AfA-Buchung, Beleg- und E-Rechnungs-Buchung nennen
  Beträge im deutschen Format.
- Auch Hinweise und Fehlermeldungen der Fachlogik nennen Beträge deutsch – in Oberfläche,
  API und MCP gleichermaßen: UStVA-Hinweis „Konten ohne UStVA-Funktion“ und Kennzahl-35-
  Bezeichnung (Steuersatz), Begründungen des Belegabgleichs, Warnungen der Beleg-Analyse
  (Netto + Steuer ≠ Brutto, KI-Kontrolle, Trinkgeld, mehrere Steuersätze), Soll/Haben-
  Differenz bei unausgeglichenen Buchungen, zu viele Nachkommastellen, Saldovortrag
  („Bestandskonten gehen nicht auf“), Steueraufteilung der E-Rechnung und Fehler beim
  Anwenden von Bankregeln. Bereits gespeicherte Begründungen bleiben, wie sie sind.
- Die Formatierung liegt zentral in `domain/formatting.py` (`format_amount`, `format_rate`,
  `format_number`); Anzeigefilter, Chat-Zusammenfassungen und Fachlogik nutzen sie
  gemeinsam. Felder in CSV-Exporten, API- und MCP-Antworten bleiben unverändert technisch,
  ebenso Buchungstexte (z. B. Steuerzeilen aus Bankregeln).

### Projekt-Webseite: App für iPhone und iPad
- Smart App Banner: Startseite, Impressum und Datenschutzerklärung tragen
  `<meta name="apple-itunes-app" content="app-id=6826612646">`, damit Safari auf iPhone und
  iPad auf die App im App Store hinweist – ohne Skript, passend zur strikten CSP.
- Neuer Abschnitt „App für iPhone und iPad“ (`#app`, auch in der Navigation) auf der
  Startseite: Belege scannen, Inbox, KI-Chat, Übersicht und Spalten auf dem iPad, dazu
  Anmeldung und Datenschutz mit Link auf `datenschutz.html#app` und auf die App im App Store.
- `tests/test_website.py` prüft Banner und App-Store-Link. Ausgeliefert wird die Webseite
  erst, wenn Apple die App freigegeben hat.

### Datenschutzerklärung für die iOS-App
- `website/datenschutz.html` hat einen neuen Abschnitt „App für iPhone und iPad“ (Anker
  `#app`, verlinkt aus der App und als Datenschutz-URL im App Store): Die App spricht nur
  mit der gewählten Instanz, ohne Tracking und Drittanbieter-Bausteine; was sie überträgt
  (Anmeldung per OAuth, Belege mit Erfassungsangaben und Prüfsumme), was auf dem Gerät
  bleibt, KI-Funktionen erst nach Zustimmung, Demo-Instanz und App Store. Rechte und
  Änderungen rücken auf 6 und 7.

### Übersicht eine Ebene tiefer (iOS-App) und alle Bankkonten im Dashboard
- **Bankstände aller Geldkonten:** `GET /api/v1/dashboard` (und MCP `get_dashboard`)
  listete nur Konten mit importierten Umsätzen; Tages-, Festgeld- oder Girokonten, die
  ohne Kontoauszugsimport gebucht werden, fehlten. Jetzt zählen auch Konten mit
  Bankverbindung (FinTS, Open Banking) und – bei erkennbarem Kontenrahmen – bebuchte
  Kassen- und Bankkonten (SKR03 1000–1299, SKR04 1600–1899; Geldtransit nicht). Neu je
  Konto: `transaction_count` (importierte Umsätze) und `latest_entry_date` (letzte
  Buchung).
- **Behoben:** Der Buchsaldo im Saldenabgleich je Bankkonto (Bankseite,
  `GET /api/v1/bank-reconciliation`, Dashboard) zählte nach einem Jahresabschluss die
  Saldovorträge doppelt; sie wiederholen nur die Vorjahre und bleiben jetzt außen vor
  (wie in Kontoblatt und Bilanz).
- **Filter für den Drilldown:** `GET /api/v1/bank-transactions?bank_account_id=…`
  (Umsätze eines Kontos; UI: Bankseite mit Absprung aus dem Saldenabgleich),
  `GET /api/v1/documents?unlinked=1` mit `limit`/`offset` und `total` (aktuelle Belege
  ohne Buchung), `GET /api/v1/open-items?overdue=1` (UI: Schalter „Überfällige“ auf der
  OPOS-Seite); alle drei auch in den MCP-Tools. Die Dashboard-Kacheln der
  Weboberfläche springen direkt in die gefilterten Listen.
- **Belege ohne Buchung** zählen nur noch aktuelle Fassungen: Eine ersetzte Version
  blieb sonst dauerhaft „ohne Buchung“, auch wenn ihre Nachfolgerin verknüpft war
  (Dashboard-Kachel, Beleg-Seite, API).
- **Belegabgleich-Vorschläge** liefern zusätzlich den Beleg (`document`), den
  Bruttobetrag der vorgeschlagenen Buchung (`journal_entry.amount`) und im
  `booking_proposal` Kontonummer/-bezeichnung, Steuercode, Partnername und das
  vorgeschlagene Gegenkonto (`creditor_account_id`, Verbindlichkeiten aLuL wie in der
  Freigabemaske) – Grundlage für Prüfen und Freigeben in der iOS-App.
- **Demo-Beleg:** Die Musterrechnung der Demo-Daten ist jetzt ein vollständiges PDF mit
  Querverweistabelle; PDF-Betrachter wie die Belegvorschau der App zeigten bisher eine leere
  Seite.

### MCP: Zahlen in Textfeldern werden als Text weitergegeben
- MCP-Clients, die Typ-Unions wie `["string", "null"]` nicht auswerten, schickten
  ziffernartige Texte als JSON-Zahl; die API lehnte etwa eine PLZ beim Anlegen eines
  Partners mit „postal_code muss ein Text sein.“ ab. Der MCP-Server wandelt Zahlen in
  Feldern, die laut Tool-Schema Text sind, jetzt vor dem API-Aufruf in Text um (auch in
  verschachtelten Objekten und Listen, z. B. Buchungszeilen). Die REST-API bleibt streng.

### KI-Chat: Reasoning-Schranke statt Gesamt-Zeitlimit
- Ein Modell, dessen Denkprozess in eine Endlosschleife geriet, blockierte den KI-Server
  bis zum Abbrechen in der App oder bis zum Zeitlimit von 20 Minuten – bei lokalen
  Servern, die nur eine Anfrage gleichzeitig bearbeiten, für alle Benutzer.
- Neu: `CHAT_LLM_MAX_REASONING_TOKENS` (Standard `16000`, `0` = aus) begrenzt den
  Denkprozess je Modellaufruf. Gezählt wird im Stream, unabhängig davon, wie das Modell
  den Denkprozess liefert: getypte Reasoning-Ereignisse (`response.reasoning_text.delta`,
  `response.reasoning_summary_text.delta`) und `<think>`-Text in der Antwort. Die
  gesamte Ausgabe je Aufruf ist zusätzlich auf das Budget + 8000 Token begrenzt; das
  fängt Modelle, deren `<think>` schon im Prompt-Template steht und deren Denkprozess
  deshalb erst am `</think>` erkennbar ist.
- Dieselbe Obergrenze geht als `max_output_tokens` an den Endpoint (Anbieter mit
  verdecktem Reasoning wie OpenAI o-/gpt-5-Modelle; LM Studio zählt den Denkprozess mit).
  Ein am Limit abgeschnittener Aufruf (`status: incomplete` mit Grund
  `max_output_tokens`, bei LM Studio `usage.output_tokens` am Limit) gilt nicht mehr als
  leere Antwort.
- Bei Überschreitung schließt der Chat die Verbindung (der Server hört auf zu
  generieren) und meldet „Obi hat zu lange nachgedacht und wurde abgebrochen – bitte die
  Frage neu oder genauer stellen.“ – in der Weboberfläche, im NDJSON-Stream der REST-API
  (iOS-App) und über MCP (`send_chat_message`). Der Hinweis wird wie ein Abbruch als
  Antwort im Verlauf gespeichert, damit die abgebrochene Frage beim nächsten Zug nicht
  unbeantwortet im Verlauf steht.
- **Geändert:** `CHAT_LLM_TIMEOUT_SECONDS` entfällt (wird ignoriert, Warnung beim
  Start). Gegen tote Verbindungen gilt nur noch ein Leerlauf-Timeout,
  `CHAT_LLM_IDLE_TIMEOUT_SECONDS` (Standard `600`): Abbruch, wenn das Modell so lange
  keine Daten liefert. `LLM_TIMEOUT_SECONDS` (Beleg-OCR usw.) bleibt unverändert.

### KI-Chat: Obi, der KI-Buchhalter
- Der Chat-Assistent heißt jetzt Obi und hat ein eigenes Logo: Nickelbrille,
  Scheitel, Pullunder mit Rautenmuster und Bleistift hinterm Ohr
  (`app/static/obi-icon.svg`, mit Wortmarke `app/static/obi-logo.svg`).
- Assistenten-Nachrichten zeigen Obi statt „KI“ als Avatar; die Begrüßung im
  leeren Chat stellt Obi mit Logo vor.
- Der System-Prompt nennt den Namen, damit sich der Assistent auf Nachfrage als
  Obi vorstellt.

### KI-Chat: Konten gezielt abfragen, gekürzte Ergebnisse nicht mehr als „fehlt“ werten
- „Rufe die Buchungen auf Konto 4985 ab“ endete mit „Konto 4985 gibt es nicht“: Der Chat
  rief den ganzen Kontenplan ab, das Ergebnis wurde für das Modell nach 20.000 Zeichen
  abgeschnitten (bei gut 70 Konten etwa ab Kontenklasse 3), und das Modell schloss aus
  dem Fehlen, dass das Konto nicht existiert.
- `GET /api/v1/accounts` bzw. das MCP-Tool `list_accounts` filtern jetzt nach `code`
  (exakte Kontonummer), `q` (Teiltreffer in Nummer/Bezeichnung) und `account_type` –
  wie die Suche auf der Kontenseite.
- Neuer Endpoint `GET /api/v1/accounts/ledger` mit `account_id` oder
  `company_id` + `account_code`; `get_account_ledger` nimmt damit auch die Kontonummer
  direkt. `/api/v1/accounts/<id>/ledger` bleibt unverändert.
- Der Chat gibt Tool-Ergebnisse als kompaktes JSON ans Modell (gut ein Drittel weniger
  Zeichen); die Anzeige rückt weiterhin ein, auch bei abgeschnittenen Ergebnissen.
- Gekürzte Ergebnisse tragen einen deutlichen Hinweis („nur die ersten … von … Zeichen,
  UNVOLLSTÄNDIG – was fehlt, kann trotzdem existieren, mit Filtern eingrenzen“); der
  System-Prompt weist zusätzlich auf gezielte Abfragen hin.

### E-Rechnungen mit mehreren Steuersätzen
- Der E-Rechnungs-Import (XRechnung/ZUGFeRD) bucht Rechnungen mit mehreren
  Steuersätzen, z. B. 7 % und 19 %, jetzt je Satz: eine Aufwands- und eine
  Vorsteuerzeile pro Satz aus der Steueraufschlüsselung des XML. Bisher wurde die
  ganze Steuer mit einem Steuercode gebucht.
- Steuercode je Satz: Der gewählte Steuercode gilt für den Satz, zu dem er passt.
  Für die übrigen Sätze wird der Vorsteuer-Code mit diesem Satz ermittelt.
  `POST /api/v1/einvoices/import` und das MCP-Tool `import_einvoice` nehmen
  `tax_lines` an (`rate` mit `tax_code_id` und/oder `expense_account_id`). Die
  Weboberfläche hat dafür eine Auswahl je Steuersatz. Rechnungen mit einem Satz
  werden wie bisher gebucht.
- Passt die Summe der Steueraufschlüsselung nicht zum Rechnungsbetrag, wird die
  Rechnung nicht gebucht (HTTP 422).
- ZUGFeRD 1 (`CrossIndustryDocument`): Der Steuersatz aus `ApplicablePercent` wird
  jetzt gelesen.

### Projekt-Webseite ohne GitHub-Links
- Das Repository ist nicht mehr öffentlich. Die Webseite verlinkt deshalb nicht mehr auf
  GitHub (Kopfzeile, Hero, Fußzeile, README-Hinweis, Abschnitt „Mitmachen“ und die
  zugehörige FAQ). Die Installationsbefehle nennen `<Repository-URL>` statt der
  GitHub-Adresse; Impressum und Datenschutzerklärung erwähnen GitHub nicht mehr.

### Belegbuchung mit mehreren Steuersätzen und Trinkgeld
- Beleg-OCR und Belegabgleich buchen Belege mit mehreren Steuersätzen jetzt in einem
  Schritt, z. B. Restaurant 100,00 € netto zu 7 % plus 10,00 € netto zu 19 % oder
  Hotel mit Übernachtung und Frühstück. Je Satz entstehen eine Aufwands- und eine
  Vorsteuerzeile. Bisher gab es dafür nur den Hinweis „Bitte je Steuersatz buchen“.
- Der Kontierungsvorschlag (`booking_proposal.tax_lines`) enthält die Aufteilung samt
  Vorsteuer-Code je Satz. `POST /api/v1/receipt-ocr/book` und
  `POST /api/v1/receipt-matching/suggestions/<id>/approve` nehmen sie als `tax_lines`
  an, ebenso die MCP-Tools `book_receipt_ocr_suggestion` und
  `approve_receipt_match_suggestion`. Fehlt der Steuercode einer Zeile, gilt der
  Vorsteuer-Code zum angegebenen `rate`. Ein abweichendes Aufwandskonto je Satz ist
  möglich.
- Trinkgeld (`tip_amount`) wird als eigene Aufwandszeile ohne Umsatzsteuer gebucht
  und erhöht den Betrag an den Kreditor.
- Die Buchungsmasken zeigen bei mehreren Sätzen eine Tabelle mit je einer Zeile pro
  Satz plus einer Leerzeile für einen weiteren Satz. Das Trinkgeld ist vorbelegt.
- Beleg-OCR und Belegabgleich nutzen dafür dieselbe Buchungsfunktion
  (`book_incoming_invoice`).
- Migration `20261018_0051` speichert die Aufteilung am Belegabgleich-Vorschlag.

### Beleg-OCR und Belegabgleich: bessere Vorschläge, Kontierungsvorschlag
- Die KI-Extraktion hatte das Ergebnis des Modells nur in leere Felder übernommen.
  Falsche Treffer der Schlüsselwortsuche blieben deshalb stehen (USt-IdNr.
  `DE123456789` als Steuerbetrag, „Page 1 of 1“ als Lieferant). Jetzt werden beide
  Ergebnisse auf Plausibilität geprüft: Stimmt Netto + Steuer = Brutto, liegt die
  Steuerquote unter 28 % und steht der Bruttobetrag im Text, gelten die KI-Beträge
  (Status „korrigiert“). Lieferant, USt-IdNr. und Beschreibung kommen bevorzugt von
  der KI.
- Neuer Prompt mit klaren Regeln: Rechnungssteller statt Empfänger, Rechnungs- statt
  Fälligkeitsdatum, Anzahlungen mindern den Rechnungsbetrag nicht. Neue Felder:
  Aufteilung je Steuersatz (`tax_lines`, z. B. 7 % Speisen / 19 % Getränke),
  Trinkgeld, Reverse Charge (§ 13b) und eine kurze Leistungsbeschreibung.
  Temperatur 0 und JSON-Schema (`text.format`). Lehnt der Server das ab (HTTP 400),
  wird ohne beides wiederholt.
- **Kontierungsvorschlag:** Konto, Steuercode und Geschäftspartner werden
  vorbelegt. Grundlage ist die letzte Buchung desselben Lieferanten (Partner per
  USt-IdNr. oder Name, sonst Buchungstext). Gibt es keine, wählt die KI ein Konto
  aus dem Kontenplan (Aufwandskonten plus Anlagekonten, keine AfA-Konten). Das
  liefern `POST /api/v1/receipt-ocr/suggestions` und der Belegabgleich als
  `booking_proposal`, mit Begründung. In der Weboberfläche ist der Vorschlag
  vorausgewählt. Die Freigabe einer neuen Buchung übernimmt ihn, wenn Konto oder
  Steuercode fehlen. Der Partner steht auf den Buchungszeilen (`partner_id` auch
  bei `book_receipt_ocr_suggestion`).
- Regelbasiert: Ziffern aus Kennungen (USt-IdNr., Rechnungsnummern) zählen nicht
  mehr als Betrag. „inkl. MwSt.“ verweist nicht mehr auf den Steuerbetrag. Daten
  vor 2000 oder mehr als ein Jahr in der Zukunft werden ignoriert. Adress- und
  „Feld: Wert“-Zeilen gelten nicht als Lieferant.
- Belegabgleich: Kandidaten passen auch auf Brutto + Trinkgeld (Kartenzahlung im
  Restaurant).
- Migration `20261018_0050` ergänzt die Vorschlagsfelder am Belegabgleich-Vorschlag.

### KI-Chat: 20 Minuten Zeit und Live-Fortschritt aus dem Modell
- Lange Antworten lokaler Modelle brachen mit „Chat-LLM-Endpoint antwortete nicht
  rechtzeitig.“ ab (120 s je Modellaufruf, ohne Rückmeldung bis zur fertigen Antwort).
- Der Chat holt die Modellantwort jetzt gestreamt (`stream: true` am
  `/responses`-Endpoint; Endpoints ohne Stream antworten weiter mit JSON). Der
  Fortschritts-Stream meldet zusätzlich `generating` (Phase Denken/Antworten,
  Token-Zähler, Ausschnitt des Denkprozesses) und `preparing_tool`; Abbrechen stoppt
  den Modellaufruf jetzt sofort statt erst nach dessen Ende.
- Die Weboberfläche zeigt „Denkt nach … · 528 Tokens“ mit dem aktuellen Gedanken,
  „Schreibt die Antwort …“, „Bereitet „…“ vor …“ und nach 30 s ohne neue Daten
  „letzte Rückmeldung vor …“.
- `CHAT_LLM_TIMEOUT_SECONDS` (neu Standard `1200`) begrenzt jetzt die Gesamtdauer einer
  Chat-Nachricht samt aller Modell- und Tool-Aufrufe statt jedes einzelnen Aufrufs.

### KI-Chat: Fortschritt auch über die REST-API
- `POST /api/v1/chat/messages` und `/api/v1/chat/actions/<id>/confirm|reject` liefern mit
  `Accept: application/x-ndjson` denselben Fortschritts-Stream wie die Weboberfläche
  (Keep-alive alle 5 s, Abbrechen durch Schließen der Verbindung). Damit zeigt die
  iOS-App den Chat-Fortschritt live und läuft bei langen Antworten nicht in Timeouts.
  Ohne den Header bleibt die JSON-Antwort unverändert.

### Betrieb: gunicorn mit gthread-Workern
- Ein KI-Chat, der länger als 180 s dauerte (lokale Modelle, mehrere Tool-Runden), brach
  mitten in der Antwort ab: Der sync-Worker wurde nach `--timeout` hart beendet, der
  Browser zeigte „Load failed“, nginx meldete „upstream sent invalid chunked response“.
- Der Produktions-Stack (`docker-compose.production.yml`, `Dockerfile`) läuft jetzt mit
  `--worker-class gthread --threads ${GUNICORN_THREADS:-4}`. `--timeout` gilt damit nur
  noch für hängende Worker-Prozesse, nicht für einzelne lange Requests; lange Chats
  blockieren außerdem keinen ganzen Worker mehr.

### KI-Chat: Denkprozess nicht mehr in der Antwort
- Bei LM Studio (Nemotron) stand vereinzelt der Denkprozess des Modells („Der Benutzer
  fragt nach …“) als eigener Textteil vor der eigentlichen Antwort. Der Chat übernimmt
  jetzt nur noch die letzte Antwort-Nachricht, verwirft Zwischen-Nachrichten mit
  `phase="commentary"` und entfernt `<think>…</think>`-Text bzw. alles vor einem
  einzelnen `</think>`.
- Antworten mit mehreren Textteilen werden mit ihrer Struktur (Typen, Längen, kein
  Inhalt) ins Log geschrieben, um weitere Formate zu erkennen.

### KI-Chat: Fortschritt und Abbrechen
- Während der Antwort zeigt der Chat live, was passiert („Denkt nach …“, „Bankumsätze
  durchsuchen …“, „Wertet die Ergebnisse aus …“), die erledigten Schritte und die
  verstrichene Zeit; die eigene Nachricht erscheint sofort.
- „Abbrechen“ beendet die Antwort; im Verlauf steht danach „Antwort abgebrochen.“. Bei
  bestätigten Aktionen ist Abbrechen erst möglich, wenn die Aktion ausgeführt ist.
- Technisch: `/chat/send` und `/chat/actions/<id>/confirm|reject` streamen mit
  `Accept: application/x-ndjson` (Zug im Hintergrund-Thread, Keep-alive alle 5 s,
  `X-Accel-Buffering: no`); ohne den Header bleibt es bei JSON.

### KI-Chat: Layout, Umbenennen, Handy
- Helle Seitenleiste, Unterhaltungen nach Heute/Gestern/Letzte 7 bzw. 30 Tage/Älter
  gruppiert, Titel zweizeilig statt abgeschnitten. Umbenennen und Löschen direkt am
  Eintrag, auf Touch-Geräten immer sichtbar.
- Neu: Unterhaltung umbenennen in UI, REST (`POST /api/v1/chat/conversations/<id>/rename`)
  und MCP (`rename_chat_conversation`); die Reihenfolge der Liste bleibt dabei erhalten.
- Kopfzeile mit dem Titel der Unterhaltung; auf schmalen Bildschirmen klappt die
  Unterhaltungsliste über „☰ Unterhaltungen“ auf, der Verlauf nutzt die volle Breite.
- Startseite mit anklickbaren Beispielfragen und „Beleg hochladen“; kürzerer Platzhalter,
  `aria-live` für neue Nachrichten.

### KI-Chat: verständliche Tool-Aufrufe und Bestätigungen
- Jedes Tool hat einen deutschen Anzeigenamen (`app/services/tool_titles.py`); der
  MCP-Server liefert ihn als `title` aus.
- Die Schritte einer Antwort stehen zugeklappt in einer Zeile („2 Schritte · Konten
  auflisten · Buchung erfassen“); Ergebnisse ohne interne Fremddaten-Markierung, JSON
  eingerückt.
- Die Bestätigungsbox zeigt die Aktion als Titel, die Argumente als beschriftete Felder
  und Buchungszeilen als Tabelle (Beträge, Datum im deutschen Format); das rohe JSON
  steht unter „Technische Details“.

### KI-Chat: formatierte Antworten
- Antworten des Assistenten werden als Markdown dargestellt: Tabellen (Beträge
  rechtsbündig, waagerecht scrollbar), Listen, Überschriften, fett/kursiv, Code und
  Zitate. Der Renderer (`app/static/chat_markdown.js`) baut DOM-Knoten direkt und
  reicht nie HTML durch; anklickbar sind nur Links auf Pfade der App.
- „Tabelle kopieren“ (tabulatorgetrennt, z. B. für Excel) und „Antwort kopieren“.
- Der System-Prompt weist das Modell auf die Markdown-Darstellung hin.

### Online-Demo auf der Projekt-Webseite
- Neuer Abschnitt „Online-Demo“ mit Zugang, Demo-Daten, Sperren und Anleitung zum
  Verbinden des Demo-MCP (Claude, ChatGPT, Claude Code); Hero-Button und FAQ verweisen
  darauf.

### Demo-Instanz hinter vorhandenem nginx
- Neues Overlay `docker-compose.demo-proxy.yml`: Der nginx einer öffentlichen Instanz
  liefert zusätzlich die Demo-Instanz (eigenes Compose-Projekt) unter `DEMO_DOMAIN` mit
  eigenem Let's-Encrypt-Zertifikat aus. nginx tritt dem Netz des Demo-Projekts bei
  (`DEMO_NETWORK`) und löst `DEMO_UPSTREAM` zur Laufzeit auf; eine gestoppte Demo legt
  die übrigen Domains nicht lahm.
- certbot und der Reload-Hook von nginx berücksichtigen `DEMO_DOMAIN`.
- Demo-MCP: `COMPOSE_PROFILES=mcp` startet im Demo-Stack den MCP-Server, nginx leitet
  `https://<DEMO_DOMAIN>/mcp` an `DEMO_MCP_UPSTREAM` weiter. Ohne Server-Token nimmt er
  nur Benutzer- bzw. OAuth-Tokens an (Connector-Login `demo`/`demo1234`); die
  Demo-Sperren gelten auch für MCP-Tools (Test).
- Behoben: Mit dem Demo-Proxy landete die eigene Domain der Instanz auf der Demo, weil
  auch deren App im mitgenutzten Netz `app` heißt. nginx erreicht App und MCP der
  eigenen Instanz jetzt über eindeutige Aliase (`obh-instance-app`, `obh-instance-mcp`).

### Lokale KI-Server (LM Studio, Ollama)
- Neu: Modellname `loaded` (Instanz-Umgebung und KI-Zugang je Benutzer) verwendet das
  Modell, das der Server beim Aufruf gerade geladen hat (LM Studio `/api/v1/models` bzw.
  `/api/v0/models`, Ollama `/api/ps`). OpenBuchhaltung lädt oder wechselt dadurch nie
  selbst ein Modell; ist keines geladen, schlägt der Aufruf fehl.
- Beleg-OCR: Lehnt der Endpoint PDFs als Datei ab (HTTP 400, z. B. LM Studio), werden die
  Seitenbilder des Scans (JPEG direkt, sonst verlustfrei als PNG) als Bilder geschickt.
- Neu: `LLM_TIMEOUT_SECONDS` für Beleg-OCR, Feldextraktion, Belegabgleich und
  Dokument-Update (bisher fest 30 bzw. 20 s); Lese-Timeouts der LLM-Aufrufe enden jetzt
  mit einer verständlichen Meldung statt einem Serverfehler.
- KI-Chat: Reasoning-Elemente der Antwort (LM Studio liefert sie mit `reasoning_text`)
  erscheinen nicht mehr als Teil der Chat-Antwort.
- MCP: `send_chat_message`, `confirm_chat_action` und `create_receipt_match_suggestion`
  warten bis zu 175 s auf die App statt 15 s (mehrere LLM-Runden mit lokalen Modellen).

### Belege per Link (`source_url`)
- Neu: `upload_document`, `replace_document` und `create_receipt_ocr_suggestion` (MCP und
  REST, JSON-Body) nehmen statt `content_base64` auch `source_url` an; der Server lädt die
  Datei dann selbst, statt sie als Base64 durch das Sprachmodell zu schleusen (z. B.
  `downloadUrl` eines Mail-Anhangs aus mcp-imap).
- Abgeschaltet, solange `DOCUMENT_FETCH_ALLOWED_HOSTS` leer ist. Nur http(s), Host:Port
  auf der Allowlist, Weiterleitungen nur innerhalb des Hosts, Zeitlimit
  (`DOCUMENT_FETCH_TIMEOUT_SECONDS`, Standard 30 s), gestreamtes Größenlimit, interne
  Adressen nur für exakt eingetragene Hosts.
- `file_name`/`mime_type` werden bei `source_url` aus `Content-Disposition` und
  `Content-Type` abgeleitet; `client_sha256` wird gegen die geladene Datei geprüft, jetzt
  auch bei `replace_document`. Fehler nennen den Grund (`source_url_error`) und den
  Rückfall `content_base64`. Das Audit-Log vermerkt `source_host`.

### Einheitliches Logo
- Neues Logo für Web-App, Webseite und iOS-App: das T-Konto mit „O“ und „B“ unter den
  Querstrichen (`app/static/favicon.svg`, `website/assets/favicon.svg`).
- Die Web-App zeigt das Logo in der Kopfzeile und liefert Favicon und Apple-Touch-Icon aus;
  die Webseite hat neue Favicons und ein aktualisiertes Vorschaubild (`og-image.png`).

### Öffentliche Demo-Instanz
- Neu: `DEMO_MODE` für eine öffentliche Demo (z. B. demo.openbuchhaltung.de):
  - Banner „Demo-Instanz“ und vorbelegter Login `demo`/`demo1234`
  - gesperrt (UI und API, Antwort 403): Benutzer- und Mandantenverwaltung,
    Passwortänderung, KI-Zugang je Benutzer, FinTS/Open Banking, ELSTER-Übermittlung
- Neu: `flask demo-reset` leert Datenbank und Uploads und spielt die Demo-Daten neu ein;
  `--loop` wiederholt das täglich zu `DEMO_RESET_TIME`. PostgreSQL wird per `TRUNCATE`
  geleert (die GoBD-Trigger sperren einzelne Löschungen; das Schema bleibt erhalten),
  SQLite neu migriert. Compose-Overlay `docker-compose.demo.yml` mit Dienst `demo-reset`.
- `seed-demo` legt zusätzlich Alltag an: gebuchte und offene Bankumsätze mit
  Buchungsvorschlägen („wie zuletzt“, Regel „Google Ads“), einen überfälligen offenen
  Posten und einen Beleg ohne Buchung. Die Demo-Logik liegt jetzt in
  `app/services/demo.py`.

### Buchungsvorschlag je Bankumsatz
- Neu: Offene Bankumsätze bekommen einen Buchungsvorschlag aus passender Regel, aus
  einem Eigenübertrag (Geldtransit) oder „wie zuletzt“ aus der letzten Bankbuchung
  derselben Gegenseite mit gleichem Vorzeichen (Gegenkonto, Steuercode, Kontierung,
  Partner).
- Die Bank-Seite belegt den Buchungsdialog damit vor und zeigt den Hinweis
  „Wie zuletzt“.
- `GET /api/v1/bank-transactions?include_suggestions=1` und MCP
  `list_bank_transactions` liefern je offenem Umsatz `booking_proposal`. Regel-Treffer
  waren bisher nur in der Weboberfläche sichtbar.

### Zeitangaben in deutscher Ortszeit
- Behoben: Die Oberfläche zeigte gespeicherte Zeitpunkte (UTC) unverändert an, ein um
  17:42 MESZ aufgenommener Beleg erschien als 15:42. Die Filter `datum_zeit` und
  `datum` rechnen Zeitpunkte jetzt nach Europe/Berlin um (Sommer- und Winterzeit);
  naive Werte aus SQLite gelten als UTC, reine Datumswerte bleiben unverändert.
- Einheitlich über die Filter statt eigener `strftime`-/ISO-Ausschnitte: Belegabgleich,
  Audit-Log, Controlling-Historie, UStVA-/Ertragsteuer-Übermittlungen, OAuth-Zugriffe
  und Push-Geräte, FinTS-Bankenliste, Open-Banking-Zustimmung. Audit-Log und
  Controlling zeigen dabei das deutsche Format mit Sekunden.
- Gespeicherte Werte, API-Ausgaben (ISO mit UTC) und Exporte bleiben unverändert.

### Mobile Belegerfassung (Server-Vorarbeit III)
- Neu: Belege speichern ihren Erfassungsweg (`capture_source`: web, api, einvoice,
  mobile_scan, mobile_share), bei mobiler Erfassung zusätzlich Aufnahmezeitpunkt und
  Gerät (`captured_at`, `capture_device`; Migration `20261014_0049`). Altbelege bleiben
  ohne Angabe.
- `POST /api/v1/documents` und `POST /api/v1/receipt-ocr/suggestions` sowie die
  MCP-Tools `upload_document`/`create_receipt_ocr_suggestion` nehmen diese Angaben und
  den auf dem Gerät berechneten `client_sha256` an. Weicht der Hash ab, wird nichts
  gespeichert (422).
- Ein erneut gesendeter Beleg mit gleichem Inhalt erzeugt kein Duplikat: Der Upload
  liefert den vorhandenen Beleg mit `duplicate: true`, der OCR-Vorschlag antwortet
  mit 409.
- Belegliste zeigt den Erfassungsweg. Audit-Log und Prüferexport enthalten die
  Erfassungsangaben. Die Verfahrensdokumentation hat einen neuen Abschnitt
  „Mobile Erfassung“ (inkl. Hinweis zum ersetzenden Scannen).

### Push-Relay
- Neu: eigenständiger Dienst `push_relay/` mit eigenem Image (`push_relay/Dockerfile`)
  und `docker-compose.push-relay.yml`. Er nimmt Mitteilungen der Instanzen über
  Protokoll v1 an und stellt sie per HTTP/2 an APNs zu (ES256-Provider-Token aus dem
  `.p8`-Schlüssel, Erneuerung nach 50 Minuten, einmalige Wiederholung bei abgelaufenem
  Token). Apples `410 Unregistered` meldet er als `invalid_token`.
- Instanzen weisen sich mit einem Schlüssel aus, von dem das Relay nur den SHA-256-Hash
  kennt (`python -m push_relay new-instance-key <name>`). Rate-Limit je Instanz,
  Prüfung jedes Eintrags (Token, Umgebung, Längen, 4-KB-Grenze von APNs).
- Das Relay speichert nichts und protokolliert keine Inhalte.
- Trockenlauf `RELAY_APNS_MODE=dry-run` für den Betrieb vor dem Apple-Account.
- Neue Variablen (nur Relay-Host): `RELAY_INSTANCE_KEYS`, `RELAY_APNS_MODE`,
  `RELAY_APNS_KEY_PATH`, `RELAY_APNS_KEY_ID`, `RELAY_APNS_TEAM_ID`, `RELAY_APNS_TOPIC`,
  `RELAY_RATE_LIMIT_PER_MINUTE`, `RELAY_PORT`. Für die Relay-Tests ist `httpx[http2]`
  neu in `requirements-dev.txt`.

### Push-Mitteilungen für die iOS-App (Instanz-Seite)
- Neu: Mobilgeräte registrieren sich für Push-Mitteilungen
  (`POST /api/v1/devices`, nur mit Benutzer-Token) und wählen Ereignisse: neue
  Bankumsätze (Datei-Import, FinTS, Open Banking), ELSTER-Übermittlung erfolgreich oder
  fehlgeschlagen, tägliche Zusammenfassung überfälliger offener Posten.
- Ereignisse legen Mitteilungen in einer Ausgangswarteschlange an, und zwar in derselben
  Transaktion wie die auslösende Änderung (Migration `20261013_0048`, Tabellen
  `push_device` und `push_notification`). Der Dispatcher `flask push-dispatch`
  (Compose-Dienst `push`, Profil `push`) übergibt sie an ein zentrales Push-Relay
  (Protokoll v1, siehe README). Er versucht bis zu fünfmal, verwirft Einträge nach
  24 Stunden und widerruft abgemeldete Geräte automatisch.
- Texte nennen nur Anzahlen bzw. den Meldezeitraum, keine Beträge oder Namen.
- Geräte verwalten in UI (**Apps**: Ereignisse, Testmitteilung, Widerruf), REST und
  MCP (`get_push_status`, `list_push_devices`, `update_push_device`,
  `revoke_push_device`, `send_push_test`); im KI-Chat gesperrt.
- Neue Variablen: `PUSH_RELAY_URL`, `PUSH_RELAY_TOKEN`, `PUSH_DIGEST_HOUR`,
  `PUSH_DISPATCH_INTERVAL_SECONDS`. Ohne `PUSH_RELAY_URL` bleibt alles aus.
- Behoben: Die Liste der verbundenen Apps zeigt bei nativen Apps das App-Schema statt
  eines leeren Weiterleitungsziels.

### Server-Vorarbeit für die iOS-App (ADR-003)
- Neu: `GET /api/v1/dashboard` und MCP `get_dashboard` liefern die Übersicht für den
  Startbildschirm und die Widgets der App: offene Aufgaben, Bankstände je Bankkonto
  (Buchsaldo, Auszugssumme, offene Umsätze, letzter Buchungstag), Ergebnis des
  laufenden Geschäftsjahres bis `as_of` und Bilanzsumme. Die Dashboard-Seite nutzt
  denselben Service (`app/services/dashboard.py`).
- Neu: Der OAuth-Server akzeptiert Redirects nativer Apps über ein eigenes URI-Schema in
  Reverse-Domain-Form (RFC 8252, z. B. `de.openbuchhaltung.app:/oauth/callback`).
  Die Zustimmungsseite nennt die App, die CSP erlaubt das Schema als `form-action`.
  `OAUTH_ALLOWED_REDIRECT_HOSTS` beschränkt auch App-Schemata.
- Doku: ADR-003 „Native iOS-Begleit-App“ und Phase 6 im Umsetzungsplan.

### Investitionen in Kostenstellen- und Profitcenter-Bericht
- Neu: Der Controlling-Bericht zeigt je Einheit zusätzlich Anschaffungswert,
  Abschreibung und Buchwert. Bisher zählten nur Erlös- und Aufwandskonten – Einheiten,
  die (wie beim Breitbandausbau) nur auf Anlagekonten wie „Anlagen im Bau“ kontiert
  sind, standen deshalb überall auf 0,00. Anschaffungswert und Buchwert gelten zum
  Ende des Berichtszeitraums, die Abschreibung (planmäßig, außerplanmäßig,
  Restbuchwert beim Abgang aus der Anlagenbuchhaltung, Stornos eingerechnet) für den
  Zeitraum; Aufschlüsselung je Anlagekonto.
- `GET /api/v1/controlling-report` und MCP `get_controlling_report` liefern je Einheit
  `investments` (`acquisition_cost`, `depreciation`, `book_value`, `accounts`);
  der CSV-Export (`export_controlling_csv`) hat die Spalten `acquisition_cost`,
  `depreciation`, `book_value` und `total_*` angehängt.

### Tabellen nach jeder Spalte sortieren
- Neu: Ein Klick auf einen Spaltenkopf sortiert die Tabelle auf- bzw. absteigend (▲/▼).
  Die paginierten Listen – Journal, Bankumsätze, Belege, Geschäftspartner, Offene
  Posten und Kontoblatt – sortiert der Server über `?sort=<Spalte>&dir=asc|desc` über
  alle Seiten hinweg; Blättern und Filter behalten die Sortierung. Alle übrigen
  Tabellen sortieren im Browser (Datum, deutsche Beträge und Kontonummern numerisch,
  leere Werte am Ende); ein dritter Klick stellt die ursprüngliche Reihenfolge her.
  Summenzeilen und der Anfangssaldo bleiben stehen; GuV, Steuerberechnung,
  Mahnschreiben und Eingabetabellen bleiben unsortiert.
- Neu: Kontoblatt sortierbar per `GET /api/v1/accounts/<id>/ledger?sort=&dir=` und MCP
  `get_account_ledger` (`sort`: date, number, text, contra, debit, credit, balance).
  Der Saldo je Zeile bleibt der chronologisch laufende.

### Kostenstelle und Profitcenter nachträglich zuordnen
- Neu: Offene Buchungen lassen sich je Zeile um Kostenstelle und Profitcenter ergänzen
  oder davon befreien – `PATCH /api/v1/journal-entries/<id>` mit
  `lines[].cost_center_id`/`profit_center_id` (null entfernt), MCP `amend_journal_entry`
  und Auswahlfelder je Zeile auf der Buchungsdetailseite. Geprüft wird wie beim Buchen
  (Einheitentyp, aktiv, gültig am Buchungsdatum); Festgeschriebene, stornierte und
  Vortragsbuchungen bleiben gesperrt. Das Audit-Log (`amended`) hält alte und neue
  Einheit je Zeile fest (`cost_centers`/`profit_centers`), das Änderungsprotokoll der
  Detailseite zeigt sie an.

### Kontoblatt: Buchungen je Konto
- Neu: Kontoblatt unter `/konten/<id>` – Klick auf ein Konto im Kontenplan, im Journal
  (Buchungssatz), auf der Buchungsdetailseite, in Summen-/Saldenliste, GuV und Bilanz,
  auf der Bankseite, in OPOS, Controlling und der Kontenrahmen-Prüfung öffnet die
  Buchungszeilen des Kontos mit Anfangssaldo, Gegenkonten, Steuercode, Geschäftspartner
  und laufendem Saldo (S/H). Standard ist das laufende Geschäftsjahr; wählbar sind jedes
  Geschäftsjahr, der gesamte Zeitraum oder Von/Bis. Saldovorträge erscheinen nicht als
  Zeile, sondern als Anfangssaldo; Erfolgskonten beginnen je Geschäftsjahr bei null.
  Kontobearbeitung und Änderungshistorie sind auf der Seite enthalten.
- Neu: `GET /api/v1/accounts/<id>/ledger` (`fiscal_year_id`, `date_from`, `date_to`,
  `limit` bis 1000, `offset`) und MCP-Tool `get_account_ledger`.
- Geändert: Summen-/Saldenliste, GuV und Bilanz liefern je Zeile `account_id` (API, MCP)
  als Sprungziel fürs Kontoblatt.

### Buchungen zu Kostenstellen und Profitcentern finden
- Neu: Journalfilter nach Konto, Kostenstelle und Profitcenter in der Buchungsliste,
  `GET /api/v1/journal-entries` (`account_id`, `cost_center_id`, `profit_center_id`)
  und MCP `list_journal_entries`. Konto und Einheit müssen auf derselben Zeile stehen;
  `none` findet Erlös-/Aufwandszeilen ohne Einheit („Nicht zugeordnet“).
- Neu: Kostenstellenrechnung und Profitcenter-GuV verlinken Einheit und Konto jeder
  Zeile auf die gefilterte Buchungsliste; die Controlling-Seite hat einen
  Berichtszeitraum, der auch für Drilldown und CSV-Export gilt. „Nicht zugeordnet“
  zeigt jetzt ebenfalls die Konten.
- Korrigiert: Die MCP-Beschreibung von `get_controlling_report` versprach einen
  Buchungsdrilldown, den der Bericht selbst nicht liefert; sie verweist nun auf
  `list_journal_entries`.

### Übersichtlichere Oberfläche und Geschäftspartner an jeder Buchung
- Geändert: Geschäftspartner sind auf allen Buchungszeilen zulässig (ADR-002, Nachtrag
  2026-10-12). Auf Debitoren-/Kreditoren-Sammelkonten bildet der Partner weiter das
  Nebenbuch (Rollenprüfung, Saldovortrag je Partner), auf allen anderen Konten ist er
  Partnerbezug ohne Rollenbindung – z. B. der Lieferant einer Direktbuchung „Aufwand an
  Bank“. Der Saldovortrag trennt nur Sammelkonten nach Partner. Kein Schema- und kein
  Hashwechsel (der Partner je Zeile ist seit Hashversion 3 versiegelt).
- Neu: Partner der Buchung (`partner_id`/`partner_number` auf oberster Ebene) beim
  Buchen (`POST /api/v1/journal-entries`, Buchungsmaske), Ergänzen (`PATCH
  /api/v1/journal-entries/<id>`) und Verbuchen von Bankumsätzen (`POST
  /api/v1/bank-transactions/<id>/book`, Buchungsdialog der Bankseite): gilt für alle
  Zeilen ohne eigenen Partner außer Steuerzeilen. `GET /api/v1/journal-entries` filtert
  nach `partner_id` und liefert je Buchung `partners`; MCP-Tools `create_journal_entry`,
  `amend_journal_entry`, `list_journal_entries` und `book_bank_transaction` entsprechend
  erweitert. Vorlagen prüfen die Partnerrolle nur noch auf Sammelkonten.
- Neu: Journal mit einer Zeile je Buchung – Geschäftspartner als eigene Spalte,
  Kontierung „Soll an Haben“, Betrag, Gegenseite laut Bank als Hinweis; Filter nach
  Partner und Status; „Partner zuordnen“ ordnet offenen Buchungen direkt aus der Liste
  einen Partner zu. Die Erfassungsmaske ist eingeklappt, kennt den Partner der Buchung
  und nimmt Beträge auch im deutschen Format (1.190,00) an.
- Neu: Detailseite je Buchung (`/buchungen/<id>`, auch unter `/ergaenzen`) mit Zeilen,
  Partner je Zeile („Partner für alle Zeilen übernehmen“), Leistungsdatum, Belegen,
  Bankumsatz, Änderungsprotokoll, Festschreiben und Stornieren.
- Neu: Partnerseite mit Übersicht, Buchungen des Partners und lesbarer Änderungshistorie;
  Partnerliste mit Rollen und Anzahl der Buchungen (Link ins gefilterte Journal).
- Geändert: Oberfläche aufgeräumt – Kopfzeile in einer Zeile mit Benutzermenü, deutsche
  Beträge und Datumsangaben, Seitenkopf mit Aktionen, eingeklappte Formulare und
  Werkzeuge, Dialoge statt Formularstapeln in Tabellenzeilen. Bank: Umsätze zuerst,
  Buchen im Dialog inklusive Partner und Buchungstext; Konten mit Suche und Filter;
  Belege mit Filter „nur ohne Buchung“; OPOS mit Überfälligkeits-Kennzeichen; UStVA mit
  eingeklappter ELSTER-Konfiguration; Dashboard, Anlagen und Berichte im deutschen
  Zahlenformat.

### Belegkategorien und mehrere Belege je Buchung
- Neu: Belegkategorien je Gesellschaft mit der Vorauswahl Rechnung, Gutschrift,
  Zahlungsbeleg, Bewirtungsbeleg und Zahlungsanweisung (Migration `20261012_0047` legt sie
  für bestehende Gesellschaften an, neue Gesellschaften erhalten sie beim Anlegen).
  Admin und Buchhalter können eigene Kategorien ergänzen und Kategorien deaktivieren;
  bestehende Belege behalten deaktivierte Kategorien. Kategorie beim Upload und
  nachträglich wählbar, jede Zuordnung im Audit-Log. E-Rechnungs-Importe erhalten
  automatisch „Rechnung“.
- Neu: API `GET/POST /api/v1/document-categories`,
  `POST /api/v1/document-categories/<id>/active`, `POST /api/v1/documents/<id>/category`,
  `category_id` bei Upload und als Filter der Belegliste; MCP-Tools
  `list_document_categories`, `create_document_category`, `set_document_category_active`,
  `set_document_category`.
- Neu: Die Buchungsliste zeigt alle Belege einer Buchung mit Kategorie und Download-Link;
  „+ weiterer Beleg“ öffnet den Upload mit vorausgewählter Buchung. `GET
  /api/v1/journal-entries` liefert je Buchung die verknüpften Belege.
- Geändert: Der Belegabgleich berücksichtigt auch Buchungen, die schon Belege haben
  (nachrangig nach Buchungen ohne Beleg). Passen nur solche Buchungen, schlägt die
  Regel den Beleg als weiteren Nachweis zur nächstgelegenen Buchung vor (höchstens
  60 Tage Abstand zum Belegdatum); das LLM sieht die Anzahl vorhandener Belege.
- Neu: Der Prüferexport enthält den Datensatz `document_categories`; der Belegindex führt
  `category_id`.

### Weitere Domains für die öffentliche Instanz
- Neu: `PUBLIC_DOMAIN_ALIASES` im nginx-Overlay macht dieselbe Instanz unter weiteren
  Domains erreichbar, ohne Umleitung und je Domain mit eigenem Let's-Encrypt-Zertifikat
  (nginx wählt es per SNI, certbot holt und erneuert es, der Reload-Hook überwacht es).
- Der OAuth-Hinweis des MCP-Servers im 401 folgt der aufgerufenen Domain statt fest
  `PUBLIC_DOMAIN` (`MCP_PUBLIC_URL` bleibt als Override).
- Fix: certbot gibt Zertifikate und Schlüssel für die Gruppe des nginx-Workers frei
  (nach Platzhaltern, Ausstellen und jeder Erneuerung). Per SNI gewählte Zertifikate
  lädt der Worker statt des root-Masters; ohne Leserecht scheiterte der TLS-Handshake.

### Projekt-Webseite
- Neu: statische Projekt-Webseite unter `website/` für openbuchhaltung.de: Funktionen,
  Ablauf vom Beleg bis zur Meldung, Aufnahmen der Demo-Instanz, Umsatzsteuer und DATEV,
  Prüfbarkeit (GoBD-Basis), REST-API/MCP/KI-Chat, Betrieb, Installation, Projektstand und
  FAQ sowie Impressum, Datenschutz und 404-Seite. Ohne Cookies, Tracking und Inhalte von
  Drittanbietern, ohne Inline-Skripte und -Styles; helles und dunkles Farbschema.
- Neu: Overlay `docker-compose.website.yml` liefert die Seite über den nginx des
  nginx-Overlays unter `WEBSITE_DOMAIN` aus: eigenes Let's-Encrypt-Zertifikat für Domain
  und `www` (Umleitung auf die Domain), strenge Content-Security-Policy, keine
  Zugriffsprotokolle. Die Dateien kommen per Bind-Mount aus dem Checkout.
- certbot-Service und Reload-Hook des nginx-Overlays verwalten dafür ein zweites
  Zertifikat; ohne `WEBSITE_DOMAIN` bleibt alles wie bisher. Das nginx-Overlay bindet
  seine Vorlage jetzt als einzelne Datei ein.
- `tests/test_website.py` prüft Links, lokale Ressourcen, CSP-Tauglichkeit der Seiten und
  die nginx-Vorlage.

### Open Banking (PSD2) für Banken ohne FinTS
- Neu: Umsatzabruf über Enable Banking für Banken ohne FinTS, z. B. Finom.
  Bankzugang anlegen (Bank laut Enable-Banking-Liste, Geschäfts-/Privatkonto,
  Bank-Sachkonto, optional IBAN), Bank-Zustimmung per Weiterleitung zur Bank
  (Rücksprung `/bank/open-banking/callback`), Abruf gebuchter Umsätze mit Pagination
  über die gemeinsame Import-Pipeline (Quelle `open_banking`, Bankreferenz =
  `entry_reference`), Deaktivieren widerruft die Sitzung.
- Tabelle `open_banking_connection` (Migration 0046); die Sitzungs-ID wird
  Fernet-verschlüsselt (Schlüssel aus `SECRET_KEY`) gespeichert.
- API: `GET /api/v1/open-banking/institutes`, `GET/POST /api/v1/open-banking-connections`,
  `…/<id>/active`, `…/<id>/authorize`, `…/<id>/sync`, `POST /api/v1/open-banking/complete`.
  MCP: `list_open_banking_institutes`, `list_open_banking_connections`,
  `create_open_banking_connection`, `set_open_banking_connection_active`,
  `start_open_banking_authorization`, `complete_open_banking_authorization`,
  `sync_open_banking_transactions` (im KI-Chat gesperrt).
- Konfiguration: `ENABLE_BANKING_APP_ID`, `ENABLE_BANKING_KEY_FILE`,
  `ENABLE_BANKING_REDIRECT_URL`, `ENABLE_BANKING_API_URL`.

### Bankimport: Finom-Kontoauszug
- Der CSV-Import erkennt den Original-Export der Finom-Bank (Spalten
  „Transaktions-ID“ und „Zahlungsbetrag“) – in UI, API und MCP
  `import_bank_transactions`. Übernommen werden nur Zeilen mit Status „Completed“;
  Betrag = Zahlungsbetrag, Gegenpartei = Auftraggeber/Empfänger, Kartenzahlungen als
  „Kartenzahlung {Empfänger}“ plus „({Währung} {Ursprungsbetrag})“ bei Fremdwährung.
  Die Transaktions-ID wird bankseitige Referenz.
- Bestände aus der bisherigen manuellen Umwandlung (ohne Referenz) gelten beim
  Re-Import als Duplikat – jetzt auch mehrere gleich aussehende Zeilen derselben Datei
  (Hash-Suffix `|n:k`), nicht nur die erste.
- Das CSV-Trennzeichen wird aus der Kopfzeile bestimmt, damit Semikolons in
  Verwendungszwecken komma-getrennte Dateien nicht fehldeuten.

### FinTS-Registrierung und Bankenliste
- `FINTS_PRODUCT_ID` ist die 25-stellige Registrierungsnummer der Deutschen
  Kreditwirtschaft: Beim Start wird eine abweichende Länge gewarnt, beim Abruf werden
  mehr als 25 Zeichen oder Leerzeichen abgelehnt. Doku: je Betreiber eigene
  Registrierung, Nummer nur in die Instanz-`.env`.
- Neu: FinTS-Bankenliste (`fints_institute`, Migration 0045) – Import der DK-CSV
  (cp1252/UTF-8, ersetzt den Bestand) durch globale Administratoren in der Verwaltung,
  per `POST /api/v1/fints-institutes/import`, MCP `import_fints_institutes` und
  `flask import-fints-institute`. Die Liste wird nicht mitgeliefert.
- BLZ-Abfrage `GET /api/v1/fints-institutes?blz=…` bzw. MCP `lookup_fints_institute`;
  im Anlageformular schlägt die BLZ Institut, BIC und FinTS-URL vor. Die FinTS-URL ist
  beim Anlegen optional und wird sonst aus der Liste ermittelt.
- FinTS-Fehler zeigen die Rückmeldungen der Bank (Code und Text aus HIRMG/HIRMS) in
  Fehlermeldung und Log. python-fints meldet abgelehnte Anmeldungen pauschal als
  „PIN wrong?“ und loggt die Rückmeldungen dabei nicht; bei diesem Fehler weist die
  Meldung zusätzlich auf die Sperre nach mehreren Fehlversuchen hin.
- Sicherheit (Review S5): Mit importierter Liste sind nur FinTS-URLs aus der Liste
  zulässig, beim Anlegen und vor jedem Abruf. Hosts im lokalen oder privaten Netz und
  URLs mit Zugangsdaten sind immer gesperrt.

### Leistungsdatum und Ergänzen offener Buchungen
- Neu: Buchungen tragen optional ein Leistungsdatum (`journal_entry.service_date`,
  Migration 0044) – Feld in der Buchungsmaske, `service_date` in
  `POST /api/v1/journal-entries` und MCP `create_journal_entry`, Anzeige im Journal und
  Spalte im Journal-CSV.
- UStVA, Jahreserklärung und ZM ordnen danach zu: Umsätze und EU-Leistungen (Kz 21,
  ZM „S“, § 13b Abs. 1 Kz 46/47) im Zeitraum der Leistung, ig. Lieferungen, ig. Erwerb
  und übrige § 13b-Fälle mit der Rechnung (spätestens Ende des Folgemonats), Vorsteuer
  zum späteren Datum aus Leistung und Rechnung. Ohne Leistungsdatum gilt weiter das
  Buchungsdatum. Ein Storno übernimmt das Leistungsdatum; in der ZM heben sich
  Buchung und Storno ohne Partner im selben Zeitraum auf (nicht „fehlend“).
- Neu: Offene (nicht festgeschriebene) Buchungen ergänzen – Leistungsdatum und
  Geschäftspartner auf Sammelkonto-Zeilen; UI-Link „Ergänzen“, API
  `PATCH /api/v1/journal-entries/<id>`, MCP `amend_journal_entry`. Jede Änderung steht
  mit altem und neuem Wert im Audit-Log; festgeschriebene und stornierte Buchungen,
  gesperrte Perioden und abgeschlossene Geschäftsjahre sind ausgeschlossen.
- Inhaltshash Version 4 versiegelt das Leistungsdatum; Siegel der Versionen 2 und 3
  bleiben gültig (kein Re-Hashing).
- DATEV-Export: Mit Leistungsdatum schreibt der Stapel 116 Felder mit Feld 115
  „Leistungsdatum“ und Feld 116 „Datum Zuord. Steuerperiode“; sonst unverändert 14.
- Über die API angelegte Buchungen protokollieren jetzt den API-Benutzer statt
  „system“.

### UStVA: EU-Umsätze, Reverse Charge, ig. Erwerb und Zusammenfassende Meldung

- Erträge ohne Umsatzsteuer ordnet die UStVA über die DATEV-Kontenfunktion des
  Erlöskontos zu: Kz 41 (ig. Lieferung, 8125/4125), 42 (Dreiecksgeschäft), 43 (Ausfuhr,
  § 4 Nr. 2–7), 44, 48 (§ 4 Nr. 8 ff.), 21 (sonstige Leistung an EU-Unternehmer,
  8336/4336), 45 (nicht steuerbar), 60 (§ 13b als Leistender), 87 (0 %). Neue Spalte
  `kennzahl` in `data/kontenrahmen/datev_kontenfunktionen.csv`.
- **Geändert:** Erträge ohne Umsatzsteuer auf Konten ohne UStVA-Funktion (z. B. Zinsen)
  zählen nicht mehr pauschal in Kz 48 (Review F10), sondern erscheinen als Hinweis;
  `GET /api/v1/vat-return` liefert dazu `warnings` und `unassigned`, die UStVA-Seite
  zeigt beides.
- Reverse Charge als Leistungsempfänger und innergemeinschaftlicher Erwerb über die
  Steuerkonten (SKR03 1572/1574, 1577/1578, 1772/1774, 1785/1787; SKR04 1402/1404,
  1407/1408, 3802/3804, 3835/3837): Kz 46/47 bzw. 84/85, 89/93, Vorsteuer 61/67;
  Bemessungsgrundlage aus den Aufwands-/Anlagenzeilen der Buchung (ohne Aufwandszeile
  oder bei zusätzlicher normaler Vorsteuer aus Steuer ÷ Satz), EU-Leistungen über das
  EU-Aufwandskonto (3123/5923) oder einen Partner mit EU-USt-IdNr.; Kz 83 rechnet alle
  Umsatz- gegen alle Vorsteuer.
- Neu: Zusammenfassende Meldung je Kunden-USt-IdNr. und Art (L/D/S) – UI auf der
  UStVA-Seite, API `GET /api/v1/zm`, MCP `get_zm_report`.
- DATEV-Kontenfunktionen liegen jetzt in `app/services/datev_account_functions.py`
  (gemeinsam für DATEV-Export und UStVA).

### DATEV-Export: Rundungscent und Steuerkonten des anderen Kontenrahmens

- Weicht die gebuchte Steuer um wenige Cent von DATEVs Rechnung aus dem Bruttobetrag ab
  (einzeln gerundete Rechnungspositionen, Aufteilung auf mehrere Gegenkonten; höchstens
  5 Cent und 1 % der Steuer), bleibt der Satz brutto mit Automatikkonto bzw.
  Steuerschlüssel; ein Korrektursatz „Steuer-Rundungsdifferenz“ verschiebt die Differenz
  zwischen Konto und DATEV-Steuerkonto. Bisher fiel der ganze Satz auf Netto plus
  eigene Steuerzeile zurück.
- Steuerkonten des jeweils anderen Kontenrahmens (SKR04 1401/1406/3801/3806 in einer
  SKR03-Buchhaltung und umgekehrt) erscheinen im Stapel unter der Nummer des erkannten
  Rahmens; Sätze, die danach Konto und Gegenkonto gleich hätten, entfallen.

### DATEV-Export je Wirtschaftsjahr

- Der Buchungsstapel umfasst genau ein Wirtschaftsjahr bzw. einen Zeitraum darin:
  DATEV liest das Jahr des Belegdatums (TTMM) aus dem WJ-Beginn im Kopffeld 13.
  Bisher enthielt die Datei alle Jahre mit WJ-Beginn 1.1. des ältesten Belegs; ein
  Mehrjahresstapel landete in DATEV im falschen Jahr oder wurde abgelehnt (Review F3).
- Kopffeld 13 ist der tatsächliche WJ-Beginn (auch abweichendes und Rumpf-WJ),
  15/16 der gewählte Zeitraum (Standard: das ganze Wirtschaftsjahr), das
  Festschreibekennzeichen (Feld 21) gilt nur für die exportierten Buchungen.
- **Geändert:** `GET /api/v1/exports/datev.csv` und MCP `export_datev_csv` nehmen
  `fiscal_year_id` sowie optional `date_from`/`date_to`. Ohne Angabe wird das
  Wirtschaftsjahr mit Buchungen exportiert; haben mehrere Wirtschaftsjahre
  Buchungen, antwortet die API mit 400 und listet sie unter `fiscal_years`.
  Ein Zeitraum über die WJ-Grenze ergibt ebenfalls 400. Dateiname mit WJ und
  Zeitraum (`EXTF_Buchungsstapel_1_WJ2026_20260101-20261231.csv`).
- UI: Auf der Berichte-Seite Auswahl des Wirtschaftsjahres (vorgewählt das des
  Auswertungszeitraums bzw. das jüngste mit Buchungen) mit optionalem Von/Bis;
  eine ungültige Auswahl erscheint als Hinweis (`GET /reports/datev.csv`).

### DATEV-Export: Brutto-Prinzip und Gegenkonto

- Der Buchungsstapel folgt dem Brutto-Prinzip, das DATEV beim Import verlangt
  (DATEV-Hilfe Dok.-Nr. 1036228): Steuerzeilen gehen in den Bruttobetrag ihrer
  Bemessungsgrundlage auf – auf Automatikkonten (AM/AV laut DATEV-Kontenrahmen 2026,
  z. B. 8400/4400, SKR03 3400) ohne BU-Schlüssel, sonst mit Steuerschlüssel
  101/102/401/402. Bisher standen der Nettobetrag auf dem Automatikkonto und die Steuer
  in eigener Zeile; DATEV hätte die Steuer ein zweites Mal errechnet.
- Rechnet DATEV aus dem Brutto nicht exakt die gebuchte Steuer (Rundung laut Rechnung,
  Aufteilung auf mehrere Gegenkonten), passt der Steuersatz nicht zur Kontenfunktion oder
  fehlt die Steuerzeile (Abschluss-, Umbuchungen), trägt der Satz auf dem Automatikkonto
  BU 40 (Aufhebung der Automatik) und die Steuer bleibt eigener Satz.
- Jeder Buchungssatz hat Konto und Gegenkonto (DATEV-Muss-Felder, sonst Importfehler
  REW00223); mehrzeilige Buchungen werden zerlegt statt als Zeilen ohne Gegenkonto
  exportiert.
- Der Kontenrahmen SKR03/SKR04 wird erkannt (`detect_company_chart`), im Kopffeld 27
  „Sachkontenrahmen“ übergeben und auf der Berichte-Seite am Download genannt; die
  Kopfzeile hat alle 31 Felder des DATEV-Musters.
- Neu: `data/kontenrahmen/datev_kontenfunktionen.csv` (Automatik- und Zusatzfunktionen
  aus den DATEV-Kontenrahmen 2026) und `tools/datev_kontenfunktionen.py` zum Erneuern.
- MCP: API-Antworten werden im Zeichensatz des Content-Type gelesen; `export_datev_csv`
  liefert Umlaute damit korrekt (vorher Ersatzzeichen, weil Windows-1252 als UTF-8 galt).

### UStVA: Steuer auch ohne Steuercodes

- UStVA und DATEV-Export erkennen Steuerzeilen über dieselbe Funktion
  (`company_tax_accounts`): die Steuerkonten der Steuercodes und – auch wenn eine
  Gesellschaft gar keine Steuercodes hat – die Standard-Steuerkonten 1571/1576/1771/1776
  (SKR03) bzw. 1401/1406/3801/3806 (SKR04), sofern Kontoart und Bezeichnung passen.
  Bisher zählte die UStVA ohne Steuercodes alle Erlöse als steuerfrei (Kz 48) und
  keine Vorsteuer (betraf z. B. Buchungen auf alten SKR04-Steuerkonten in einer
  SKR03-Buchhaltung).
- Umbuchungen zwischen Steuerkonten (Bereinigung 3806 → 1776, 1406 → 1576) sind für die
  UStVA neutral; der Hinweis der Kontenrahmen-Prüfung zu Steuerkonten mit Steuercode
  nennt deshalb nur noch das Deaktivieren als Problem.

### KI-Zugang (LLM-API-Key) je Benutzer

- Der Administrator hinterlegt je Benutzer einen KI-Zugang: Standard OpenAI
  (`https://api.openai.com/v1/responses`, nur API-Key und optional Modell) oder ein
  anderer OpenAI-`/responses`-kompatibler Endpunkt (Azure, OpenRouter, Ollama …;
  Key optional). Der Key liegt Fernet-verschlüsselt (Schlüssel aus `SECRET_KEY`
  abgeleitet) in `user.llm_api_key_encrypted`, ausgegeben werden nur die letzten
  vier Zeichen; Audit-Ereignisse `llm_settings_updated`/`llm_settings_cleared`.
- KI-Chat, Beleg-OCR, KI-Kontrolle, Belegabgleich und Dokument-Update verwenden den
  Zugang des handelnden Benutzers und senden den Key als Bearer-Header; ohne Zugang
  gelten die Instanz-Endpoints (`*_LLM_ENDPOINT_URL`) wie bisher. PDF-Scans gehen
  als `input_file` an den OCR-Endpoint (von OpenAI akzeptiertes Format).
- UI: Abschnitt **KI-Zugang (LLM) je Benutzer** in der Verwaltung; API:
  `POST /api/v1/users/<id>/llm`, `POST /api/v1/users/<id>/llm/delete`, Feld `llm`
  in der Benutzerausgabe; MCP: `set_user_llm_settings`, `clear_user_llm_settings`
  (im KI-Chat gesperrt). Migration `20261009_0043`.
- **Entfernt:** `CHAT_LLM_API_KEY` wird nicht mehr ausgewertet (Warnung beim Start).
- Neue Abhängigkeit `cryptography`.

### Geschäftspartner (Debitoren/Kreditoren), PR 1

- Neuer Kunden-/Lieferantenstamm `business_partner`: Debitoren- (10000–69999) und
  Kreditorennummern (70000–99999) mit automatischer Vergabe, Art, Anschrift,
  USt-IdNr, Steuernummer, Kontakt, Zahlungsziel, Notizen, Aktivstatus. Nummern und
  Rollen sind nach der ersten Verwendung fest; kein Löschen, nur Deaktivieren;
  Dublettenhinweise (USt-IdNr, IBAN, Name). Vorher-/Nachher-Historie, Bankdaten
  nur über eigenen Endpunkt (`bank_details_changed`), im KI-Chat gesperrt.
- Nebenbuch statt Personenkonten (ADR-002): Kontenkennzeichen `subledger`
  (`debtor`/`creditor`), `partner_id` an Buchungszeilen nur auf passenden
  Sammelkonten. Festschreibungs-Hash Version 3 inkl. Partner; Version-2-Siegel
  bleiben unverändert gültig. Storno, Buchungsvorlagen, Eröffnungsbilanz
  (vierte Spalte Partnernummer) und Saldovortrag (je Partner) übernehmen den
  Partner; Journal-API und Journal-CSV zeigen Partnernummer und -name.
- UI: Seite **Partner** (Liste, Anlage, Detail mit Bankdaten und Historie),
  Partnerauswahl je Buchungszeile, Sammelkonto-Spalte unter **Konten**.
  API: `/api/v1/partners` (+ `/<id>`, `/<id>/bank-details`, `/<id>/history`);
  MCP: `list_partners`, `get_partner`, `create_partner`, `update_partner`,
  `set_partner_bank_details`, `get_partner_history`. Prüferexport:
  `business_partners.json`, `business_partner_history.json`.
- Kontoarten werden auch bei der Kontoanlage (UI/API/MCP) geprüft; `receivable`/
  `payable` sind keine gültigen Kontoarten mehr (Bilanz und Saldovortrag werten
  sie nicht aus) und erscheinen in der Kontenrahmen-Prüfung als unbekannte
  Kontoart. Ungültige Altwerte (z. B. 4240 „Strom“ aus dem alten SKR04-Import)
  lassen sich per UI/API/MCP reparieren. Der Kontenrahmen-Import kennzeichnet
  Forderungen/Verbindlichkeiten aLuL an der exakten Bezeichnung als Sammelkonto
  oder nimmt eine optionale Spalte `subledger`.
- Sammelkonten erscheinen nicht mehr in der Bankkontenauswahl.
- Migration `20261008_0042` (keine Datenänderung an Bestandskonten:
  Sammelkonten bitte unter **Konten** kennzeichnen).

### Kontenrahmen SKR04

- `data/kontenrahmen/skr04.csv` neu aufgestellt nach DATEV-Kontenrahmen SKR04 2026
  (Art.-Nr. 11175), Umfang wie `skr03.csv` (30 Konten — „Aufwendungen für bezogene
  Leistungen“ ist im SKR04 die GuV-Position von 5900 Fremdleistungen): u. a. Kasse 1600,
  Bank 1800, Geldtransit 1460, Forderungen aLuL 1200, Verbindlichkeiten aLuL 3300,
  Erlöse 19 %/7 % 4400/4300, Aufwendungen 5100–6930. Die alte Datei mischte SKR03-Nummern
  (1000 Kasse, 1200 Bank, 1600 Verbindlichkeiten, 8000/8300 Erlöse …) mit
  SKR04-Steuerkonten; „Gas, Strom, Wasser“ landete wegen eines unmaskierten Kommas als
  Konto „Gas“ mit Kontoart „Strom“.
- Funktionskonten kontenrahmensicher (`app/services/standard_accounts.py`): Geldtransit
  nur über die Bezeichnung (SKR04 1360 = Darlehen, SKR03 1460 = Zweifelhafte
  Forderungen), Gewinnvortrag 0860/2970 per Nummer nur mit Kontoart `equity` (SKR04 0860
  = Beteiligungen an Personengesellschaften), Saldenvortrag bevorzugt 9000. Bank-,
  Beleg-OCR-, Belegabgleich- und E-Rechnungsmaske wählen Bank- bzw. Kreditorenkonto
  passend zum Kontenrahmen vor statt fest 1200/1600 (im SKR04 Forderungen bzw. Kasse).
- Kontenrahmen-Import lehnt Zeilen mit mehr Spalten als die Kopfzeile und unbekannte
  Kontoarten ab; die Kontoart wird kleingeschrieben übernommen.
- Neu: Kontenrahmen-Prüfung — UI-Hinweis auf **Konten**, `GET /api/v1/account-chart/check`,
  MCP-Tool `check_account_chart`. Meldet Altkonten aus dem fehlerhaften SKR04-Import mit
  richtiger SKR04-Nummer, Buchungsanzahl und Saldo sowie Konten mit unbekannter Kontoart.
  Bestehende Gesellschaften werden nicht automatisch umgebaut (Kontonummern bleiben
  unveränderlich, GoBD); Vorgehen im README unter „Kontenrahmenimport“.

### OAuth für MCP-Connectoren

- OAuth-2.1-Server nach MCP-Autorisierungsspezifikation, damit ChatGPT- und
  claude.ai-Connectoren sich anmelden können (beide senden keine festen Bearer-Tokens):
  Discovery (RFC 9728/8414), Dynamic Client Registration (RFC 7591),
  Authorization-Code-Flow mit PKCE S256, Login und Zustimmungsseite, Refresh-Token-Rotation,
  Widerruf (RFC 7009). Access-Tokens wirken wie Benutzer-Tokens (Rolle, Mandant, Audit).
- MCP-HTTP antwortet bei 401 mit `WWW-Authenticate: Bearer resource_metadata=…`.
- Verbundene Apps: UI-Seite **Apps**, API `GET /api/v1/oauth/grants`,
  `POST /api/v1/oauth/grants/<id>/revoke`, MCP-Tools `list_oauth_grants`,
  `revoke_oauth_grant`. Migration `20261008_0041`.

### MCP

- MCP-HTTP-Endpunkt akzeptiert Benutzer-API-Tokens (`MCP_HTTP_ALLOW_USER_TOKENS`,
  Default an): Prüfung über `GET /api/v1/users/me`, Weitergabe pro Request an die
  REST-API — Tools laufen mit Rolle, Mandant und Audit-Akteur des Benutzers.
- Neuer Endpunkt `GET /api/v1/users/me` und MCP-Tool `get_current_user`.

### Betrieb

- Overlay `docker-compose.nginx.yml`: nginx-Reverse-Proxy mit Let's-Encrypt-Zertifikat
  (certbot, HTTP-01) für eine öffentlich erreichbare Instanz — Web-UI, REST-API und
  `/mcp` unter einer Domain (`PUBLIC_DOMAIN`), Login-Drossel, Platzhalter-Zertifikat
  bis zur ersten Ausstellung, automatische Erneuerung und nginx-Reload.
- `redeploy.sh`/`backup.sh` lesen `COMPOSE_FILE` auch aus der `.env` und akzeptieren
  mehrere Compose-Dateien (`:`-getrennt); Host-Port des MCP-Servers per `MCP_PORT`.

### Behoben

- Kontenrahmen-Prüfung erkennt SKR03-Buchhaltung nach dem fehlerhaften SKR04-Import.
  Bisher galt jede Gesellschaft mit SKR04-Steuerkonten als SKR04-Gesellschaft; bucht
  sie faktisch SKR03, meldete die Prüfung ihre richtigen SKR03-Konten als Altkonten
  und empfahl die Umbuchung in die falsche Richtung. Jetzt bestimmt sie den
  vorherrschenden Kontenrahmen (`dominant_chart`, `chart_evidence`) an den Konten
  außerhalb des alten Imports, deren Nummernbereich nur in einem Kontenrahmen zur
  Kontoart passt, samt Buchungszeilen. Bei SKR03 meldet sie die SKR04-Fremdkonten
  0420, 1401/1406, 2100/2180, 2970 und 3801/3806 mit SKR03-Gegenkonto (0200,
  1571/1576, 1800/1890, 0860, 1771/1776 laut DATEV-Kontenrahmen SKR03 2026),
  Bedeutung der Nummer im SKR03, Buchungsanzahl, Saldo, Belegung der SKR03-Nummer
  und verweisenden Steuercodes (`foreign_skr04_accounts`; Steuerkonten mit
  Steuercode nicht umbuchen, weil die UStVA Steuerzeilen darüber erkennt). Als
  Hinweis ohne Einfluss auf `ok` kommen die Nummern der alten Datei hinzu, die im
  SKR03 ein anderes Konto bezeichnen oder kein Einzelkonto sind: 0400, 3400, 4800,
  6200 und 8000 mit Standardkonto 0010, 3100, 4260, 4830 bzw. 8400
  (`nonstandard_skr03_accounts`). Gilt für die Seite **Konten**,
  `GET /api/v1/account-chart/check` und das MCP-Tool `check_account_chart`; die
  Prüfung bleibt lesend, Vorgehen im README unter „Kontenrahmen-Prüfung und
  Altbestände“.
- Kostenstellen- und Profitcenter-Bericht zählen Erlöskonten vom Typ `income` als
  Erlös (Filter, Vorzeichen, `total_revenue`) — wie die GuV über
  `REVENUE_ACCOUNT_TYPES`. Bisher fehlten bei SKR03/SKR04-Kontenrahmen und bei in
  der UI angelegten Ertragskonten sämtliche Erlöse; betroffen waren UI,
  `GET /api/v1/controlling-report`, `/api/v1/exports/controlling.csv` und die
  MCP-Tools `get_controlling_report`/`export_controlling_csv`.

## [0.1.0] – 2026-09-20

Erstes versioniertes Release. Fasst den bis dahin auf `main` erreichten Stand
zusammen (siehe `docs/review/projektreview-2026-09-19.md` für die Bewertung).

### Betrieb (Sprint 3, PR #149)

- `redeploy.sh` arbeitet ausschließlich mit `docker-compose.production.yml`,
  zieht vor `compose down` ein Backup, gibt Commit/Tag aus, führt
  `alembic upgrade head` als eigenen Schritt aus und wartet auf den Health-Check.
- `backup.sh`: `pg_dump` (Custom-Format), Archiv der Belegablage, Metadaten
  (Commit, Alembic-Revision, Image), Prüfsummen, Aufbewahrung; Restore-Runbook in
  `docs/compliance/produktionsbetrieb.md`; systemd-Timer für Backup und
  `verify-integrity` unter `deploy/systemd/`.
- Dockerfile: Basis-Image per Digest gepinnt, unprivilegierter Benutzer `app`,
  `HEALTHCHECK` gegen `/api/v1/health`, gunicorn als `CMD`; `.dockerignore`
  hält `instance/`, `.git`, `.venv`, Tests und Agenten-Verzeichnisse aus dem Image.
- gunicorn mit `--timeout 180 --graceful-timeout 30`, Access-Log mit Dauer und
  Request-ID; `healthcheck` für den `app`-Service im Compose.
- `DB_AUTO_MIGRATE`: Auto-Migration beim Start abschaltbar (Produktion: aus,
  fail-fast bei Schema-Rückstand); `flask`-CLI-Aufrufe migrieren eine bestehende
  Datenbank nicht mehr nebenbei.
- Logging über `dictConfig` (`LOG_LEVEL`, `LOG_FORMAT=text|json`), Request-ID
  je Request (`X-Request-ID` ein- und ausgehend), Alembic-`fileConfig` ohne
  `disable_existing_loggers`.
- Health-Endpoint mit `SELECT 1`, Alembic-Revision gegen Head, Version und Commit
  (503 bei Störung).
- Engine mit `pool_pre_ping`; SQLite mit `PRAGMA foreign_keys=ON` und WAL.
- Versionsnummer in `pyproject.toml`, dieses Changelog, `.env.example` und
  ENV-Referenz im README; ELSTER-/Lohn-Runner-Optionen aus der Umgebung lesbar.
- `worker`-Platzhalter (und ungenutztes `redis`) aus `docker-compose.yml`
  entfernt; Caddyfile mit Sicherheits-Headern, dokumentierter IP-Allowlist und
  optionalem Rate-Limit (`deploy/caddy/Dockerfile`).

### Fachliche Korrektheit (Sprint 1, PR #147)

- Abschlussbuchungen (Periode 13) in SuSa/GuV/Bilanz/UStVA/KSt standardmäßig
  ausgeklammert (Schalter `include_closing_entries`), Jahresabschluss atomar mit
  Saldovortrag ins Folgejahr; Netto-aus-Brutto mit Rundungscent auf der
  Steuerzeile; Buchung und Fachoperation in einer Transaktion (AfA, Lohn,
  Belegabgleich, Storno); `TaxCode.kind` (input/output) mit Validierung;
  Buchungsnummern je Geschäftsjahr mit Sequenztabelle und Retry; Storno-Hooks
  für Bankumsatz, AfA, Lohnlauf und offene Posten; Cent-Quantisierung,
  Stornodatum ≥ Originaldatum, Prüfung überlappender Geschäftsjahre.

### Sicherheit (Sprint 2, PR #148)

- KI-Chat: nur lesende Tools sofort, schreibende mit Bestätigungsschritt,
  sensible Tools gesperrt, Anhänge und Tool-Ergebnisse als „untrusted data“,
  Secret-Redaktion vor Persistierung; `/api/v1/mcp/call` in-process mit
  Aufruferkontext; `ProxyFix` (`TRUSTED_PROXY_COUNT`), Login-Rate-Limit in der
  Tabelle `login_attempt`, Secure-Cookie/HSTS/Session-Laufzeit in Produktion,
  Open-Redirect-Schutz, Admin-Check bei Mandantenanlage, MCP-HTTP-Body-Limit,
  Audit-Events für Login/Token/Benutzer/Passwort, Passwort-ändern-Flow
  (UI/API/MCP/CLI).

### Funktionsumfang zum Release

- Kernbuchhaltung: Mandanten, Gesellschaften, Kontenrahmen (SKR03/SKR04-Import),
  Steuercodes, mehrzeilige Journalbuchungen mit Validierung, Storno,
  Festschreibung mit DB-seitigem Schutz, Buchungsvorlagen, Eröffnungsbilanz.
- Belege: Upload mit Hash und Versionierung, OCR-/LLM-gestützte
  Buchungsvorschläge, Belegabgleich, E-Rechnung (XRechnung/ZUGFeRD) Import/Export.
- Bank und OPOS: Kontoauszugs-Import (CSV, CAMT.053, MT940), FinTS-Direktabruf
  mit TAN-Flow, Bankregeln, Zahlungsabgleich, offene Posten, Mahnwesen,
  SEPA-Zahllauf (pain.001).
- Anlagenbuchhaltung (AfA, GWG, Sammelposten, Abgang) und Lohn-MVP.
- Auswertungen: Summen-/Saldenliste, GuV, Bilanz, Kostenstellen/Profitcenter,
  UStVA-/USt-Jahres-Snapshots mit ELSTER-Preflight, KSt/GewSt-Arbeitssnapshots,
  DATEV-Buchungsstapel, Prüferexport mit Manifest und Hashes.
- Schnittstellen: REST-API mit Token-Auth, MCP-Server (stdio und Streamable
  HTTP), KI-Chat mit Tool-Zugriff; Rollen, Tenant-Scoping, append-only Audit-Log
  mit Hashkette, Integritätsprüfung per UI/API/MCP/CLI.

[Unreleased]: https://github.com/unikinCK/OpenBuchhaltung/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/unikinCK/OpenBuchhaltung/releases/tag/v0.1.0
