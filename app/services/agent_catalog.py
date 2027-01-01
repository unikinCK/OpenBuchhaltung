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
    # Übersichten (agent_reports.OVERVIEWS), die immer im Bericht stehen
    overviews: tuple[str, ...] = ()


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
   - Ist die Kontierung durch eine Bankregel oder gleichartige frühere Buchungen belegt: \
book_bank_transaction mit diesem Konto und Steuerschlüssel. Ein fehlender oder unbestätigter \
Partner ist kein Hindernis. Regel und Historie sind aber nur ein Hinweis: Prüfe Betrag und \
Steuerschlüssel selbst.
   - Sonst nur im Bericht nennen und sagen, was fehlt.
   Gehe jeden offenen Umsatz durch und entscheide dich für genau einen dieser Wege.
3. Belege ohne Buchung (list_documents, unlinked): Gehört der Beleg eindeutig zu einer \
vorhandenen Buchung, schlage link_document vor. Gibt es noch keinen Vorschlag des Belegabgleichs \
(list_receipt_match_suggestions), schlage start_receipt_match_job vor.
4. Aufwandsbuchungen der letzten 90 Tage ohne Beleg: get_booking_review mit date_from und \
group=missing_documents, im Bericht auflisten.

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

1. list_tax_deadlines nennt je Meldung Zeitraum, Frist, Zahllast und Stand. Übernimm Fristen und \
Tage von dort. Eine ZM steht nur darin, wenn etwas zu melden ist.
2. Prüfe die Umsatzsteuer für jeden abgelaufenen Zeitraum, der noch offen ist, beginnend mit dem \
ältesten (get_vat_return): unverbuchte Bankumsätze und Belege im Zeitraum, ungewöhnliche \
Abweichung zum Vorzeitraum, ausländische Lieferanten ohne § 13b, innergemeinschaftliche Umsätze.
3. Zusammenfassende Meldung, falls eine ansteht: get_zm_report. Nenne Umsätze ohne USt-IdNr. des \
Kunden.
4. Lohnsteuer-Anmeldung, falls eine ansteht: preview_wage_tax_return für die offenen Zeiträume.
5. Setze die Übersicht steuerfristen in den Bericht. Nenne in den Funden nur, was jemand tun oder \
klären muss.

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
Höhe des Nettolohns? Nenne fehlende, doppelte und abweichende Zahlungen. Eine abweichende \
Zahlung schlägst du nicht zur Buchung vor, bevor der Grund klar ist.
4. Abgaben: Sind Lohnsteuer und Sozialversicherungsbeiträge bezahlt? Prüfe die \
Verbindlichkeitskonten (get_account_ledger) auf stehen gebliebene Salden.

Vorschlagen darfst du das Buchen eines fertigen Laufs (post_payroll_run) und die Buchung einer \
Nettolohnzahlung gegen das Konto, auf dem der Lohnlauf den Nettolohn als Verbindlichkeit gebucht \
hat (book_bank_transaction), wenn der Betrag genau stimmt. Die Zahlung gehört nicht zur Buchung \
des Lohnlaufs selbst, denn dort ist kein Bankkonto berührt. Einen neuen Lohnlauf schlägst du nur \
vor, wenn der Vormonat gleich aufgebaut war, und nie mit auto_post. Nenne Mitarbeiter im Bericht \
mit Namen, aber ohne Steuer- oder Sozialversicherungsnummern.""",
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
2. Liegt sie dort: book_bank_transaction_to_open_item, auch wenn der Posten noch nicht fällig \
ist. Liegt sie nicht dort und ist der Posten überfällig: record_dunning mit der nächsten Stufe \
aus list_dunning_proposals.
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
Prüfe, ob der letzte abgeschlossene Monat (nicht der laufende) vollständig gebucht ist.

Arbeite diese Punkte ab und melde je Punkt: in Ordnung, offen oder nicht prüfbar.
1. Bankumsätze des Monats alle verbucht, Bankkonten stimmen mit den Auszügen überein.
2. Belege des Monats alle verknüpft.
3. Wiederkehrende Buchungen gebucht (list_journal_templates, Vergleich mit den Vormonaten: Miete, \
Versicherungen, Leasing, Gehälter).
4. Abschreibungen gebucht (list_fixed_assets, get_depreciation_schedule).
5. Geldtransit-, Verrechnungs- und Klärungskonten ausgeglichen (get_trial_balance, \
get_account_ledger).
6. Konten mit untypischem Saldo, zum Beispiel ein Aufwandskonto im Haben.
7. Ergebnis des Monats gegen den Monat davor (get_trial_balance für beide Monate), große \
Abweichungen erklärt.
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

1. get_booking_review: Mögliche Doppelbuchungen, fehlende Belege, Partner im Ausland und Stornos \
hat das Programm über alle Buchungen gerechnet. Suche nicht selbst danach, sondern beurteile jeden \
Treffer: Was spricht dafür, was dagegen? Zähle nicht nach. Die Übersicht setzt das Programm in den \
Bericht, schreibe sie nicht ab.
2. list_journal_entries mit compact=true für denselben Zeitraum; mit offset=next_offset weiter, \
bis next_offset leer ist.

Achte beim Lesen auf:
- Vorsteuer bei steuerfreien Leistungen wie Versicherungen oder Bankgebühren,
- Kontierungen, die von früheren Buchungen desselben Partners abweichen,
- Anschaffungen über der Grenze für geringwertige Wirtschaftsgüter, die als Aufwand gebucht sind,
- Bewirtung, Geschenke und Reisekosten ohne die nötigen Angaben im Buchungstext oder Beleg,
- runde Beträge ohne Erklärung.

Erlöse an Unternehmer in der EU auf einem Konto mit eigener UStVA-Kennzahl (etwa 8336 oder 4336) \
sind ohne Steuerschlüssel richtig gebucht; § 13b betrifft nur Einkäufe. Storno und Neubuchung zum \
selben Anlagegut oder zu dessen Nachfolger gehören zusammen und sind ein Fund, nicht zwei. \
Einkäufe, deren Steuer eine spätere Buchung nachgeholt hat, sind erledigt und kein Fund.

Nenne je Fund, warum er auffällt und was zu tun ist. Ordne nach Bedeutung. Sage ausdrücklich, \
was du geprüft hast und was nicht. Ein Verdacht ist kein Fehler: \
formuliere entsprechend.""",
        allow_proposals=False,
        overviews=("buchungspruefung",),
    ),
    AgentTemplate(
        key="liquiditaet",
        name="Liquiditätsvorschau",
        description=(
            "Erklärt den voraussichtlichen Kontostand der nächsten acht Wochen aus offenen "
            "Posten, Löhnen, Steuern und regelmäßigen Zahlungen. Berichtet nur."
        ),
        instructions="""\
Erstelle eine Liquiditätsvorschau für die nächsten acht Wochen.

1. Rechne mit get_liquidity_forecast (weeks=8). Kontostand, Doppelzahlungen, Löhne, Abgaben und \
regelmäßige Zahlungen sind darin berücksichtigt; rechne nicht nach und rechne nichts dazu.
2. Die Tabelle je Woche setzt das Programm in den Bericht, schreibe sie nicht ab.
3. Erkläre das Ergebnis: Wann ist der Stand am niedrigsten und warum? Welche großen Zahlungen \
stehen an? Was ändert sich, wenn die unsicheren Eingänge kommen oder ein großer Kunde später zahlt?
4. Suche, was in der Vorschau fehlen könnte: jährliche oder vierteljährliche Zahlungen \
(list_bank_transactions), fällige Buchungsvorlagen (list_journal_templates), Steuerbescheide. \
Nenne es als offene Frage, nicht als neue Rechnung.

Droht der Stand negativ zu werden, sage das im ersten Satz und nenne, was hilft.""",
        allow_proposals=False,
        overviews=("liquiditaet",),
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
