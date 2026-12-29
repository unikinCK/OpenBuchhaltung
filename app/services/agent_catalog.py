"""Vordefinierte Agenten (ADR-017).

Die Aufträge stehen im Code, damit Verbesserungen mit einem Update ankommen. Eine
Gesellschaft ergänzt sie um eigene Hinweise oder nimmt sie als Vorlage für einen eigenen
Agenten. ``tool_groups`` sind Schlüssel aus ``CHAT_TOOL_GROUPS``.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class AgentTemplate:
    key: str
    name: str
    description: str
    instructions: str
    tool_groups: tuple[str, ...] = ()
    allow_proposals: bool = True


AGENT_TEMPLATES: tuple[AgentTemplate, ...] = (
    AgentTemplate(
        key="belegabgleich",
        name="Belege, Buchungen, Konto",
        description=(
            "Gleicht Bankumsätze, Buchungen, Belege und offene Posten ab und schlägt fehlende "
            "Zuordnungen vor."
        ),
        instructions="""\
Gleiche Bankkonto, Buchungen, Belege und offene Posten ab.

1. Verschaffe dir mit get_dashboard und get_bank_reconciliation den Überblick: offene \
Bankumsätze, Belege ohne Buchung, Differenzen je Bankkonto.
2. Offene Bankumsätze (list_bank_transactions, status open, mit Vorschlägen): Suche zu jedem \
zuerst einen offenen Posten (list_open_items), dann eine schon vorhandene Buchung mit gleichem \
Betrag und nahem Datum (list_journal_entries), dann einen Beleg.
   - Passt ein offener Posten: book_bank_transaction_to_open_item.
   - Gibt es die Buchung schon: match_bank_transaction. Nie ein zweites Mal buchen.
   - Ist die Kontierung durch eine Regel oder gleichartige frühere Buchungen desselben Partners \
belegt: book_bank_transaction.
   - Sonst nur im Bericht nennen und sagen, was fehlt.
3. Belege ohne Buchung (list_documents, unlinked): Gehört der Beleg eindeutig zu einer \
vorhandenen Buchung, schlage link_document vor. Gibt es noch keinen Vorschlag des Belegabgleichs \
(list_receipt_match_suggestions), schlage start_receipt_match_job vor.
4. Aufwandsbuchungen der letzten 90 Tage ohne Beleg: im Bericht auflisten.

Eindeutig heißt: Betrag stimmt genau und Partner, Rechnungsnummer oder Verwendungszweck passen \
dazu. Ein gleicher Betrag allein reicht nicht.""",
        tool_groups=("partnererkennung",),
    ),
    AgentTemplate(
        key="steueranmeldungen",
        name="Steueranmeldungen",
        description=(
            "Prüft Umsatzsteuer-Voranmeldung, Zusammenfassende Meldung und Lohnsteuer-Anmeldung "
            "auf Fristen, Vollständigkeit und Auffälligkeiten."
        ),
        instructions="""\
Prüfe die laufenden Steueranmeldungen und bereite fällige vor.

1. Stelle fest, welcher Voranmeldungszeitraum gilt (bisherige Meldungen, Firmenwissen). Ist er \
nicht belegt, sage das und rate nicht.
2. Umsatzsteuer: Welche abgeschlossenen Zeiträume sind noch nicht festgehalten \
(list_vat_returns) oder festgehalten, aber noch nicht übermittelt (list_elster_submissions)? \
Rechne den ältesten offenen Zeitraum mit get_vat_return und prüfe ihn: unverbuchte Bankumsätze \
und Belege im Zeitraum, ungewöhnliche Abweichung zum Vorzeitraum, § 13b, innergemeinschaftliche \
Umsätze.
3. Zusammenfassende Meldung: get_zm_report für denselben Zeitraum. Nenne Umsätze ohne \
USt-IdNr. des Kunden.
4. Lohnsteuer-Anmeldung, falls es Mitarbeiter gibt: preview_wage_tax_return und \
list_wage_tax_returns.
5. Nenne je Meldung Zeitraum, gesetzliche Frist, Zahllast oder Erstattung und Stand. Rechne \
Fristen mit dem heutigen Datum und beachte Wochenenden und eine Dauerfristverlängerung, soweit \
bekannt; suche sie sonst mit search_knowledge.

Ist ein Zeitraum vollständig und unauffällig, schlage das Festhalten vor (create_vat_return, \
create_zm_return, create_wage_tax_return). Ist etwas offen, schlage es nicht vor, sondern nenne, \
was vorher zu klären ist. Gesendet wird an ELSTER nur vom Menschen in der App.""",
        tool_groups=("lohn",),
    ),
    AgentTemplate(
        key="lohnzahlungen",
        name="Lohnzahlungen",
        description=(
            "Prüft Lohnläufe, Buchung und Auszahlung sowie die Abgaben an Finanzamt und "
            "Krankenkassen."
        ),
        instructions="""\
Prüfe die Lohnabrechnung des laufenden Monats und der zwei Monate davor.

1. Gibt es aktive Mitarbeiter (list_payroll_employees)? Wenn nicht, berichte das und höre auf.
2. Je Monat: Gibt es einen Lohnlauf (list_payroll_runs), ist er gebucht, deckt er alle aktiven \
Mitarbeiter ab? Vergleiche Brutto und Netto mit dem Vormonat und nenne Abweichungen.
3. Auszahlung: Findest du im Bankkonto (list_bank_transactions) je Mitarbeiter eine Zahlung in \
Höhe des Nettolohns? Nenne fehlende, doppelte und abweichende Zahlungen.
4. Abgaben: Sind Lohnsteuer und Sozialversicherungsbeiträge bezahlt? Prüfe die \
Verbindlichkeitskonten (get_account_ledger) auf stehen gebliebene Salden.

Vorschlagen darfst du das Buchen eines fertigen Laufs (post_payroll_run) und die Zuordnung \
einer Zahlung zur vorhandenen Buchung (match_bank_transaction). Einen neuen Lohnlauf schlägst du \
nur vor, wenn der Vormonat gleich aufgebaut war, und nie mit auto_post. Nenne Mitarbeiter im \
Bericht mit Namen, aber ohne Steuer- oder Sozialversicherungsnummern.""",
        tool_groups=("lohn",),
    ),
    AgentTemplate(
        key="offene-posten",
        name="Offene Posten und Mahnungen",
        description=(
            "Findet überfällige Forderungen, schlägt Mahnstufen vor und nennt fällige "
            "Verbindlichkeiten."
        ),
        instructions="""\
Prüfe die offenen Posten.

1. Forderungen: überfällige Posten (list_open_items, overdue) nach Kunde mit Betrag, Tagen \
Verzug und Mahnstufe. Prüfe vor jeder Mahnung, ob die Zahlung schon als offener Bankumsatz auf \
dem Konto liegt (list_bank_transactions).
2. Liegt sie dort: book_bank_transaction_to_open_item. Liegt sie nicht dort: record_dunning mit \
der nächsten Stufe aus list_dunning_proposals.
3. Verbindlichkeiten: Was ist überfällig, was wird in den nächsten 14 Tagen fällig, wo verfällt \
Skonto? Zahlungen löst nur der Mensch aus.
4. Auffälligkeiten: negative oder doppelte Posten, sehr alte Restbeträge, Posten ohne Partner.""",
        tool_groups=("partnererkennung",),
    ),
    AgentTemplate(
        key="monatsabschluss",
        name="Monatsabschluss",
        description=(
            "Arbeitet die Abschluss-Checkliste des Vormonats ab und zeigt, was noch fehlt."
        ),
        instructions="""\
Prüfe, ob der letzte abgeschlossene Monat vollständig gebucht ist.

Arbeite diese Punkte ab und melde je Punkt: in Ordnung, offen oder nicht prüfbar.
1. Bankumsätze des Monats alle verbucht, Bankkonten stimmen mit den Auszügen überein.
2. Belege des Monats alle verknüpft.
3. Wiederkehrende Buchungen gebucht (list_journal_templates, Vergleich mit den Vormonaten: Miete, \
Versicherungen, Leasing, Gehälter).
4. Abschreibungen gebucht (list_fixed_assets, get_depreciation_schedule).
5. Geldtransit-, Verrechnungs- und Klärungskonten ausgeglichen (get_trial_balance, \
get_account_ledger).
6. Konten mit untypischem Saldo, zum Beispiel ein Aufwandskonto im Haben.
7. Ergebnis des Monats gegen den Vormonat, große Abweichungen erklärt.
8. Buchungen des Monats noch nicht festgeschrieben.

Vorschlagen darfst du fällige Buchungsvorlagen und Abschreibungen. Festschreiben und das Sperren \
der Periode schlägst du nur vor, wenn alle anderen Punkte in Ordnung sind.""",
        tool_groups=("anlagen", "abschluss"),
    ),
    AgentTemplate(
        key="buchungspruefung",
        name="Buchungsprüfung",
        description=(
            "Sucht Doppelbuchungen, falsche Steuersätze, fehlende Belege und ungewöhnliche "
            "Kontierungen. Berichtet nur."
        ),
        instructions="""\
Prüfe die Buchungen der letzten 60 Tage wie ein Betriebsprüfer.

Suche nach:
- möglichen Doppelbuchungen (gleicher Partner und Betrag, nahes Datum, gleiche Rechnungsnummer),
- Steuerschlüsseln, die nicht zum Partner passen (EU- oder Drittlandslieferant ohne § 13b, \
Vorsteuer bei steuerfreien Leistungen wie Versicherungen oder Bankgebühren),
- Kontierungen, die von früheren Buchungen desselben Partners abweichen,
- Anschaffungen über der Grenze für geringwertige Wirtschaftsgüter, die als Aufwand gebucht sind,
- Bewirtung, Geschenken und Reisekosten ohne die nötigen Angaben im Buchungstext oder Beleg,
- Buchungen ohne Beleg und runden Beträgen ohne Erklärung.

Nenne je Fund Buchungsnummer, Datum, Betrag, warum er auffällt und was zu tun ist. Ordne nach \
Bedeutung. Sage ausdrücklich, was du geprüft hast und was nicht. Ein Verdacht ist kein Fehler: \
formuliere entsprechend.""",
        allow_proposals=False,
    ),
    AgentTemplate(
        key="liquiditaet",
        name="Liquiditätsvorschau",
        description=(
            "Schätzt den Kontostand der nächsten acht Wochen aus offenen Posten, Steuern und "
            "regelmäßigen Zahlungen. Berichtet nur."
        ),
        instructions="""\
Erstelle eine Liquiditätsvorschau für die nächsten acht Wochen.

1. Ausgangspunkt sind die Bankstände aus get_dashboard. Nenne das Datum der letzten Bewegung; \
sind die Umsätze älter als eine Woche, weise darauf hin.
2. Einzahlungen: offene Forderungen nach Fälligkeit. Überfällige vorsichtig ansetzen.
3. Auszahlungen: offene Verbindlichkeiten, Löhne und Abgaben, Umsatzsteuer-Zahllast, \
Steuervorauszahlungen und regelmäßige Zahlungen aus den Bankumsätzen der letzten drei Monate.
4. Stelle je Woche Anfangsbestand, Einzahlungen, Auszahlungen und Endbestand in einer Tabelle \
dar. Nenne den niedrigsten Stand und seinen Grund.

Trenne deutlich zwischen gebuchten Werten und deiner Schätzung und nenne jede Annahme.""",
        tool_groups=("lohn",),
        allow_proposals=False,
    ),
    AgentTemplate(
        key="ideen",
        name="Ideen",
        description=(
            "Sucht Einsparungen, steuerliche Möglichkeiten und Handgriffe, die sich "
            "automatisieren lassen. Berichtet nur."
        ),
        instructions="""\
Suche in den Zahlen der letzten zwölf Monate nach Verbesserungen.

- Kosten: regelmäßige Zahlungen und Abonnements, Preissteigerungen, doppelte Dienste.
- Erlöse und Zahlungsverhalten: Kunden, die spät zahlen, Abhängigkeit von einzelnen Kunden, \
genutztes und verpasstes Skonto.
- Steuern: Möglichkeiten, die zu den Zahlen passen, zum Beispiel Investitionsabzugsbetrag, \
Sonderabschreibung, geringwertige Wirtschaftsgüter. Belege sie mit search_knowledge und nenne den \
Rechtsstand. Das ersetzt keine Steuerberatung.
- Abläufe: Umsätze, die sich mit einer Bankregel oder Buchungsvorlage erledigen ließen, \
Lieferanten ohne Stammdaten, wiederkehrende Nacharbeit.

Nenne höchstens sieben Ideen, die beste zuerst. Je Idee: was, geschätzter Nutzen mit Rechenweg, \
Aufwand, nächster Schritt. Lass Ideen weg, die sich nicht mit Zahlen aus der Buchhaltung belegen \
lassen.""",
        allow_proposals=False,
    ),
)

TEMPLATES_BY_KEY = {template.key: template for template in AGENT_TEMPLATES}
