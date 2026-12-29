"""The dashboard query module: given a view, a Period and filters, it returns the chart series and table rows.
The views only render what it returns.

Everywhere: Transfers are left out, Refunds net against spending in their Subcategory, and unresolved
Transactions form an "Awaiting review" bucket: on the spending side, the unresolved money out. A Split Transaction
counts each Part in the Part's own Subcategory (ADR 0003); it is money in or out as its Parts are."""

from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any, NamedTuple

from django.db.models import Exists, F, IntegerField, OuterRef, Q, QuerySet, Subquery, Sum
from django.db.models.functions import Coalesce, TruncMonth
from django.utils.translation import gettext as _

from ledger.models import (
    UNRESOLVED,
    Account,
    AccountIBAN,
    Category,
    Part,
    Subcategory,
    Transaction,
    TransactionQuerySet,
    counts_in,
)
from pursegraph.figures import month_short

from . import periods
from .periods import Period

# The drill-down key of the Awaiting review bucket; Categories use their id.
AWAITING_REVIEW = "awaiting"
# The drill-down key of the Joint bucket in Per Member; Members use their id.
JOINT = "joint"
# The drill-down key of what Transfers moved to or from other Members, under a Member filter.
OTHERS = "others"


@dataclass(frozen=True)
class Filters:
    """Narrows every view to the Accounts of one Per Member bucket, `member` (a Member's key, or the Joint one),
    and to the chosen `accounts`; nothing chosen means all of them."""

    member: str | None = None
    accounts: frozenset[int] = frozenset()

    @classmethod
    def from_query(cls, params, *, of_account: dict[int, str] | None = None) -> "Filters":
        """The filters in a request's query, `member` and any number of `account`; unknown ones are ignored.
        `of_account` is each Account's bucket, when the caller has already looked it up."""
        if of_account is None:
            of_account = buckets().of_account
        member = params.get("member")
        chosen = {
            int(account_id) for account_id in params.getlist("account") if account_id.isdigit()
        }
        return cls(
            member if member in of_account.values() else None,
            frozenset(chosen & of_account.keys()),
        )

    @property
    def params(self) -> list[tuple[str, str]]:
        """The query parameters that name these filters."""
        member = [("member", self.member)] if self.member else []
        return member + [("account", str(account_id)) for account_id in sorted(self.accounts)]

    def scope(self) -> Q:
        """The Transactions in the filtered Accounts."""
        condition = Q()
        if self.member:
            condition &= Q(account__in=_bucket(self.member))
        if self.accounts:
            condition &= Q(account__in=self.accounts)
        return condition

    def included(self) -> QuerySet[Account]:
        """The filtered Accounts."""
        accounts = Account.objects.all()
        if self.member:
            accounts = accounts.filter(pk__in=_bucket(self.member))
        if self.accounts:
            accounts = accounts.filter(pk__in=self.accounts)
        return accounts


@dataclass(frozen=True)
class Row:
    """One line of a view's table. A top-level row is also a chart mark, and its `key` names the Transactions
    behind it for the drill-down."""

    label: str
    amount: Decimal
    key: str | None
    children: list["Row"] = field(default_factory=list)


@dataclass(frozen=True)
class Flow:
    """Money in against money out, for one month of Cashflow or its whole Period. Under a Member filter, `others`
    is what Transfers moved to (negative) or from other Members, so that the net is what the balance moved by."""

    label: str
    key: str | None
    money_in: Decimal
    money_out: Decimal
    others: Decimal | None = None

    @property
    def net(self) -> Decimal:
        """Returns money in minus money out, plus the other amounts when there are any."""
        return self.money_in - self.money_out + (self.others or Decimal(0))


@dataclass(frozen=True)
class Trend:
    """One Category's spending in each month of Category trends."""

    label: str
    key: str
    amounts: list[Decimal]

    @property
    def total(self) -> Decimal:
        """Returns the sum of the amounts, zero when there are none."""
        return sum(self.amounts, Decimal(0))


@dataclass(frozen=True)
class ViewData:
    """What a view shows: its table's rows and total, and the data its chart is drawn from."""

    rows: list[Any]
    total: Any
    chart: dict


def _of_kind(kind: Category.Kind) -> Q:
    """A Transaction counted as `kind`: in a Subcategory of that kind, or Split into some (its Parts are all of one
    kind)."""
    return Q(subcategory__category__kind=kind) | Q(
        Exists(Part.objects.filter(transaction=OuterRef("pk"), subcategory__category__kind=kind))
    )


# Money out is spending, Refunds netted in, and unresolved money out; money in is income and unresolved money in.
MONEY_OUT = _of_kind(Category.Kind.SPENDING) | Q(UNRESOLVED, amount__lt=0)
MONEY_IN = _of_kind(Category.Kind.INCOME) | Q(UNRESOLVED, amount__gt=0)


class _Grouping(NamedTuple):
    """What `_counted_by` groups by, as a Transaction's field and as a Part's."""

    transaction: Any
    part: Any


_GROUPINGS = {
    "subcategory": _Grouping(F("subcategory"), F("subcategory")),
    "category": _Grouping(F("subcategory__category"), F("subcategory__category")),
    "account": _Grouping(F("account"), F("transaction__account")),
    "month": _Grouping(TruncMonth("date"), TruncMonth("transaction__date")),
}


def _counted_by(transactions: QuerySet[Transaction], *group_by: str) -> dict[tuple, Decimal]:
    """The money `transactions` count, summed per combination of `by` (names in `_GROUPINGS`, None for an
    unresolved Transaction's Subcategory or Category): each unsplit Transaction's amount, and each Split's Parts' in
    their own Subcategories."""
    whole = transactions.filter(is_split=False)
    parts = Part.objects.filter(transaction__in=transactions.filter(is_split=True).values("pk"))
    sums: dict[tuple, Decimal] = {}
    for records, field_of in (
        (whole, lambda grouping: grouping.transaction),
        (parts, lambda grouping: grouping.part),
    ):
        grouped = (
            records.values(**{f"by_{name}": field_of(_GROUPINGS[name]) for name in group_by})
            .annotate(total=Sum("amount"))
            .values_list(*(f"by_{name}" for name in group_by), "total")
            .order_by()
        )
        for *key, total in grouped:
            sums[tuple(key)] = sums.get(tuple(key), Decimal(0)) + total
    return sums


def _marked(
    transactions: TransactionQuerySet, *, subcategories: Q | None = None
) -> QuerySet[Transaction]:
    """A drill-down's Transactions: those of `transactions` with money counted in `subcategories` (see
    `ledger.models.counts_in`), or all of them, each with what it counts there."""
    if subcategories is not None:
        transactions = transactions.filter(counts_in(subcategories))
    return transactions.with_counted(subcategories=subcategories)


def _transactions(period: Period, filters: Filters) -> TransactionQuerySet:
    return Transaction.objects.filter(
        filters.scope(), date__gte=period.start, date__lte=period.end, is_transfer=False
    )


def _to_other_members(period: Period, filters: Filters) -> TransactionQuerySet:
    """Under a Member filter, the Transfers between the filtered Accounts and other Members' Accounts: those whose
    other side, the paired counterpart or else the Account of the counterparty IBAN, is outside the Member's
    bucket. A Transfer whose other side isn't known is left out, as it can't be told apart from one of the
    Member's own."""
    if not filters.member:
        return Transaction.objects.none()
    other_account = Coalesce(
        "counterpart__account",
        Subquery(
            AccountIBAN.objects.filter(iban=OuterRef("counterparty_iban")).values("account")[:1]
        ),
        output_field=IntegerField(),
    )
    return (
        Transaction.objects.filter(
            filters.scope(), date__gte=period.start, date__lte=period.end, is_transfer=True
        )
        .alias(other_account=other_account)
        .filter(other_account__isnull=False)
        .exclude(other_account__in=_bucket(filters.member))
    )


def _all_money(period: Period, filters: Filters) -> TransactionQuerySet:
    """Money in, money out and, under a Member filter, the Transfers to or from other Members."""
    return Transaction.objects.filter(
        Q(pk__in=_transactions(period, filters).filter(MONEY_IN | MONEY_OUT).values("pk"))
        | Q(pk__in=_to_other_members(period, filters).values("pk"))
    )


def _spending(period: Period, filters: Filters) -> TransactionQuerySet:
    """What Spending by Category counts: spending Subcategories, Refunds included, and unresolved money out."""
    return _transactions(period, filters).filter(MONEY_OUT)


def _months_shown(period: Period, with_data: Iterable[str]) -> list[Period]:
    """The months of a Period a chart over time shows: those up to the current one, quiet ones too, and any later
    one holding Transactions (`with_data` are their keys)."""
    with_data = set(with_data)
    return [
        month
        for month in period.months
        if month.start <= periods.today() or _month_key(month) in with_data
    ]


def _month_key(month: Period) -> str:
    return f"{month.start:%Y-%m}"


def _month_in(period: Period, key: str) -> Period | None:
    """The month of `period` that `key` names, if any."""
    return next((month for month in period.months if _month_key(month) == key), None)


def _month_label(month: Period) -> str:
    """Short, as months sit side by side on a chart's axis."""
    return month_short(month.start)


def _month_columns(months: list[Period]) -> list[str]:
    """Months as a table's column heads: without their year, unless a month of the year comes round again."""
    columns = [month_short(month.start, year=False) for month in months]
    return (
        columns if len(set(columns)) == len(columns) else [_month_label(month) for month in months]
    )


def _income_key() -> str | None:
    """The key of the first Income Category, whose hue Cash flow's Money in wears (docs/design/charts.md)."""
    income = Category.objects.filter(kind=Category.Kind.INCOME).first()
    return str(income.pk) if income else None


def spending_by_category(period: Period, filters: Filters) -> ViewData:
    """Spending per Category, biggest first, each with its Subcategories, then the Awaiting review bucket."""
    # None is the unresolved money out.
    by_subcategory: dict[int | None, Decimal] = {
        subcategory: -total
        for (subcategory,), total in _counted_by(_spending(period, filters), "subcategory").items()
    }
    category_rows = []
    for category in Category.objects.filter(kind=Category.Kind.SPENDING).prefetch_related(
        "subcategories"
    ):
        children = [
            Row(subcategory.name, by_subcategory[subcategory.pk], None)
            for subcategory in category.subcategories.all()
            if subcategory.pk in by_subcategory
        ]
        if children:
            category_rows.append(
                Row(
                    category.name,
                    sum((child.amount for child in children), Decimal(0)),
                    str(category.pk),
                    children,
                )
            )
    category_rows.sort(key=lambda row: row.amount, reverse=True)
    if None in by_subcategory:
        category_rows.append(Row(_("Awaiting review"), by_subcategory[None], AWAITING_REVIEW))
    # A donut can't draw what nets to a Refund.
    segments = [
        {"name": row.label, "value": float(row.amount), "key": row.key}
        for row in category_rows
        if row.amount > 0
    ]
    chart = {
        "segments": segments,
        # The share bars are scaled to the largest amount.
        "largest": float(max((row.amount for row in category_rows), default=Decimal(0))),
        "category_count": sum(1 for row in category_rows if row.key != AWAITING_REVIEW),
    }
    total = sum((row.amount for row in category_rows), Decimal(0))
    # Shares are of the whole total, Refunds netted in, as the list's are.
    chart["total"] = float(total)
    return ViewData(category_rows, total, chart)


def spending_transactions(period: Period, filters: Filters, key: str) -> QuerySet[Transaction]:
    """The Transactions behind one Spending by Category mark, as the drill-down lists them."""
    spending = _spending(period, filters)
    if key == AWAITING_REVIEW:
        return _marked(spending.filter(UNRESOLVED))
    if key.isdigit():
        return _marked(spending, subcategories=Q(subcategory__category=int(key)))
    return _marked(spending.none())


def cashflow(period: Period, filters: Filters) -> ViewData:
    """Money in against money out per month, and under a Member filter what Transfers moved to or from other
    Members. A month's key drills into all of it; with ":in", ":out" or ":others", one side."""
    by_month = {
        f"{month_total['month']:%Y-%m}": (
            month_total["money_in"] or Decimal(0),
            month_total["money_out"] or Decimal(0),
        )
        for month_total in _transactions(period, filters)
        .annotate(month=TruncMonth("date"))
        .values("month")
        .annotate(
            money_in=Sum("amount", filter=MONEY_IN), money_out=-Sum("amount", filter=MONEY_OUT)
        )
    }
    others = {
        f"{month_total['month']:%Y-%m}": month_total["total"]
        for month_total in _to_other_members(period, filters)
        .annotate(month=TruncMonth("date"))
        .values("month")
        .annotate(total=Sum("amount"))
    }
    shown = by_month.keys() | others.keys()
    nothing = (Decimal(0), Decimal(0))
    flows = [
        Flow(
            _month_label(month),
            _month_key(month),
            *by_month.get(_month_key(month), nothing),
            others.get(_month_key(month), Decimal(0)) if filters.member else None,
        )
        for month in _months_shown(period, shown)
        if shown  # none at all when the whole Period is quiet
    ]
    total = Flow(
        _("Total"),
        None,
        sum((flow.money_in for flow in flows), Decimal(0)),
        sum((flow.money_out for flow in flows), Decimal(0)),
        sum((flow.others or Decimal(0) for flow in flows), Decimal(0)) if filters.member else None,
    )
    labels = {"in": _("Money in"), "out": _("Money out"), "net": _("Net")}
    chart: dict[str, Any] = {
        "in_key": _income_key(),
        "months": [flow.label for flow in flows],
        "keys": [flow.key for flow in flows],
        "in": [float(flow.money_in) for flow in flows],
        "out": [float(flow.money_out) for flow in flows],
        "net": [float(flow.net) for flow in flows],
        "labels": labels,
    }
    if filters.member:
        chart["others"] = [float(flow.others or 0) for flow in flows]
        labels["others"] = _("To/from other Members")
    return ViewData(flows, total, chart)


def cashflow_transactions(period: Period, filters: Filters, key: str) -> QuerySet[Transaction]:
    """Returns the Transactions behind one bar of the cashflow chart, named by `key`.

    `key` is a month, optionally followed by ":in", ":out" or the others bucket. It is empty when the
    month isn't in the Period or the side is unknown.
    """
    month_key, _sep, side = key.partition(":")
    month = _month_in(period, month_key)
    if month is None or side not in ("", "in", "out", OTHERS):
        return _marked(Transaction.objects.none())
    transactions = _transactions(month, filters)
    if side == "in":
        return _marked(transactions.filter(MONEY_IN))
    if side == "out":
        return _marked(transactions.filter(MONEY_OUT))
    if side == OTHERS:
        return _marked(_to_other_members(month, filters))
    return _marked(_all_money(month, filters))


def category_trends(period: Period, filters: Filters) -> ViewData:
    """Each Category's spending per month, biggest first, then Awaiting review. A line's key is its Category's
    key from Spending by Category; a point's adds ":<month>"."""
    by_line: dict[str, dict[str, Decimal]] = {}
    for (month, category), total in _counted_by(
        _spending(period, filters), "month", "category"
    ).items():
        line = str(category) if category else AWAITING_REVIEW
        by_line.setdefault(line, {})[f"{month:%Y-%m}"] = -total
    months = _months_shown(period, {month for line in by_line.values() for month in line})

    def trend(label: str, key: str) -> Trend:
        return Trend(
            label, key, [by_line[key].get(_month_key(month), Decimal(0)) for month in months]
        )

    trends = [
        trend(category.name, str(category.pk))
        for category in Category.objects.filter(kind=Category.Kind.SPENDING)
        if str(category.pk) in by_line
    ]
    trends.sort(key=lambda trend_line: trend_line.total, reverse=True)
    if AWAITING_REVIEW in by_line:
        trends.append(trend(_("Awaiting review"), AWAITING_REVIEW))
    chart = {
        "months": [_month_label(month) for month in months],
        "keys": [_month_key(month) for month in months],
        "columns": _month_columns(months),
        "lines": [
            {
                "name": trend_line.label,
                "key": trend_line.key,
                "data": [float(amount) for amount in trend_line.amounts],
                "keys": [f"{trend_line.key}:{_month_key(month)}" for month in months],
            }
            for trend_line in trends
        ],
    }
    return ViewData(trends, None, chart)


def trends_transactions(period: Period, filters: Filters, key: str) -> QuerySet[Transaction]:
    """Returns the Transactions behind one point of the trends chart, named by `key`.

    `key` is a line, optionally followed by ":" and a month to narrow the Period to. It is empty
    when that month isn't in the Period.
    """
    line, _sep, month_key = key.partition(":")
    if month_key:
        month = _month_in(period, month_key)
        if month is None:
            return _marked(Transaction.objects.none())
        period = month
    return spending_transactions(period, filters, line)


@dataclass(frozen=True, kw_only=True)
class Buckets:
    """The Per Member buckets: `of_account` maps each Account's id to its bucket's key, its Member's or the Joint
    one when several Members own it, and `labels` maps each bucket's key to its label."""

    of_account: dict[int, str]
    labels: dict[str, str]


def buckets() -> Buckets:
    """Returns each Account's Per Member bucket, its Member's key or the Joint one when several Members own it, and
    each bucket's label."""
    of_account, labels = {}, {}
    for account in Account.objects.prefetch_related("owners"):
        owners = list(account.owners.all())
        if len(owners) == 1:
            key = str(owners[0].pk)
            labels[key] = owners[0].shown_name
        else:
            key = JOINT
        of_account[account.pk] = key
    labels[JOINT] = _("Joint")
    return Buckets(of_account=of_account, labels=labels)


def _bucket(key: str) -> list[int]:
    """The Accounts in one Per Member bucket."""
    of_account = buckets().of_account
    return [account for account, bucket in of_account.items() if bucket == key]


@dataclass(frozen=True, kw_only=True)
class FilterChoices:
    """What the filter bar offers: `members`, each Per Member bucket's key and label, Members by name then Joint,
    and `accounts`, the Accounts that receive Statements."""

    members: list[tuple[str, str]]
    accounts: list[Account]


def filter_choices() -> FilterChoices:
    """Returns what the filter bar offers: each Per Member bucket's key and label, Members by name then Joint, and
    the Accounts that receive Statements."""
    member_buckets = buckets()
    labels = member_buckets.labels
    keys = set(member_buckets.of_account.values())
    members = sorted(
        (bucket_key for bucket_key in keys if bucket_key != JOINT),
        key=lambda bucket_key: labels[bucket_key].casefold(),
    )
    if JOINT in keys:
        members.append(JOINT)
    accounts = [account for account in Account.objects.all() if account.receives_statements]
    return FilterChoices(
        members=[(bucket_key, labels[bucket_key]) for bucket_key in members], accounts=accounts
    )


def per_member(period: Period, filters: Filters) -> ViewData:
    """Spending per Member, each split by Category, with the joint Accounts' spending in a Joint bucket of its
    own rather than shared out. A Member's key drills into their spending; with ":<Category key>", one segment.
    It compares every Member, so it ignores the Member filter."""
    filters = replace(filters, member=None)
    member_buckets = buckets()
    of_account, labels = member_buckets.of_account, member_buckets.labels
    by_bucket: dict[str, dict[str, Decimal]] = {}
    for (account, category), total in _counted_by(
        _spending(period, filters), "account", "category"
    ).items():
        segment = str(category) if category else AWAITING_REVIEW
        bucket = by_bucket.setdefault(of_account[account], {})
        bucket[segment] = bucket.get(segment, Decimal(0)) - total
    segments = [
        (str(category.pk), category.name)
        for category in Category.objects.filter(kind=Category.Kind.SPENDING)
    ] + [(AWAITING_REVIEW, _("Awaiting review"))]
    members = sorted(
        (bucket_key for bucket_key in by_bucket if bucket_key != JOINT),
        key=lambda bucket_key: labels[bucket_key].casefold(),
    )
    if JOINT in by_bucket:
        members.append(JOINT)
    member_rows = []
    for member in members:
        children = [
            Row(label, by_bucket[member][key], f"{member}:{key}")
            for key, label in segments
            if key in by_bucket[member]
        ]
        member_rows.append(
            Row(
                labels[member],
                sum((child.amount for child in children), Decimal(0)),
                member,
                children,
            )
        )
    chart = {
        "members": [row.label for row in member_rows],
        "segments": [
            {
                "name": label,
                "key": key,
                "data": [
                    {
                        "value": float(by_bucket[member].get(key, Decimal(0))),
                        "key": f"{member}:{key}",
                    }
                    for member in members
                ],
            }
            for key, label in segments
            if any(key in by_bucket[member] for member in members)
        ],
    }
    return ViewData(member_rows, sum((row.amount for row in member_rows), Decimal(0)), chart)


def per_member_transactions(period: Period, filters: Filters, key: str) -> QuerySet[Transaction]:
    """Returns the Transactions behind one Member's bucket of a per-Member view, narrowed by the Member filter."""
    # The Member's bucket, as the Member filter narrows to it.
    member, _sep, segment = key.partition(":")
    filters = replace(filters, member=member)
    if not segment:
        return _marked(_spending(period, filters))
    return spending_transactions(period, filters, segment)


# Money flow's node keys besides Categories' and income Subcategories'.
INCOME = "in"
HOUSEHOLD = "household"
# Money flow's balance nodes, which name no Transactions: what is left of money in, or what was spent beyond it.
LEFT_OVER = "left_over"
BEYOND = "beyond"


def _income(period: Period, filters: Filters) -> TransactionQuerySet:
    return _transactions(period, filters).filter(MONEY_IN)


def _balance_label(left_over: Decimal) -> str:
    """What Money flow calls its balance: money in that wasn't spent, which isn't a claim that it was saved."""
    return _("Left over") if left_over >= 0 else _("Spent beyond money in")


def money_flow(period: Period, filters: Filters) -> ViewData:
    """A Sankey from income, per income Subcategory, through the Household to the Categories of Spending by
    Category, balanced by what was left over or spent beyond money in. Unresolved money in is "Income awaiting
    review", as the node names must be unique. Only positive flows are drawn. Each node names the Category whose
    hue it wears (an income Subcategory its own Income Category's), if any."""
    # None is the unresolved money in.
    received: dict[int | None, Decimal] = {
        subcategory: total
        for (subcategory,), total in _counted_by(_income(period, filters), "subcategory").items()
    }
    income = [
        subcategory
        for subcategory in Subcategory.objects.filter(category__kind=Category.Kind.INCOME).order_by(
            "category__position", "category", "is_catch_all", "position", "id"
        )
        if subcategory.pk in received
    ]
    sources = [
        Row(subcategory.name, received[subcategory.pk], f"{INCOME}:{subcategory.pk}")
        for subcategory in income
    ]
    # The Category whose hue each node wears.
    hues: dict[str | None, str] = {
        f"{INCOME}:{subcategory.pk}": str(subcategory.category_id) for subcategory in income
    }
    if None in received:
        sources.append(
            Row(_("Income awaiting review"), received[None], f"{INCOME}:{AWAITING_REVIEW}")
        )
        hues[f"{INCOME}:{AWAITING_REVIEW}"] = AWAITING_REVIEW
    spending = spending_by_category(period, filters)
    sinks = [Row(row.label, row.amount, row.key) for row in spending.rows]
    hues |= {row.key: row.key for row in sinks if row.key}
    money_in = sum((row.amount for row in sources), Decimal(0))
    flow_rows = [
        Row(_("Money in"), money_in, INCOME, sources),
        Row(_("Money out"), spending.total, "out", sinks),
    ]
    # Under a Member filter, Transfers to or from other Members, as one node on whichever side they net to.
    others = Decimal(0)
    if filters.member:
        others = _to_other_members(period, filters).aggregate(total=Sum("amount"))[
            "total"
        ] or Decimal(0)
        flow_rows.append(Row(_("To/from other Members"), others, OTHERS))
    left_over = money_in + others - spending.total
    balance = Row(_balance_label(left_over), abs(left_over), None)

    nodes = [{"name": row.key, "label": row.label, "key": row.key} for row in sources]
    nodes.append({"name": HOUSEHOLD, "label": _("Household"), "key": HOUSEHOLD})
    nodes += [{"name": row.key, "label": row.label, "key": row.key} for row in sinks]
    nodes.append({"name": OTHERS, "label": _("To/from other Members"), "key": OTHERS})
    # Only positive flows can be drawn, so the drawn balance can differ from the table's when a Category nets
    # to a Refund or an income Subcategory to a reversal.
    flows: list[tuple[str | None, str | None, Decimal]] = [
        (row.key, HOUSEHOLD, row.amount) for row in sources if row.amount > 0
    ]
    flows += [(HOUSEHOLD, row.key, row.amount) for row in sinks if row.amount > 0]
    if others > 0:
        flows.append((OTHERS, HOUSEHOLD, others))
    elif others < 0:
        flows.append((HOUSEHOLD, OTHERS, -others))
    drawn = sum(
        (amount for source, _target, amount in flows if source != HOUSEHOLD), Decimal(0)
    ) - sum((amount for source, _target, amount in flows if source == HOUSEHOLD), Decimal(0))
    if drawn:
        name = LEFT_OVER if drawn > 0 else BEYOND
        nodes.append({"name": name, "label": _balance_label(drawn), "key": None})
        flows.append((HOUSEHOLD, name, drawn) if drawn > 0 else (name, HOUSEHOLD, -drawn))
    links = [
        {"source": source, "target": target, "value": float(amount)}
        for source, target, amount in flows
    ]
    linked = {link["source"] for link in links} | {link["target"] for link in links}
    chart = {
        "nodes": [
            {**node, "category": hues.get(node["name"])} for node in nodes if node["name"] in linked
        ],
        "links": links,
    }
    return ViewData(flow_rows, balance, chart)


def money_flow_transactions(period: Period, filters: Filters, key: str) -> QuerySet[Transaction]:
    """A node's Transactions: an income Subcategory's ("in:<id>", or "in:awaiting"), a Category's as in Spending
    by Category, all money in ("in"), all money out ("out"), what Transfers moved to or from other Members
    ("others") or all of it ("household")."""
    if key == HOUSEHOLD:
        return _marked(_all_money(period, filters))
    if key == OTHERS:
        return _marked(_to_other_members(period, filters))
    if key == INCOME:
        return _marked(_income(period, filters))
    if key == "out":
        return _marked(_spending(period, filters))
    group, _sep, source = key.partition(":")
    if group != INCOME:
        return spending_transactions(period, filters, key)
    income = _income(period, filters)
    if source == AWAITING_REVIEW:
        return _marked(income.filter(UNRESOLVED))
    if source.isdigit():
        return _marked(income, subcategories=Q(subcategory=int(source)))
    return _marked(income.none())


VIEWS = {
    "spending": spending_by_category,
    "cashflow": cashflow,
    "trends": category_trends,
    "per_member": per_member,
    "money_flow": money_flow,
}
DRILL_DOWNS = {
    "spending": spending_transactions,
    "cashflow": cashflow_transactions,
    "trends": trends_transactions,
    "per_member": per_member_transactions,
    "money_flow": money_flow_transactions,
}


def _spending_params(key: str) -> list[tuple[str, str]] | None:
    """The Transactions page's facets naming a Spending by Category mark's Transactions."""
    if key == AWAITING_REVIEW:
        return [("outcome", "unresolved"), ("dir", "out")]
    if key.isdigit() and Category.objects.filter(pk=key, kind=Category.Kind.SPENDING).exists():
        return [("outcome", f"category-{key}")]
    return None


def transactions_params(
    view: str, period: Period, filters: Filters, key: str
) -> list[tuple[str, str]] | None:
    """The Transactions page's query that lists just the Transactions of the mark `key`, as the drill-down does;
    None for a mark its facets can't name (such as all money in, which mixes income with what awaits review)."""
    if view == "trends":
        line, _sep, month_key = key.partition(":")
        if month_key:
            month = _month_in(period, month_key)
            if month is None:
                return None
            whole = Period.month(month.start.year, month.start.month)
            period = month if month == whole else Period("custom", month.start, month.end)
        return transactions_params("spending", period, filters, line)
    if view == "per_member":
        member, _sep, segment = key.partition(":")
        if not segment or member not in buckets().of_account.values():
            return None
        return transactions_params("spending", period, replace(filters, member=member), segment)
    if view == "money_flow":
        group, _sep, source = key.partition(":")
        if group != INCOME:
            facets = _spending_params(key) if key.isdigit() else None
        elif source == AWAITING_REVIEW:
            facets = [("outcome", "unresolved"), ("dir", "in")]
        elif (
            source.isdigit()
            and Subcategory.objects.filter(pk=source, category__kind=Category.Kind.INCOME).exists()
        ):
            facets = [("outcome", f"subcategory-{source}")]
        else:
            facets = None
    elif view == "spending":
        facets = _spending_params(key)
    else:
        facets = None
    if facets is None:
        return None
    return [("period", period.token), *filters.params, *facets]


@dataclass(frozen=True)
class Tile:
    """One of the stat tiles over every view: a headline figure of the Period, and the same figure for the Period
    before, `previous`, which it is compared with. `signed` figures show their sign, as Net does."""

    label: str
    amount: Decimal
    previous: Decimal
    signed: bool = False

    @property
    def change(self) -> Decimal:
        """How far the figure moved since the Period before, whichever way: see `direction`."""
        return abs(self.amount - self.previous)

    @property
    def direction(self) -> str:
        """ "more", "less" or "same" than the Period before."""
        if self.amount == self.previous:
            return "same"
        return "more" if self.amount > self.previous else "less"


@dataclass(frozen=True, kw_only=True)
class Headline:
    """A Period's headline figures, which the stat tiles show: its `money_out`, its `money_in` and their `net`."""

    money_out: Decimal
    money_in: Decimal
    net: Decimal


def _headline(period: Period, filters: Filters) -> Headline:
    """Returns the Period's money out, money in and their net, the net counting what Transfers moved to or from
    other Members under a Member filter, as Cash flow does."""
    totals = _transactions(period, filters).aggregate(
        money_in=Sum("amount", filter=MONEY_IN), money_out=-Sum("amount", filter=MONEY_OUT)
    )
    money_in, money_out = totals["money_in"] or Decimal(0), totals["money_out"] or Decimal(0)
    others = _to_other_members(period, filters).aggregate(total=Sum("amount"))["total"] or Decimal(
        0
    )
    return Headline(money_out=money_out, money_in=money_in, net=money_in - money_out + others)


@dataclass(frozen=True, kw_only=True)
class AwaitingReview:
    """A Period's money out awaiting review: its `amount`, and its `share` of all money out (None when there is no
    money out to share)."""

    amount: Decimal
    share: Decimal | None


def awaiting_review(period: Period, filters: Filters) -> AwaitingReview:
    """Returns the Period's money out awaiting review, and its share of all money out."""
    totals = _spending(period, filters).aggregate(
        awaiting=-Sum("amount", filter=UNRESOLVED), spent=-Sum("amount")
    )
    awaiting, spent = totals["awaiting"] or Decimal(0), totals["spent"] or Decimal(0)
    return AwaitingReview(amount=awaiting, share=awaiting / spent if spent > 0 else None)


def tiles(view: str, period: Period, filters: Filters) -> list[Tile]:
    """Spent, Money in and Net for the Period, each against the Period before, under the filters the view itself
    heeds: Per Member ignores the Member filter."""
    filters = heeded(view, filters)
    headline, before = _headline(period, filters), _headline(period.previous, filters)
    return [
        Tile(_("Spent"), headline.money_out, before.money_out),
        Tile(_("Money in"), headline.money_in, before.money_in),
        Tile(_("Net"), headline.net, before.net, signed=True),
    ]


def heeded(view: str, filters: Filters) -> Filters:
    """The filters a view heeds: Per Member compares every Member, so it ignores the Member filter."""
    return replace(filters, member=None) if view == "per_member" else filters


def view_data(view: str, period: Period, filters: Filters) -> ViewData:
    """Returns the data the named dashboard view shows for the Period under the filters."""
    return VIEWS[view](period, filters)


def drill_down(view: str, period: Period, filters: Filters, key: str) -> QuerySet[Transaction]:
    """The Transactions behind the mark `key`, each with what it counts there (`TransactionQuerySet.with_counted`)."""
    return DRILL_DOWNS[view](period, filters, key)


def mark_label(view: str, period: Period, filters: Filters, key: str) -> str | None:
    """What the view's table calls the mark `key` names, as the drill-down's title; None for a key it doesn't list."""
    for row in view_data(view, period, filters).rows:
        for mark in [row, *getattr(row, "children", [])]:
            if mark.key == key:
                return mark.label
    return None
