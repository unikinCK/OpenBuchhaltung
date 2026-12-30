# Phase 11: Getrennte Handels- und Steuerbilanz

**Stand:** 2026-12-30 · **Status:** PR 1 bis 9 umgesetzt; Generalprobe und Testübermittlung offen · **Architektur und Rechtsquellen:**
[ADR-016](../adr/ADR-016-handels-und-steuerbilanz.md)

Alle Beispiele und Beträge sind erfunden. Dieses Dokument ersetzt keine Steuerberatung.

## Kurzfassung
- Das Hauptbuch bleibt die Handelsbilanz. Ein **Steuerbuch** hält nur die Unterschiede. Beides zusammen ergibt die
  Steuerbilanz.
- Für Abschluss und E-Bilanz 2026 sind die **PRs 1 bis 9** nötig. Was danach kommt, fehlt nicht unbemerkt: Das Programm
  lehnt solche Fälle ab.
- Bis dahin gilt für ein betroffenes Jahr 2026: **nicht abschließen**, keine E-Bilanz und keine Steuererklärung senden.

## Termine für das Wirtschaftsjahr 2026 (Kalenderjahr, kleine GmbH)
| Schritt | Spätestens | Vorschrift |
| --- | --- | --- |
| Jahresabschluss aufstellen | 30.06.2027 | § 264 Abs. 1 HGB (kleine Gesellschaft: sechs Monate) |
| E-Bilanz, KSt- und GewSt-Erklärung ohne Steuerberatung | **02.08.2027** | § 149 Abs. 2 AO; der 31.07.2027 ist ein Samstag, daher § 108 Abs. 3 AO |
| dieselben Erklärungen mit Steuerberatung | 29.02.2028 | § 149 Abs. 3 AO (letzter Februartag 2028) |
| Jahresabschluss feststellen | 30.11.2027 | § 42a Abs. 2 GmbHG (kleine Gesellschaft: elf Monate) |
| Offenlegen | 31.12.2027 | § 325 Abs. 1a HGB |

Die Handelsbilanz braucht die handelsrechtliche AfA und die Steuerrückstellung, die Rückstellung braucht das steuerliche
Ergebnis. Die PRs 1 bis 7 müssen deshalb schon **vor dem Aufstellen** fertig sein, die PRs 8 und 9 vor der Abgabe.

**Zusätzliche Abhängigkeit:** Die E-Bilanz 2026 (Taxonomie 6.9) nimmt ERiC 44 an. KSt und GewSt sind im Code nur bis 2025
freigegeben; für 2026 braucht es ERiC 45. Das ist eine eigene Aufgabe, aber für denselben Termin.

## Ablauf des Jahresabschlusses
1. Laufende Buchungen abschließen, handelsrechtliche AfA und übrige Abschlussbuchungen buchen.
2. Steuerliche Werte erfassen: Anlagen, Rückstellungen, sonstige Unterschiede. Das Steuerbuch ist noch offen.
3. Steuerliches Ergebnis vor Ertragsteuern prüfen, KSt und GewSt berechnen, außerbilanzielle Korrekturen eintragen.
4. Steuerrückstellung im Hauptbuch buchen. Ein Zirkel entsteht nicht: KSt, SolZ und GewSt mindern das Einkommen nicht
   und werden wieder hinzugerechnet.
5. Handelsbilanz prüfen, Wirtschaftsjahr abschließen.
6. Steuerbuch festschreiben. Verzeichnis und Überleitungsrechnung ablegen.
7. E-Bilanz, KSt und GewSt aus demselben Stand prüfen, dann senden.
8. Offenlegen: nur die Handelsbilanz, ohne Steuerbuch.

## Durchgerechnetes Beispiel (wird Testfall)
| Gut | Handelsrecht | Steuerrecht |
| --- | --- | --- |
| **A** Montagetisch, 6.000,00 €, 15.07.2026 | linear, 10 Jahre | degressiv 30 %, dazu 40 % Sonderabschreibung 2026; ab 2031 Restwert 648,27 € auf 66 Monate |
| **B** Notebook, 2.400,00 €, 05.10.2026, verschrottet Juni 2028 | linear, 3 Jahre | `digital`, voll in 2026 |
| **C** Großformatscanner, 1.500,00 €, 20.11.2026 | linear, 3 Jahre | `digital`, voll in 2026 |
| **D** Rückstellung für drohende Verluste, 3.000,00 € | gebildet 2026, aufgelöst 2027 | nicht zulässig |
| **E** Messgerät, 10.000,00 €, 04.01.2027 | linear, 8 Jahre | Kürzung 2.000,00 € nach § 7g Abs. 2, Rest linear, 8 Jahre |

Aufwand Handelsbilanz / Steuerbilanz und Wirkung auf das Ergebnis (Minus = Steuerbilanz-Ergebnis niedriger):

| Jahr | A | B | C | D | E | Unterschied im Jahr | Ausgleichsposten am Ende |
| --- | --- | --- | --- | --- | --- | ---: | ---: |
| 2026 | 300,00 / 3.300,00 | 200,00 / 2.400,00 | 83,33 / 1.500,00 | 3.000,00 / 0,00 | – | −3.616,67 | −3.616,67 |
| 2027 | 600,00 / 810,00 | 800,00 / 0,00 | 500,00 / 0,00 | −3.000,00 / 0,00 | 1.250,00 / 3.000,00 | −3.660,00 | −7.276,67 |
| 2028 | 600,00 / 567,00 | 1.400,00 / 0,00 | 500,00 / 0,00 | – | 1.250,00 / 1.000,00 | 2.183,00 | −5.093,67 |
| 2029 | 600,00 / 396,90 | – | 416,67 / 0,00 | – | 1.250,00 / 1.000,00 | 869,77 | −4.223,90 |
| 2030 | 600,00 / 277,83 | – | – | – | 1.250,00 / 1.000,00 | 572,17 | −3.651,73 |
| 2031 bis 2034, je Jahr | 600,00 / 117,87 | – | – | – | 1.250,00 / 1.000,00 | 732,13 | −723,21 (Ende 2034) |
| 2035 | 600,00 / 117,87 | – | – | – | – | 482,13 | −241,08 |
| 2036 | 300,00 / 58,92 | – | – | – | – | 241,08 | **0,00** |

Der Ausgleichsposten endet bei null: Es wird nur anders verteilt, insgesamt aber gleich viel Aufwand gebucht.

Vom Ergebnis zur Steuer (Hebesatz 400 %, KSt 15 %, 2028 14 %, § 23 Abs. 1 KStG). Der Gewerbesteuer-Messbetrag ist
auf volle Euro abgerundet (R 14.1 Satz 3 GewStR 2009), 2027 also 1.172 statt 1.172,50 € und 2028 1.662 statt 1.662,50 €:

| | 2026 | 2027 | 2028 |
| --- | ---: | ---: | ---: |
| Ergebnis vor Ertragsteuern, Handelsbilanz | 40.000,00 | 35.000,00 | 45.000,00 |
| ± Unterschied laut Steuerbuch | −3.616,67 | −3.660,00 | 2.183,00 |
| = Ergebnis vor Ertragsteuern, Steuerbilanz | 36.383,33 | 31.340,00 | 47.183,00 |
| + nicht abziehbare Ausgaben (außerbilanziell) | 300,00 | 250,00 | 400,00 |
| ± Investitionsabzugsbetrag (außerbilanziell) | −2.000,00 | 2.000,00 | 0,00 |
| = zu versteuern | 34.683,33 | 33.590,00 | 47.583,00 |
| Gewerbesteuer / KSt / SolZ | 4.844,00 / 5.202,00 / 286,11 | 4.688,00 / 5.038,00 / 277,09 | 6.648,00 / 6.661,00 / 366,35 |
| Jahresüberschuss Handelsbilanz | 29.667,89 | 24.996,91 | 31.324,65 |
| **Jahresüberschuss Steuerbilanz** (E-Bilanz, KSt, GewSt) | **26.051,22** | **21.336,91** | **33.507,65** |

Satz im Steuerbuch für A in 2026 (SKR03, Anlagekonto als Beispiel 0490):

| Konto | Soll | Haben |
| --- | ---: | ---: |
| 4830 Abschreibungen (900,00 − 300,00) | 600,00 | |
| 4851 Sonderabschreibung § 7g Abs. 5 EStG | 2.400,00 | |
| 0490 Betriebsausstattung | | 3.000,00 |

## PR-Schnitt
Regeln für jeden PR: vor der Migration `origin/main` prüfen und an den aktuellen Head hängen (Nummern unten sind
Platzhalter ab 0083); Upgrade und Downgrade auf SQLite und PostgreSQL testen; Oberfläche, REST und MCP zusammen liefern;
README, CHANGELOG, Wissensbasis und Prüferexport-Beschreibung im selben PR; nur `ruff check`. Bestehende Tests bleiben
unverändert grün.

**Schutz von Anfang an:** Sobald das Steuerbuch ab einem Jahr eingeschaltet ist, lehnen E-Bilanz, KSt, GewSt und die
Schätzung der Ertragsteuern dieses Jahr und alle Folgejahre ab (PR 3). Die Sperre fällt je Meldung erst mit dem PR, der sie richtig rechnet.

### PR 1 – Wissensbasis richtigstellen
- **Umfang:** `data/wissen/anlagevermoegen-afa.md` und Kurzfassungen. Ein Jahr Nutzungsdauer ist kein Wahlrecht nach § 5
  Abs. 1 EStG. Smartphones nennt das BMF-Schreiben nicht; es kommt auf den tatsächlichen Einsatz an, eine begründete
  Einordnung am Anlagegut gilt. Sonderabschreibung nicht als außerplanmäßige AfA buchen.
- **Migration:** keine. **Hängt ab von:** nichts, sofort möglich.
- **Tests:** vorhandene Tests der Wissenssuche, Größenbudget des Systemprompts.
- **Fertig, wenn:** Obi empfiehlt die Behelfsbuchung nicht mehr.

### PR 2 – Rechenkern für steuerliche Abschreibung
- **Umfang:** `domain/services/tax_depreciation.py`, reine Funktionen: Sonderabschreibung über fünf Jahre mit Obergrenze
  40 %, Kürzung nach § 7g Abs. 2 bis 50 % und Minderung der Bemessungsgrundlage, Restwert und Restnutzungsdauer nach dem
  Begünstigungszeitraum, degressive AfA (Zeitraum und Höchstsatz, keine außergewöhnliche Abschreibung), Abgang.
- **Migration:** keine; der heutige Rechenkern bleibt unverändert.
- **Tests:** Güter A, B, C und E auf den Cent; Grenzwerte 40 % und 50 %; Anschaffung 30.06./01.07.2025 und
  31.12.2027/01.01.2028; Summe aller Beträge = Anschaffungskosten.
- **Fertig, wenn:** jede Zahl der Beispieltabelle entsteht. Keine sichtbare Änderung im Programm.

### PR 3 – Steuerbuch, Ausgleichsposten, Überleitung
- **Umfang:** Einschalten je Gesellschaft ab einem Jahr; Sätze mit Zeilen, Katalog der Sachverhalte und Rechtsgrundlagen,
  manuelle Posten, Eröffnungsunterschied; gerechneter Ausgleichsposten; Berichte „Überleitungsrechnung“ und
  „Steuerbilanz“ (Bildschirm, CSV, PDF); Sperre der Steuermeldungen; Abweisung außerbilanzieller Sachverhalte.
- **Migration 0083:** `tax_ledger_year`, `tax_adjustment`, `tax_adjustment_line`. Nur neue Tabellen, keine Datenänderung.
- **Schnittstellen:** Steuern & Berichte → „Steuerbilanz“; `/api/v1/tax-ledger…`; MCP `get_tax_reconciliation`,
  `list_tax_adjustments`, `create_`, `update_`, `delete_tax_adjustment`, `set_tax_ledger_year`.
- **Tests:** Soll = Haben; Fall D über zwei Jahre; Mandantentrennung und Rechte; Audit-Kette; Prüferexport;
  Regressionstest: Berichte, DATEV, Prüfsummen und E-Bilanz einer Gesellschaft ohne Steuerbuch sind bytegleich.
- **Fertig, wenn:** Handelsbilanz + Unterschiede = Steuerbilanz, Aktiva = Passiva, und jede gesperrte Meldung den Grund
  nennt.
- **Umgesetzt mit diesen Festlegungen:** `tax_ledger_year` speichert nur das Ein- und Ausschalten; der Stand gilt bis zur
  nächsten Zeile. Einschalten geht nicht, wenn ab dem Jahr schon KSt, GewSt oder E-Bilanz übermittelt sind. Sätze berühren
  keine Eigenkapitalkonten und immer mindestens ein Bilanzkonto. Den Eröffnungsunterschied gibt es nur im ersten Jahr, ohne
  gebuchte Gegenseite. Bis zum Festschreiben (PR 9) bleiben Sätze auch in abgeschlossenen Jahren änderbar, jede Änderung
  steht im Audit-Log.

### PR 4 – Steuerliche Werte je Anlagegut und Verzeichnis
- **Umfang:** steuerliche Bewertung und Bewegungen je Gut; steuerlicher Plan neben dem handelsrechtlichen; Buchung des
  Jahres erzeugt oder erneuert den Satz im Steuerbuch; Pflichtbegründung und Bestätigung der Voraussetzungen nach § 7g
  Abs. 6 EStG (Gewinngrenze im Vorjahr, fast ausschließlich betriebliche Nutzung); GWG und Sammelposten steuerlich
  einheitlich je Jahr; Konten für Sonderabschreibung finden oder nach Vorschau anlegen; Verzeichnis nach § 5 Abs. 1 Satz 2
  und § 7a Abs. 8 EStG.
- **Bis PR 5 gesperrt:** Abgang und Storno bei Gütern mit steuerlicher Bewertung (seit PR 5 möglich).
- **Doppelzählung:** Handerfasste Sätze auf Konten der Anlagenbuchhaltung nennen das Anlagegut oder bestätigen, dass keines
  betroffen ist; bei Gütern mit steuerlicher Bewertung sind sie gesperrt.
- **Migration 0084:** `asset_tax_valuation`, `asset_tax_movement`, `tax_adjustment_asset`.
- **Schnittstellen:** Anlagen → Bereich „Steuerrecht“; `/api/v1/fixed-assets/<id>/tax-valuation`; MCP
  `set_fixed_asset_tax_valuation`, `get_fixed_asset_tax_schedule`, `post_tax_depreciation`, `get_tax_asset_register`.
- **Tests:** A bis C und E über alle Jahre in der Datenbank; geänderte handelsrechtliche AfA macht den Satz ungültig und
  sperrt die Auswertung bis zur Neuberechnung; Sperre der Reihenfolge (Folgejahr erst nach Vorjahr); Verzeichnis vollständig.
- **Fertig, wenn:** Buchwert laut Verzeichnis = Anlagekonto in der Steuerbilanz, je Gut und in Summe.

### PR 5 – Abgang, Storno, Rückgängigmachung
- **Umfang:** Abgang mit zwei Restbuchwerten; Storno im Hauptbuch nimmt den offenen Satz im Steuerbuch zurück oder verlangt
  bei festgeschriebenem Steuerbuch einen Gegensatz; Warnung beim Abgang im Jahr nach der Anschaffung, wenn § 7g genutzt
  wurde; außergewöhnliche Abnutzung, Teilwert und Zuschreibung als erfasste Bewegung.
- **Migration 0085:** `asset_tax_value_change` (erfasste Wertänderungen), `depreciation_reversal` (stornierte
  Abschreibungen und Abgänge); Bewegungsart `disposal_reversal`.
- **Schnittstellen:** Anlagen → Abgang, „Zurücknehmen“ und „Steuerrecht“; `/api/v1/fixed-assets/<id>/disposal`,
  `/reverse-disposal`, `/tax-value-change`; MCP `dispose_fixed_asset`, `reverse_fixed_asset_disposal`,
  `set_fixed_asset_tax_value_change`.
- **Tests:** Verschrottung von B 2028 (1.000,00 € Restbuchwert nur handelsrechtlich); Verkauf von A in jedem Jahr; Storno
  der AfA und des Abgangs in offenen und geschlossenen Jahren; Sperrreihenfolge auf PostgreSQL.
- **Fertig, wenn:** nach jedem Abgang der Unterschied des Guts null ist.
- **Umgesetzt mit diesen Festlegungen:**
  - Der Abgang bucht bei Gütern mit steuerlichen Werten in beiden Bilanzen die AfA bis einschließlich des Abgangsmonats,
    sofern die Jahres-AfA noch nicht gebucht ist, und den Restbuchwert; im Hauptbuch steht beides in einer Buchung.
    Andere Güter verhalten sich wie bisher.
  - Ein Storno wirkt in dem Jahr, in dem er gebucht wird. Liegt es nach dem Jahr der Buchung, bleibt der alte Satz stehen
    und die Umkehr entsteht im Stornojahr. Das ist der Gegensatz, der auch für ein festgeschriebenes Steuerbuch (PR 9)
    genügt.
  - Ausnahme von „Unterschied null“: Der steuerliche Sammelposten läuft nach dem Abgang bis zum fünften Jahr weiter
    (§ 6 Abs. 2a Satz 3 EStG).
  - Nach Abwertung oder Zuschreibung verteilt der Plan ab dem Folgejahr den Restwert auf die Restnutzungsdauer; degressiv
    gilt der Satz auf den neuen Buchwert. Für bewegliche Güter regelt das Gesetz das nicht ausdrücklich (Frage 9).
  - § 7g EStG: Das Programm warnt beim Abgang bis zum Ende des Folgejahres und hält die steuerlichen Werte änderbar. Die
    Folgen für das Anschaffungsjahr zieht es nicht selbst.

### PR 6 – Bestehende Anlagen geführt umstellen
- **Umfang:** Vorschau je Anlagegut, dann in **einer** Transaktion:
  1. bisherige Werte, Verfahren und Notiz als steuerliche Bewertung übernehmen,
  2. eine als außerplanmäßig gebuchte Sonderabschreibung steuerlich als „Sonderabschreibung § 7g Abs. 5“ einordnen,
  3. betroffene AfA des offenen Jahres im selben Jahr stornieren,
  4. handelsrechtliches Verfahren und Nutzungsdauer setzen, AfA neu buchen,
  5. Satz im Steuerbuch bilden.
- **Schutz:** Umstellung nur, wenn der steuerliche Buchwert vorher und nachher auf den Cent gleich ist. Abgeschlossene Jahre
  werden nicht angefasst; festgeschriebene Buchungen offener Jahre nur storniert, nie geändert. Für Güter aus Vorjahren
  gilt der vorhandene Buchwert in beiden Bilanzen, bis etwas anderes entschieden ist.
- **Migration:** keine; niemand wird automatisch umgestellt.
- **Schnittstellen:** Assistent unter Anlagen; REST und MCP mit getrennter Vorschau und Ausführung samt Prüfsumme.
- **Tests:** Gut A mit Behelfsbuchung: vorher 2.700,00 € in der gemeinsamen Bilanz, nachher 5.700,00 € Handels- und
  2.700,00 € Steuerbilanz; B, C; Abbruch mitten im Ablauf hinterlässt nichts; zweiter Aufruf ändert nichts.
- **Fertig, wenn:** der Ablauf auf einer Kopie echter Daten geprobt ist und die steuerlichen Summen gleich bleiben.
- **Offen:** Die Probe auf einer Kopie echter Daten steht noch aus; geprüft ist bisher nur mit erfundenen Daten. Sie muss
  vor der ersten echten Umstellung stattfinden.
- **Umgesetzt mit diesen Festlegungen:**
  - Schnittstellen: Anlagen → „Auf zwei Bilanzen umstellen“; `/api/v1/fixed-assets/conversion` und `/preview`; MCP
    `list_fixed_asset_conversions`, `preview_fixed_asset_conversion`, `convert_fixed_assets`.
  - Die Vorschau führt den ganzen Ablauf aus und nimmt ihn zurück. Die Prüfsumme umfasst Angaben, bisherige Buchungen und
    Ergebnis, aber keine neuen Buchungsnummern: Andere Buchungen dazwischen stören nicht.
  - Mehrere Güter stehen in einer Transaktion. Der Buchwert wird am Ende jedes gebuchten Jahres verglichen.
  - Verfahren (linear oder degressiv) und Nutzungsdauer der Handelsbilanz gibt immer der Benutzer an.
  - Storniert wird am Tag der Buchung, auch wenn sie noch nicht festgeschrieben ist. Ist die Periode gesperrt, bricht der
    Ablauf ab.
  - Eine außerplanmäßige Abschreibung wird nur nach Bestätigung zur Sonderabschreibung. Echte Wertminderungen, Leistungs-AfA
    und Abschreibung von Hand stellt der Assistent nicht um.
  - Ein vorhandenes Konto für § 7g EStG oder Zuschreibung wird nur bei passender Bezeichnung automatisch verwendet.

### PR 7 – KSt, GewSt und Steuerrückstellung
- **Umfang:** eine Quelle für das steuerliche Ergebnis; Vorschlag, Berechnung und Schätzung lesen sie; abweichende Eingabe
  wird bei eingeschaltetem Steuerbuch abgelehnt; Eigenkapital laut Steuerbilanz des Vorjahres wird berechnet; Kürzung nach
  § 7g Abs. 2 gegen die erklärte Hinzurechnung geprüft; Prüfsumme je Fassung sperrt veraltete Sendungen.
- **Migration:** voraussichtlich keine (Prüfsumme in den gespeicherten Berechnungen).
- **Tests:** Steuertabelle oben; Änderung im Steuerbuch nach dem Festhalten sperrt; 2025 ohne Steuerbuch bytegleich; ERiC
  mit Testfall 2025, für 2026 nach Einbau von ERiC 45.
- **Fertig, wenn:** der Wert in KSt, GewSt und Überleitungsrechnung derselbe ist. Senden bleibt bis PR 9 gesperrt.
- **Festlegungen beim Umsetzen:**
  - Die Quelle ist `app/services/tax_result.py`. Fehlen steuerliche Abschreibungen oder geht die Steuerbilanz nicht auf,
    gibt es keine Berechnung.
  - Der Messbetrag wird auch ohne Steuerbuch auf volle Euro abgerundet (entschieden am 29.12.2026). Sonst bleibt ohne
    Steuerbuch bis 2027 jede Berechnung unverändert. Ab 2028 gilt überall der neue KSt-Satz.
  - Die Prüfsumme umfasst Salden der Bilanz- und Erfolgskonten, die Summe des Eigenkapitals und die Sätze im Steuerbuch.
    Einzelne Eigenkapitalkonten zählen nicht, weil der Jahresabschluss das Ergebnis zwischen ihnen verschiebt.
  - Das Eigenkapital des Vorjahres enthält einen Eröffnungsunterschied des ersten Jahres mit Steuerbuch.
  - Die Steuerrückstellung ist die Zahllast der Schätzung. Gebucht wird sie von Hand.
  - Die Körperschaftsteuererklärung gibt es weiter nur bis 2027; für 2028 rechnet die Schätzung.

### PR 8 – E-Bilanz mit errechneter Steuerbilanz
- **Umfang:** Standard „deutsches Steuerrecht“ bei Unterschieden, sonst Einheitsbilanz; steuerliche Salden in Bilanz, GuV,
  Betriebsvermögensvergleich, Kontennachweis und Anlagenspiegel; Sonderabschreibung und § 7g-Kürzung in eigenen Zeilen;
  Ausgleichsposten (Vorjahr und laufendes Jahr), auch bei Ausweis eines Bilanzgewinns; latente Steuern werden ausgebucht;
  eigene Abstimmung vor ERiC.
- **Migration:** voraussichtlich keine.
- **Tests:** Beispiel 2026 und 2027 gegen echtes ERiC, dazu Fehlbetrag, Gewinnverwendung, nicht gedeckter Fehlbetrag,
  Gründung; Gegenproben mit verfälschtem Ausgleichsposten; Einheitsbilanz bytegleich; Sperre „Unterschiede unter Einheitsbilanz“.
- **Fertig, wenn:** ERiC ohne Fehler prüft und eine Testübermittlung mit erfundenen Daten vom ELSTER-Server angenommen ist
  (**nur nach Freigabe**, mit Testmerker). Echtes Senden bleibt bis PR 9 gesperrt.
- **Offen:** die angenommene Testübermittlung. Sie ist für diesen PR ausdrücklich nicht freigegeben (Entscheidung 5);
  geprüft ist nur lokal mit ERiC, mit erfundenen Daten und ohne Netzwerk.
- **Festlegungen beim Umsetzen:**
  - `app/services/ebilanz_tax.py` holt Ergebnis, Unterschiede und Ausgleichsposten in einem Zug aus derselben Quelle wie KSt
    und GewSt (`tax_result`) und enthält die eigene Abstimmung. Sie läuft vor dem Festhalten und noch einmal vor dem Datensatz.
  - Der Standard folgt aus den Sätzen: Weicht am Anfang oder im Laufe des Jahres ein Konto ab, gilt „deutsches Steuerrecht“,
    auch wenn sich die Unterschiede in der Summe aufheben.
  - Mit Bilanzgewinn stehen Ergebnisverwendung und Bilanzgewinn handelsrechtlich, der Unterschied allein im
    Ausgleichsposten (Technischer Leitfaden 6.9, B.14.3.2.3.4.2).
  - Latente Steuern, Drohverluste und selbst geschaffene immaterielle Werte bucht der Benutzer im Steuerbuch aus. Bleibt ein
    Rest, sperrt die E-Bilanz und nennt Konto und Sachverhalt.
  - Prüfen und Senden über die Anwendung sind bis PR 9 gesperrt, auch als Testfall, wie bei KSt und GewSt.
  - Güter im Sammelposten bleiben nach einem Abgang bis zum letzten Jahr des Postens im Anlagenspiegel.
  - ERiC 44 lehnt die Taxonomie 6.9 für Wirtschaftsjahre ab 2027 ab, 6.10 folgt mit PR 14. Das Beispiel ist deshalb mit
    Beginn 2025 (Jahre 2025 und 2026) vollständig geprüft; für 2027 beanstandet ERiC allein den Zeitraum der Taxonomie.

### PR 9 – Festschreiben, Abschluss-Checkliste, Freigabe
- **Umfang:** Steuerbuch festschreiben (Hash je Satz, danach nur Storno); Integritätsprüfung; Checkliste in der
  Reihenfolge oben; Wiederöffnen eines Jahres nur ohne verbindliche Abgabe; Aufhebung der Sendesperre für vollständig
  abgestimmte Jahre; Verfahrensdokumentation und ADR-015 anpassen.
- **Migration:** Siegel, Zeitpunkt und Benutzer am Steuerbuch.
- **Tests:** verfälschte Zeile wird erkannt; kompletter Ablauf 2026 bis 2028 als Ende-zu-Ende-Test einschließlich Abschluss,
  E-Bilanz, KSt, GewSt und Prüferexport.
- **Fertig, wenn:** die Generalprobe auf einer lokalen Kopie der Daten ohne Senden vollständig aufgeht.
- **Offen, nicht freigegeben (Stand 30.12.2026):** die Generalprobe auf einer Kopie echter Daten, jede Übermittlung (auch mit
  Testmerker) und das Deployment. Geprüft ist nur mit erfundenen Daten.
- **Migration 0087:** `tax_ledger_closing`; Siegel und Storno-Verweis an `tax_adjustment`; Trigger auf SQLite und PostgreSQL.
- **Schnittstellen:** Steuern & Berichte → „Jahresabschluss“; `/api/v1/year-end-checklist`, `/tax-ledger/closing`, `/close`,
  `/reopen`, `/adjustments/<id>/reverse`; MCP `get_year_end_checklist`, `get_tax_ledger_closing`, `close_tax_ledger_year`,
  `reopen_tax_ledger_year`, `reverse_tax_adjustment`.
- **Festlegungen beim Umsetzen:**
  - Festschreiben und Wiederöffnen darf nur ein Administrator, mit Bestätigung und der Prüfsumme des gezeigten Stands. Im
    Chat ist immer der Knopf des Benutzers nötig.
  - Die Jahre werden der Reihe nach festgeschrieben. Zum Wiederöffnen eines Jahres müssen spätere Jahre zuerst
    geöffnet werden, und für keines davon darf etwas verbindlich abgegeben sein.
  - Wiederöffnen betrifft das Steuerbuch, nicht das Wirtschaftsjahr. Ein abgeschlossenes Wirtschaftsjahr lässt sich weiterhin
    nicht öffnen; Fehler im Hauptbuch werden im Folgejahr korrigiert.
  - Siegel werden nie entfernt. Ändert sich nach dem Öffnen ein Anlagewert, bildet das Programm Storno und neuen Satz.
  - Überleitungsrechnung, Steuerbilanz und Verzeichnis werden als PDF bei den Belegen abgelegt und lassen sich nicht ersetzen.
  - Die Checkliste sperrt selbst nichts. Schritte, die das Programm nicht beurteilen kann, stehen auf „selbst prüfen“.
  - Verbindliches Senden von E-Bilanz, KSt und GewSt verlangt über REST und MCP `confirmed: true`, auch beim Wiederholen.
    USt, ZM und Lohnsteuer sind davon unberührt.
  - Gesperrt bleiben auch Prüfung und Testfall, solange das Steuerbuch offen ist.
- **Grenzen des Tests 2026 bis 2028:** Die E-Bilanz gibt es mit Taxonomie 6.9 nur für 2026; 2027 und 2028 sind mit derselben
  Taxonomie nur gerechnet (6.10 folgt mit PR 14). KSt und GewSt lehnt das Programm ab 2026 mit klarer Meldung ab, bis ERiC 45
  da ist; die KSt-Erklärung selbst rechnet nur bis 2027. Der Weg bis zur verbindlichen Abgabe ist deshalb mit einem
  erfundenen Jahr 2025 und einem Ersatzprogramm statt ERiC geprüft.

### Danach, einzeln und ohne Termindruck
Diese Fälle sind bis dahin entweder als manueller Posten mit Rechtsgrundlage erfassbar oder gesperrt.

| PR | Inhalt | Nötig ab |
| --- | --- | --- |
| 10 | Rechenhilfen: Abzinsung von Rückstellungen, § 6a EStG aus Gutachten, selbst geschaffene immaterielle Werte, Fremdwährung | bei Bedarf |
| 11 | Hinweisbericht latente Steuern, freiwilliger Ansatz nach § 274 HGB | nach Klärung der Fachfrage |
| 12 | Handelsbilanz mit Überleitungsrechnung als zweite Übermittlungsform | bei Bedarf |
| 13 | Eigener DATEV-Stapel für Steueranpassungen; Kennziffern vorher an der DATEV-Formatbeschreibung prüfen (bisher nur „0 = unabhängig“ belegt) | bei Übergabe an eine Kanzlei |
| 14 | Taxonomie 6.10 | E-Bilanz 2027 |
| 15 | Anlagenverzeichnis und Verzeichnis nach § 5 Abs. 1 Satz 2 EStG elektronisch übermitteln (§ 52 Abs. 11 EStG) | Wirtschaftsjahre ab 2028 |
| 16 | Berichtigte E-Bilanz, abweichendes Wirtschaftsjahr, § 6b EStG, § 7 Abs. 2a EStG | bei Bedarf |

## Nebenbefunde (nicht Teil dieser Phase)
- **KSt-Satz:** Ab 2028 sinkt er jährlich um einen Punkt bis auf 10 % ab 2032 (§ 23 Abs. 1 KStG). In PR 7 behoben.
- **ERiC 45** für KSt und GewSt 2026, siehe Termine.

## Entscheidungen des Auftraggebers
1. **Architektur** nach ADR-016 und Reihenfolge der PRs: **freigegeben am 2026-12-29.** Die Punkte 3 bis 5 sind offen.
2. **Form der Übermittlung:** errechnete Steuerbilanz (Finanzamt sieht nur Steuerwerte, Überleitung liegt bereit) oder
   Handelsbilanz mit Überleitungsrechnung. **Entschieden am 2026-12-30: errechnete Steuerbilanz.**
3. **Abgabe 2026** mit oder ohne Steuerberatung. *Empfehlung: Bau auf den 02.08.2027 ausrichten, Fachfragen in jedem Fall
   vorher stellen.*
4. **Handelsrechtliche Nutzungsdauern** der digitalen Güter festlegen, sobald Frage 1 unten beantwortet ist.
5. **Testübermittlung** mit erfundenen Daten erlauben. Für PR 8 am 2026-12-30 ausdrücklich nicht freigegeben; offen.

Bereits begründete Einordnungen am Anlagegut, etwa als Peripherie mit dem Verfahren `digital`, werden übernommen und nicht
neu aufgerollt.

## Fragen an die Steuerberatung
**Vor dem Abschluss 2026 zu klären:**
1. Welche Nutzungsdauern gelten handelsrechtlich für Computer und Peripherie? Darf der Unterschied im
   Einzelfall als unwesentlich gelten?
2. Güter mit einem Jahr Nutzungsdauer aus abgeschlossenen Jahren: Muss die Handelsbilanz korrigiert werden, in laufender
   Rechnung oder gar nicht?
3. Sonderabschreibung neben degressiver AfA: Gilt nach fünf Jahren zwingend „Restwert durch Restnutzungsdauer“ (§ 7a Abs. 9
   EStG), oder darf degressiv weitergerechnet werden? Der Plan nimmt die erste Lesart.
4. Muss eine kleine GmbH für künftige Steuerlasten aus den Unterschieden eine Rückstellung nach § 249 HGB bilden? IDW und
   Bundessteuerberaterkammer sind verschiedener Ansicht.
5. Bestehen Bedenken gegen eine errechnete, nicht gebuchte Steuerbilanz mit Kontennachweis aus Hauptbuch und Steuerbuch?
6. Sind die Voraussetzungen des § 7g Abs. 6 EStG für die betroffenen Güter belegt, und welche Nachweise sollen vorliegen?

**Kann später geklärt werden:**

7. Darstellung des Abgangs, wenn die Restbuchwerte abweichen.
8. Abzinsung und Ansatz der Rückstellungen, falls solche Fälle auftreten.
9. AfA beweglicher Güter nach Teilwertabschreibung, außergewöhnlicher Abnutzung oder Zuschreibung: Gilt „Restwert durch
   Restnutzungsdauer“ ab dem Folgejahr? § 11c Abs. 2 EStDV regelt nur Gebäude.
