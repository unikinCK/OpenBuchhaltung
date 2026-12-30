# ADR-016: Getrennte Handels- und Steuerbilanz

- **Status:** Akzeptiert (Architektur und Reihenfolge der PRs, 2026-12-29)
- **Datum:** 2026-12-29
- **Entscheider:** OpenBuchhaltung Kernteam

Umsetzung, PR-Schnitt, Beispielrechnung und offene Fragen: [Phase 11](../tasks/phase-11-handels-und-steuerbilanz.md).

## Kontext
OpenBuchhaltung führt je Gesellschaft eine Bilanz, die zugleich Steuerbilanz ist (Einheitsbilanz, ADR-015). Das reicht
nicht, sobald das Steuerrecht einen anderen Wert vorschreibt oder erlaubt als das Handelsrecht. Alle Rechtsquellen wurden
am 29.12.2026 im Wortlaut gelesen, soweit nicht anders vermerkt.

**Die Bilanzen können auseinanderlaufen, teils müssen sie es.**
- Ausgangspunkt der Steuerbilanz ist die Handelsbilanz. Ein steuerliches Wahlrecht darf davon abweichen
  ([§ 5 Abs. 1 Satz 1 EStG](https://www.gesetze-im-internet.de/estg/__5.html)), auch wenn es handelsrechtlich keine
  Entsprechung gibt ([BMF 12.03.2010](https://esth.bundesfinanzministerium.de/esth/2024/C-Anhaenge/Anhang-09/III/inhalt.html),
  Rn. 13 bis 18).
- Handelsrechtlich wird planmäßig über die voraussichtliche Nutzung abgeschrieben. Außerplanmäßig ist nur eine
  voraussichtlich dauernde Wertminderung ([§ 253 Abs. 3 HGB](https://www.gesetze-im-internet.de/hgb/__253.html)). Eine
  Sonderabschreibung nach § 7g Abs. 5 EStG ist keine Wertminderung und hat in der Handelsbilanz keinen Platz.
- Steuerlich ist neben degressiver AfA eine außergewöhnliche Abschreibung sogar verboten
  ([§ 7 Abs. 2 Satz 4 EStG](https://www.gesetze-im-internet.de/estg/__7.html)), die Sonderabschreibung dagegen erlaubt
  ([§ 7g Abs. 5 EStG](https://www.gesetze-im-internet.de/estg/__7g.html)). Wer sie als „außerplanmäßig“ bucht,
  bezeichnet sie also in beiden Rechtskreisen falsch.
- Für Computerhardware und Software darf steuerlich ein Jahr Nutzungsdauer angesetzt werden. Das ist ausdrücklich **kein**
  Wahlrecht nach § 5 Abs. 1 EStG ([BMF 22.02.2022](https://betriebs-berater.ruw.de/news/media/2/BMF-22.2.22-15571.pdf),
  Rz. 1 und 1.1); abweichende Nutzungsdauern in der Handelsbilanz sind möglich
  ([BMF an die Verbände, 26.04.2022](https://wts.com/wts.de/publications/wts-tax-weekly/anhange/2022/2022_15_03_Antwortschreiben-mit-Datum-vom-26042022.pdf)).
  Das IDW hält ein Jahr für die Handelsbilanz grundsätzlich nicht für zulässig
  ([NWB, Zitat des IDW](https://www.nwb-experten-blog.de/?p=18091); den IDW-Text selbst haben wir nicht gelesen).

**Ohne Verzeichnis kein Wahlrecht.** Abweichende Wirtschaftsgüter gehören in ein laufend geführtes Verzeichnis mit
Anschaffungstag, Kosten, Vorschrift und Abschreibungen (§ 5 Abs. 1 Satz 2 und 3 EStG). Fehlt es oder ist es
unvollständig, rechnet das Finanzamt, als wäre das Wahlrecht nicht ausgeübt. Es genügt, das Anlagenverzeichnis zu
ergänzen, auch noch beim Erstellen der Steuererklärung (BMF 2010, Rn. 19 bis 21). Für Sonderabschreibungen und degressive
AfA verlangt [§ 7a Abs. 8 EStG](https://www.gesetze-im-internet.de/estg/__7a.html) zusätzlich Nutzungsdauer und jährliche
Beträge.

**Zwei Wege zum Finanzamt** ([§ 5b Abs. 1 EStG](https://www.gesetze-im-internet.de/estg/__5b.html),
[§ 60 Abs. 2 EStDV](https://www.gesetze-im-internet.de/estdv_1955/__60.html)): Handelsbilanz mit Überleitungsrechnung oder
eine eigene Steuerbilanz. Diese muss nicht gebucht sein: Laut den FAQ der Finanzverwaltung zur E-Bilanz (Januar 2026,
Abschnitt „Steuerbilanz“) geht die Verwaltung zwar grundsätzlich davon aus, technisch darf sie aber aus der gebuchten
Handelsbilanz über eine interne Überleitung errechnet werden, dann samt steuerlicher Gewinn- und Verlustrechnung.

**Was der heutige Code dafür nicht kann:** ein Abschreibungsverfahren je Anlagegut; keine Sonderabschreibung, keine Kürzung
nach § 7g Abs. 2, keine Zuschreibung; die lineare AfA rechnet nach einer Sonderabschreibung dauerhaft von den
Anschaffungskosten statt nach dem Begünstigungszeitraum von Restwert und Restnutzungsdauer (§ 7a Abs. 9 EStG); die E-Bilanz
lehnt `separate_tax_balance` ab; bei KSt und GewSt ist ein abweichender Gewinn nur eine Warnung.

## Entscheidung

### 1. Das Hauptbuch bleibt Handelsbilanz, ein Steuerbuch hält nur die Unterschiede
Das **Steuerbuch** besteht aus eigenen Tabellen. Jeder Satz ist doppisch (Soll gleich Haben), benutzt die Konten der
Gesellschaft, nennt Wirtschaftsjahr, Rechtsgrundlage und Begründung und enthält nur den Unterschied zur Handelsbilanz.

> Steuerbilanzwert eines Kontos = Saldo im Hauptbuch + Summe seiner Sätze im Steuerbuch

- `journal_entry` und `journal_entry_line` bleiben unverändert: kein Kennzeichen, keine neue Hashversion, keine geänderte
  Abfrage. Summen- und Saldenliste, Bilanz, GuV, Kontoblatt, Konsolidierung, Controlling, Kontenabstimmung und
  Offenlegung zeigen weiterhin allein die Handelsbilanz.
- Bilanzkonten im Steuerbuch summieren sich über die Jahre von selbst. Erfolgskonten zählen nur in ihrem Jahr. Ein eigener
  Saldovortrag ist nicht nötig, vergessen kann man ihn auch nicht.

### 2. Der steuerliche Ausgleichsposten wird gerechnet, nie gebucht
Er hält die Steuerbilanz im Gleichgewicht und trennt Altes von Neuem:
- *Letzter Stichtag* = Eröffnungsunterschied + alle Ergebnisunterschiede früherer Jahre
- *Laufendes Jahr* = Ergebnis laut Steuerbilanz − Jahresüberschuss laut Handelsbilanz

Gezeichnetes Kapital, Rücklagen und Ergebnisverwendung bleiben handelsrechtlich. Steuerliches Eigenkapital =
handelsrechtliches Eigenkapital + Ausgleichsposten.

### 3. Anlagegüter: steuerliche Werte vollständig führen, Unterschied ableiten
`fixed_asset` und `depreciation_entry` bleiben die handelsrechtliche Seite. Daneben kommen je Gut höchstens eine
**steuerliche Bewertung** (Verfahren, Nutzungsdauer, Satz, Bemessungsgrundlage, Rechtsgrundlage, Begründung) und
**steuerliche Bewegungen** je Wirtschaftsjahr mit eigener Art:

| Art | Vorschrift | Handelsbilanz |
| --- | --- | --- |
| planmäßig (linear, degressiv, Leistung, digital, GWG, Sammelposten) | § 7 Abs. 1 und 2, § 6 Abs. 2 und 2a EStG | eigener Plan |
| Sonderabschreibung | § 7g Abs. 5 EStG | nicht zulässig |
| Kürzung der Anschaffungskosten | § 7g Abs. 2 Satz 3 EStG | nicht zulässig |
| außergewöhnliche Abnutzung (nicht bei degressiver AfA), Teilwert | § 7 Abs. 1 Satz 7, § 6 Abs. 1 Nr. 1 EStG | eigene Prüfung nach § 253 HGB |
| Zuschreibung, Abgang | § 6 Abs. 1 Nr. 1 Satz 4 EStG | eigener Wert nach § 253 Abs. 5 HGB |

- Ohne steuerliche Bewertung gilt der handelsrechtliche Wert auch steuerlich.
- Der Satz im Steuerbuch entsteht aus der Differenz beider Buchwerte. Ändert sich eine Seite, bevor das Jahr
  festgeschrieben ist, wird er neu gebildet; passt er nicht mehr, sperren alle Auswertungen und Meldungen.
- Das Verzeichnis nach § 5 Abs. 1 Satz 2 und § 7a Abs. 8 EStG ist ein Bericht aus diesen Daten. `digital` steht dort in
  einem eigenen Abschnitt „abweichende Nutzungsdauer“, weil es kein Wahlrecht ist. Begründungen am Anlagegut werden
  wörtlich übernommen; das Programm bewertet eine getroffene Einordnung nicht neu.

### 4. Andere Abweichungen über Sätze mit Rechtsgrundlage
Ein fester Katalog nennt je Sachverhalt Vorschrift, erlaubte Kontoarten und ob er sich umkehrt: Drohverluste (§ 5 Abs. 4a
EStG), Bewertung und Abzinsung von Rückstellungen (§ 6 Abs. 1 Nr. 3a EStG, § 253 Abs. 2 HGB), Pensionen (§ 6a EStG), selbst
geschaffene immaterielle Werte (§ 5 Abs. 2 EStG, § 248 Abs. 2 HGB), Fremdwährung (§ 256a HGB), latente Steuern (§ 274 HGB),
Rechnungsabgrenzung (§ 5 Abs. 5 EStG), Eröffnungsunterschied, sonstiger Posten mit Pflichtbegründung. Zunächst gibt der
Benutzer den steuerlichen Wert ein; Rechenhilfen folgen später.

### 5. Außerbilanzielles gehört nicht ins Steuerbuch
Investitionsabzugsbetrag und seine Hinzurechnung (§ 7g Abs. 1 und 2 Satz 1 EStG), nicht abziehbare Ausgaben, Steuern vom
Einkommen, steuerfreie Erträge und Verlustabzug ändern keinen Bilanzwert. Sie bleiben in der Steuererklärung. Das
Steuerbuch lehnt sie mit einem Hinweis dorthin ab. Nur die *Kürzung* nach § 7g Abs. 2 Satz 3 ist innerbilanziell; sie
verlangt eine Hinzurechnung in mindestens gleicher Höhe, sonst wird sie abgelehnt.

### 6. Eine Zahl für alle Steuermeldungen
Eine Funktion liefert den Jahresüberschuss laut Steuerbilanz. E-Bilanz, Körperschaft- und Gewerbesteuer sowie die
Berechnung der Steuerrückstellung lesen ihn von dort. Der Vordruck verlangt genau diesen Wert („bei Handelsbilanz: nach
Berücksichtigung der Überleitungsrechnung“, KSt 2025, Kennzahl E8002001). Jede Fassung merkt sich eine Prüfsumme über
Hauptbuchsalden und Steuerbuch; weicht sie beim Senden ab, wird nicht gesendet. Gibt es Unterschiede, wird aus der Warnung
„Ergebnis weicht ab“ eine Sperre.

### 7. E-Bilanz zuerst als errechnete Steuerbilanz
Bestehen Unterschiede, meldet OpenBuchhaltung den Standard „deutsches Steuerrecht“ mit steuerlichen Werten in Bilanz, GuV,
Betriebsvermögensvergleich, Anlagenspiegel und Kontennachweis (Saldo je Konto = Hauptbuch + Steuerbuch) sowie dem
Ausgleichsposten. Sind alle Unterschiede null, bleibt es bei der Einheitsbilanz. Welcher Standard gilt, entscheidet das
Programm; ERiC prüft es nicht (siehe Machbarkeitsprobe).

Die interne Überleitungsrechnung ist als Bericht immer verfügbar. Handelsbilanz **mit** Überleitungsrechnung im Datensatz
ist ein späterer zusätzlicher Weg auf denselben Daten.

### 8. Festschreiben und prüfen
- Das Steuerbuch ist Teil der Buchführung (BMF 2010, Rn. 19) und unterliegt denselben Regeln: Anlegen, Ändern und Löschen
  offener Sätze stehen in der bestehenden Audit-Hashkette.
- „Steuerbuch festschreiben“ setzt ein abgeschlossenes Wirtschaftsjahr voraus und versiegelt jeden Satz mit einem Hash.
  Danach gibt es nur Storno und Neuanlage, nach verbindlicher Abgabe zunächst keine Änderung mehr.
- Eine zweite Tabelle (`tax_ledger_closing`) hält je Festschreiben den ganzen Stand fest: Sätze mit Hash, Bewegungen der
  Anlagen, Ergebnis, Prüfsumme und abgelegte Berichte. So fallen auch gelöschte und untergeschobene Sätze auf.
  Datenbank-Trigger verhindern Änderungen an Siegeln, Sätzen, Zeilen und Festschreibungen.
- **Wiederöffnen** hebt nur die Sperre des Jahres auf, nie ein Siegel. Es verlangt Administrator, Begründung und
  Bestätigung und geht nicht, sobald für dieses oder ein späteres Jahr etwas verbindlich abgegeben ist. Das Wirtschaftsjahr
  im Hauptbuch bleibt abgeschlossen.
- **Eine Freigabe für alle Meldungen:** E-Bilanz, KSt und GewSt fragen dieselbe Funktion. Sie gibt nur frei, wenn das
  Steuerbuch festgeschrieben ist, alle Siegel bis zu diesem Jahr stimmen und die Prüfsumme der Fassung die des
  Festschreibens ist. Die übrigen Sperren (Hinweise, Bestätigung, neueste Fassung, abgeschlossenes Jahr, ERiC-Grenzen) gelten
  zusätzlich. Verbindliches Senden dieser drei Meldungen verlangt auch über REST und MCP eine ausdrückliche Bestätigung.
- **Anlagegüter nach dem Festschreiben:** Weder steuerliche Werte noch Stammdaten dürfen ein festgeschriebenes Jahr ändern.
  Eigene steuerliche Werte lassen sich noch nachtragen, wenn beide Bilanzen dort gleich waren (etwa für den Abgang eines
  Sammelpostens); das Jahr bekommt dann nur den Vermerk ohne Satz.
- Die Integritätsprüfung und der Prüferexport umfassen die neuen Tabellen ab dem ersten PR.

### 9. Aus bis zur bewussten Einschaltung
Die Trennung wird je Gesellschaft ab einem Wirtschaftsjahr eingeschaltet und gilt dann auch für alle Folgejahre, denn die
Unterschiede wirken fort. Abschalten geht erst, wenn alle Unterschiede null sind. Ohne Einschaltung rechnet jede Funktion
wie heute; Regressionstests vergleichen Berichte, Exporte und Datensätze Byte für Byte. Bis E-Bilanz, KSt, GewSt und die
Schätzung der Ertragsteuern die Unterschiede beherrschen, lehnen sie ein Jahr mit Steuerbuch ab, statt einen falschen
Wert zu melden.

## Machbarkeitsprobe (29.12.2026)
Mit erfundenen Werten, lokal und ohne Senden, ERiC 44.3.6:
- Eigene Steuerbilanz und Handelsbilanz mit Überleitung bestehen die Prüfung in je drei Fällen (Anlagen mit
  Sonderabschreibung und Kürzung nach § 7g, Rückstellung mit Unterschied aus dem Vorjahr, Ergebnisverwendung), jeweils mit
  Taxonomie 6.8 und 6.9: zwölf Datensätze.
- Falscher Ausgleichsposten, falscher Überleitungsbetrag, fehlende Überleitung und Überleitung unter „deutsches Steuerrecht“
  werden zurückgewiesen.
- **Nicht** zurückgewiesen wird eine Einheitsbilanz mit Ausgleichsposten. Diese Sperre muss OpenBuchhaltung selbst setzen.

Offen ist die Annahme durch den ELSTER-Server. Eine Testübermittlung war im E-Bilanz-PR vorgesehen, ist aber noch nicht
freigegeben (Stand 30.12.2026).

## Konsequenzen
- **Positiv:**
  - Gebuchtes und Festgeschriebenes bleibt unberührt; wer bei der Einheitsbilanz bleibt, merkt nichts.
  - Unterschiede, Umkehr und Ausgleichsposten sind jederzeit bis zum einzelnen Gut erklärbar.
  - Bilanz-Logik der E-Bilanz (Zuordnung, Summen, Abstimmung) wird weiterverwendet, nur die Eingangswerte ändern sich.
- **Negativ:**
  - Zwei Abschreibungspläne je abweichendem Gut, mehr Pflege und eine feste Reihenfolge beim Abschluss.
  - Der Kontennachweis zeigt Steuerbilanzsalden, die so nicht im Hauptbuch stehen. Die Überleitung muss bereitliegen.
  - Für den DATEV-Export ist ein eigener Weg nötig; der normale Buchungsstapel enthält bewusst nur die Handelsbilanz.
- **Grenzen des ersten Ausbaus:** Kapitalgesellschaften, Kalenderjahr als Wirtschaftsjahr (der Abschreibungsplan rechnet
  heute nach Kalenderjahren), keine Organschaft, keine Rücklage nach § 6b EStG, keine berichtigte E-Bilanz. Nicht
  unterstützte Fälle werden abgelehnt.
- **Latente Steuern:** Kleine Kapitalgesellschaften sind von § 274 HGB befreit
  ([§ 274a Nr. 4 HGB](https://www.gesetze-im-internet.de/hgb/__274a.html)). Ob sie für künftige Steuerlasten trotzdem eine
  Rückstellung nach § 249 HGB bilden müssen, ist zwischen IDW und Bundessteuerberaterkammer
  [umstritten](https://www.iww.de/mbp/steuern-und-bilanzierung-aktuell/bilanzierung-passive-latente-steuern-als-rueckstellungen-unterschiedliche-vorgaben-fuer-wp-und-stb-f62488).
  Das Programm zeigt den Betrag, entscheidet aber nicht.
- **Offene Punkte:** Fachfragen und Entscheidungen stehen im [Phasenplan](../tasks/phase-11-handels-und-steuerbilanz.md).
- ADR-015 ist in Punkt 1 (Umfang) und Punkt 8 (Sperren) angepasst.

## Alternativen
- **Paralleles Hauptbuch je Rechtskreis** (jede Buchung doppelt oder mit Bereich „gemeinsam/Handels-/Steuerrecht“): in großen
  Systemen üblich. Hier müsste jede Abfrage den Bereich kennen; eine vergessene Bedingung liefert unbemerkt falsche Zahlen.
  Buchungen bräuchten eine neue Hashversion, Exporte und Jahresabschluss eine zweite Ausführung. Verworfen, weil der
  Nutzen gegenüber einem Buch der Unterschiede fehlt.
- **Steuerbuchungen mit Kennzeichen im Hauptbuch:** wirkt klein, hat aber dieselben Nachteile und vermischt
  Handelsbilanz und Steuerwerte in der festgeschriebenen Buchführung. Verworfen.
- **Nur eine Überleitungsliste am Jahresende** (Beträge je Position ohne Anlagewerte): schnell gebaut, aber ohne Verzeichnis,
  Umkehr und Folgejahre. Der Fehler zeigte sich erst im zweiten Jahr. Verworfen.
- **Nur den Gewinn in KSt und GewSt ändern** (heute möglich): passt nicht zur E-Bilanz. Verworfen.
- **Vollständige zweite Buchführung mit eigenem Mandanten:** doppelte Arbeit, keine Abstimmung. Verworfen.
- **E-Bilanz zuerst als Handelsbilanz mit Überleitungsrechnung:** ebenso zulässig und mit ERiC machbar. Sie legt dem Finanzamt
  die Handelsbilanz und jeden Unterschied offen, braucht aber zusätzliche Überleitungssätze für jede Ober- und Unterposition
  und den Anlagenspiegel in drei Fassungen. Zurückgestellt, nicht verworfen.
