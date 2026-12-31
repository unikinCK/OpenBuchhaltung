# ADR-011: ELSTER-Übermittlung über ERiC

- **Status:** Angenommen
- **Datum:** 2026-11-22
- **Entscheider:** OpenBuchhaltung Kernteam

## Kontext
Bisher erzeugte OpenBuchhaltung für die Umsatzsteuer eine eigene XML-Nutzlast (`OpenBuchhaltungElster`) und gab
sie an einen externen Befehl (`ELSTER_ERIC_COMMAND`) weiter. Einen Befehl, der daraus eine amtliche Übermittlung
macht, gab es nicht.

Die Finanzverwaltung stellt für Steuersoftware den **ERiC** (ELSTER Rich Client) bereit: eine C-Bibliothek, die
Datensätze nach amtlichem Schema prüft (Schema- und Plausibilitätsprüfung), verschlüsselt, authentifiziert
überträgt und auf Wunsch ein PDF erzeugt. Erkenntnisse aus dem ELSTER-Entwicklerbereich (Stand November 2026):

- **Zugang:** Registrierung als Hersteller, danach Zugang zum Entwicklerbereich. Dort liegen ERiC, Dokumentation,
  Schemata, Testzertifikate und das Herstellerforum. Fragen zur Implementierung beantwortet ELSTER nur im Forum.
- **Releases:** Jährlich gibt es ein technisches Mai-Release und ein November-Release mit der
  Jahresfortschreibung (neue Anmeldezeiträume). Jeweils im April steigt die Mindestversion, ältere Versionen
  übermitteln dann nicht mehr. Seit dem 27.04.2026 ist das ERiC 43. Aktuell ist ERiC 45 (November-Release,
  45.2.6.0) mit den Prüfmodulen `UStVA_2027` und `LStA_2027`; ERiC 44 reicht nur bis 2026.
- **Plattformen:** ERiC gibt es unter anderem für Linux x86_64 (unser Produktionsbetrieb im Container) und macOS
  (lokale Entwicklung). Beigelegt sind Beispiele, auch eines in Python über `ctypes`.
- **Hersteller-ID:** Jeder Datensatz trägt eine fünfstellige Hersteller-ID, im TransferHeader und in Kennzahl 09.
  Sie gilt je Produkt und ist **auch für Testfälle Pflicht**; die frühere Beispiel-ID ist gesperrt. Für
  unser Produkt ist sie am 22.12.2026 zugeteilt, unter dem Namen „unikin OpenBuchhaltung“ („OpenBuchhaltung“
  allein war ELSTER zu unspezifisch). Genau diesen Namen trägt der Datensatz als `ProduktName`.
- **Testbetrieb:** Testfälle tragen den Testmerker `700000004` und werden mit Testzertifikaten der ELSTER-Test-CA
  signiert; Fälle ohne Testmerker lehnt der Server dann ab. Für Tests gibt es Testfinanzämter.
- **Lizenz:** ERiC wird kostenlos überlassen und darf nur zusammen mit der eigenen Software als ein Produkt
  weitergegeben werden. Unterlizenzen sind nicht erlaubt, Testzertifikate dürfen nicht weitergegeben werden.
  Produkt- und Herstellername dürfen „ELSTER“ nicht enthalten. Der Hersteller muss die Nutzer vor der Nutzung auf
  den Datenschutz der Steuerverwaltung hinweisen (mit Bestätigung der Kenntnisnahme) und darauf, dass ERiC
  Protokolldateien schreibt – bei uns auf dem Server. Der Hersteller hält die Mindestversion ein und leistet den
  Support selbst.

## Entscheidung
1. **ERiC läuft in einem eigenen Prozess.** `app.services.eric` bindet die Bibliothek per `ctypes` an;
   geladen wird sie nur im Runner `python -m app.services.eric_runner`, den der ERiC-Transport für jede Prüfung
   und Übermittlung startet. ERiC hält globalen Zustand je Prozess; ein Absturz der C-Bibliothek trifft so nicht
   den Webprozess, und mehrere Gunicorn-Worker kommen sich nicht in die Quere. Der bisherige Vertrag über
   Umgebungsvariablen und Antwort-JSON bleibt; `ELSTER_ERIC_COMMAND` kann den integrierten Runner weiter ersetzen.
2. **ERiC und Testzertifikate liegen nicht im Repo und nicht im öffentlichen Image.** Der Betreiber lädt ERiC
   im Entwicklerbereich herunter und bindet das `lib`-Verzeichnis ein (`ELSTER_ERIC_LIBRARY_PATH`, im Container
   per Overlay `docker-compose.eric.yml` als Read-only-Volume). Das gilt auch für die ERiC-Dokumentation und die
   Schemata.
3. **Der ERiC-Transport übermittelt den amtlichen Datensatz.** `app.services.elster_xml` baut aus dem
   UStVA-Snapshot und den Firmenstammdaten den ElsterXML-Datensatz (Schnittstelle Version 11, Verfahren
   `ElsterAnmeldung`, Datenart `UStVA`, Vorgang `send-Auth`). Gespeichert und gehasht wird genau dieser Datensatz.
   Der Mock-Transport behält die interne Nutzlast.
   - Bemessungsgrundlagen in vollen Euro (Cent entfallen), Steuerbeträge auf Cent; Kennzahlen mit 0 entfallen,
     Kennzahl 83 steht immer. Die interne Zwischensumme „USt“ wird nicht übermittelt; die Steuer zu Kz 81/86/89/93
     rechnet ELSTER selbst.
   - Zeitraum: Monat `01`–`12`, Quartal `41`–`44`. Halbjahr und Jahr sind keine UStVA-Zeiträume.
   - ERiC verlangt Standard-Namensräume ohne Präfix; der Nutzdatenteil bringt seinen eigenen mit.
4. **Steuernummer im ELSTER-Format aus Bescheid-Steuernummer und Bundesfinanzamtsnummer.** Neues Feld
   `company.tax_office_number` (vierstellig, Migration 0068) in UI, REST und MCP. Die 13-stellige
   ELSTER-Steuernummer ist Bundesfinanzamtsnummer + `0` + die letzten acht Ziffern der Steuernummer laut
   Bescheid; das stimmt für alle Länderformate und deckt sich mit `EricMakeElsterStnr`. Eine schon 13-stellige
   Angabe wird übernommen. Die Bundesfinanzamtsnummer ist zugleich der Empfänger.
5. **Testmerker nach Umgebung.** `ELSTER_ENVIRONMENT=test` setzt den Testmerker, `production` nicht.
   Auch eine Instanz im Echtbetrieb kann auf ausdrücklichen Wunsch einen Testfall senden („Als Test senden“, REST/MCP
   `environment=test`); umgekehrt gibt eine Testinstanz nie eine echte Meldung ab.
6. **Preflight prüft mit ERiC.** Ist ERiC eingebunden, prüft der Preflight den Datensatz lokal (ohne Senden) und
   meldet Fehler der Plausibilitätsprüfung feldgenau. Dafür reichen Hersteller-ID und Bibliothek; zum Senden
   braucht es zusätzlich Zertifikat und PIN (`ELSTER_CERTIFICATE_PATH`, `ELSTER_CERTIFICATE_PIN`).
7. **Zertifikat und PIN je Gesellschaft** (Migration 0069). Jede Gesellschaft hinterlegt ihr Soft-PSE (.pfx) mit
   PIN in den Firmendaten (UI, REST, MCP; im KI-Chat gesperrt). Beim Hochladen wird die Datei mit der PIN
   geöffnet; eine falsche PIN, eine unlesbare oder abgelaufene Datei wird sofort abgewiesen. Datei und PIN liegen
   Fernet-verschlüsselt in der Datenbank (Schlüssel aus `SECRET_KEY`), lesbar sind nur Name, Inhaber, Gültigkeit
   und Fingerabdruck. Nur zum Senden wird die Datei entschlüsselt in das temporäre Verzeichnis des Aufrufs
   geschrieben (Rechte 0600) und mit ihm gelöscht. Ohne Zertifikat der Gesellschaft gilt das der Instanz
   (`ELSTER_CERTIFICATE_PATH`/`ELSTER_CERTIFICATE_PIN`). Ein geänderter `SECRET_KEY` macht hinterlegte Zertifikate
   unlesbar; sie müssen dann neu hochgeladen werden.
8. **USt-Jahreserklärung aus dem Jahres-Snapshot.** `app.services.elster_annual_xml` übersetzt die Kennziffern in
   die Felder des Vordrucks (Verfahren `ElsterErklaerung`, Datenart `USt`, 2023 bis 2026, gegen ERiC 44 geprüft).
   Die Steuer wird aus den vollen Euro gerechnet, weil ELSTER nur 1 € Abweichung duldet; weicht die gebuchte Steuer
   deutlich ab, wird abgelehnt. Was die Buchhaltung nicht weiß (Vorauszahlungssoll, Ausfuhranteil,
   Befreiungsvorschrift), gibt der Benutzer an; die Angaben stehen an der Übermittlung (Migration 0074). Fälle, die
   sich nicht eindeutig zuordnen lassen, verweist die Meldung an Mein ELSTER. Echt gesendet wird erst nach Jahresende.
9. **Pflichthinweise je Benutzer** (Migration 0073). Der ERiC-Lizenzvertrag verlangt vor der Nutzung das
   Datenschutzschreiben der Steuerverwaltung mit bestätigter Kenntnisnahme sowie Hinweise auf Datenschutz,
   Protokolldateien und Datensicherung. Jeder Benutzer bestätigt für sich in UI, REST oder MCP (im KI-Chat gesperrt);
   gespeichert werden Fassung, Zeitpunkt und SHA-256 der angezeigten Texte. Ohne Bestätigung ruft OpenBuchhaltung
   ERiC für ihn weder zum Prüfen noch zum Senden auf. Ein geänderter Text braucht eine neue `NOTICE_VERSION`, dann
   bestätigen alle erneut. Zugänge ohne Benutzer können nicht bestätigen und ERiC daher nicht nutzen.
10. **Senden nach Prüfung, echt nur einmal.** Die Oberfläche prüft den Snapshot mit ERiC und sendet erst nach
   Bestätigung für die angezeigte Umgebung. Eine echte Übermittlung verlangt `ELSTER_ENVIRONMENT=production` und
   sperrt den Snapshot, bis das Ergebnis protokolliert ist; danach weist der Dienst jede weitere ab. Berichtigte
   Voranmeldungen (Kennzahl 10) gibt es noch nicht, sie gehen über Mein ELSTER. ERiC-Testfälle ändern den Status
   der UStVA nicht. Bleibt nach einem Timeout offen, ob die Meldung ankam, gilt der Versuch als fehlgeschlagen;
   vor einem neuen Versuch ist in Mein ELSTER nachzusehen.
11. **Dokumente aus dem ELSTER-Postfach** (Migration 0075). `app.services.elster_postbox` fragt mit ERiC an
   (Verfahren `ElsterDatenabholung` 32), lädt die Dateien im Runner mit `libotto` aus demselben ERiC-Paket und legt
   sie als Belege ab. Erst nach dem Commit wird der Empfang bestätigt: ELSTER verlangt das binnen 24 Stunden, und eine
   Bestätigung ohne gespeicherten Beleg könnte ein Dokument verlieren. Offene Bestätigungen holt der nächste Abruf nach.
   Ein Zertifikat sieht unter Umständen auch fremde oder private Dokumente. Deshalb wird nur geladen, was die
   Steuernummer der Gesellschaft trägt; andere Steuernummern werden nur gezählt, unklare Fälle entscheidet ein Mensch.
   Reine Datensätze (z. B. `ESB`, `USB`) werden nicht angefragt.
12. **Zusammenfassende Meldung** (Migration 0076). `app.services.elster_zm_xml` baut den Datensatz (Verfahren
   `ElsterExtern`, Datenart `ZMDO`, Vorgang `send-Auth`, Empfänger `BF`) aus einem Snapshot in `zm_return`.
   Zeitraum-, Art- und Meldecodes stammen aus Schema und Jahresdokumentation der ERiC-Dokumentation.
   - Der Snapshot ist unveränderlich, hat aber Fassungen: Bis zur Abgabe ersetzt eine neue die alte, sonst ließe
     sich nach einer korrigierten USt-IdNr. nichts mehr melden. Abgegeben wird nur die neueste, nach Ende des
     Zeitraums und nur, wenn kein überschneidender Zeitraum schon abgegeben ist.
   - Festhalten verlangt eine vollständige Meldung. Eine unschlüssige Kunden-USt-IdNr. ist für ERiC nur ein Hinweis;
     die Prüfung fragt Hinweise deshalb ausdrücklich ab (`ERIC_PRUEFE_HINWEISE`) und zeigt sie, ohne zu sperren.
   - Gesendet wird nur die Erstmeldung (`meldeart` 10). Für berichtigte Meldungen (11) sagen die Unterlagen nicht, ob
     alle oder nur die geänderten Zeilen zu melden sind. `anzeige` und `widerruf` sind immer `false`, weil sie den
     Unternehmer auf Dauer binden. Zweimonatsmeldungen (Codes 11–14) gibt es nicht.
13. **Eine Beschreibung je Meldung.** `ElsterDeclaration` (`app.services.elster`) nennt Snapshot, Verfahren,
   Datenartversion, Datensatz und Abgabehindernis. Prüfung, Versand, Einmaligkeit, Protokoll und Wiederholung sind für
   alle Meldungen derselbe Code, ebenso die Sendeseite (`app.web.elster_sending`, `elster_senden.html`). Eine
   Übermittlung verweist auf genau einen Snapshot.
14. **Lohnsteuer-Anmeldung** (Migration 0077). `app.services.elster_lsta_xml` baut den Datensatz (Verfahren
   `ElsterAnmeldung`, Datenart `LStA`, Version je Jahr, 2021 bis 2027) aus dem Snapshot in `wage_tax_return` (ADR-013).
   - Ab 2027 ist der Datensatz anders gegliedert: Der `Steuerfall` entfällt, Steuernummer und Zeitraum (`Allgemein`)
     stehen vorn, Kennzahl 86 steht in `Lohnsteueranmeldung`, die Beträge stehen in `LStSoliKi`. Kennzahlen und Regeln,
     die OpenBuchhaltung nutzt, sind gleich geblieben.
   - Kennzahl 10 ist eine eigene Angabe (`is_correction`), nicht die Nummer der Fassung: Vor der Abgabe ersetzt eine
     neue Fassung die alte ohne Kennzahl 10, danach ist nur noch eine Berichtigung möglich. Sie enthält alle Werte neu;
     eine weggefallene Kirchensteuer steht mit 0.
   - Vor der Abgabe rechnet OpenBuchhaltung neu. Ungebuchte Lohnläufe im Zeitraum, geänderte Werte und
     überschneidende Zeiträume verhindern sie.
   - Regeln aus der Jahresdokumentation, die am Zeitraum (Vorjahr, Folgejahr) oder am Land hängen
     (Kirchensteuer-Kennzahlen, Kammerbeiträge), prüft schon der Bau des Datensatzes mit verständlicher Meldung.
15. **Gewerbesteuererklärung** (Migration 0078). `app.services.elster_gewst_xml` baut den Datensatz (Verfahren
   `ElsterErklaerung`, Datenart `GewSt`, Version je Jahr, 2022 bis 2025) aus dem Snapshot in `income_tax_return`.
   Vorsatz und Umschlag teilt er mit der USt-Jahreserklärung (`elster_declaration_xml`), die Gewinnermittlung
   (`tax_profit`) ist für die Körperschaftsteuer mitgedacht.
   - ELSTER erhält Rohbeträge. Freibetrag, Verlustabzug und Messbetrag setzt das Finanzamt fest; `trade_tax` rechnet
     sie nur zur Probe (§§ 8, 9, 10a, 11 GewStG).
   - Die Buchhaltung kennt nur das Jahresergebnis. Steuern im Aufwand, Finanzierungskosten, Spenden und festgestellte
     Vorträge gibt der Benutzer an und bestätigt sie; aus Kontennamen wird nichts abgeleitet.
   - Zeile „Gewinn aus Gewerbebetrieb“ ist der Jahresüberschuss zuzüglich Körperschaftsteuer, Solidaritätszuschlag,
     Gewerbesteuer, weiterer nicht abziehbarer Aufwendungen und Spenden, abzüglich steuerfreier Erträge (Schema
     R 7.1 KStR). Der Spendenabzug folgt als Kürzung nach § 9 Nr. 5 GewStG.
   - Gerundet wird auf volle Euro zugunsten des Unternehmens: Gewinn und Hinzurechnungen ab, Kürzungen auf.
   - Die Angaben stehen zusätzlich im Feld `calculation` (`declaration`). Die Schätzung mit Summen behält Form und
     Verträge, lässt sich aber nicht senden. Snapshots haben Fassungen; abgegeben wird nur die neueste, nach Ende des
     Kalenderjahres und nur bei unverändertem Jahresergebnis.
   - Sonderfälle fragt das Formular ausdrücklich ab, und jeder führt zur Ablehnung. Ein Kennzeichen für berichtigte
     Erklärungen enthält die Datenart nicht. Grundbesitz bis 2024 bräuchte Einheitswert und Aktenzeichen.
16. **Körperschaftsteuererklärung** (Migration 0079). `app.services.elster_kst_xml` baut den Datensatz (Datenart `KSt`,
   Unterfallart 30, Datenartversion `KSt_30_<Jahr>`, Vordruck `E30`, 2022 bis 2025) aus Angaben und Rechnung in
   `corporate_tax`. Ablauf, Fassungen und Sperren teilen beide Ertragsteuererklärungen (`annual_declaration`).
   - Der Vordruck enthält Ergebnisse, nicht nur Angaben. OpenBuchhaltung rechnet Einkommen, Spendenabzug, Verlustabzug,
     Steuer und Einlagekonto aus; ERiC rechnet nach und weist Abweichungen zurück.
   - Verlustvortrag: 1 Mio. € voll, darüber 60 %, für 2024 bis 2027 70 % (§ 10d Abs. 2, § 52 Abs. 18b EStG).
     Rücktrag höchstens 10 Mio. € bis 2023, danach 1 Mio. €; im Verlustjahr ist die Angabe Pflicht, 0 ist der
     Verzicht. Jahre nach 2027 sind gesperrt, weil dann Steuersatz (§ 23 KStG) und Prozentsatz wechseln.
   - Gerundet wird je Zeile auf volle Euro: Hinzurechnungen ab, Abzüge auf. Kapitalertragsteuer und
     Solidaritätszuschlag laut Bescheinigung gehen mit Cent in die Anlage WA.
   - Einlagekonto (§ 27 KStG): Ausschüttungen verbrauchen zuerst den ausschüttbaren Gewinn. Aus dem Einlagekonto gilt
     nur als verwendet, was bescheinigt ist; mehr als der errechnete Betrag wird abgelehnt.
   - Die Gewerbesteuererklärung liefert Vorschläge. Abweichungen blockieren nicht, sondern werden angezeigt, weil sie
     fachlich richtig sein können.
   - Vor 2022 ist KSt 1 F anders aufgebaut. 2022 verlangt zusätzlich die erhaltenen Corona-Hilfen.
   - Eine Berichtigung bildet OpenBuchhaltung wie bei der Gewerbesteuer nicht ab.
17. **E-Bilanz** (Migration 0080): Verfahren `ElsterBilanz`, Datenart `Bilanz`, Version `Bilanz_6.8` oder `Bilanz_6.9`. Inhalt,
   Zuordnung und Grenzen regelt ADR-015; Versand, Protokoll und Sperren folgen den übrigen Erklärungen.
18. **Steuerkontoabfrage** (Migration 0081): Verfahren `ElsterKontoabfrage`, Datenart `Kontoabfrage`, Version
   `ElsterKontoabfrage_6`. `app.services.elster_tax_account_xml` fragt in einer Anfrage offene Beträge (`O`),
   Istbuchungen (`I`) und Sollstellungen je Steuer und Jahr (`ZS`) ab; das Schema erlaubt 75 Teile. Der Abruf startet nur
   durch den Benutzer. Antwort, Zeitpunkt und Umgebung werden gespeichert, das Audit-Protokoll nennt keine Beträge.
   Test- und Echtdaten erscheinen nie zusammen, Testdaten werden nicht mit der Buchhaltung verglichen.
   Zeilen, deren Vorzeichen die Unterlagen nicht erklären (zweiter Antwortaufbau mit Zufluss und Abfluss), zeigt
   OpenBuchhaltung wörtlich und ohne Summe. Der Abgleich nennt nur eindeutige Treffer und bucht nie.
19. **Nachrichten ans Finanzamt** (Migration 0082): Verfahren `ElsterNachricht`. `app.services.elster_nachricht_xml` baut
   `SonstigeNachrichten_22`, `Belegnachreichung_24`, `Fristverlaengerung_22`, `AnpassungVorauszahlung_22`,
   `StundungAntrag_1`, `Einspruch_23` und `EinspruchRuecknahme_2`; `app.services.tax_office_messages` hält Entwürfe,
   Anhänge und Fristberechnung.
   - **Bestätigung:** Eine Nachricht hat rechtliche Wirkung. Verbindlich gesendet wird nur mit `confirmed` und dem
     `payload_hash` der Vorschau, in Oberfläche, REST und MCP gleich. Weicht der Datensatz ab, bricht der Versand vor
     jeder Protokollierung ab. Im KI-Chat sind Vorschau und Versand gesperrt, Entwürfe brauchen dort wie jede
     Schreibaktion eine Bestätigung.
   - **Unveränderlich:** Nach dem verbindlichen Versand sind Ändern, Löschen und erneutes Senden gesperrt. Schon nach
     einem gescheiterten verbindlichen Versuch bleibt der Entwurf samt Protokoll erhalten. Eine automatische
     Wiederholung gibt es nicht: Nach einem Abbruch ohne Antwort muss der Benutzer prüfen, ob die Nachricht ankam.
   - **Anhänge:** nur PDF-Belege der Gesellschaft. Der SHA-256 beim Anhängen wird beim Senden erneut geprüft. Das Archiv
     speichert statt der Dateiinhalte Belegnummer und Prüfsumme sowie den Hash des gesendeten Datensatzes; daraus lässt
     er sich wiederherstellen.
   - **Frist:** Die Einspruchsfrist folgt §§ 108, 122, 122a, 355 AO mit bundesweiten Feiertagen. Sie ist eine
     Orientierung und sperrt das Senden nicht.
20. **Täglicher automatischer Abruf des Postfachs mit Fristanzeige** (Migration 0089). Ab 2027 ist der elektronische
   Bescheid der Regelfall; er gilt am vierten Tag nach der Bereitstellung als bekannt gegeben, auch ohne Abruf
   (§ 122a Abs. 4 AO). Ein Abruf nur auf Knopfdruck reicht deshalb nicht.
   - **Schalter je Gesellschaft** (`elster_postbox_auto_fetch`). Der Lauf hat keinen Benutzer am Bildschirm. Er läuft
     im Namen dessen, der ihn eingeschaltet hat, und stützt sich auf dessen Bestätigung der Pflichthinweise (Punkt 9);
     ohne aktiven Benutzer mit Bestätigung läuft er nicht. Beim Einschalten wird geprüft, was der Lauf braucht.
   - **Ein eigener Prozess** (`flask elster-postbox-fetch --loop`, Compose-Dienst `elster-postbox`) nach dem Vorbild
     des Bankabrufs: einmal täglich ab `ELSTER_POSTBOX_FETCH_TIME`, verpasste Läufe werden nachgeholt, ein gescheiterter
     nach drei Stunden wiederholt. Der Dienst steht im Overlay `docker-compose.eric.yml`, weil nur dort ERiC
     eingebunden ist.
   - **Derselbe Abruf wie der Knopf** (`fetch_postbox`, Punkt 11): ablegen, committen, dann bestätigen. Ein Lauf, der
     vorher scheitert, bestätigt nichts. Jeder Lauf steht mit Ergebnis in `elster_postbox_run`; unvollständig
     (Dokument nicht abgelegt, Empfang nicht bestätigt) zählt als Fehler. Oberfläche und Dashboard zeigen den letzten
     Fehler und warnen, wenn trotz Schalter seit über einem Tag kein Lauf stattfand. Im Audit-Protokoll stehen
     Ein- und Ausschalten und wie bisher jedes abgelegte Dokument, nicht die täglichen Läufe.
   - **Frist aus dem Bescheiddatum.** Die Postfach-Antwort hat kein Feld für die Bereitstellung. `bescheiddatum` ist
     laut Schnittstellenbeschreibung das Versanddatum; vorher ist der Bescheid nicht abrufbar (Status `EINGESTELLT`).
     Es gilt deshalb als Tag der Bereitstellung. Fehlt es, steht am Eintrag das Erstelldatum, das nie nach der
     Bereitstellung liegt; die Frist endet dann eher zu früh als zu spät. Ohne jedes Datum zählt der Tag des ersten
     Abrufs, als Schätzung gekennzeichnet. `app.services.elster_postbox_deadlines` rechnet Bekanntgabe und Fristende
     mit der Funktion des Einspruchs (Punkt 19) und nur für Verwaltungsakte, nicht für Mitteilungen. Gespeichert wird
     die Frist nicht.
   - **Neu bis gelesen.** Ein Dokument gilt als neu, bis es jemand als gelesen markiert (`seen_at`); das Dashboard
     zählt diese Dokumente, der automatische Lauf löst die Push-Mitteilung `elster_postbox` aus. Die Frist bleibt
     davon unberührt in der Fristenübersicht.

## Konsequenzen
- Positiv: Der Datensatz ist gegen das echte ERiC geprüft – lokal mit der macOS-Bibliothek, im Preflight mit der
  eingebundenen. Fehler zeigt OpenBuchhaltung vor der Übermittlung feldgenau an. Ohne ERiC-Bibliothek laufen alle
  Tests weiter; der Integrationstest läuft nur mit `OBH_TEST_ERIC_LIBRARY`.
- Die erste Testübermittlung (UStVA 2026, Testfinanzamt, Testzertifikat, Testmerker) hat der ELSTER-Server am
  22.12.2026 fehlerfrei angenommen; gesendet wurde mit der macOS-Bibliothek über den ERiC-Transport der App.
- Abruf, Download und Empfangsbestätigung liefen am 22.12.2026 mit dem amtlichen Testzertifikat gegen das
  ELSTER-Testpostfach (macOS-Bibliothek).
- Eine Zusammenfassende Meldung mit erfundenen Daten, Testzertifikat und Testmerker hat der ELSTER-Server am
  23.12.2026 fehlerfrei angenommen (macOS-Bibliothek).
- Eine Lohnsteuer-Anmeldung mit erfundenen Daten, Testfinanzamt, Testzertifikat und Testmerker hat der ELSTER-Server am
  23.12.2026 fehlerfrei angenommen (macOS-Bibliothek).
- Eine Körperschaftsteuererklärung 2025 mit erfundenen Daten, Testfinanzamt, Testzertifikat und Testmerker hat der
  ELSTER-Server am 23.12.2026 fehlerfrei angenommen (macOS-Bibliothek).
- Zwei E-Bilanzen (Taxonomie 6.8 und 6.9) mit erfundenen Daten, Testfinanzamt, Testzertifikat und Testmerker hat der
  ELSTER-Server am 23.12.2026 fehlerfrei angenommen (macOS-Bibliothek).
- Steuerkontoabfragen mit Teststeuernummern, Testzertifikat und Testmerker hat der ELSTER-Server am 25.12.2026
  beantwortet (macOS-Bibliothek), darunter eine Ablehnung wegen fehlender Berechtigung (`230077012`). Kein Testkonto
  enthielt Beträge; deren Auswertung stützt sich auf die amtlichen Beispieldateien.
- Je eine Nachricht aller sieben Arten mit erfundenen Daten, Testfinanzamt, Testzertifikat und Testmerker hat der
  ELSTER-Server am 25.12.2026 fehlerfrei angenommen (macOS-Bibliothek), sechs davon mit PDF-Anhang.
- ERiC 45.2.6.0 (Linux, 31.12.2026): Erfundene Datensätze UStVA und Lohnsteuer-Anmeldung 2027 (Monat, Quartal, Jahr,
  Nullmeldung, Berichtigung, Vor- und Folgejahr) bestehen die lokale Prüfung, die Jahre bis 2026 und die übrigen
  Meldungen ebenso. Im Aufbau weicht die UStVA 2027 von 2026 nur bei der W-IdNr. (siehe offene Punkte) und der auf fünf
  Ziffern festgelegten Kennzahl 09 ab; beides ändert unseren Datensatz nicht.
- Je eine UStVA und Lohnsteuer-Anmeldung für Januar 2027 mit erfundenen Daten, Testfinanzamt, Testzertifikat und
  Testmerker hat der ELSTER-Server am 31.12.2026 fehlerfrei angenommen (ERiC 45.2.6.0, Linux).
- Fehlt der Bibliothek das Prüfmodul (Code `610001042`, etwa ERiC 44 für 2027), nennt die Meldung Modul und nötige Version.
- Negativ: Jede Prüfung startet einen Prozess und initialisiert ERiC (etwa eine Sekunde). Jedes November-Release verlangt neue Prüfmodule und eine Anpassung
  der unterstützten Jahre (`USTVA_MAX_YEAR`, `LSTA_MAX_YEAR`, `GEWST_MAX_YEAR`, `KST_MAX_YEAR`). Die PIN liegt verschlüsselt auf dem Server, damit Übermittlungen
  ohne erneute Eingabe laufen; wer `SECRET_KEY` und Datenbank hat, kann sie entschlüsseln.
- Offene Punkte (Abgleich mit dem Angebot von Mein ELSTER und Reihenfolge:
  `docs/review/elster-portal-bestandsaufnahme-2026-12-30.md`):
  - UStVA und Lohnsteuer-Anmeldung 2027: Instanzen brauchen vor der ersten Abgabe (Januar 2027, monatlich, fällig am
    10.02.2027) ERiC 45.
  - W-IdNr. in der UStVA: freiwillig, ERiC gibt ohne sie nur einen Hinweis. Wer sie ergänzt, muss sie ab 2027 mit
    Unterscheidungsmerkmal angeben (17 Zeichen, `DE123456789-00001`), bis 2026 ohne (11 Zeichen).
  - Erinnerung vor Ablauf des Zertifikats (Gültigkeit wird schon angezeigt).
  - Übermittlungsprotokoll als PDF (`ERIC_DRUCKE`) ablegen.
  - Berichtigte Voranmeldung (Kennzahl 10).
  - Zusammenfassende Meldung: berichtigte Meldung (Umfang der Zeilen klären), Anzeige und Widerruf der monatlichen
    Abgabe, Zweimonatsmeldung.
  - Lohnsteuer-Anmeldung: nicht berechnete Kennzahlen (ADR-013), Verrechnungswunsch, Widerruf des Lastschriftmandats
    und ergänzende Angaben (Kz 29, 26, 23), eigene Steuernummer oder mehrere Betriebsstätten.
  - Gewerbesteuererklärung: 2026 (ERiC 45.2.6.0 hat noch kein Prüfmodul `GewSt_2026`), Berichtigung, Zerlegung (`GewStZ`), Einheitswert bis 2024.
  - Körperschaftsteuererklärung: 2026 mit ERiC 45, Berichtigung, Zerlegung (`KStZ`), Beteiligungserträge (§ 8b KStG),
    mehrere Ausschüttungen mit Einlagenrückgewähr, Anteilseigner ohne deutsche Steuernummer.
  - Steuerkontoabfrage:
    - Das Handbuch (Kap. 9.4) nennt nur die Anmeldung mit Signaturkarte. Der erste echte Abruf am 30.12.2026 mit der
      Zertifikatsdatei eines Organisationskontos wurde abgelehnt (`130025001`, Signatur für das Verfahren nicht
      zugelassen). Die ELSTER-Hilfe zur Registrierung lässt die Steuerkontoabfrage für Organisationen mit ElsterSecure,
      Sicherheitsstick und Signaturkarte zu, nicht mit Zertifikatsdatei; für Privatpersonen nennt sie auch die
      Zertifikatsdatei. ElsterSecure steht über ERiC nicht zur Verfügung. Im Echtbetrieb ist die Abfrage für
      Organisationskonten damit nicht nutzbar; OpenBuchhaltung erklärt die Ablehnung und verweist auf Mein ELSTER.
      Offen: Anbindung von Sicherheitsstick oder Signaturkarte (PKCS#11-Treiber am Rechner, auf dem ERiC läuft) und ob
      der Server den Stick über ERiC annimmt.
    - Das Schnittstellenpaket mit der Fehlerliste (`ElsterKontoabfrage_v*.zip`) lag nicht vor. Offen sind dadurch die
      Bedeutung der Option `J`, der zweite Antwortaufbau und die Schreibweise monatlicher Zeiträume.
    - Eine Vorgabe zur Aufbewahrung abgerufener Daten fand sich in Handbuch und Lizenz nicht. Löschen lassen sich
      einzelne Abrufe bisher nicht.
    - Sollstellungen zu Körperschaft- und Gewerbesteuer werden nicht mit den Erklärungen verglichen.
  - Postfach: Fristen der Bescheide in den Berichten der Agenten, Erinnerung per Push kurz vor Fristende, Rücknahme
    eines Einspruchs in der Fristanzeige.
  - Nachrichten: Stundung ohne Verrechnung (Fragebogen), Einspruch ergänzen oder einschränken (`EinspruchNachtrag`),
    Landesfeiertage in der Fristberechnung. Stundungsanträge nimmt ELSTER im Echtbetrieb laut Unterlagen ab 01.06.2026
    zunächst nur für Niedersachsen an.
  - Im Herstellerforum klären, wie sich eine Hersteller-ID mit einem Open-Source-Produkt verträgt, das andere
    selbst betreiben.

## Alternativen
- **ERiC im Webprozess laden:** weniger Aufwand je Aufruf, aber globaler ERiC-Zustand in jedem Gunicorn-Worker
  und ein Absturz der Bibliothek beendet den Worker. Verworfen.
- **Eigene Übermittlung ohne ERiC:** Die Annahmeserver erwarten den von ERiC verschlüsselten und signierten
  Datensatz; ERiC ist der vorgesehene Weg. Verworfen.
- **Fremder Übermittlungsdienst:** Steuerdaten liefen über einen Dritten, und die Abhängigkeit wäre dauerhaft.
  Verworfen.
- **Bundesland statt Bundesfinanzamtsnummer pflegen:** Die Steuernummernformate sind je Land verschieden und
  teils gleich lang; ohne Finanzamt fehlt zudem der Empfänger. Die Bundesfinanzamtsnummer liefert beides.
