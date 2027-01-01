# ADR-018: Belegpostfach – Belege per IMAP übernehmen

- **Status:** Angenommen
- **Datum:** 2027-01-01
- **Entscheider:** OpenBuchhaltung Kernteam

## Kontext
Die meisten Eingangsrechnungen kommen per E-Mail. Heute muss sie jemand herunterladen und hochladen,
oder Obi holt sie über einen externen Mail-MCP-Server, den der Betreiber getrennt betreibt. Ein
eigener Abruf fehlt. Auch Zahlungsavise (ADR-012) sollen später aus einem Postfach kommen.

Alles in einer E-Mail stammt von Fremden: Absender lassen sich fälschen, Anhänge können beliebig groß
oder falsch benannt sein, Texte können sich an eine KI richten.

## Entscheidung
1. **Eigener IMAP-Abruf in OpenBuchhaltung.** Er braucht weder KI noch MCP-Server. Der Weg über einen
   externen MCP-Server für Obi bleibt daneben möglich.
2. **Ein Ordner je Gesellschaft.** Der Administrator trägt Server, Port, Benutzer, Passwort und Ordner
   ein, dazu einen Beginn („Mails ab Datum“). Gedacht ist ein Ordner im normalen Postfach, in den nur
   Belege kommen, etwa über eine Regel im Mailprogramm: Der Abruf übernimmt jeden zulässigen Anhang.
3. **Nur lesen.** Der Ordner wird mit `EXAMINE` geöffnet, Inhalte mit `BODY.PEEK` geholt. Mails werden
   weder gelöscht noch verschoben noch als gelesen markiert. Was schon verarbeitet ist, steht in
   OpenBuchhaltung (UID, UIDVALIDITY und Message-ID), nicht im Postfach.
4. **Ablage als Beleg ohne Buchung.** PDF, JPEG, PNG und XML-Rechnungen werden Belege mit Erfassungsweg
   „E-Mail“ und Herkunft (Absender, Betreff, Datum, Message-ID). Derselbe Inhalt (SHA-256) wird nicht
   zweimal abgelegt; die Mail verweist dann auf den vorhandenen Beleg. Abgewiesene Anhänge stehen mit
   Grund im Protokoll. Gebucht wird nichts.
5. **Mailinhalte bleiben Daten.** Größe, Anzahl und Dateisignatur werden geprüft, Archive nicht
   entpackt, Links nie abgerufen, HTML nie gespeichert oder angezeigt. Betreff und Absender gehen nicht
   in Prompts für Obi.
6. **Zugang geschützt.** TLS mit Zertifikatsprüfung ist Pflicht (Port 993 oder STARTTLS). Das Passwort
   liegt Fernet-verschlüsselt (Schlüssel aus `SECRET_KEY`) und wird nie ausgegeben. „Verbindung prüfen“
   läuft vor dem Speichern. Interne Adressen sind nur erlaubt, wenn der Betreiber den Host freigibt.
   Nach einer abgelehnten Anmeldung hält der automatische Abruf an, damit das Konto nicht gesperrt wird.
7. **Von Hand und nach Zeitplan.** `flask document-mailbox-fetch --loop` läuft als eigener Compose-Dienst
   `document-mailbox` wie `bank-sync`; je Postfach ausdrücklich einzuschalten.
8. **Parität:** UI, REST und MCP. Im KI-Chat sind die Werkzeuge des Belegpostfachs gesperrt: Obi nimmt
   keine Passwörter entgegen und liest keine Betreffzeilen.

## Konsequenzen
- Positiv: Belege kommen ohne KI und ohne weiteren Dienst an, mit nachvollziehbarer Herkunft.
- Positiv: Weil die Übernahme je Mail protokolliert ist, lassen sich später Avise an ADR-012 übergeben.
- Negativ: In einem gemischten Postfach landen auch Anhänge, die keine Belege sind.
- Negativ: Anbieter ohne Passwort-Anmeldung über IMAP (etwa Microsoft 365) brauchen OAuth und gehen in
  der ersten Stufe nicht; bei anderen ist oft ein App-Passwort nötig.
- Negativ: XML-Rechnungen ohne PDF liest der Belegabgleich nicht. Gebucht werden sie über die Seite
  „E-Rechnung“, die die Datei beim Import noch einmal als Beleg ablegt.
- Offene Punkte: XML-Belege aus dem Postfach direkt als E-Rechnung buchen, verarbeitete Mails
  verschieben, OAuth, Avise erkennen, Regeln je Absender, Rechnungen, die nur als Link oder im Mailtext
  kommen.

## Alternativen
- **Nur externer MCP-Server für Obi:** ohne neuen Code, aber jeder Abruf braucht einen KI-Lauf, ein
  zweites System und ein Modell, das fremde Mailtexte liest.
- **Weiterleitungsadresse mit eigenem Mailempfang (SMTP):** braucht einen öffentlich erreichbaren
  Mailserver samt Spamschutz.
