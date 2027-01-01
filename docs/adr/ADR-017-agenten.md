# ADR-017: Agenten mit Freigabe

- **Status:** Akzeptiert
- **Datum:** 2026-12-29
- **Entscheider:** OpenBuchhaltung Kernteam

## Kontext
Der KI-Chat beantwortet Fragen und bereitet einzelne Buchungen vor, aber nur, solange jemand davor sitzt. Regelmäßige
Durchsichten (Bankabgleich, Steueranmeldungen, Lohn, Monatsabschluss) laufen immer gleich ab und brauchen viele
Werkzeugaufrufe. Sie sollen ohne Gegenüber laufen, auch nach Zeitplan, und Gesellschaften sollen eigene Aufträge anlegen
können. Dabei darf die KI nichts unbeaufsichtigt in den Büchern ändern.

## Entscheidung
**Ein Agent ist ein Auftrag, kein eigenes Programm.** Er besteht aus Auftragstext, Fachgebieten (Werkzeuggruppen), der
Angabe, ob er Vorschläge machen darf, und optional einem Zeitplan. Er benutzt die Werkzeugschleife des KI-Chats und dieselben
MCP-Werkzeuge. Aufträge vordefinierter Agenten stehen im Code (`app/services/agent_catalog.py`), damit Verbesserungen mit
einem Update ankommen. Eine Gesellschaft kann sie um eigene Hinweise ergänzen oder als Vorlage kopieren.

**Lesen sofort, ändern nur nach Freigabe.**
- Lesende Werkzeuge laufen über die eigene REST-API mit einem Benutzerkontext, der auf die Rolle Prüfer und den Mandanten
  der Gesellschaft beschränkt ist. Das gilt auch, wenn ein globaler Administrator startet, denn den Bericht sehen alle
  Benutzer des Mandanten.
- Jeder schreibende Aufruf wird als Vorschlag gespeichert und nicht ausgeführt. Der Agent erfährt das und arbeitet weiter.
- Ausgeführt wird erst nach Freigabe durch einen Benutzer mit Schreibrecht, mit dessen Rechten und genau einmal. Ausführung
  und Ablehnung stehen im Audit-Protokoll.
- Es gilt die Sperrliste des KI-Chats: kein Senden an ELSTER, keine Benutzerverwaltung, keine Zugangsdaten. Agenten können
  keine Agenten starten oder freigeben, Obi auch nicht.

**Vorschläge müssen prüfbar sein.** IDs werden für die Anzeige in Klartext aufgelöst (Konto, Bankumsatz, offener Posten).
Verweist ein Aufruf auf etwas, das es in der Gesellschaft nicht gibt, wird er schon beim Vormerken zurückgewiesen. Jeder
Vorschlag trägt eine Begründung. Ein neuer fertiger Lauf ersetzt offene Vorschläge des vorigen; abgelehnte wiederholt der
Agent nicht.

**Das Programm liefert und prüft die Fakten, das Modell urteilt und erklärt** (Ergänzung vom 2026-12-30). Läufe mit echten
Modellen zeigten Rechenfehler, erfundene oder interne Nummern in Berichten und plausibel klingende, aber falsche Vorschläge.
Genauere Anweisungen halfen nur teilweise. Deshalb:
- **Bericht mit Verweisen.** Der Agent gibt den Bericht über das Werkzeug `submit_report` ab und nennt Datensätze nur als Art
  und ID. Nummer, Datum, Partner, Betrag und Link setzt das Programm ein. Unbekannte Verweise gehen zweimal zurück, danach
  steht im Bericht, dass sie sich nicht auflösen ließen. Werkzeugnamen im Text ersetzt das Programm durch ihren
  Anzeigenamen, wegen interner Nummern und Feldnamen geht der Bericht einmal zurück. Gespeichert wird Markdown.
- **Prüfung beim Vorschlag** (`app/services/proposal_checks.py`). Fällt dem Programm etwas auf, wird der Vorschlag zuerst mit
  Hinweis zurückgegeben. Reicht der Agent ihn unverändert noch einmal ein, wird er vorgemerkt, der Freigebende sieht den
  Hinweis und muss den Vorschlag einzeln anhaken. Die Prüfungen sperren nichts, denn sie sind Anhaltspunkte. Sie rechnen
  beim Anzeigen neu und zeigen so auch überholte Vorschläge.
- **Rechnen im Programm.** Fristen (`tax_deadlines`) und Liquidität (`liquidity`) sind normale Funktionen mit Seite, REST und
  MCP. Agenten rufen sie auf; die fertige Übersicht setzt das Programm ein, bei der Liquiditätsvorschau immer.

**Das Programm zählt, was der Agent gelesen hat** (Ergänzung vom 2027-01-01). Werkzeugergebnisse werden ab 20.000 Zeichen
gekürzt. In einem echten Lauf sah der Agent so nur einen Bruchteil der Buchungen, wiederholte dieselbe Abfrage und berichtete
trotzdem über den ganzen Zeitraum. Deshalb:
- **Abdeckung** (`app/services/agent_coverage.py`). Zu jeder Liste merkt sich das Programm, wie viele Datensätze vollständig
  beim Modell ankamen und wie viele es gibt. Fehlt etwas, geht der Bericht einmal zurück. Liest der Agent den Rest nicht,
  setzt das Programm den Hinweis selbst an den Anfang des Berichts. Listen zum Nachschlagen (Konten, Partner) zählen nicht.
- **Seiten, die ankommen.** `list_journal_entries` blättert mit `offset` und hat eine kompakte Form, deren Seiten unter der
  Grenze bleiben. Eine wiederholte gekürzte Abfrage beantwortet das Programm nur mit dem Hinweis aufs Weiterblättern.
- **Buchungsprüfung im Programm** (`app/services/booking_review.py`). Doppelbuchungen, fehlende Belege, Partner im Ausland
  und Stornos sind Vergleiche über alle Buchungen und damit Rechenarbeit. Auch dafür gibt es Seite, REST und MCP; im Bericht
  des Agenten `buchungspruefung` stehen die Ergebnisse immer.
- **Erledigtes nur bei hartem Bezug** (`app/services/booking_review.py`). Ein Treffer gilt nur als erledigt, wenn eine
  Buchung die andere mit ihrer Nummer nennt und Konten und Beträge passen: § 13b gesammelt nachgeholt, Umbuchung zwischen
  Anlagekonten mit Beleg an der Zugangsbuchung, Nachholbuchung mit Belegen an allen Einkäufen. Ähnliche Beträge oder Texte reichen nicht. Nachgeholte Einkäufe bleiben in
  einer eigenen Liste sichtbar, denn das Programm prüft weder den Voranmeldungszeitraum noch die Rechnung. Aus demselben
  Grund nennt es den Nachfolger eines stornierten Anlageguts nur, wenn es genau einen gibt.
- **Steuerhinweise behaupten nur, was aus den Daten folgt.** Ob deutsche Vorsteuer eines ausländischen Anbieters abziehbar
  ist, hängt an der Rechnung (§ 15 Abs. 1 Satz 1 Nr. 1 UStG, Abschnitt 15.2 Abs. 1 UStAE) und daran, ob die Lieferung
  überhaupt ein Fernverkauf an einen Erwerber nach § 3c Abs. 1 Satz 3 UStG war. Die Prüfung sagt deshalb, worauf zu achten
  ist, und spricht kein Abzugsverbot aus.

**Zeitplan im eigenen Dienst.** `flask agents --loop` (Compose-Dienst `agents`) prüft jede Minute, was fällig ist. Ein
geplanter Lauf nutzt den KI-Zugang des Benutzers, der den Zeitplan eingestellt hat. Verliert dieser Benutzer das
Schreibrecht, den Mandanten oder sein Konto, endet der Lauf mit Fehler und der Zeitplan wird ausgeschaltet. Verpasste Termine
werden einmal nachgeholt, nicht einzeln.

## Konsequenzen
- Positiv: neue Agenten brauchen keinen Code; jede neue Fachfunktion mit MCP-Werkzeug steht Agenten sofort offen.
- Positiv: ein untergeschobener Text in einem Beleg kann höchstens einen falschen Vorschlag auslösen, keine Buchung.
- Negativ: Qualität und Dauer hängen vom Modell ab. Grenzen je Lauf: `AGENT_MAX_TOOL_CALLS` Werkzeugaufrufe (Standard 40),
  50 Vorschläge und 240.000 Zeichen Werkzeugergebnisse.
- Negativ: ein Lauf endet mit dem Prozess. Bleibt das Lebenszeichen aus, gilt er als fehlgeschlagen.
- Negativ: die Prüfungen erkennen nur, wofür es eine Regel gibt. Freigeben bleibt eine Entscheidung mit Blick auf den Beleg.
- Negativ: die Abdeckung zählt, was beim Modell ankam, nicht, was es davon beachtet hat.
- Offen: Push-Nachricht nach einem geplanten Lauf.
- Offen: Vorschläge bestimmter Art ohne Freigabe ausführen. Das bräuchte eine eigene Entscheidung.

## Alternativen
- **Agenten dürfen selbst buchen.** Verworfen: Fehler fielen erst im Abschluss auf und wären nur per Storno zu beheben.
- **Den Lauf beim ersten schreibenden Aufruf anhalten, wie im Chat.** Verworfen: unbeaufsichtigt bliebe jeder Lauf nach dem
  ersten Vorschlag stehen.
- **Werkzeuge externer MCP-Server für Agenten.** Vorerst verworfen: Ein unbeaufsichtigter Lauf soll fremde Texte und
  persönliche Zugänge nicht zusammenbringen.
- **Vordefinierte Aufträge in der Datenbank.** Verworfen: Verbesserungen kämen bei bestehenden Gesellschaften nicht an.
