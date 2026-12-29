"""The import pipeline: one Statement file in, committed Statement and Transactions out.

It runs in two calls, because the Account may have to be asked for after parsing:

- `check_statement`: sha256 re-import check, parse, balance check, printed totals check, then
  Account detection from the Statement's own IBAN;
- `commit_statement`: into the detected Account, or one the Member picked or creates (whom it
  then belongs to), checks the opening balance and Duplicates against the Account's Coverage,
  then stores the Statement, its Transactions (less the Duplicates) and the original file,
  and gives the new Transactions their automatic outcomes (`run_automatic_steps`).

Any failure raises ImportRejected and stores nothing of that Statement.
"""

import hashlib
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import PurePath

from django.core.files.base import ContentFile
from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from pursegraph import figures

from . import webhooks
from .coverage import ONE_DAY
from .error_reports import report_parse_error
from .models import (
    Account,
    AccountIBAN,
    Bank,
    Source,
    Statement,
    Subcategory,
    Transaction,
    TransactionQuerySet,
)
from .parsers import ParsedRow, ParsedStatement, ParseError, Totals, parse
from .rules import apply_rules
from .transfers import apply_iban_rule, pair


@dataclass(frozen=True)
class NewAccount:
    """An Account to create during the import, with its owners: the importing Member, if none are named."""

    name: str
    owners: tuple = ()


@dataclass(frozen=True)
class Diagnosis:
    """Why a Statement's numbers didn't add up: its balances and printed totals against its rows."""

    opening_balance: Decimal
    rows_total: Decimal
    closing_balance: Decimal
    rows: list[ParsedRow]
    printed_totals: Totals | None
    parsed_totals: Totals

    @property
    def expected_closing(self) -> Decimal:
        """The closing balance the rows read lead to."""
        return self.opening_balance + self.rows_total

    @property
    def balances_add_up(self) -> bool:
        """Whether the Transactions add up to the Statement's closing balance."""
        return self.expected_closing == self.closing_balance


@dataclass(frozen=True)
class DayMismatch:
    """A day inside the Account's Coverage whose rows don't match the Transactions already imported."""

    day: date
    missing: list[Transaction]
    """Already imported for this day, but not on the new Statement."""
    unexpected: list[ParsedRow]
    """On the new Statement, but not among the Transactions already imported for this day."""


@dataclass(frozen=True)
class BalanceBreak:
    """Where a new Statement's running balance doesn't follow the Account's: going into `day`, the Account had
    `expected`, the Statement `balance`."""

    day: date
    expected: Decimal
    balance: Decimal


class ImportRejected(Exception):
    """The Statement was not imported (docs/design/import.md, Import copy).

    `heading` names the cause, the message says it, `next_step` says what the Member can do. The evidence, where
    there is some: `diagnosis` when the numbers didn't add up, `balances` when the Statement didn't follow on,
    `mismatch` when rows inside the Coverage didn't match, `found` what the reader found. A Statement that was
    `already_imported` is no failure; `existing` is the Statement it was, if known.
    """

    def __init__(
        self,
        message: str,
        *,
        heading: str,
        next_step: str = "",
        diagnosis: Diagnosis | None = None,
        balances: BalanceBreak | None = None,
        mismatch: list[DayMismatch] | None = None,
        found: str = "",
        already_imported: bool = False,
        existing: Statement | None = None,
    ):
        """Sets the message and the evidence the Member is shown: the cause as `heading`, what to do as `next_step`, and what was found."""
        super().__init__(message)
        self.heading = heading
        self.next_step = next_step
        self.diagnosis = diagnosis
        self.balances = balances
        self.mismatch = mismatch or []
        self.found = found
        self.already_imported = already_imported
        self.existing = existing


@dataclass(frozen=True)
class CheckedStatement:
    """A parsed Statement that passed every check, waiting to be committed into an Account."""

    content: bytes
    filename: str
    sha256: str
    format: str
    parsed: ParsedStatement
    account: Account | None
    """The Account detected from the Statement's IBAN, if any."""


@dataclass(frozen=True)
class ImportSummary:
    """The result of importing one Statement: its Account, its period and how many Transactions were imported,
    left out as Duplicates or skipped, and how the automatic steps resolved the new ones."""

    account: Account
    period_start: date
    period_end: date
    imported_count: int
    duplicate_count: int
    skipped_count: int
    rule_count: int
    """The new Transactions the Rules categorized."""
    paired_count: int
    """The new Transactions that are Transfers paired with their other side."""
    one_sided_count: int
    """The new Transactions that are Transfers with no other side."""
    converted_count: int
    """The categorized Transactions, new or already imported, converted to Transfers to pair them."""
    ambiguous_count: int
    """The Transfer sides, new or already imported, sent to the Review queue for a tie between candidates."""
    awaiting_count: int
    """The new Transactions still unresolved, waiting for a Suggestion or the Review queue."""


@dataclass(frozen=True)
class FileResult:
    """The result of one uploaded file: its filename, with a summary if it was imported or the rejection if not."""

    filename: str
    summary: ImportSummary | None = None
    rejection: ImportRejected | None = None


def check_statement(*, content: bytes, filename: str) -> CheckedStatement:
    """Returns the uploaded Statement once it has been read and its balances and totals checked.

    :raises ImportRejected: when it was already imported, isn't a PDF or CSV, can't be read, or
        doesn't add up.
    """
    sha256 = hashlib.sha256(content).hexdigest()
    existing = Statement.objects.filter(sha256=sha256).select_related("account").first()
    if existing:
        raise ImportRejected(
            _("This Statement went into %(account)s on %(date)s; nothing changed.")
            % {"account": existing.account, "date": figures.day(existing.imported_at.date())},
            heading=_("Already imported"),
            already_imported=True,
            existing=existing,
        )

    format = PurePath(filename).suffix.lower().removeprefix(".")
    if format not in Statement.Format.values:
        raise ImportRejected(
            _("Only PDF Statements, and the CSV exports Revolut gives, can be imported."),
            heading=_("Not a PDF or CSV file"),
            next_step=_("Download the Statement as a PDF (or a CSV from Revolut) and import that."),
        )
    try:
        parsed = parse(content, format)
    except ParseError as error:
        report_parse_error(error)
        raise ImportRejected(
            _(
                "Pursegraph couldn't read it as a Statement from Sparkasse SI, OTP banka, N26 or Revolut."
            ),
            heading=_("Not a Statement Pursegraph can read"),
            next_step=_(
                "Download the Statement from your bank's website or app; scans and photos can't be read. "
                "If it is a downloaded Statement, keep it: the reader may need a fix."
            ),
            found=str(error),
        ) from error

    known = (
        AccountIBAN.objects.filter(iban=parsed.iban).select_related("account").first()
        if parsed.iban
        else None
    )
    account = known.account if known else None
    check_balances_and_totals(parsed, account=account)
    return CheckedStatement(content, filename, sha256, format, parsed, account)


def check_balances_and_totals(parsed: ParsedStatement, *, account: Account | None = None) -> None:
    """Opening balance + rows = closing balance, and the rows match the printed totals, if any.

    `account`, the one the Statement's IBAN names, is told to have a Gap for its period until a fix."""
    parsed_totals = _totals(parsed.rows)
    diagnosis = Diagnosis(
        parsed.opening_balance,
        sum((row.amount for row in parsed.rows), Decimal(0)),
        parsed.closing_balance,
        parsed.rows,
        parsed.printed_totals,
        parsed_totals,
    )
    totals_match = parsed.printed_totals is None or parsed.printed_totals.matches(parsed_totals)
    if not diagnosis.balances_add_up or not totals_match:
        bank = Bank(parsed.bank).label
        next_step = _("Keep the file: the %(bank)s reader needs a fix.") % {"bank": bank}
        if account:
            next_step += " " + _("Until then, %(account)s has a Gap for %(period)s.") % {
                "account": account,
                "period": figures.date_range(parsed.period_start, parsed.period_end),
            }
        raise ImportRejected(
            _missing_payment(diagnosis) if not totals_match else _rows_dont_add_up(diagnosis),
            heading=_("A payment seems to be missing"),
            next_step=next_step,
            diagnosis=diagnosis,
        )


def _missing_payment(diagnosis: Diagnosis) -> str:
    """The printed totals against the rows read, on the side (money in or out) where they differ."""
    printed, read = diagnosis.printed_totals, diagnosis.parsed_totals
    assert printed is not None
    if printed.money_out != read.money_out or printed.count_out not in (None, read.count_out):
        printed_money, read_money, printed_count, read_count = (
            printed.money_out,
            read.money_out,
            printed.count_out,
            read.count_out,
        )
        listed = ngettext(
            "The Statement lists %(count)s payment out, totalling %(money)s.",
            "The Statement lists %(count)s payments out, totalling %(money)s.",
            printed_count or 0,
        )
        prints = _("The Statement prints %(money)s of payments out.")
    else:
        printed_money, read_money, printed_count, read_count = (
            printed.money_in,
            read.money_in,
            printed.count_in,
            read.count_in,
        )
        listed = ngettext(
            "The Statement lists %(count)s payment in, totalling %(money)s.",
            "The Statement lists %(count)s payments in, totalling %(money)s.",
            printed_count or 0,
        )
        prints = _("The Statement prints %(money)s of payments in.")
    difference = figures.money(abs(printed_money - read_money))
    said = {"money": figures.money(printed_money), "count": printed_count}
    if printed_count is None:
        return f"{prints % said} " + (
            _("Pursegraph read %(money)s: %(difference)s short.")
            if read_money < printed_money
            else _("Pursegraph read %(money)s: %(difference)s over.")
        ) % {"money": figures.money(read_money), "difference": difference}
    read_said = {"count": read_count, "money": figures.money(read_money), "difference": difference}
    if read_money == printed_money:
        sentence = _("Pursegraph read %(count)s of them, with the same total.")
    elif read_money < printed_money:
        sentence = _(
            "Pursegraph read %(count)s of them, totalling %(money)s: %(difference)s short."
        )
    else:
        sentence = _("Pursegraph read %(count)s of them, totalling %(money)s: %(difference)s over.")
    return f"{listed % said} {sentence % read_said}"


def _rows_dont_add_up(diagnosis: Diagnosis) -> str:
    """Returns the message saying the Statement's rows don't add up to the change between its opening and closing balance."""
    return _(
        "It opens with %(opening)s and closes with %(closing)s, so its rows should add up to %(expected)s. "
        "The rows Pursegraph read add up to %(rows)s."
    ) % {
        "opening": figures.money(diagnosis.opening_balance),
        "closing": figures.money(diagnosis.closing_balance),
        "expected": figures.money(diagnosis.closing_balance - diagnosis.opening_balance),
        "rows": figures.money(diagnosis.rows_total),
    }


def commit_statement(
    checked: CheckedStatement, *, member, account: Account | NewAccount
) -> ImportSummary:
    """Imports the checked Statement into the Account and returns a summary of what it did.

    Duplicates are skipped, the new Transactions go through the automatic steps and the Webhook
    fires if any wait. Nothing is stored when it is rejected.

    :param account: the Account to import into, or a new one to create.
    :raises ImportRejected: when the Statement doesn't belong to that Account or doesn't follow on
        from its Coverage, or when it was imported meanwhile.
    """
    parsed = checked.parsed
    if checked.account and account != checked.account:
        raise ImportRejected(
            _("Its IBAN %(iban)s is on %(account)s, but %(chosen)s was chosen.")
            % {
                "iban": parsed.iban,
                "account": checked.account,
                "chosen": account.name,
            },
            heading=_("This Statement belongs to %(account)s") % {"account": checked.account},
            next_step=_("Import it again without choosing an Account: it goes there by its IBAN."),
        )

    with transaction.atomic():
        if isinstance(account, NewAccount):
            account_owners = account.owners
            account = Account.objects.create(name=account.name, bank=parsed.bank)
            account.owners.add(*(account_owners or [member]))
        else:
            # Imports into one Account run one at a time, so each sees the Coverage the previous one left.
            account = Account.objects.select_for_update().get(pk=account.pk)
            # Checked once held: an admin may have changed its bank meanwhile.
            _check_bank(account, parsed)
        duplicates, new_rows = _match_coverage(account, parsed)
        _check_running_balance(account, parsed, new_rows)
        statement = Statement(
            account=account,
            format=checked.format,
            period_start=parsed.period_start,
            period_end=parsed.period_end,
            opening_balance=parsed.opening_balance,
            closing_balance=parsed.closing_balance,
            imported_by=member,
            sha256=checked.sha256,
        )
        statement.file.save(
            PurePath(checked.filename).name, ContentFile(checked.content), save=False
        )
        try:
            if parsed.iban and not checked.account:
                # An unknown IBAN now identifies the Account it was imported into.
                AccountIBAN.objects.create(account=account, iban=parsed.iban)
            statement.save()
            transactions = Transaction.objects.bulk_create(
                Transaction(
                    account=account,
                    date=row.date,
                    amount=row.amount,
                    description=row.description,
                    counterparty_name=row.counterparty_name,
                    counterparty_iban=row.counterparty_iban,
                    reference=row.reference,
                    running_balance=row.running_balance,
                    is_fee=row.is_fee,
                    raw=row.raw,
                )
                for row in new_rows
            )
            statement.transactions.add(*transactions, *duplicates)
            new_transactions = Transaction.objects.filter(
                pk__in=[transaction.pk for transaction in transactions]
            )
            steps = run_automatic_steps(new_transactions)
            transfers = new_transactions.filter(is_transfer=True)
            paired_count = transfers.filter(counterpart__isnull=False).count()
            one_sided_count = transfers.filter(counterpart__isnull=True).count()
            awaiting_count = new_transactions.unresolved().count()
            webhooks.fire_if_waiting()
        except IntegrityError as err:
            # The same file (or another Statement of this IBAN) was imported concurrently, after the checks.
            statement.file.delete(save=False)
            raise ImportRejected(
                _("It was already imported; nothing changed."),
                heading=_("Already imported"),
                already_imported=True,
            ) from err
        except BaseException:
            statement.file.delete(save=False)
            raise

    return ImportSummary(
        account,
        parsed.period_start,
        parsed.period_end,
        len(transactions),
        len(duplicates),
        parsed.skipped_count,
        steps.rule_count,
        paired_count,
        one_sided_count,
        steps.converted_count,
        steps.ambiguous_count,
        awaiting_count,
    )


@dataclass(frozen=True)
class AutomaticSteps:
    """The counts of one run of the automatic steps on new Transactions: how many the Rules categorized, how many
    categorized Transactions were converted to Transfers to pair them, and how many Transfer sides were left
    ambiguous."""

    rule_count: int
    converted_count: int
    ambiguous_count: int


def run_automatic_steps(new_transactions: TransactionQuerySet) -> AutomaticSteps:
    """Gives the unresolved ones of `new_transactions`, Transactions just imported, their automatic outcomes.

    In order: bank fees the parser split off are categorized, the IBAN rule and pairing recognise
    Transfers, the Rules categorize, and pairing runs again for the Transfers the Rules marked.
    What is still unresolved then waits for a Suggestion.
    """
    # None once an admin deleted it; fees then wait in the Review queue.
    bank_fees = Subcategory.objects.filter(is_bank_fees=True).first()
    if bank_fees:
        new_transactions.unresolved().filter(is_fee=True).update(
            subcategory=bank_fees, source=Source.PARSER, decided_at=timezone.now()
        )
    apply_iban_rule(new_transactions)
    before_rules = pair(new_transactions)
    rule_count = apply_rules(new_transactions)
    after_rules = pair(new_transactions)
    return AutomaticSteps(
        rule_count,
        before_rules.converted_count + after_rules.converted_count,
        before_rules.ambiguous_count + after_rules.ambiguous_count,
    )


def _check_bank(account: Account, parsed: ParsedStatement) -> None:
    """Checks that the Statement can go into the Account.

    :raises ImportRejected: when the Account takes no Statements or is with another bank.
    """
    if not account.receives_statements:
        raise ImportRejected(
            _(
                'It\'s an Account with bank "Other", known only by its IBANs, so money moved to it counts as '
                "a Transfer."
            ),
            heading=_("%(account)s takes no Statements") % {"account": account},
            next_step=_("Choose another Account, or ask an admin to change its bank."),
        )
    if account.bank != parsed.bank:
        statement_bank = Bank(parsed.bank).label
        raise ImportRejected(
            _(
                "This Statement is from %(statement_bank)s, but %(account)s is with %(account_bank)s."
            )
            % {
                "statement_bank": statement_bank,
                "account": account,
                "account_bank": account.get_bank_display(),
            },
            heading=_("Wrong bank for that Account"),
            next_step=_("Import it again and choose an Account with %(bank)s, or a new one.")
            % {"bank": statement_bank},
        )


def _totals(rows: list[ParsedRow]) -> Totals:
    """The parsed rows' money in/out and counts, to compare with the printed ones."""
    money_in = [row.amount for row in rows if row.amount > 0]
    money_out = [-row.amount for row in rows if row.amount < 0]
    return Totals(
        sum(money_in, Decimal(0)), sum(money_out, Decimal(0)), len(money_in), len(money_out)
    )


def _check_running_balance(account: Account, parsed: ParsedStatement, inserted: list[ParsedRow]):
    """The new Statement must follow the Account's running balance wherever it runs into the Coverage.

    That is where it starts after an existing Statement's first day (up to the day after its
    last day), and where it reaches the first day of a Coverage range. `inserted` are the
    Statement's rows that aren't Duplicates.

    An existing Statement's own rows give the balance after its first day; rows other Statements
    added on its last day follow its own rows, so they count too, while rows added on its first
    day precede its opening balance. Going into a Coverage range, the new Statement's rows added on
    the range's first day therefore come before the opening balance of the Statement starting there.
    """
    start = parsed.period_start
    before = (
        account.statements.filter(period_start__lt=start, period_end__gte=start - ONE_DAY)
        .order_by("period_start", "id")
        .first()
    )
    if before is not None:
        added_on_last_day = account.transactions.filter(
            date=before.period_end, date__lt=start
        ).exclude(statements=before)
        expected = (
            before.opening_balance
            + _total(before.transactions.filter(date__lt=start))
            + _total(added_on_last_day)
        )
        _require_balance(account, start, parsed.opening_balance, expected)

    for covered in account.coverage():
        if not start <= covered.start <= parsed.period_end + ONE_DAY:
            continue
        # Of the Statements starting that day, the latest imported has every row of the day.
        first = account.statements.filter(period_start=covered.start).latest("id")
        reached = (
            parsed.opening_balance
            + sum((row.amount for row in parsed.rows if row.date < covered.start), Decimal(0))
            + sum((row.amount for row in inserted if row.date == covered.start), Decimal(0))
        )
        _require_balance(account, covered.start, reached, first.opening_balance)


def _total(transactions) -> Decimal:
    return transactions.aggregate(total=Sum("amount"))["total"] or Decimal(0)


def _require_balance(account: Account, day: date, balance: Decimal, expected: Decimal):
    """Checks that the balance on `day` is the expected one.

    :raises ImportRejected: when it differs.
    """
    if balance != expected:
        said = _("Going into %(date)s it has %(balance)s, but %(account)s had %(expected)s.") % {
            "date": figures.day(day),
            "balance": figures.money(balance),
            "account": account,
            "expected": figures.money(expected),
        }
        raise ImportRejected(
            said,
            heading=_("Doesn't follow on from what's imported"),
            next_step=_("A Statement in between may be missing, or a balance was misread."),
            balances=BalanceBreak(day, expected, balance),
        )


def _match_coverage(
    account: Account, parsed: ParsedStatement
) -> tuple[list[Transaction], list[ParsedRow]]:
    """Split a new Statement's rows against the Account's Coverage.

    Returns the already imported Transactions the rows inside the Coverage matched (the
    Duplicates) and the rows to insert. Inside the Coverage, each day's rows must match the
    Transactions already imported for that day as a multiset; only on the first and last day of
    a Coverage range may the new Statement add rows, as long as it matches every existing one.
    """
    rows = parsed.rows
    ranges = account.coverage()
    if not ranges:
        return [], rows
    edge_days = {date_range.start for date_range in ranges} | {
        date_range.end for date_range in ranges
    }

    def covered(day):
        return any(day in date_range for date_range in ranges)

    new_by_day: dict[date, list[ParsedRow]] = {}
    for row in rows:
        new_by_day.setdefault(row.date, []).append(row)
    existing_by_day: dict[date, list[Transaction]] = {}
    days = [parsed.period_start, parsed.period_end, *new_by_day]
    for existing in account.transactions.filter(date__range=(min(days), max(days))):
        existing_by_day.setdefault(existing.date, []).append(existing)

    duplicates: list[Transaction] = []
    to_insert = [row for row in rows if not covered(row.date)]
    mismatch: list[DayMismatch] = []
    for day in sorted(set(new_by_day) | set(existing_by_day)):
        if not covered(day):
            continue
        matched, missing, unexpected = _match_day(
            existing_by_day.get(day, []), new_by_day.get(day, [])
        )
        if missing or (unexpected and day not in edge_days):
            mismatch.append(DayMismatch(day, missing, unexpected))
        duplicates += matched
        to_insert += unexpected
    if mismatch:
        said = ngettext(
            "On %(count)s day inside %(account)s's Coverage, its rows don't match the Transactions already imported.",
            "On %(count)s days inside %(account)s's Coverage, its rows don't match the Transactions already imported.",
            len(mismatch),
        ) % {"count": len(mismatch), "account": account}
        raise ImportRejected(
            said,
            heading=_("Disagrees with what's already imported"),
            next_step=_(
                "The bank may have re-booked or reverted a payment since the earlier export."
            ),
            mismatch=mismatch,
        )
    return duplicates, to_insert


def _match_key(
    transaction_or_row: Transaction | ParsedRow, with_balance: bool
) -> tuple[Decimal, Decimal | None]:
    """Returns what makes two entries of one day the same: the amount, plus the running balance if `with_balance`."""
    return (
        transaction_or_row.amount,
        transaction_or_row.running_balance if with_balance else None,
    )


def _match_day(
    existing: list[Transaction], new_rows: list[ParsedRow]
) -> tuple[list[Transaction], list[Transaction], list[ParsedRow]]:
    """Match one day's rows as a multiset on (amount, plus running balance where printed).

    Returns the matched existing Transactions, the unmatched existing ones and the unmatched new rows.
    """
    candidates: list[Transaction | ParsedRow] = [*existing, *new_rows]
    with_balance = all(
        transaction_or_row.running_balance is not None for transaction_or_row in candidates
    )

    unmatched = list(existing)
    matched: list[Transaction] = []
    unexpected: list[ParsedRow] = []
    for row in new_rows:
        match = next(
            (
                transaction
                for transaction in unmatched
                if _match_key(transaction, with_balance) == _match_key(row, with_balance)
            ),
            None,
        )
        if match is None:
            unexpected.append(row)
        else:
            unmatched.remove(match)
            matched.append(match)
    return matched, unmatched, unexpected
