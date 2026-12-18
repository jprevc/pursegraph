"""Re-parsing stored Statement files, to see what a parser fix would change, and to apply it.

`reparse()` parses a Statement's stored original file again and compares the result with what
is stored: the Statement's own fields and the Transactions on it. It only reads; nothing is changed.
`apply_changes()` then takes the changed Transactions' fields on in place.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from django.db import transaction
from django.db.models import Q

from . import webhooks
from .error_reports import report_parse_error
from .importer import ImportRejected, check_balances_and_totals, run_automatic_steps
from .models import Part, Source, Statement, Transaction
from .parsers import ParsedRow, ParsedStatement, ParseError, parse
from .transfers import WINDOW

# The Transaction fields a parser sets, apart from the date the rows are matched by.
# `raw` is left out: it is everything the parser saw, so any parser change shows there.
ROW_FIELDS = (
    "amount",
    "description",
    "counterparty_name",
    "counterparty_iban",
    "reference",
    "running_balance",
    "is_fee",
)
# The fields the automatic steps read: a change to one gives the Transaction its outcome again.
RERUN_FIELDS = (
    "amount",
    "description",
    "counterparty_name",
    "counterparty_iban",
    "reference",
    "is_fee",
)
# What a Duplicate was matched by: the rest of it comes from the Statement that first had it.
DUPLICATE_FIELDS = ("amount", "running_balance")
STATEMENT_FIELDS = ("period_start", "period_end", "opening_balance", "closing_balance")


@dataclass(frozen=True)
class FieldChange:
    """One field that differs between the stored value and the re-parsed one."""

    name: str
    stored: Any
    parsed: Any


@dataclass(frozen=True)
class ChangedRow:
    """A stored Transaction the re-parsed Statement still has, with some of its fields different."""

    transaction: Transaction
    row: ParsedRow
    changes: list[FieldChange]


@dataclass(frozen=True)
class OutcomeChange:
    """A Transaction whose outcome applying a re-parse changed, each described for the Member."""

    transaction: Transaction
    before: str
    after: str


@dataclass
class ReparseResult:
    """A Statement re-parsed: its differences against what is stored, or why it couldn't be."""

    statement: Statement
    error: str = ""
    """Why the file couldn't be re-parsed, or why the re-parsed Statement would be rejected."""
    statement_changes: list[FieldChange] = field(default_factory=list)
    changed: list[ChangedRow] = field(default_factory=list)
    added: list[ParsedRow] = field(default_factory=list)
    """Rows the re-parsed Statement has that no stored Transaction matches."""
    removed: list[Transaction] = field(default_factory=list)
    """Transactions on the Statement that no re-parsed row matches."""

    @property
    def has_differences(self) -> bool:
        """Whether re-parsing found anything different from what is stored."""
        return bool(self.statement_changes or self.changed or self.added or self.removed)


def reparse(statement: Statement) -> ReparseResult:
    """Returns what parsing the Statement's stored file again would change, without saving anything.

    The result's error says why it could not be compared: a missing file, a parse failure, or balances or totals that don't match.
    """
    result = ReparseResult(statement)
    name = statement.file.name
    if not name or not statement.file.storage.exists(name):
        result.error = "the stored file is missing"
        return result
    try:
        with statement.file.open("rb") as file:
            content = file.read()
        parsed = parse(content, statement.format)
    except ParseError as error:
        report_parse_error(error)
        result.error = str(error)
        return result
    except Exception as error:
        # A parser bug, say, fails this Statement only.
        result.error = f"{type(error).__name__}: {error}"
        return result

    result.statement_changes = _statement_changes(statement, parsed)
    _diff_rows(result, list(statement.transactions.all()), _duplicate_ids(statement), parsed.rows)
    try:
        check_balances_and_totals(parsed)
    except ImportRejected as rejection:
        diagnosis = rejection.diagnosis
        assert diagnosis is not None
        if not diagnosis.balances_add_up:
            result.error = (
                f"the balances don't add up: opening {diagnosis.opening_balance}"
                f" + rows {diagnosis.rows_total} ≠ closing {diagnosis.closing_balance}"
            )
        else:
            result.error = (
                f"the rows don't match the printed totals: printed {diagnosis.printed_totals},"
                f" parsed {diagnosis.parsed_totals}"
            )
    return result


def _duplicate_ids(statement: Statement) -> set[int]:
    """The Transactions that were Duplicates on the Statement: an earlier imported Statement has them too."""
    return set(
        Transaction.statements.through.objects.filter(
            transaction__statements=statement, statement__id__lt=statement.pk
        ).values_list("transaction_id", flat=True)
    )


def _statement_changes(statement: Statement, parsed: ParsedStatement) -> list[FieldChange]:
    changes = _field_changes(statement, parsed, STATEMENT_FIELDS)
    if parsed.bank != statement.account.bank:
        changes.append(FieldChange("bank", statement.account.bank, parsed.bank))
    if parsed.iban and not statement.account.ibans.filter(iban=parsed.iban).exists():
        changes.append(FieldChange("iban", None, parsed.iban))
    return changes


def _compared_fields(
    transaction: Transaction, row: ParsedRow, duplicate_ids: set[int]
) -> tuple[str, ...]:
    """Returns the names of the fields to compare between the Transaction and the parsed row.

    A Duplicate is compared on its amount alone, plus the rest of the Duplicate fields where both have a running balance.
    """
    if transaction.pk not in duplicate_ids:
        return ROW_FIELDS
    # Like the Duplicate check, the running balance counts only where both have one.
    if transaction.running_balance is None or row.running_balance is None:
        return ("amount",)
    return DUPLICATE_FIELDS


def _field_changes(stored, parsed, names: tuple[str, ...]) -> list[FieldChange]:
    return [
        FieldChange(name, getattr(stored, name), getattr(parsed, name))
        for name in names
        if getattr(stored, name) != getattr(parsed, name)
    ]


def _diff_rows(
    result: ReparseResult,
    stored: list[Transaction],
    duplicate_ids: set[int],
    rows: list[ParsedRow],
) -> None:
    """Match the rows to the stored Transactions day by day, the closest matches first.

    First every compared field equal, then the same amount and running balance (a changed
    description, say), then the same description (a changed amount). What is left over is added
    or removed.
    """
    passes: list[Callable[[Transaction, ParsedRow], bool]] = [
        lambda stored_transaction, row: (
            not _field_changes(
                stored_transaction, row, _compared_fields(stored_transaction, row, duplicate_ids)
            )
        ),
        lambda stored_transaction, row: (
            (stored_transaction.amount, stored_transaction.running_balance)
            == (row.amount, row.running_balance)
        ),
        lambda stored_transaction, row: stored_transaction.description == row.description,
    ]
    stored_by_day = _by_day(stored)
    rows_by_day = _by_day(rows)
    for day in sorted(stored_by_day.keys() | rows_by_day.keys()):
        unmatched_stored = stored_by_day.get(day, [])
        unmatched_rows = rows_by_day.get(day, [])
        for matches in passes:
            still_unmatched = []
            for row in unmatched_rows:
                match = next(
                    (
                        stored_transaction
                        for stored_transaction in unmatched_stored
                        if matches(stored_transaction, row)
                    ),
                    None,
                )
                if match is None:
                    still_unmatched.append(row)
                    continue
                unmatched_stored.remove(match)
                compared = _compared_fields(match, row, duplicate_ids)
                if changes := _field_changes(match, row, compared):
                    result.changed.append(ChangedRow(match, row, changes))
            unmatched_rows = still_unmatched
        result.added += unmatched_rows
        result.removed += unmatched_stored


def _by_day[T: (Transaction, ParsedRow)](items: list[T]) -> dict[date, list[T]]:
    by_day: dict[date, list[T]] = {}
    for item in items:
        by_day.setdefault(item.date, []).append(item)
    return by_day


def refusal(result: ReparseResult) -> str:
    """Why `apply_changes()` won't take the differences on, if it won't; those need delete and re-import."""
    if result.statement_changes:
        return "the Statement's own fields changed"
    if result.added or result.removed:
        return "rows were added or removed"
    statement = result.statement
    duplicate_ids = _duplicate_ids(statement)
    through = Transaction.statements.through.objects
    for changed in result.changed:
        stored_transaction = changed.transaction
        others = sorted(
            through.filter(transaction=stored_transaction)
            .exclude(statement=statement)
            .values_list("statement_id", flat=True)
        )
        if stored_transaction.pk in duplicate_ids:
            return (
                f"{describe_row(stored_transaction)} is a Duplicate here; re-parse Statement {others[0]}, which first"
                " had it, instead"
            )
        if others and any(change.name in DUPLICATE_FIELDS for change in changed.changes):
            return (
                f"the amount or running balance of {describe_row(stored_transaction)} changed, but Statement"
                f"{'' if len(others) == 1 else 's'} {', '.join(map(str, others))}"
                f" {'has' if len(others) == 1 else 'have'} it too"
            )
    return ""


def describe_row(transaction_or_row) -> str:
    """A Transaction or re-parsed row on one line: its date, amount and description."""
    return f"{transaction_or_row.date} {transaction_or_row.amount:.2f} {transaction_or_row.description}"


def apply_changes(result: ReparseResult) -> list[OutcomeChange]:
    """Takes the changed Transactions' parser-set fields and `raw` on from the re-parsed rows, unless
    there is a `refusal()`.

    Those whose change could alter their automatic outcome get it again, as at import; a manual
    outcome is kept, but a Split whose amount changed is dropped, so the Transaction waits in the Review queue again.
    The Webhooks are called if Transactions wait for a Suggestion then. Returns the outcomes that changed, of these
    Transactions and of those they were or are now paired with."""
    rerun = [
        changed.transaction
        for changed in result.changed
        if changed.transaction.source != Source.MANUAL
        and any(change.name in RERUN_FIELDS for change in changed.changes)
    ]
    dropped = [
        changed.transaction
        for changed in result.changed
        if changed.transaction.is_split
        and any(change.name == "amount" for change in changed.changes)
    ]
    reach = Q(pk__in=[])
    for stored_transaction in rerun:
        reach |= Q(date__range=(stored_transaction.date - WINDOW, stored_transaction.date + WINDOW))
    affected = Transaction.objects.filter(reach).select_related(
        "subcategory__category", "counterpart"
    )
    with transaction.atomic():
        before = {
            stored_transaction.pk: (
                _outcome(stored_transaction),
                describe_outcome(stored_transaction),
            )
            for stored_transaction in affected
        }
        split_before = {
            stored_transaction.pk: describe_outcome(stored_transaction)
            for stored_transaction in dropped
        }
        for changed in result.changed:
            stored_transaction = changed.transaction
            for name in (*ROW_FIELDS, "raw"):
                setattr(stored_transaction, name, getattr(changed.row, name))
            stored_transaction.save(update_fields=[*ROW_FIELDS, "raw"])
        if dropped:
            transaction_pks = [stored_transaction.pk for stored_transaction in dropped]
            Part.objects.filter(transaction__in=transaction_pks).delete()
            Transaction.objects.filter(pk__in=transaction_pks).update(
                is_split=False,
                source="",
                decided_at=None,
                suggested_subcategory=None,
                confidence=None,
            )
        outcome_changes = [
            OutcomeChange(
                stored_transaction,
                split_before[stored_transaction.pk],
                f"{describe_outcome(stored_transaction)} (Split removed: the amount changed)",
            )
            for stored_transaction in Transaction.objects.filter(pk__in=split_before)
        ]
        if rerun:
            transaction_pks = [stored_transaction.pk for stored_transaction in rerun]
            # Like leaving Transfer in set_outcome(): the counterpart stays a one-sided Transfer.
            Transaction.objects.filter(counterpart__in=transaction_pks).update(counterpart=None)
            Transaction.objects.filter(pk__in=transaction_pks).update(
                subcategory=None,
                is_transfer=False,
                source="",
                decided_at=None,
                rule=None,
                counterpart=None,
                ambiguous_pairing=False,
                suggested_subcategory=None,
                confidence=None,
            )
            run_automatic_steps(Transaction.objects.filter(pk__in=transaction_pks))
            outcome_changes += [
                OutcomeChange(
                    stored_transaction,
                    before[stored_transaction.pk][1],
                    describe_outcome(stored_transaction),
                )
                for stored_transaction in affected.filter(pk__in=before.keys()).exclude(
                    pk__in=split_before
                )
                if _outcome(stored_transaction) != before[stored_transaction.pk][0]
            ]
        if rerun or dropped:
            webhooks.fire_if_waiting()
        return outcome_changes


def _outcome(stored_transaction: Transaction) -> tuple:
    return (
        stored_transaction.subcategory_id,
        stored_transaction.is_transfer,
        stored_transaction.counterpart_id,
        stored_transaction.ambiguous_pairing,
        stored_transaction.source,
    )


def describe_outcome(stored_transaction: Transaction) -> str:
    """The Transaction's outcome as the Member would read it, with what set it."""
    if stored_transaction.is_transfer:
        if stored_transaction.counterpart:
            pairing = f"paired with {stored_transaction.counterpart}"
        else:
            pairing = "ambiguous pairing" if stored_transaction.ambiguous_pairing else "one-sided"
        return f"Transfer, {pairing} ({Source(stored_transaction.source).label})"
    if stored_transaction.subcategory:
        subcategory = stored_transaction.subcategory
        return f"{subcategory.category} / {subcategory.name} ({Source(stored_transaction.source).label})"
    if stored_transaction.is_split:
        parts = ", ".join(
            f"{part.subcategory.category} / {part.subcategory.name} {abs(part.amount):.2f}"
            for part in stored_transaction.parts.select_related("subcategory__category")
        )
        return f"Split: {parts} ({Source(stored_transaction.source).label})"
    return "awaiting review"
