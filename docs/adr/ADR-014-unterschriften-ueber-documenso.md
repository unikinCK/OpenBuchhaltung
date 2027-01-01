# ADR-014: Unterschriften über Documenso als eigenen Dienst

- **Status:** Angenommen
- **Datum:** 2026-12-20
- **Entscheider:** OpenBuchhaltung Kernteam

## Kontext
Verträge, Vereinbarungen und Freigaben liegen als PDF-Beleg in OpenBuchhaltung, unterschrieben wird
außerhalb: ausdrucken oder in ein anderes Werkzeug laden, verschicken, die fertige Datei wieder
hochladen. Dabei geht der Bezug zum Original und der Nachweis verloren, wer wann unterschrieben hat.

Gesucht war eine quelloffene Lösung, die selbst betrieben werden kann und eine Schnittstelle zum
Versenden, Verfolgen und Abholen hat. Eine eigene Signaturstrecke (öffentliche Seite für Fremde, Mail,
Nachweisprotokoll, Versiegelung) wäre ein eigenes Produkt mit eigener Angriffsfläche.

## Entscheidung
1. **Documenso als eigener Container.** Anbindung nur über REST-API v2 und Webhook; Code von Documenso
   (AGPL-3.0) kommt nicht in dieses Repo. Overlay `docker-compose.documenso.yml` mit eigener Datenbank und
   fester Version. Ohne Adresse und API-Token ist die Funktion aus und unsichtbar.
2. **Der Beleg bleibt führend.** Versandt wird die aktuelle Belegversion (PDF, Hash vorher geprüft). Das
   unterschriebene PDF wird eine **neue Version** des Belegs (`capture_source=signature`), das Original
   bleibt unverändert. Solange eine Anforderung offen ist, lässt sich der Beleg nicht ersetzen, und es gibt
   je Beleg höchstens eine. Ausgestellte Ausgangsrechnungen sind ausgeschlossen, ebenso PDFs, die schon
   eine digitale Signatur tragen (das Anhängen und erneute Versiegeln würde sie brechen).
3. **Unterschriftenblatt statt Feldsuche.** Standardmäßig hängt OpenBuchhaltung ein Blatt mit Name,
   Unterschrifts- und Datumsfeld je Unterzeichner an, dazu Dateiname und SHA-256 des Dokuments. Die
   Position der Felder ist damit immer richtig. Wer Felder im Text braucht, legt nur einen Entwurf an,
   platziert sie im Editor von Documenso und versendet dort.
4. **Der Webhook ist nur ein Anstoß.** Er weist sich mit einem eigenen Geheimnis aus; aus seinem Inhalt
   zählt allein, welche Anforderung gemeint ist. Stand und PDF holt OpenBuchhaltung selbst über die API.
   Der Endstand wird durch ein bedingtes Update genau einmal gesetzt, auch wenn Webhooks doppelt, verspätet
   oder gleichzeitig mit „Stand abrufen“ eintreffen. Ohne Webhook funktioniert alles über diesen Knopf.
5. **Unklare Übergaben bleiben sichtbar.** Geht beim Versand die Antwort verloren, fragt OpenBuchhaltung den
   Stand nach. Ist Documenso dann nicht erreichbar, bleibt die Anforderung mit Hinweis offen, statt als
   fehlgeschlagen zu gelten, während die Einladungen schon unterwegs sind.
6. **Signierlinks werden weder gespeichert noch ausgegeben.** Wer einen Link hat, kann unterschreiben;
   er geht nur per Mail von Documenso an den Unterzeichner.
7. **Schnittstellen:** UI (Beleg → Unterschrift, Belege → Unterschriften), REST
   `/api/v1/document-signatures`, MCP-Tools `request_/list_/get_/refresh_/cancel_document_signature`; für Obi
   als Werkzeuggruppe „unterschriften“, Versand erst nach Bestätigung. Audit:
   `document_signature/requested|completed|rejected|cancelled|failed` und `document/replaced`.

### Nachtrag 2027-01-01: Einstellungen in der Verwaltung
8. **Eine Zeile für die Installation.** Adressen, API-Token und Webhook-Geheimnis stehen in
   `documenso_settings`, Token und Geheimnis Fernet-verschlüsselt. Alle Mandanten teilen sich ein
   Documenso-Team; wer die Adresse ändert, lenkt die Belege aller um. Deshalb ändern sie nur globale
   Administratoren, und die Änderung steht im Audit-Log jedes Mandanten (`documenso_settings/updated|cleared`).
9. **Umgebungsvariablen gehen je Feld vor** und sperren das Feld in der Oberfläche. So laufen bestehende
   Installationen unverändert, und das Overlay, das `DOCUMENSO_PUBLIC_URL` immer verlangt, sperrt nicht den
   Rest. Ausnahme: `DOCUMENSO_API_TOKEN` zählt nur mit `DOCUMENSO_URL`, sonst ginge ein Token des Betreibers
   an eine in der Oberfläche eingetragene Adresse. Aus demselben Grund verlangt eine neue Adresse auch den
   gespeicherten Token neu.
10. **Kein Zwischenspeicher.** Die Einstellungen werden je Anfrage gelesen; Änderungen gelten damit sofort in
    allen Gunicorn-Workern. Der Preis ist eine kleine Abfrage je Seite.
11. **Interne Ziele sind erlaubt**, weil Documenso üblicherweise im selben Netz läuft. Gesperrt bleiben
    Cloud-Metadaten und ähnliche Adressen, auch bei jeder Verwendung; außerhalb des eigenen Netzes ist HTTPS nötig.
12. **Kein Zugriff auf Docker.** Container, Mailversand und Zertifikat richtet weiterhin der Betreiber über
    Compose ein. Obi und die Demo-Instanz können die Anbindung nicht ändern.

## Konsequenzen
- Positiv: Original, unterschriebene Fassung und Verlauf hängen am selben Beleg. Das PDF enthält die
  Versiegelung und das Unterzeichnungszertifikat von Documenso (Zeitpunkte, Mailadressen, IP).
- Positiv: Kein zusätzlicher Code auf der öffentlichen Angriffsfläche von OpenBuchhaltung außer dem Webhook.
- Negativ: Ein weiterer Dienst mit Datenbank, Mailversand, Zertifikat und öffentlicher Adresse ist zu
  betreiben und zu sichern; seine Datenbank erfasst `backup.sh` (seit 2027-01-01), Zertifikat und
  Schlüssel sind getrennt zu sichern.
- Negativ: Namen, Mailadressen und das Dokument liegen zusätzlich bei Documenso; Aufbewahrung und Löschung
  sind dort zu regeln.
- **Rechtlich** entsteht in der Regel eine einfache elektronische Signatur (Art. 3 Nr. 10 eIDAS). Sie genügt,
  wo das Gesetz keine Form verlangt oder Textform reicht; wo Schriftform vorgeschrieben ist, reicht sie
  nicht (§ 126a BGB verlangt eine qualifizierte Signatur). Mit selbst erstelltem Zertifikat zeigen
  PDF-Programme den Aussteller als unbekannt an, Änderungen am PDF bleiben erkennbar.
- Offene Punkte: qualifizierte Signatur über einen Vertrauensdiensteanbieter; Vorbelegung der
  Unterzeichner aus dem Partnerstamm; Erinnerungen aus OpenBuchhaltung auslösen.

## Alternativen
- **DocuSeal:** ähnlicher Umfang und ebenfalls AGPL; das Anlegen aus einem PDF über die API gibt es jedoch
  nur in der kostenpflichtigen Ausgabe.
- **Eigene Signaturstrecke, Versiegelung mit pyHanko:** volle Kontrolle, aber öffentliche Seiten, Mail,
  Identitäts- und Nachweisführung wären selbst zu bauen. pyHanko bleibt eine Möglichkeit, um eigene PDFs
  ohne fremde Unterzeichner zu versiegeln.
- **Gehostete Dienste:** kein eigener Betrieb, aber Belege gingen an einen weiteren Auftragsverarbeiter.
