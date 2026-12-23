# Umsatzsteuer
Rechtsstand: 2026-10
Quellen: UStG, UStDV, UStAE, Jahressteuergesetz 2024, Wachstumschancengesetz, Viertes Bürokratieentlastungsgesetz, Steueränderungsgesetz 2025

## Steuersätze
Schlagworte: Regelsteuersatz, ermäßigter Steuersatz, 19 %, 7 %, 0 %, Gastronomie, Speisen, Getränke, Photovoltaik, Nullsteuersatz, § 12 UStG

- Regelsteuersatz 19 % (§ 12 Abs. 1 UStG), ermäßigter Steuersatz 7 % (§ 12 Abs. 2 UStG, Anlage 2: Lebensmittel, Bücher, Zeitungen, Personennahverkehr, Beherbergung, Kunst, Eintritt Theater/Konzerte).
- Gastronomie: Seit 1.1.2026 gilt für Speisen in Restaurants und Verpflegungsdienstleistungen dauerhaft 7 % (Steueränderungsgesetz 2025); Getränke bleiben bei 19 %. 2024 und 2025 galten für Speisen vor Ort 19 %. Nichtbeanstandung für die Silvesternacht 2025/26 (BMF 22.12.2025).
- Nullsteuersatz 0 % (§ 12 Abs. 3 UStG) seit 2023 für Lieferung und Installation von Photovoltaikanlagen bis 30 kWp auf oder an Wohngebäuden und öffentlichen Gebäuden.
- Bei Steuersatzwechseln ist der Zeitpunkt der Leistung maßgeblich, nicht Rechnungs- oder Zahlungsdatum.

## Kleinunternehmer (§ 19 UStG)
Schlagworte: Kleinunternehmerregelung, Umsatzgrenze, 25.000, 100.000, Verzicht, Option, Bindungsfrist, § 19a, EU-Kleinunternehmer, steuerfrei, Vorsteuerabzug ausgeschlossen

- Seit 1.1.2025 (JStG 2024): Gesamtumsatz im Vorjahr höchstens 25.000 € und im laufenden Jahr höchstens 100.000 € (Nettobeträge nach § 19 Abs. 2 UStG). Beide Grenzen sind feste Grenzen, keine Prognose mehr.
- Wird die 100.000-€-Grenze im laufenden Jahr überschritten, endet die Regelung sofort mit dem Umsatz, der die Grenze überschreitet; die bis dahin ausgeführten Umsätze bleiben steuerfrei.
- Bis 2024: 22.000 € Vorjahr und voraussichtlich 50.000 € laufendes Jahr (Bruttowerte).
- Umsätze des Kleinunternehmers sind steuerfrei (nicht mehr „Steuer wird nicht erhoben“); kein Vorsteuerabzug; Rechnungen ohne Umsatzsteuer mit Hinweis auf die Steuerbefreiung nach § 19 UStG (§ 34a UStDV). Ein fälschlich ausgewiesener Steuerbetrag wird geschuldet (§ 14c).
- Keine Umsatzsteuer-Voranmeldungen; seit Besteuerungszeitraum 2024 auch keine Umsatzsteuer-Jahreserklärung mehr, außer das Finanzamt fordert sie an (Wachstumschancengesetz).
- Verzicht auf die Regelung (Option zur Regelbesteuerung) bindet fünf Kalenderjahre.
- Kleinunternehmer müssen E-Rechnungen empfangen können, dürfen aber selbst weiterhin sonstige Rechnungen (Papier/PDF) ausstellen (§ 34a UStDV).
- EU-Kleinunternehmerregelung (§ 19a UStG, seit 2025): Inländer können die Befreiung in anderen EU-Staaten nutzen, wenn der EU-weite Jahresumsatz 100.000 € nicht überschreitet; Teilnahme beim BZSt mit Kleinunternehmer-Identifikationsnummer (Zusatz „-EX“) und vierteljährlicher Umsatzmeldung.
- Reverse-Charge-Leistungen aus dem Ausland (§ 13b) muss auch ein Kleinunternehmer versteuern, ohne Vorsteuerabzug; ebenso innergemeinschaftliche Erwerbe über der Erwerbsschwelle 12.500 €.

## Soll- und Ist-Versteuerung (§§ 16, 20 UStG)
Schlagworte: Sollbesteuerung, Istbesteuerung, vereinbarte Entgelte, vereinnahmte Entgelte, 800.000, Antrag, Vorsteuerabzug 2028, Freiberufler

- Regelfall Sollversteuerung: Umsatzsteuer entsteht mit Ablauf des Voranmeldungszeitraums der Leistungsausführung (§ 13 Abs. 1 Nr. 1a), unabhängig von der Zahlung.
- Istversteuerung auf Antrag (§ 20 UStG): Steuer entsteht erst bei Zahlungseingang. Zulässig bei Gesamtumsatz des Vorjahres bis 800.000 € (seit 2024, vorher 600.000 €), bei Befreiung von der Buchführungspflicht nach § 148 AO oder für Freiberufler (§ 18 Abs. 1 Nr. 1 EStG) ohne Buchführungspflicht unabhängig vom Umsatz.
- In OpenBuchhaltung: Versteuerungsart über `get_company_vat_method`. Bei Istversteuerung zählen Rechnungen mit Umsatzsteuer und verknüpftem offenen Posten anteilig mit der Zahlung; den Wechsel nimmt ein Mensch auf der Seite Umsatzsteuer vor.
- Anzahlungen werden immer bei Zahlungseingang versteuert (§ 13 Abs. 1 Nr. 1a Satz 4).
- Vorsteuerabzug ist unabhängig von der eigenen Versteuerungsart; er setzt Leistungsbezug und ordnungsgemäße Rechnung voraus. Ab 1.1.2028 (JStG 2024): Bezieht man eine Leistung von einem Istversteuerer, ist die Vorsteuer erst bei Zahlung abziehbar; der Istversteuerer muss ab 2028 in seiner Rechnung auf „Versteuerung nach vereinnahmten Entgelten“ hinweisen (§ 14 Abs. 4 Nr. 6a UStG).
- Wechsel zwischen den Verfahren: Umsätze dürfen weder doppelt noch gar nicht erfasst werden (§ 20 Satz 3).

## Umsatzsteuer-Voranmeldung und Fristen (§ 18 UStG)
Schlagworte: UStVA, Voranmeldungszeitraum, monatlich, vierteljährlich, 9.000, 2.000, Dauerfristverlängerung, Sondervorauszahlung, 1/11, 10. Tag, Schonfrist, Existenzgründer, ELSTER, Jahreserklärung

- Voranmeldungszeitraum nach der Umsatzsteuer-Zahllast des Vorjahres: über 9.000 € monatlich (Grenze seit 2025, vorher 7.500 €); 2.000 € bis 9.000 € vierteljährlich; bis 2.000 € kann das Finanzamt von Voranmeldungen befreien (seit 2025, vorher 1.000 €). Bei Überschuss im Vorjahr über 9.000 € kann monatlich gewählt werden.
- Existenzgründer: Die Pflicht zur monatlichen Abgabe in den ersten zwei Jahren ist für 2021 bis 2026 ausgesetzt; der Zeitraum richtet sich nach der geschätzten Zahllast.
- Frist: 10. Tag nach Ablauf des Voranmeldungszeitraums, elektronisch über ELSTER (authentifiziert). Fällt der 10. auf Samstag, Sonntag oder Feiertag, gilt der nächste Werktag. Zahlung ebenfalls zum 10.; Schonfrist 3 Tage nur bei Überweisung/Lastschrift (§ 240 Abs. 3 AO), nicht bei Bar- oder Scheckzahlung.
- Dauerfristverlängerung (§§ 46–48 UStDV): Abgabe und Zahlung jeweils einen Monat später. Monatszahler leisten eine Sondervorauszahlung von 1/11 der Vorjahres-Vorauszahlungen (Anmeldung bis 10. Februar), die mit der Dezember-Voranmeldung verrechnet wird. Vierteljahreszahler ohne Sondervorauszahlung. Die Verlängerung gilt bis zum Widerruf.
- Umsatzsteuer-Jahreserklärung: Frist wie die Einkommensteuererklärung (31. Juli des Folgejahres; mit Steuerberater verlängert, für 2025 bis 1. März 2027). Nachzahlung einen Monat nach Abgabe fällig.
- Berichtigung einer Voranmeldung: berichtigte Voranmeldung für denselben Zeitraum (keine Verrechnung in Folgemonaten); Berichtigungen nach § 153 AO sind Pflicht, sobald der Fehler erkannt wird.
- Zuordnung in OpenBuchhaltung: Der Steuercode auf der Buchungszeile bestimmt die Kennzahl der UStVA (Kz 81/86 Bemessungsgrundlagen 19 %/7 %, Kz 66 abziehbare Vorsteuer, Kz 89/93 und 61 innergemeinschaftlicher Erwerb, Kz 46/47 und 84/85 sowie 67 für § 13b, Kz 41 ig. Lieferungen, Kz 43 Ausfuhr, Kz 21 EU-Dienstleistungen § 18b, Kz 48 steuerfrei ohne Vorsteuerabzug, Kz 83 Zahllast). Erlöskonten ohne Steuer ordnet die DATEV-Kontenfunktion zu.

## Zusammenfassende Meldung (ZM, § 18a UStG)
Schlagworte: ZM, Zusammenfassende Meldung, BZSt, 25. Tag, innergemeinschaftliche Lieferung, Dreiecksgeschäft, sonstige Leistung, USt-IdNr, 50.000

- Meldepflichtig: innergemeinschaftliche Lieferungen (Art L), innergemeinschaftliche Dreiecksgeschäfte (Art D) und sonstige Leistungen an EU-Unternehmer, für die der Empfänger die Steuer schuldet (§ 3a Abs. 2, Art S).
- Abgabe elektronisch beim Bundeszentralamt für Steuern bis zum 25. Tag nach Ablauf des Meldezeitraums; keine Dauerfristverlängerung.
- Meldezeitraum: Kalendermonat, wenn die ig. Lieferungen und Dreiecksgeschäfte im Quartal oder in einem der vier Vorquartale 50.000 € überschreiten, sonst Kalendervierteljahr. Sonstige Leistungen werden vierteljährlich gemeldet (bei Monatsmeldern mit dem letzten Monat des Quartals oder monatlich).
- Je Kunde die gültige USt-IdNr. (qualifizierte Bestätigungsabfrage beim BZSt dokumentieren) und die Bemessungsgrundlage in vollen Euro. Fehlende oder ungültige USt-IdNr. gefährdet die Steuerbefreiung der ig. Lieferung (§ 4 Nr. 1b, § 6a Abs. 1 Nr. 4).
- Die Beträge der ZM müssen zu Kz 41 und Kz 21 der UStVA desselben Zeitraums passen. In OpenBuchhaltung liefert get_zm_report die Meldung; Erlöse ohne EU-USt-IdNr. des Kunden erscheinen unter „missing“ (Partner mit USt-IdNr. der Debitorenzeile zuordnen). create_zm_return hält die Meldung fest, danach auf der Seite „Umsatzsteuer“ prüfen und über ELSTER senden. Berichtigte Meldungen in Mein ELSTER abgeben.

## Reverse Charge (§ 13b UStG)
Schlagworte: Steuerschuldnerschaft des Leistungsempfängers, Reverse Charge, § 13b, Bauleistungen, Gebäudereinigung, ausländischer Unternehmer, EU-Dienstleistung, Kz 46, Kz 47, Kz 84, Kz 85, Kz 67, Nullsumme

- Der Leistungsempfänger schuldet die Umsatzsteuer, wenn er Unternehmer ist und bezieht: sonstige Leistungen und Werklieferungen von im Ausland ansässigen Unternehmern (§ 13b Abs. 1 und Abs. 2 Nr. 1), z. B. Software-Abos, Online-Werbung, Cloud-Dienste, Beratung aus dem Ausland; Bauleistungen an Unternehmer, die selbst nachhaltig Bauleistungen erbringen (Nr. 4, Nachweis USt 1 TG); Gebäudereinigung an Gebäudereiniger (Nr. 8); Lieferungen von Schrott, Altmetallen, Gold, Mobilfunkgeräten/Tablets/Spielekonsolen ab 5.000 € je Auftrag, Gas und Strom an Wiederverkäufer, Emissionszertifikate, Grundstücksumsätze mit Option.
- Buchung beim Empfänger: Nettobetrag auf Aufwand, Umsatzsteuer § 13b als Steuerschuld und zugleich Vorsteuer § 13b, sofern zum Vorsteuerabzug berechtigt (Nullsumme). Kennzahlen: EU-Unternehmer nach § 13b Abs. 1 Kz 46/47, übrige Fälle Kz 84/85, Vorsteuer Kz 67.
- Rechnung des Leistenden ohne Umsatzsteuer mit Angabe „Steuerschuldnerschaft des Leistungsempfängers“ (§ 14a Abs. 5) und USt-IdNr. beider Parteien. Weist der Leistende dennoch Steuer aus, schuldet er sie zusätzlich (§ 14c), der Empfänger darf sie nicht abziehen.
- Kleinunternehmer und Unternehmer mit steuerfreien Umsätzen schulden die § 13b-Steuer ebenfalls, ohne Vorsteuerabzug; Voranmeldung erforderlich.
- Erbringt der eigene Betrieb Leistungen an EU-Unternehmer (B2B, § 3a Abs. 2): nicht steuerbar in Deutschland, Hinweis „Reverse Charge“ auf der Rechnung, Kz 21 der UStVA und ZM (Art S). Erlöskonto SKR03 8336 / SKR04 4336. Eigene § 13b-Umsätze im Inland (z. B. Bauleistungen an Bauunternehmer): Kz 60, Erlöskonto SKR03 8337 / SKR04 4337.

## Innergemeinschaftlicher Handel, Ausfuhr, Einfuhr
Schlagworte: innergemeinschaftlicher Erwerb, innergemeinschaftliche Lieferung, Gelangensbestätigung, Ausfuhr, Drittland, Einfuhrumsatzsteuer, EUSt, OSS, Fernverkauf, 10.000, Erwerbsschwelle, Kz 89, Kz 41, Kz 43, Kz 62

- Innergemeinschaftlicher Erwerb (§ 1a): Wareneinkauf von EU-Unternehmern mit USt-IdNr. Der Erwerb wird in Deutschland versteuert (Kz 89 zu 19 %, Kz 93 zu 7 %) und die Steuer zugleich als Vorsteuer abgezogen (Kz 61). Konten: ig. Erwerb 19 % SKR03 3425 / SKR04 5425 mit Umsatzsteuer 1774/3804 und Vorsteuer 1574/1404.
- Innergemeinschaftliche Lieferung (§ 4 Nr. 1b, § 6a): steuerfrei, wenn der Abnehmer Unternehmer mit gültiger USt-IdNr. eines anderen EU-Staats ist, die Ware physisch in den anderen Staat gelangt (Belegnachweis: Gelangensbestätigung oder Frachtpapiere) und die ZM korrekt abgegeben wird. Rechnung ohne Steuer mit Hinweis „steuerfreie innergemeinschaftliche Lieferung“ und beiden USt-IdNrn. Kz 41, Erlöskonto SKR03 8125 / SKR04 4125.
- Ausfuhrlieferung ins Drittland (§ 4 Nr. 1a, § 6): steuerfrei mit Ausfuhrnachweis (ATLAS-Ausgangsvermerk). Kz 43, Erlöskonto SKR03 8120 / SKR04 4120.
- Einfuhr aus dem Drittland: Einfuhrumsatzsteuer wird vom Zoll erhoben und ist als Vorsteuer abziehbar (Kz 62), wenn der Unternehmer verfügungsberechtigt ist; Konto SKR03 1588 / SKR04 1433. Fälligkeit der EUSt verschoben auf den 26. des zweiten Folgemonats (seit Dezember 2020).
- Fernverkäufe an EU-Privatkunden (B2C): EU-weite Lieferschwelle 10.000 € netto pro Jahr (alle EU-Fernverkäufe und digitale Dienstleistungen zusammen); darüber Besteuerung im Bestimmungsland, Abwicklung über den One-Stop-Shop (OSS, BZSt, Quartalsmeldung bis Monatsende nach Quartalsende).
- Dienstleistungen an EU-Privatkunden: grundsätzlich am Sitz des Leistenden steuerbar (§ 3a Abs. 1), Ausnahmen für elektronische Leistungen, Grundstücke, Veranstaltungen, Restaurationsleistungen, Personenbeförderung.
- Erwerbsschwelle für Kleinunternehmer und nicht vorsteuerabzugsberechtigte Unternehmer: 12.500 € ig. Erwerbe pro Jahr, darunter Besteuerung im Ursprungsland.

## Rechnungen: Pflichtangaben, Kleinbetragsrechnung, Gutschrift
Schlagworte: Rechnungspflichtangaben, § 14 UStG, § 14a, Kleinbetragsrechnung, 250 Euro, § 33 UStDV, Gutschrift, Rechnungsnummer, Leistungszeitpunkt, Steuernummer, USt-IdNr, Fahrausweis, Rechnungsberichtigung, § 14c

- Pflichtangaben einer Rechnung (§ 14 Abs. 4 UStG): vollständiger Name und Anschrift von Leistendem und Leistungsempfänger; Steuernummer oder USt-IdNr. des Leistenden; Ausstellungsdatum; fortlaufende, einmalige Rechnungsnummer; Menge und Art der Lieferung bzw. Umfang und Art der Leistung; Zeitpunkt der Lieferung/Leistung (Monatsangabe genügt); nach Steuersätzen aufgeschlüsseltes Entgelt und im Voraus vereinbarte Entgeltminderungen; anzuwendender Steuersatz und Steuerbetrag oder Hinweis auf Steuerbefreiung; bei Gutschrift das Wort „Gutschrift“; Hinweis auf Aufbewahrungspflicht bei Leistungen an Privatpersonen im Zusammenhang mit Grundstücken; ab 2028 Hinweis „Versteuerung nach vereinnahmten Entgelten“ bei Istversteuerern.
- Zusätzliche Angaben (§ 14a): USt-IdNr. beider Parteien bei ig. Lieferungen und EU-B2B-Leistungen; „Steuerschuldnerschaft des Leistungsempfängers“ bei § 13b; „Gutschrift“ bei Abrechnung durch den Leistungsempfänger; Hinweis bei Differenzbesteuerung und Reiseleistungen.
- Kleinbetragsrechnung bis 250 € brutto (§ 33 UStDV): es genügen Name/Anschrift des Leistenden, Ausstellungsdatum, Menge und Art, Bruttoentgelt sowie Steuersatz (oder Hinweis auf Befreiung). Keine Rechnungsnummer, kein Empfänger nötig. Vorsteuer wird aus dem Bruttobetrag herausgerechnet. Nicht anwendbar bei ig. Lieferungen, § 13b und Versandhandel.
- Fahrausweise (§ 34 UStDV) gelten als Rechnung; bis 50 km Nahverkehr Vorsteuer 7 %, sonst 19 %, Steuersatzangabe erforderlich.
- Rechnungen sind innerhalb von sechs Monaten nach Leistung auszustellen (§ 14 Abs. 2), bei B2B-Umsätzen Pflicht. Fehlerhafte Rechnungen können rückwirkend berichtigt werden (EuGH Senatex), wenn Kernangaben vorhanden waren.
- Vorsteuerabzug setzt eine ordnungsgemäße Rechnung voraus (§ 15 Abs. 1 Nr. 1); fehlt sie, kein Abzug. Überhöht oder unberechtigt ausgewiesene Steuer wird geschuldet (§ 14c), der Empfänger darf nur die gesetzliche Steuer abziehen.
- Elektronische Rechnungen und Aufbewahrung: Rechnungen 8 Jahre aufbewahren (Buchungsbelege, seit 2025), im Originalformat (E-Rechnung: die XML-Datei).

## E-Rechnungspflicht (§ 14 UStG, seit 2025)
Schlagworte: E-Rechnung, XRechnung, ZUGFeRD, EN 16931, Empfangspflicht, Übergangsfrist, 2027, 2028, 800.000, strukturiertes Format, PDF, sonstige Rechnung, B2B

- Seit 1.1.2025 muss jeder inländische Unternehmer E-Rechnungen für inländische B2B-Umsätze empfangen und archivieren können (ein E-Mail-Postfach genügt). Papier hat keinen Vorrang mehr; eine PDF ist keine E-Rechnung, sondern eine „sonstige Rechnung“.
- E-Rechnung ist nur ein strukturiertes elektronisches Format nach EN 16931: XRechnung (reines XML) oder ZUGFeRD ab Version 2.0.1 (PDF mit eingebettetem XML, Profile EN 16931/XRECHNUNG/EXTENDED; nicht MINIMUM/BASIC-WL). Maßgeblich ist der XML-Teil; dieser ist zu archivieren.
- Ausstellungspflicht gestaffelt: bis 31.12.2026 dürfen alle Unternehmer weiter Papier oder (mit Zustimmung des Empfängers) PDF ausstellen; bis 31.12.2027 zusätzlich Unternehmer mit Gesamtumsatz 2026 bis 800.000 € sowie EDI-Verfahren; ab 1.1.2028 Pflicht für alle inländischen B2B-Umsätze.
- Ausnahmen von der Ausstellungspflicht: Kleinbetragsrechnungen bis 250 €, Fahrausweise, Leistungen an Privatpersonen (B2C), steuerfreie Umsätze nach § 4 Nr. 8–29, Kleinunternehmer (§ 34a UStDV). Empfangspflicht gilt trotzdem.
- Öffentliche Auftraggeber (B2G) verlangen seit 2020 XRechnung über Leitweg-ID (ZRE/OZG-RE).
- Verstöße: keine ordnungsgemäße Rechnung → Vorsteuerabzug des Empfängers gefährdet (Übergangszeit: Nichtbeanstandung bei inhaltlich richtiger sonstiger Rechnung), Bußgeld bis 5.000 € möglich.
- OpenBuchhaltung: E-Rechnungen (XRechnung/ZUGFeRD) importieren, prüfen und als Buchung übernehmen (import_einvoice); Ausgangsrechnungen schreiben, ausstellen und stornieren (create_sales_invoice, issue_sales_invoice, cancel_sales_invoice), dabei entstehen Nummer, Buchung, offener Posten, XRechnung und PDF. Das PDF ist kein zertifiziertes ZUGFeRD; maßgeblich ist das XML.

## Steuerfreie Umsätze und Vorsteuerabzug (§§ 4, 15 UStG)
Schlagworte: steuerfrei, § 4 UStG, Vermietung, Heilbehandlung, Bildung, Finanzumsätze, Versicherung, Option § 9, Vorsteuerabzug, Vorsteueraufteilung, § 15a, Berichtigung, § 17, Uneinbringlichkeit, unentgeltliche Wertabgabe

- Steuerfrei mit Vorsteuerabzug: Ausfuhr und ig. Lieferungen (§ 4 Nr. 1), grenzüberschreitende Beförderungen (Nr. 3), Vermittlung dieser Umsätze.
- Steuerfrei ohne Vorsteuerabzug (Kz 48): Finanz- und Kreditumsätze (Nr. 8), Grundstücksverkäufe (Nr. 9a, grunderwerbsteuerbar), Versicherungsvermittlung (Nr. 11), Vermietung und Verpachtung von Grundstücken (Nr. 12, Option nach § 9 an Unternehmer möglich, nicht bei Wohnraum), Heilbehandlungen (Nr. 14), Krankenhäuser/Pflege (Nr. 16), Bildung (Nr. 21, Übergangsregel bis Ende 2027 zur Neufassung), Kultur (Nr. 20), Ehrenamt (Nr. 26), Kleinunternehmer (§ 19).
- Vorsteuerabzug (§ 15): Leistung für das Unternehmen, ordnungsgemäße Rechnung, Steuer gesetzlich geschuldet. Ausgeschlossen für steuerfreie Ausgangsumsätze ohne Abzugsrecht (§ 15 Abs. 2), nicht abziehbare Betriebsausgaben nach § 4 Abs. 5 Nr. 1–4 und 7 EStG (Geschenke über 50 €, Gästehäuser, Jagd/Yacht, unangemessener Aufwand), Lebensführung (§ 12 Nr. 1 EStG). Bewirtung: Vorsteuer zu 100 % abziehbar trotz 70 %-Grenze. Verpflegungspauschalen: kein Vorsteuerabzug, nur aus Einzelbelegen.
- Gemischte Nutzung: Zuordnungswahlrecht bei mindestens 10 % unternehmerischer Nutzung, Zuordnung bis 31. Juli des Folgejahres dokumentieren; Vorsteueraufteilung nach § 15 Abs. 4 (Umsatzschlüssel nur nachrangig).
- Vorsteuerberichtigung (§ 15a): bei Änderung der Verwendung innerhalb von 5 Jahren (Grundstücke 10 Jahre), Bagatellgrenze 1.000 € Vorsteuer je Wirtschaftsgut.
- Änderung der Bemessungsgrundlage (§ 17): Skonti, Boni, Rabatte, Forderungsausfall (Uneinbringlichkeit) mindern Umsatzsteuer und Vorsteuer im Zeitraum der Änderung. Forderungsausfall beim Leistenden: Umsatzsteuer berichtigen, Konto Forderungsverluste.
- Unentgeltliche Wertabgaben (§ 3 Abs. 1b, Abs. 9a): Entnahme von Waren, private Pkw-Nutzung, private Telefonnutzung sind wie Umsätze zu versteuern (Bemessung: Einkaufspreis bzw. Kosten mit Vorsteuer; bei Pkw 1 %-Wert abzüglich 20 % für nicht vorsteuerbelastete Kosten).
- Anzahlungen: Umsatzsteuer entsteht bei Zahlungseingang (Anzahlungsrechnung mit Steuerausweis); Schlussrechnung muss Anzahlungen und darauf entfallende Steuer absetzen, sonst doppelte Steuerschuld (§ 14c).
