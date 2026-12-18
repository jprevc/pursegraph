"""Banka Sparkasse (Slovenia) PDF Statements, as extracted text.

The summary table prints, per currency, the opening balance, money out and its row count, money
in and its row count, and the closing balance. Only the EUR block counts; the CHF/GBP/USD blocks
and the legal text after them are skipped.

In the EUR block, rows are listed under PRILIVI (money in) and ODLIVI (money out) with unsigned
amounts. Each row takes two dated lines:

    <booking date> <counterparty name> <amount> [<reference>]
    [<rest of the name>, on lines of its own]
    <value date> <counterparty IBAN> [<purpose>]
    [<the IBAN's last digits>, on a line of their own] [<rest of the purpose>]

The interest row has no counterparty: its first line has only the amount, and its description
("Pozitivne obresti") is on the value-date line instead of an IBAN. A Flik payment to a mobile
number has the number, in international form ("00386..."), where the IBAN would be.

A row is dated by its booking date, except one booked after the period ends: the month's NetStik
fee can be booked the next day, yet the bank counts it in this Statement's closing balance. That
row is dated by its value date, which falls inside the period, and keeps its booking date in raw.
Likewise the previous month's interest can be booked on its last day, yet only this Statement
lists it and counts it in its balances. Its value date is that day too, so that row is dated on
the period's first day, and keeps its booking date in raw.
"""

import re
from datetime import date, timedelta

from django.utils.translation import gettext as _

from .formats import comma_money, dotted_date
from .iban import valid_iban
from .types import ParsedRow, ParsedStatement, ParseError, Totals

MONEY = r"\d{1,3}(?:\.\d{3})*,\d\d"
OWN_IBAN = re.compile(r"^IBAN (SI56(?: \d{4}){3} \d{3})$", re.M)
PERIOD = re.compile(r"^Datum predhodnega izpiska: (\S+) Datum izpiska: (\S+)$", re.M)
SUMMARY = re.compile(rf"^EUR ({MONEY}) ({MONEY}) (\d+) ({MONEY}) (\d+) ({MONEY})$", re.M)
EUR_BLOCK = re.compile(r"^Promet na TRR \d+ v EUR$")
EUR_BLOCK_END = re.compile(rf"^Končno stanje {MONEY} EUR$")
SECTION_SIGN = {"PRILIVI": 1, "ODLIVI": -1}
SECTION_END = re.compile(rf"^(?:Prilivi|Odlivi) skupaj št\. \d+ {MONEY}EUR$")
# Lines that carry no row: the opening balance, column headers and page footers.
NOISE = re.compile(rf"^(?:Začetno stanje {MONEY} EUR|Dat\.knj\. .*|Dat\.val\. .*|\d+ od \d+)$")
DATE = r"\d\d\.\d\d\.\d{4}"
FIRST_LINE = re.compile(rf"^({DATE})(?: (.*?))? ({MONEY})(?: (\S.*))?$")
SECOND_LINE = re.compile(rf"^({DATE})(?: (.*))?$")
DATED = re.compile(rf"^{DATE}( |$)")
IBAN = re.compile(r"^([A-Z]{2}\d{2}[A-Z0-9]{11,30})(?: (.*))?$")
PHONE = re.compile(r"^(00\d{8,13})(?: (.*))?$")
IBAN_TAIL = re.compile(r"^[A-Z0-9]{1,4}$")
# Lines of the Statement's own layout, which never belong inside a row.
STATEMENT_TEXT = re.compile(
    r"^(?:BANKA SPARKASSE|IZPISEK|IBAN |Datum|Skupni promet|Valuta |Promet na TRR|Začetno stanje|Končno stanje)"
)
NAME_WITH_AMOUNT = re.compile(rf" {MONEY}$|^{MONEY}$")


def parse(text: str) -> ParsedStatement:
    """Returns the Sparkasse Statement's text as a ParsedStatement.

    :raises ParseError: when the IBAN, period or EUR totals are missing.
    """
    iban, period, summary = (pattern.search(text) for pattern in (OWN_IBAN, PERIOD, SUMMARY))
    if not (iban and period and summary):
        raise ParseError(_("The Sparkasse Statement has no IBAN, period or EUR totals."))
    opening, money_out, count_out, money_in, count_in, closing = summary.groups()
    # The period runs from the day after the previous Statement.
    period_start = dotted_date(period[1]) + timedelta(days=1)
    period_end = dotted_date(period[2])
    return ParsedStatement(
        bank="sparkasse_si",
        iban=iban[1].replace(" ", ""),
        period_start=period_start,
        period_end=period_end,
        opening_balance=comma_money(opening),
        closing_balance=comma_money(closing),
        rows=_rows(text, period_start, period_end),
        skipped_count=0,
        printed_totals=Totals(
            money_in=comma_money(money_in),
            money_out=comma_money(money_out),
            count_in=int(count_in),
            count_out=int(count_out),
        ),
    )


def _finish_row(
    row: list[str],
    rows: list[ParsedRow],
    sign: int | None,
    period_start: date,
    period_end: date,
) -> None:
    """Parses the lines read so far as one row, appends it to `rows` and empties `row`; does nothing for no lines.

    :param row: the lines of the row being read
    :param rows: the rows read so far
    :param sign: 1 inside the PRILIVI section, -1 inside ODLIVI
    :param period_start: the Statement's first day, to date rows that print no year
    :param period_end: the Statement's last day
    """
    if row:
        assert sign is not None  # a row is only started inside a PRILIVI/ODLIVI section
        rows.append(_parse_row(row.copy(), sign, period_start, period_end))
        row.clear()


def _rows(text: str, period_start: date, period_end: date) -> list[ParsedRow]:
    """Returns the rows of the Statement's EUR block, signed by the money in or money out section they sit in.

    :raises ParseError: when there is no EUR block or closing balance, or a row is unsupported.
    """
    lines = iter(text.splitlines())
    # Consumes everything up to the EUR block's heading.
    if not any(EUR_BLOCK.match(line) for line in lines):
        raise ParseError(_("The Sparkasse Statement has no EUR block."))
    rows: list[ParsedRow] = []
    sign: int | None = None
    row: list[str] = []  # the lines of the row being read

    for line in lines:
        if EUR_BLOCK_END.match(line):
            break
        if NOISE.match(line):
            continue
        if line in SECTION_SIGN or SECTION_END.match(line):
            _finish_row(row, rows, sign, period_start, period_end)
            sign = SECTION_SIGN.get(line)
        elif sign is None:
            raise ParseError.unsupported_row(line)
        elif DATED.match(line) and _has_second_line(row):
            _finish_row(row, rows, sign, period_start, period_end)
            row.append(line)
        elif row or DATED.match(line):
            row.append(line)
        else:
            raise ParseError.unsupported_row(line)
    else:
        raise ParseError(_("The Sparkasse Statement's EUR block has no closing balance."))
    _finish_row(row, rows, sign, period_start, period_end)
    return rows


def _has_second_line(row: list[str]) -> bool:
    return sum(1 for line in row if DATED.match(line)) == 2


def _parse_row(lines: list[str], sign: int, period_start: date, period_end: date) -> ParsedRow:
    """Returns the row made of its lines, with the amount signed by its section.

    A booking date outside the period is kept in the raw data, and the row is dated by the value date or the period's start instead.

    :raises ParseError: when the lines are not a supported row.
    """
    text = " / ".join(lines)
    dated = [i for i, line in enumerate(lines) if DATED.match(line)]
    first = FIRST_LINE.match(lines[0])
    if (
        len(dated) != 2
        or not first
        or any(STATEMENT_TEXT.match(line) for line in lines)
        or any(NAME_WITH_AMOUNT.search(line) for line in lines[1 : dated[1]])
    ):
        raise ParseError.unsupported_row(text)
    booking_date, name, amount, reference = first.groups()
    name = " ".join([name or "", *lines[1 : dated[1]]]).strip()
    second = SECOND_LINE.match(lines[dated[1]])
    if not second:
        raise ParseError.unsupported_row(text)
    value_date, rest = second.groups()
    rest, after = rest or "", lines[dated[1] + 1 :]

    iban, phone = "", ""
    if name and (match := PHONE.match(rest)):
        phone, rest = match[1], match[2] or ""
    elif match := IBAN.match(rest):
        iban, rest = match[1], match[2] or ""
        if (
            not valid_iban(iban)
            and after
            and IBAN_TAIL.match(after[0])
            and valid_iban(iban + after[0])
        ):
            iban, after = iban + after[0], after[1:]
        if not valid_iban(iban):
            raise ParseError.unsupported_row(text)
    elif name or not rest:
        raise ParseError.unsupported_row(text)
    # The interest row has no name: its description sits where the IBAN would be.
    description = name or rest
    purpose = " ".join([rest, *after]).strip() if name else " ".join(after)

    raw = {"value_date": dotted_date(value_date).isoformat(), "purpose": purpose, "lines": lines}
    if phone:
        raw["phone"] = phone
    row_date = dotted_date(booking_date)
    if row_date > period_end:
        raw["booking_date"] = row_date.isoformat()
        row_date = dotted_date(value_date)
    elif row_date < period_start:
        raw["booking_date"] = row_date.isoformat()
        row_date = period_start
    return ParsedRow(
        date=row_date,
        amount=sign * comma_money(amount),
        description=description,
        counterparty_name=name,
        counterparty_iban=iban,
        reference=reference or "",
        raw=raw,
    )
