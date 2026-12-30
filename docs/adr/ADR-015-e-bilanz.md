# ADR-015: E-Bilanz nach § 5b EStG

- **Status:** Angenommen; Punkt 1 (Umfang) durch [ADR-016](ADR-016-handels-und-steuerbilanz.md) erweitert
- **Datum:** 2026-12-23
- **Entscheider:** OpenBuchhaltung Kernteam

## Kontext
Wer bilanziert, übermittelt Bilanz und Gewinn- und Verlustrechnung elektronisch als E-Bilanz (§ 5b EStG). Der Datensatz
ist ein XBRL-Dokument nach der HGB-Taxonomie, übertragen über ERiC (Verfahren `ElsterBilanz`, Datenart `Bilanz`).

- Taxonomie 6.8 gilt für Wirtschaftsjahre mit Beginn 2025 (BMF vom 27.05.2024), 6.9 für Beginn 2026 (BMF vom 10.06.2025),
  6.10 für Beginn 2027 (BMF vom 08.06.2026). Für 6.10 nimmt ERiC 44 keine Echtfälle an.
- Kontennachweise mit Salden sind für Wirtschaftsjahre nach dem 31.12.2024 Pflicht, Anhang, Lagebericht, Prüfungsbericht
  und Anlagenverzeichnis erst nach dem 31.12.2027 (§ 52 Abs. 11 EStG). Der Anlagenspiegel (brutto) ist schon länger
  Pflicht; ERiC verlangt ihn auch ohne Anlagevermögen.
- Die Taxonomie trägt den Vermerk „XBRL Deutschland e. V., alle Rechte vorbehalten“; eine ausdrückliche Erlaubnis zur
  Weitergabe haben wir nicht gefunden. Der DATEV-Kontenrahmen ist ebenfalls geschützt.

## Entscheidung
1. **Umfang:** GmbH, UG, AG und SE mit Einheitsbilanz (`HAOE`) oder errechneter Steuerbilanz (`AO`, ADR-016), Kerntaxonomie, Gesamtkostenverfahren, SKR03 oder SKR04.
   Andere Fälle fragt das Formular ab (`special_cases`) und lehnt sie ab: abweichende Steuerbilanz ohne Steuerbuch, Umsatzkostenverfahren,
   Branchentaxonomien, Konzern, Organschaft, Liquidation, § 1a KStG und andere.
2. **Keine Taxonomie im Repo.** `data/ebilanz/positionen.csv` enthält technische Positionsnamen, Summenbezug und
   Pflichtkennzeichen mit eigenen Bezeichnungen, `data/ebilanz/kontenzuordnung.csv` die eigene Zuordnung von
   Nummernbereichen. Schemas, Leitfäden und amtliche Beispiele bleiben außerhalb.
3. **Zuordnung nach Nummer und Kontoart, nie nach Kontonamen.** Jeder Bereich nennt je Saldoseite eine unterste Position
   oder den Grund, warum es keine gibt. Je Gesellschaft lässt sich jedes Konto und jede Seite überschreiben
   (`e_balance_account_position`). Konten mit Saldo ohne Position blockieren und werden einzeln genannt.
4. **Saldoabhängige Positionen:** Die Bank wechselt je Konto die Bilanzseite. Umsatzsteuerkonten werden zu einem Betrag
   zusammengefasst; der Kontennachweis zeigt sie einzeln.
5. **Cent-genaue Abstimmung.** Bilanzsumme und Jahresergebnis der E-Bilanz werden mit Bilanz und GuV der Auswertungen
   verglichen. Erklärt sind nur Seitenwechsel, Fehlbetrag und Ergebnisverwendung; jeder Rest blockiert. Der
   Betriebsvermögensvergleich muss aufgehen; dafür gibt der Benutzer Eigenkapital des Vorjahres, Ausschüttungen und
   Einlagen an, soweit die Buchhaltung sie nicht hergibt.
6. **Ergebnisverwendung** wird gemeldet, sobald Konten der Ergebnisverwendung bebucht sind; die Bilanz weist dann den
   Bilanzgewinn aus. Ein durch Eigenkapital nicht gedeckter Fehlbetrag steht auf der Aktivseite.
7. **Anlagenspiegel** aus der Anlagenbuchhaltung, sonst aus den Kontobewegungen, vom Benutzer änderbar. Buchwerte müssen
   zur Bilanz passen. Weicht die Abschreibung von der GuV ab, ist das ein Hinweis.
8. **Fassungen und Sperren** wie bei den Steuererklärungen (`e_balance_sheet`, ADR-011). Verbindlich senden geht erst, wenn
   das Wirtschaftsjahr abgeschlossen ist, und nur mit der neuesten Fassung und unveränderten Büchern. In Jahren mit
   Steuerbuch (ADR-016) muss es zusätzlich festgeschrieben und unversehrt sein, auch für Prüfung und Testfall.
9. **Fehlende Mussfelder** werden als NIL gemeldet. Bis 6.8 verlangt ERiC auch leere Felder fremder Rechtsformen und
   Verfahren; sie stehen in der Positionsliste nur für diese Version.
10. **Testübermittlung** nur mit Testmerker `700000004` im TransferHeader (ERiC-Entwicklerhandbuch 6.5.5). Für den
    XBRL-Teil nennen die Unterlagen keine Testkennzeichnung.

## Konsequenzen
- Positiv: Ein Datensatz je Kontenrahmen und Taxonomie ist mit dem echten ERiC geprüft: Gewinn, Verlust mit Bank im Minus,
  Fehlbetrag, Anlagevermögen, Ergebnisverwendung, Gründung, Folgejahr und jeder Nummernbereich auf beiden Seiten. Zwei
  Datensätze mit erfundenen Daten, Testzertifikat und Testmerker (6.8 und 6.9) hat der ELSTER-Server am 23.12.2026
  angenommen (macOS-Bibliothek).
- Negativ: Jede neue Taxonomie verlangt eine neue Positionsliste und eine Prüfung der Zuordnung.
- Fachliche Annahmen, vom Steuerberater zu bestätigen:
  - Nummern zwischen zwei DATEV-Konten erben den Bereich davor.
  - Umsatzsteuer steht saldiert auf einer Seite.
  - Debitoren mit Habensaldo und Kreditoren mit Sollsaldo erkennt OpenBuchhaltung nur je Sachkonto, nicht je Partner.
  - Geringwertige Wirtschaftsgüter stehen im Anlagenspiegel ohne fiktiven Abgang.
  - Beim Anlagenabgang bucht OpenBuchhaltung den Restbuchwert auf das Abschreibungskonto; er steht damit in der E-Bilanz
    unter den Abschreibungen, der Anlagenspiegel zeigt ihn als Abgang.
  - Ohne Buchungen vor dem Wirtschaftsjahr gelten Buchungen seines ersten Tages als Eröffnungsbilanz, außer im
    Gründungsjahr.
- Offene Punkte: Eröffnungsbilanz als eigene Meldung, berichtigte E-Bilanz, Überleitungsrechnung, Taxonomie 6.10 (Wirtschaftsjahre ab 2027), Anhang und Anlagenverzeichnis ab 2028.

## Alternativen
- **Taxonomie-Schemas einbinden und zur Laufzeit auswerten:** immer aktuell, aber ohne geklärte Weitergabe nicht im Repo
  möglich. Verworfen.
- **Nicht zugeordnete Konten auf Auffangpositionen buchen:** Der Datensatz ginge durch, wäre aber geraten. Verworfen.
