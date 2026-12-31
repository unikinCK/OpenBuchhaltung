# Mein ELSTER: Bestandsaufnahme und Abgleich mit OpenBuchhaltung – Stand 2026-12-30

## 0. Zusammenfassung

Mein ELSTER bietet einem Unternehmen gut 100 Formulare in 20 Gruppen und daneben Postfach, Vollmachten, Einwilligung
zur elektronischen Bekanntgabe, Arbeitgeberfunktionen und die Verwaltung des Benutzerkontos. OpenBuchhaltung deckt über
ERiC die laufenden Meldungen einer kleinen Kapitalgesellschaft ab: Umsatzsteuer-Voranmeldung und -Jahreserklärung,
Zusammenfassende Meldung, Lohnsteuer-Anmeldung, Gewerbe- und Körperschaftsteuererklärung, E-Bilanz, sieben Arten von
Nachrichten ans Finanzamt, den Abruf von Bescheiden aus dem Postfach und die Abfrage des Steuerkontos.

Die sechs wichtigsten Aussagen:

1. **Ab 01.01.2027 ist der elektronische Bescheid der Regelfall** (Neufassung § 122a AO). Wer ein ELSTER-Benutzerkonto
   hat, bekommt Bescheide ohne eigene Einwilligung ins Postfach; sie gelten am vierten Tag nach der Bereitstellung als
   bekannt gegeben, und damit läuft die Einspruchsfrist. OpenBuchhaltung ruft das Postfach bisher nur auf Klick ab. Der
   automatische Abruf mit Fristanzeige wird damit zur wichtigsten Lücke.
2. **Bescheiddaten fordert OpenBuchhaltung nicht an.** Zu Umsatz- und Gewerbesteuererklärung stellt die
   Finanzverwaltung auf Wunsch die Werte des Bescheids als Datensatz bereit, 180 Tage lang. Der Wunsch steht in der
   Erklärung; OpenBuchhaltung verneint ihn bisher. Damit fehlt der Abgleich „erklärt gegen festgesetzt“.
3. **Die Steuerkontoabfrage geht für Organisationskonten nicht mit der Zertifikatsdatei.** ELSTER lässt dafür nur
   ElsterSecure, Sicherheitsstick und Signaturkarte zu. Im Portal ist das Steuerkonto nach Freischaltung einer
   Abrufvollmacht einsehbar. Die Anbindung eines Sicherheitssticks lohnt sich nur, wenn der Abgleich mit Bank und
   Anmeldungen regelmäßig gebraucht wird.
4. **Für 2027 fehlt ERiC 45.** Mein ELSTER stellt die Umsatzsteuer-Voranmeldung 2027 am 01.01.2027 bereit;
   OpenBuchhaltung meldet Voranmeldung und Lohnsteuer bisher bis 2026. *(Nachtrag 31.12.2026: umgesetzt, die Instanzen
   brauchen dafür noch die neue Bibliothek.)*
5. **Lohn ist die größte fachliche Lücke gegenüber dem Portal:** Lohnsteuerbescheinigung (ab 2026 in neuer Form) und
   die Arbeitgeberfunktionen für ELStAM (an-, ab- und ummelden, Abruf) fehlen.
6. **Verwaltung des Kontos gehört ins Portal:** Registrierung, Login-Optionen, Vollmachten, Postfachvertreter und die
   Freischaltung für andere eGovernment-Dienste lassen sich dort einmalig erledigen und brauchen in OpenBuchhaltung
   höchstens einen Hinweis. Eine Ausnahme ist der Ablauf des Zertifikats nach drei Jahren: Verlängern geht nur im
   Portal und nur vor dem Ablauf, danach gilt allein die neue Datei. OpenBuchhaltung zeigt bisher erst das abgelaufene
   Zertifikat an.

## 1. Vorgehen und Quellen

- Mein ELSTER, angemeldet mit einem Organisationskonto (Registrierung mit Steuernummer, Benutzergruppe „Unternehmer“),
  am 30.12.2026 durchgesehen. Gelesen wurden Menüs, Übersichten und Hinweistexte; nichts wurde ausgefüllt oder gesendet.
  Formulare selbst und die Assistenten „Meine Belege“, „Meine Profile“ und „Arbeitgeberfunktionen für ELStAM“ wurden
  nicht geöffnet.
- Öffentliche Hilfe und Infoseiten von www.elster.de, ohne Anmeldung abgerufen (Abschnitt 5). Vollständig gelesen sind
  die 21 Themen der Hilfe-Übersicht bis auf die Fragen von Arbeitnehmern, das Glossar, die Erklärung zur
  Barrierefreiheit und Teile der Datenschutzerklärung. Von den rund 150 Ausfüllhilfen zu einzelnen Formularen wurden 22
  gelesen, die Feldhilfen der großen Erklärungen nur in den Überschriften.
- ERiC 44.3.6.0: Entwicklerhandbuch und das Verzeichnis der Datenarten. Daraus stammt die Spalte „ERiC“.
- Stand von OpenBuchhaltung: ADR-011, ADR-013, ADR-015 und der Code auf `main`.

Dieses Dokument nennt bewusst keine Angaben eines bestimmten Benutzerkontos.

## 2. Aufbau des Portals

| Bereich | Inhalt |
| --- | --- |
| Mein ELSTER | Startseite mit Kacheln: Meine Belege, Mein Posteingang, Meine Formulare, Meine Profile; darunter häufig genutzte Formulare der Benutzergruppe |
| Mein Posteingang | Nachrichten des Finanzamts: Bescheide, Bescheiddaten mit Anhang, Rückmeldungen zu Anträgen, allgemeine Hinweise; Spalten Betreff, Absender, Ordnungskriterium, Profil, Datum, „Verfügbar bis“; herunterladen, löschen, gelöschte „erneut abholen“ |
| Meine Formulare | Entwürfe, übermittelte und importierte Formulare. Enthält nur, was über Mein ELSTER, einfachELSTERplus oder „Steuererklärung mit einem Klick“ gesendet wurde, nicht Übermittlungen aus anderer Software |
| Meine Belege | Ablage für Belege zur Einkommensteuererklärung (100 MB, etwa 50 Belege), auch per App MeinELSTER+ |
| Meine Profile | Stammdaten zum Vorbelegen von Formularen |
| Meine Supportanfragen | Freischaltung als „Supporter“, um Kopien von Entwürfen anderer Benutzer zu empfangen |
| Mein Benutzerkonto | E-Mail-Einstellungen, allgemeine Einstellungen, Login-Optionen, Benutzergruppe, Besitzer des Kontos, Postfachvertreter, Berechtigungen, andere eGovernment-Dienste, Konto löschen |
| Formulare und Leistungen | Alle Formulare, Bereitstellungstermine, Bescheinigungen verwalten, Vollmachten verwalten, Elektronische Bekanntgabe verwalten, Arbeitgeberfunktionen für ELStAM, Qualifizierungen für Lohnsteuerhilfevereine |
| Benutzergruppen | Infoseiten für Privatpersonen, Arbeitgeber, Unternehmer, Vereine, Steuerberatung, Verwaltung, Entwickler |
| Weitere Softwareprodukte | Liste von 647 Programmen, die ELSTER unterstützen, filterbar nach Betriebssystem und Funktion |

### 2.1 Mein Benutzerkonto im Einzelnen

- **Login-Optionen verwalten:** Ein Konto kann mehrere Login-Optionen nebeneinander haben, etwa Zertifikatsdatei und
  ElsterSecure. Die Übersicht zeigt je Option letzten Login, letzte Datenübermittlung, Erstellungsdatum und Gültigkeit;
  Optionen lassen sich hinzufügen und entfernen. Übermittlungen aus Fremdsoftware erscheinen als „letzte
  Datenübermittlung“ der Zertifikatsdatei.
- **Berechtigungen anzeigen:** Liste dessen, was das Konto in Mein ELSTER darf. Die Berechtigungen des Zertifikats in
  Steuersoftware zeigt die Seite ausdrücklich nicht.
- **Allgemeine Einstellungen:** Portalsprache, automatisches Speichern von Entwürfen, Erinnerung an die Zusammenfassende
  Meldung (wenn die Voranmeldung eine Pflicht erkennen lässt), Erinnerung an die Meldung innergemeinschaftlicher
  Lieferungen neuer Fahrzeuge, Abschalten von Postfachnachrichten zu Berechtigungen.
- **E-Mail-Einstellungen:** Adresse und Auswahl, zu welchen Formularen und Leistungen E-Mails kommen.
- **Postfachvertreter verwalten:** andere Personen dürfen bereitgestellte Nachrichten abrufen („Personen, die mich
  vertreten“, „Personen, die ich vertrete“).
- **Andere eGovernment-Dienste nutzen:** Freischaltung des Kontos für Dienste außerhalb der Finanzverwaltung („Mein
  Unternehmenskonto“), Loginverlauf, weitergegebene Stammdaten.

### 2.2 Formulare und Leistungen im Einzelnen

- **Bereitstellungstermine:** ab wann Formulare eines Jahres verfügbar sind, mit Verweis auf eine Übersicht für Mein
  ELSTER und ERiC.
- **Bescheinigungen verwalten:** Abruf der bei der Finanzverwaltung gespeicherten Bescheinigungen zum Vorausfüllen der
  Einkommensteuererklärung, für sich selbst (Identifikationsnummer) oder für andere mit Freischaltcode per Post.
- **Vollmachten verwalten:** Vollmachtgebersicht, Vollmachtnehmersicht, Registrierung als Vollmachtnehmer und deren
  Löschung, eigene Sicht für Nutzer der Kammer-Vollmachtsdatenbank. Die Registrierung fragt nach der Rolle (inländische
  oder ausländische Steuerberatung, beschränkte Hilfeleistung, Privatperson als Angehöriger, Unternehmen), Name oder
  Firma, Adresse und der Zustimmung zur elektronischen Bekanntgabe. Erst danach lässt sich eine Abrufvollmacht anlegen;
  sie ist Voraussetzung der Steuerkontoabfrage.
- **Elektronische Bekanntgabe verwalten:** Liste der Einwilligungen je Steuernummer mit Status (zum Beispiel „In
  Freischaltung“, solange der Code aus dem Brief fehlt), weitere Steuernummer hinzufügen, widerrufen, dauerhafte
  postalische Bekanntgabe beantragen. Die Liste wird beim Öffnen von ELSTER abgerufen.
- **Arbeitgeberfunktionen für ELStAM:** Arbeitnehmer an- und abmelden, Abruf der Lohnsteuerabzugsmerkmale, Wechsel des
  Datenübermittlers.

## 3. Formulare: Katalog und Abgleich

Legende „OBH“: ✔ vorhanden, ◐ teilweise, – fehlt. „ERiC“ nennt Verfahren und Datenart aus ERiC 44; „–“ heißt, dass ERiC 44
keine Datenart dazu enthält.

### 3.1 Für eine kleine Kapitalgesellschaft einschlägig

| Formular in Mein ELSTER | ERiC | OBH | Einschätzung |
| --- | --- | --- | --- |
| Umsatzsteuer-Voranmeldung | ElsterAnmeldung/UStVA | ✔ bis 2027 | 2027 braucht ERiC 45 |
| Dauerfristverlängerung, Sondervorauszahlung | ElsterAnmeldung/UStVA | – | sinnvoll, einmal jährlich; Fristen kennt OpenBuchhaltung schon |
| Umsatzsteuererklärung | ElsterErklaerung/USt | ✔ 2023–2026 | |
| Zusammenfassende Meldung | ElsterExtern/ZMDO | ◐ | berichtigte Meldung offen |
| Lohnsteuer-Anmeldung | ElsterAnmeldung/LStA | ✔ bis 2027 | 2027 braucht ERiC 45 |
| Lohnsteuerbescheinigung, Stornierung | bis 2025 ElsterLohn/LStB, ab 2026 ElsterKMV/LSTMitteilung | – | Pflicht jedes Arbeitgebers, siehe Abschnitt 6 |
| Gewerbesteuererklärung | ElsterErklaerung/GewSt | ✔ 2022–2025 | 2026 braucht ERiC 45 |
| Zerlegung des Gewerbesteuermessbetrags | ElsterErklaerung/GewStZ | – | nur bei Betriebsstätten in mehreren Gemeinden |
| Körperschaftsteuererklärung | ElsterErklaerung/KSt | ✔ 2022–2025 | 2026 braucht ERiC 45 |
| Antrag auf Feststellung der Einlagenrückgewähr | ElsterNachricht/KStAntragEinlagenrueck | – | selten |
| Kapitalertragsteuer-Anmeldung nach EStG | ElsterKapESt/KapEStA | – | bei Gewinnausschüttungen einer GmbH nötig, siehe Abschnitt 6 |
| E-Bilanz (kein Formular im Portal, nur über Software) | ElsterBilanz/Bilanz | ✔ | Taxonomie 6.10 ab 2027 offen |
| Antrag auf Fristverlängerung | ElsterNachricht/Fristverlaengerung | ✔ | |
| Antrag auf Anpassung von Vorauszahlungen | ElsterNachricht/AnpassungVorauszahlung | ✔ | |
| Antrag auf Stundung | ElsterNachricht/StundungAntrag | ◐ | ohne Fragebogen |
| Belegnachreichung | ElsterNachricht/Belegnachreichung | ✔ | |
| Sonstige Nachricht an das Finanzamt | ElsterNachricht/SonstigeNachrichten | ✔ | |
| Einspruch einreichen | ElsterNachricht/Einspruch | ✔ | |
| Einspruch ergänzen, erweitern, einschränken | ElsterNachricht/EinspruchNachtrag | – | kleine Ergänzung zum Vorhandenen |
| Einspruch zurücknehmen | ElsterNachricht/EinspruchRuecknahme | ✔ | |
| Änderung der Bankverbindung | ElsterNachricht/AenderungBankverbindung | – | selten, im Portal schnell erledigt |
| Änderung der Adresse | ElsterNachricht/AenderungAdresse | – | selten, im Portal schnell erledigt |
| Zuwendungsbestätigung (§ 50 Abs. 2 EStDV) | ElsterKMV/Zuwendungsbestaetigung | – | nur für gemeinnützige Gesellschaften, siehe Abschnitt 6 |
| Mitteilung über elektronische Aufzeichnungssysteme (§ 146a Abs. 4 AO) | ElsterNachricht/Aufzeichnung146a | – | nur mit elektronischer Kasse; OpenBuchhaltung führt ein Kassenbuch, keine Registrierkasse |
| Anmeldung Steuerabzug bei Bauleistungen (§ 48a EStG), Erstattung | ElsterAnmeldung/BauleistungStAbAnmeldung | – | nur für Leistungsempfänger von Bauleistungen ohne Freistellungsbescheinigung |
| Fragebogen zur steuerlichen Erfassung (Kapitalgesellschaft und vier weitere) | ElsterFSE | – | einmalig bei Gründung, im Portal |
| Antrag auf Forschungszulage | – | – | im Portal; setzt die Bescheinigung der Bescheinigungsstelle voraus |
| Antrag auf verbindliche Auskunft, verbindliche Zusage | – | – | Einzelfall, im Portal |

### 3.2 Übrige Formulare

Ohne Bezug zur Buchhaltung einer Kapitalgesellschaft oder nur für besondere Fälle; OpenBuchhaltung bildet sie nicht ab
und sollte es nicht tun:

- **Einkommensteuer:** Erklärung bei unbeschränkter und beschränkter Steuerpflicht, Anlage 34a.
- **Gewinnermittlung:** Einnahmenüberschussrechnung (Anlage EÜR), Anlage 13a. Die EÜR wäre erst für Einzelunternehmen
  und Personengesellschaften ein Thema; OpenBuchhaltung richtet sich an UG, GmbH und gGmbH.
- **Feststellung:** gesonderte und einheitliche Feststellung (ESt 1 B, ESt 1 D), §§ 51 und 56 InvStG, § 18 AStG.
- **Erbschaft- und Schenkungsteuer**, **Grundsteuer** (je Land Erklärung und Änderungsanzeige).
- **Kapitalertragsteuer nach InvStG**, **Option zur Körperschaftsbesteuerung** (§ 1a KStG).
- **Lohnsteuer Arbeitnehmer:** Antrag auf Lohnsteuer-Ermäßigung.
- **Mitteilungen aufgrund gesetzlicher Verpflichtungen:** berichtigte Steuerbescheinigung, Mitteilungsverordnung mit und
  ohne Zahlungen, Nicht-Einbehalt von Kapitalertragsteuer, Stornierung einer Mitteilung (über ERiC im Verfahren
  ElsterKMV, ohne Prüfung der Nutzdaten durch ERiC; das Verarbeitungsprotokoll kommt zeitversetzt).
- **Rennwett-, Lotterie- und Glücksspielsteuern** (acht Formulare).
- **Sonstige:** Mitteilung über Auslandssachverhalte (BZSt 2, § 138 Abs. 2 AO), Steuerabzug nach § 50a EStG,
  Mindeststeuererklärung.
- **Nur Berlin, Bremen, Hamburg:** Hunde-, Übernachtung-, Vergnügung-, Wettbüro-, Kultur- und Tourismussteuer.
- **Straf- und Bußgeldsachen:** Anzeige, Akteneinsicht, sonstige Nachricht.
- **Umsatzsteuer, selten:** Vergütung nach § 4a UStG, innergemeinschaftliche Lieferung neuer Fahrzeuge,
  Fahrzeugeinzelbesteuerung.
- **Arbeitnehmersparzulage:** Verfügungsmitteilungen.

## 4. Funktionen neben den Formularen

| Funktion im Portal | ERiC | OBH | Einschätzung |
| --- | --- | --- | --- |
| Posteingang: Bescheide und Schreiben | ElsterDatenabholung (PostfachAnfrage, PostfachBestaetigung) | ✔ auf Klick | automatischer Abruf fehlt, siehe Abschnitt 6 |
| Posteingang: Bescheiddaten | Anforderung in der Erklärung, Abholung über ElsterDatenabholung (USt: USB, GewSt: GSB) | – | Abgleich mit der Erklärung möglich, siehe Abschnitt 6 |
| Rückmeldungen zu Einwilligung, E-Bilanz, Anhängen | ElsterDatenabholung (DivaEinwilligungRM, EBilanzRueckmeldung, AnhangRueckmeldung) | – | E-Bilanz-Rückmeldung wäre nützlich |
| Elektronische Bekanntgabe: Einwilligung, Status, Widerruf, postalische Bekanntgabe | ElsterBRM/DIVA, ElsterSignatur | – | Status anzeigen genügt; ändern im Portal |
| Steuerkontoabfrage | ElsterKontoabfrage | ◐ | im Echtbetrieb nicht mit Zertifikatsdatei eines Organisationskontos |
| Vollmachten: Registrierung, Abrufvollmacht, Freischaltung, Übersicht | ElsterBRMOrg, ElsterBRM/Vollmachten, ElsterVollmachtDB | – | im Portal; einmaliger Vorgang mit Briefen |
| ELStAM: an-, ab-, ummelden, Abruf | ElsterLohn2 | – | gehört zur Lohnabrechnung |
| Bescheinigungen zum Vorausfüllen (Einkommensteuer) | ElsterDatenabholung/ElsterVaStDaten | – | nicht für Kapitalgesellschaften |
| Meine Belege, App MeinELSTER+ | – | – | Einkommensteuer; OpenBuchhaltung hat ein eigenes Belegarchiv |
| E-Rechnungs-Viewer (XRechnung 3.0.1) | – | ✔ eigene Vorschau | |
| Login-Optionen, Benutzerkonto, Postfachvertreter | – | – | im Portal |
| Mein Unternehmenskonto (Anmeldung bei anderen Behördendiensten) | – | – | im Portal |
| Übertragungsprotokoll als PDF | ERiC-Druck | – | offener Punkt in ADR-011 |

## 5. Hilfe und Infoseiten

Die Hilfe liegt unter `https://www.elster.de/eportal/helpGlobal?themaGlobal=<Schlüssel>`; der Schlüssel steht jeweils in
Klammern.

### 5.1 Themen der Hilfe

| Thema | Inhalt in Kürze |
| --- | --- |
| Registrierung (`help_registrierung`) | Kontotypen Privatperson (Identifikationsnummer) und Organisation (Steuernummer), Identifizierung per Brief oder online, Login-Optionen mit der Tabelle aus 5.2, Zugangserneuerung |
| Formulare (`formulare_eop`) | Verteiler auf rund 150 Ausfüllhilfen je Formular und Jahr |
| Steuerkontoabfrage (`help_stka`) | vier Schritte bis zur Freischaltung, siehe 5.3 |
| Abholung von Bescheiddaten (`help_bescheiddaten`) | freiwilliger Service der Länder, siehe 5.4 |
| Bescheide in elektronischer Form (`help_diva`) | Einwilligung, Regelfall ab 2027, Bekanntgabe am vierten Tag, Liste der Bescheidarten, siehe 5.4 |
| Postfachvertreter (`help_Postfachvertreter_faq`) | nur für Organisationskonten: eine andere Person derselben Organisation ruft Nachrichten ab, 1 Minute bis 3 Jahre, höchstens 10 Vertreter |
| Benutzerkonto (`benutzerkonto`) | E-Mail, Benachrichtigungen je Vorgang, Löschen des Kontos; Warnung 28 und 7 Tage vor dem Löschen eines Entwurfs |
| Profile (`profile`) | Vorbelegung von Formularen; eigenes Profil mit USt-IdNr. für die Zusammenfassende Meldung |
| Datensicherheit, IT-Sicherheit (`help_datasecurity`, `help_techsecurity`) | Zertifikatsdatei ist kopierbar und jede Kopie gleichwertig; für Organisationen empfiehlt ELSTER den Sicherheitsstick; Gültigkeit drei Jahre |
| Datenschutz (`datenschutz_public`) | Abrufe und Abrufversuche der Steuerkontoabfrage werden zwei Jahre gespeichert |
| Häufige Fragen zu Mein ELSTER (`help_eop`) | Kosten, mehrere Konten je Steuernummer, ElsterSecure, Sicherheitsstick, Verlängerung und Wechsel des Zertifikats, Vollmachten |
| FAQ zu ELSTER (`help_elster_eop`) | Korrektur gesendeter Erklärungen, Verweis auf die Softwareliste |
| FAQ von Arbeitgebern (`help_arbeitgeber_eop`) | ELStAM-Abruf, Monatslisten, Lohnsteuerbescheinigung, siehe 5.6 |
| FAQ von Arbeitnehmern (`help_arbeitnehmer_eop`) | ELStAM aus Sicht des Arbeitnehmers |
| FAQ zu elektronischen Vollmachten (`help_vollmachten_faq`) | Vollmachtarten, Freischaltung, Gründe für eine nicht freigeschaltete Steuerkontoabfrage |
| Glossar, Barrierefreiheit, Chat, Hotline | Begriffe; Erklärung zur Barrierefreiheit; Hotline werktags 7 bis 22 Uhr, nur technische Fragen |

### 5.2 Login-Optionen: was womit geht

Tabelle „Registrierung mit Steuernummer der Organisation“ aus `help_registrierung`:

| Funktion | ElsterSecure | Zertifikatsdatei | Sicherheitsstick | Signaturkarte |
| --- | --- | --- | --- | --- |
| Steuererklärungen, Steueranmeldungen und weitere Formulare | ja | ja | ja | ja |
| Abruf von Bescheinigungen (nur steuerberatende Berufe) | ja | ja | ja | ja |
| Abruf von Bescheiden und sonstigen Schreiben | ja | ja | ja | ja |
| Arbeitgeberfunktionen für ELStAM | ja | ja | ja | ja |
| Steuerkontoabfrage | ja | – | ja | ja |
| Verwaltung von Vollmachten | ja | – | ja | ja |
| Datenaustausch für Kommunen, Verbände und andere Institutionen | ja | ja | ja | ja |
| Qualifizierung für Lohnsteuerhilfevereine | ja | – | ja | ja |
| Formulare bei BZStOnline | ja | ja | ja | ja |

Für ein Konto mit Identifikationsnummer (Privatperson) steht bei Steuerkontoabfrage und Vollmachten in allen Spalten
„ja“, auch bei der Zertifikatsdatei.

Dazu aus den häufigen Fragen:

- ElsterSecure funktioniert nur in Mein ELSTER; die Nutzung mit Software anderer Anbieter ist „in Planung“. Wer
  ElsterSecure nutzt, soll für Software eine Zertifikatsdatei als weitere Login-Option anlegen.
- Mit Organisationskonto und Zertifikatsdatei wird „Vollmachten verwalten“ nicht angezeigt. Abhilfe: ElsterSecure
  hinzufügen oder über die Zugangserneuerung auf Stick oder Karte wechseln. Ein direkter Wechsel von der Datei auf Stick
  oder Karte ist nicht vorgesehen.
- Das Zertifikat gilt drei Jahre. Verlängert wird per Login vor dem Ablauf; danach bleibt nur die Zugangserneuerung mit
  neuer Identitätsprüfung. Nach der Verlängerung gilt nur die neue Datei, jede hinterlegte Kopie ist zu ersetzen.
- Organisationszertifikate dürfen kontrolliert an Mitarbeiter gegeben werden, persönliche Zertifikate nie.
- Je Steuernummer sind mehrere Organisationskonten möglich (bis 200 Zertifikate mit Datei).

Die Hilfe widerspricht sich an einer Stelle: Ein älterer Eintrag der häufigen Fragen nennt für die Steuerkontoabfrage
nur die Signaturkarte, wie das ERiC-Handbuch.

### 5.3 Steuerkonto und Vollmachten

- Weg laut `help_stka`: Registrierung als Vollmachtnehmer (in der Regel 7 Tage), Abrufvollmacht mit Steuernummer
  anlegen, Vollmachtcode per Brief (in der Regel 14 Tage) in der Vollmachtnehmersicht eingeben, warten bis „aktiv“ (in
  der Regel 14 Tage). Danach: Formulare und Leistungen → Steuerkontoabfrage → Geleistete Zahlungen, Offene Beträge,
  Sollstellungen.
- Die Abrufvollmacht erlaubt nur Abrufe, keine Vertretung. Sie ist ausdrücklich „auch für den eigenen Steuerfall“
  gedacht und gilt je Steuernummer.
- Gründe, warum die Abfrage trotz Vollmacht nicht freigeschaltet ist: Vollmacht noch nicht eingearbeitet,
  Hinderungsgründe wie ein Insolvenzverfahren, nur die Finanzamtsnummer statt der Steuernummer angegeben.
- Die Softwareliste führt die Steuerkontoabfrage als Funktion von Fremdsoftware; über die Vollmachtsdatenbank der
  Kammern ist sie für Steuerberater nach etwa vier Tagen frei.

### 5.4 Bescheide und Bescheiddaten

- **Elektronischer Bescheid:** rechtsverbindlich, ersetzt das Papier, gilt am vierten Tag nach der Bereitstellung als
  bekannt gegeben, gleich ob abgerufen. Die Benachrichtigung per E-Mail ist unverschlüsselt. Abruf über die Software,
  mit der übermittelt wurde, und immer auch über Mein ELSTER. Ab Anfang 2027 ohne Einwilligung; wer Papier will, stellt
  den Antrag auf dauerhafte postalische Bekanntgabe.
- **Bereitgestellt werden** laut Hilfe: Einkommensteuerbescheide, Gewerbesteuermessbescheide und
  Körperschaftsteuerbescheide in allen Ländern; Gewerbesteuerbescheide einiger Kommunen; Stundung, Erlass und sonstige
  Schreiben noch nicht in allen Ländern. Umsatzsteuerbescheide nennt die Liste nicht.
- **Bescheiddaten:** Kennzahlen des Bescheids zum Abgleich mit der Erklärung, ohne rechtliche Wirkung, zusätzlich zum
  Bescheid. Für Einkommensteuer, Umsatzsteuer und Gewerbesteuermessbetrag, nicht für die Körperschaftsteuer und nicht zu
  geänderten Bescheiden. Mein ELSTER beantragt sie von selbst, Fremdsoftware nur, wenn der Hersteller es vorsieht.
  Abholbar 180 Tage; abgeholte Daten werden nach 60 Tagen gelöscht.
- Abgabebestätigungen im Posteingang gibt es nur für Abgaben über Mein ELSTER, nicht für Fremdsoftware.

### 5.5 Nachrichten ans Finanzamt

- Anhänge bei Fristverlängerung, Anpassung der Vorauszahlungen und Einspruch: höchstens 20, je 10 MB und 200 Seiten,
  zusammen 36,91 MB. Ein längerer Anhang wird ohne Rückmeldung gelöscht.
- Anhänge bei Belegnachreichung und sonstiger Nachricht im Portal: je 104,85 MB, zusammen 1,07 GB.
- Einspruch: Zeitraum nur bei Lohnsteuer-Anmeldung und Umsatzsteuer-Voranmeldung, Aktenzeichen nur bei der Grundsteuer.
- Änderung der Bankverbindung ersetzt kein SEPA-Lastschriftmandat; das geht gesondert ans Finanzamt.
- Zusammenfassende Meldung: Berichtigung binnen drei Monaten, je Meldezeitraum eine eigene Berichtigung.

### 5.6 Arbeitgeber

- ELStAM: Anmeldung frühestens am ersten Tag der Beschäftigung, Merkmale spätestens fünf Werktage danach; Monatslisten
  bis zum fünften Werktag des Folgemonats. Nach jeder Verlängerung des Zertifikats muss damit mindestens eine An-, Ab-
  oder Ummeldung laufen.
- Lohnsteuerbescheinigung: Übermittlung bis zum letzten Februartag des Folgejahres. Das Verarbeitungsprotokoll kommt
  zeitversetzt und ist mit demselben Zertifikat abzuholen. Storno und Korrektur brauchen die Kennung der ursprünglichen
  Lieferung.

### 5.7 Fremdsoftware und Rechtsrahmen

- Für amtlich vorgeschriebene Datensätze ist ERiC vorgeschrieben (§ 87a Abs. 6 AO). §§ 87b bis 87d AO regeln die
  Pflichten von Herstellern und die Übermittlung im Auftrag.
- Die Softwareliste nennt als Funktionen von Fremdsoftware, die im Portal kein Formular haben: E-Bilanz,
  ELStAM-Arbeitgeberabruf, Abholung der Protokolle zu Mitteilungen (ElsterKMV), Steuerkontoabfrage, Zerlegung der
  Körperschaftsteuer.
- Der E-Rechnungs-Viewer und „Mein Unternehmenskonto“ (Anmeldung bei Diensten anderer Behörden mit dem
  Organisationszertifikat) haben keine Schnittstelle für Fremdsoftware.

## 6. Empfehlungen für OpenBuchhaltung

Geordnet nach Dringlichkeit.

1. **Postfach automatisch abrufen und Fristen zeigen.** Mit § 122a AO in der Fassung ab 2027 kommt der Bescheid ohne
   Einwilligung elektronisch und gilt am vierten Tag als bekannt gegeben. Nötig sind: täglicher Abruf je Gesellschaft,
   Benachrichtigung bei neuem Dokument, Bekanntgabetag und Ende der Einspruchsfrist am Beleg und in der
   Fristenübersicht. Empfang bestätigen wie bisher nach dem Ablegen. Die Fristberechnung gibt es schon für Einsprüche. Laut Hilfe kommen
   für Kapitalgesellschaften vor allem Körperschaftsteuer- und Gewerbesteuermessbescheide elektronisch.
2. **ERiC 45 einbinden** für Voranmeldung und Lohnsteuer-Anmeldung 2027 *(umgesetzt am 31.12.2026)*, danach Gewerbe- und Körperschaftsteuer 2026.
3. **Bescheiddaten anfordern und abgleichen.** Handbuch (Kap. 7.4) und Hilfe sehen die Rückübermittlung für Umsatz- und
   Gewerbesteuererklärung vor, für die Körperschaftsteuer nicht. Nötig sind: den Wunsch in der Erklärung
   setzen (heute steht dort „nein“), die Datensätze abholen und ablegen, die Werte der übermittelten Erklärung
   gegenüberstellen. Abweichungen führen zum vorhandenen Einspruch. Die Feldnamen der Datensätze sind zu klären.
4. **Lohn vervollständigen**, sobald jemand mit OpenBuchhaltung abrechnet: Lohnsteuerbescheinigung ab 2026 als
   `LSTMitteilung` im Verfahren ElsterKMV samt Abholen des Verarbeitungsprotokolls, danach ELStAM. Beides steht schon als
   offen in ADR-013. Die Beschreibung der KMV-Datenarten liegt nicht im ERiC-Paket, sondern unter www.esteuer.de.
5. **Kapitalertragsteuer-Anmeldung** für Gewinnausschüttungen: Anmeldung in der Frist des § 44 Abs. 1 EStG, Buchung von
   Kapitalertragsteuer und Solidaritätszuschlag, Steuerbescheinigung für die Gesellschafter. Passt zur vorhandenen
   Körperschaftsteuererklärung mit Einlagenrückgewähr.
6. **Dauerfristverlängerung und Sondervorauszahlung** über die Datenart der Voranmeldung.
7. **Kleine Ergänzungen bei den Nachrichten:** Einspruch ergänzen oder einschränken, Stundung mit Fragebogen.
8. **Ablauf des Zertifikats ankündigen:** einige Wochen vorher bei den Fristen und in den Firmendaten warnen, mit dem
   Hinweis, dass nur das Portal verlängert und danach die neue Datei zu hinterlegen ist. Heute erscheint erst die
   Markierung „abgelaufen“.
9. **Status der elektronischen Bekanntgabe anzeigen** (nur lesen), damit sichtbar ist, ob Bescheide im Postfach zu
   erwarten sind.
10. **Zuwendungsbestätigungen** erst, wenn gemeinnützige Gesellschaften OpenBuchhaltung tatsächlich nutzen (Verfahren
   ElsterKMV, mit Organisationszertifikat).
11. **Steuerkonto** zuletzt. Zwei Wege sind denkbar, beide unbelegt: ein Sicherheitsstick (braucht den Treiber am
    Rechner, auf dem ERiC läuft, und ein Verfahren für die PIN) oder das persönliche Zertifikat eines Vollmachtnehmers,
    der mit Identifikationsnummer registriert ist und eine Abrufvollmacht für die Steuernummer der Gesellschaft hat.
    Für den zweiten Weg müsste OpenBuchhaltung je Abruf ein anderes Zertifikat als das der Gesellschaft zulassen.

## 7. Was im Portal bleiben sollte

- Registrierung, Login-Optionen, Verlängerung des Zertifikats, Besitzer und Löschen des Kontos.
- Vollmachten und Postfachvertreter: einmalige Vorgänge mit Briefen und Wartezeiten.
- Einwilligung zur elektronischen Bekanntgabe und Antrag auf postalische Bekanntgabe: rechtliche Erklärungen, die der
  Steuerpflichtige selbst abgibt.
- Einmalige oder seltene Anträge: Fragebogen zur steuerlichen Erfassung, Forschungszulage, verbindliche Auskunft,
  Änderung von Adresse und Bankverbindung.
- Alles zur Einkommensteuer, zu Grundsteuer, Erbschaft und Schenkung.

OpenBuchhaltung sollte an den passenden Stellen sagen, dass und wo etwas im Portal zu erledigen ist, wie jetzt bei der
Steuerkontoabfrage.

## 8. Offene Fragen

- Wie sind die Bescheiddatensätze zu Umsatz- und Gewerbesteuer aufgebaut, und gibt es sie für die Körperschaftsteuer?
- Kommen Umsatzsteuerbescheide elektronisch? Die Liste der Hilfe nennt sie nicht.
- Nimmt ELSTER über ERiC für die Steuerkontoabfrage den Sicherheitsstick oder die Zertifikatsdatei eines Privatkontos
  mit Abrufvollmacht an? Das Handbuch nennt nur die Signaturkarte, die Hilfe-Tabelle mehr.
- Die Grenzen für Anhänge im Portal (zusammen 36,91 MB) weichen von der Grenze in OpenBuchhaltung (38,7 MB) ab; zu
  prüfen ist, welche für ERiC gilt.
- Aufbau von `LSTMitteilung` und `Zuwendungsbestaetigung` (Unterlagen unter www.esteuer.de).
