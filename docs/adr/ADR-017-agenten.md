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
- Offen: Push-Nachricht nach einem geplanten Lauf.
- Offen: Vorschläge bestimmter Art ohne Freigabe ausführen. Das bräuchte eine eigene Entscheidung.

## Alternativen
- **Agenten dürfen selbst buchen.** Verworfen: Fehler fielen erst im Abschluss auf und wären nur per Storno zu beheben.
- **Den Lauf beim ersten schreibenden Aufruf anhalten, wie im Chat.** Verworfen: unbeaufsichtigt bliebe jeder Lauf nach dem
  ersten Vorschlag stehen.
- **Werkzeuge externer MCP-Server für Agenten.** Vorerst verworfen: Ein unbeaufsichtigter Lauf soll fremde Texte und
  persönliche Zugänge nicht zusammenbringen.
- **Vordefinierte Aufträge in der Datenbank.** Verworfen: Verbesserungen kämen bei bestehenden Gesellschaften nicht an.
