"""A Split Transaction counts each Part's amount in that Part's Subcategory (ADR 0003): on the Dashboard, in its
drill-downs, and in the Transactions page's outcome filter and facet counts."""

from datetime import date
from decimal import Decimal

import pytest
from django.http import QueryDict
from django.test import Client

from dashboard import queries
from dashboard.periods import Period
from dashboard.queries import Filters
from ledger import facets, outcomes
from ledger.facets import Choice
from ledger.models import Account, Category, Source, Subcategory, Transaction
from members.models import Member
from tests.conftest import request_params

from .conftest import make_account

pytestmark = pytest.mark.django_db

SEPTEMBER = Period.month(2026, 9)


def subcategory_named(category: str, name: str) -> Subcategory:
    return Subcategory.objects.get(category__name=category, name=name)


def category(name: str) -> Category:
    return Category.objects.get(name=name)


def add(
    account: Account, day: date, amount: str, description: str, **outcome: object
) -> Transaction:
    return Transaction.objects.create(
        account=account, date=day, amount=Decimal(amount), description=description, **outcome
    )


@pytest.fixture
def ana(member: Member) -> Member:
    return member


@pytest.fixture
def hypermarket(ana: Member) -> Transaction:
    """Ana's €80.00 purchase, split 50.00 Groceries / 30.00 Household goods."""
    transaction = add(
        make_account("Ana's N26", "n26", ana), date(2026, 9, 5), "-80.00", "INTERSPAR"
    )
    outcomes.split(
        transaction,
        [
            (subcategory_named("Food", "Groceries"), Decimal("-50.00")),
            (subcategory_named("Home", "Furniture & household"), Decimal("-30.00")),
        ],
    )
    transaction.refresh_from_db()
    return transaction


@pytest.fixture
def payslip(ana: Member) -> Transaction:
    """Ana's €300.00 payment in, split 200.00 Salary / 100.00 Interest."""
    transaction = add(
        make_account("Ana's Revolut", "revolut", ana), date(2026, 9, 15), "300.00", "Payslip"
    )
    outcomes.split(
        transaction,
        [
            (subcategory_named("Income", "Salary"), Decimal("200.00")),
            (subcategory_named("Income", "Interest"), Decimal("100.00")),
        ],
    )
    transaction.refresh_from_db()
    return transaction


def table(view: str) -> dict[str, tuple[Decimal, dict[str, Decimal]]]:
    """A view's rows as {label: (amount, {child label: amount})}."""
    return {
        row.label: (row.amount, {child.label: child.amount for child in row.children})
        for row in queries.view_data(view, SEPTEMBER, Filters()).rows
    }


# The Dashboard


def test_spending_counts_each_part_in_its_own_category_and_nothing_awaiting_review(
    hypermarket: Transaction,
) -> None:
    assert table("spending") == {
        "Food": (Decimal("50.00"), {"Groceries": Decimal("50.00")}),
        "Home": (Decimal("30.00"), {"Furniture & household": Decimal("30.00")}),
    }
    assert queries.view_data("spending", SEPTEMBER, Filters()).total == Decimal("80.00")
    assert queries.awaiting_review(SEPTEMBER, Filters()) == queries.AwaitingReview(
        amount=Decimal(0), share=Decimal(0)
    )


def test_cash_flow_counts_a_split_purchase_as_money_out(hypermarket: Transaction) -> None:
    data = queries.view_data("cashflow", SEPTEMBER, Filters())

    assert (data.total.money_in, data.total.money_out) == (Decimal(0), Decimal("80.00"))
    assert [
        transaction.amount for transaction in queries.tiles("cashflow", SEPTEMBER, Filters())
    ] == [
        Decimal("80.00"),
        Decimal(0),
        Decimal("-80.00"),
    ]


def test_per_member_counts_each_part_in_its_category_in_its_transactions_bucket(
    hypermarket: Transaction, ana: Member
) -> None:
    assert table("per_member") == {
        "ana": (Decimal("80.00"), {"Food": Decimal("50.00"), "Home": Decimal("30.00")}),
    }


def test_category_trends_count_each_part_in_its_category(hypermarket: Transaction) -> None:
    trends = queries.view_data("trends", SEPTEMBER, Filters()).rows

    assert {transaction.label: transaction.total for transaction in trends} == {
        "Food": Decimal("50.00"),
        "Home": Decimal("30.00"),
    }


def test_income_counts_each_part_in_its_own_subcategory(payslip: Transaction) -> None:
    data = queries.view_data("money_flow", SEPTEMBER, Filters())
    money_in = data.rows[0]

    assert {child.label: child.amount for child in money_in.children} == {
        "Salary": Decimal("200.00"),
        "Interest": Decimal("100.00"),
    }
    cashflow = queries.view_data("cashflow", SEPTEMBER, Filters()).total
    assert (cashflow.money_in, cashflow.money_out) == (Decimal("300.00"), Decimal(0))


def counted(view: str, key: str) -> list[tuple[str, Decimal, list[str]]]:
    """What a drill-down lists: each Transaction's description, its counted amount and its counted Parts."""
    return [
        (
            transaction.description,
            transaction.counted,  # type: ignore[attr-defined]
            [part.subcategory.name for part in transaction.parts.all() if part.counted],  # type: ignore[attr-defined]
        )
        for transaction in queries.drill_down(view, SEPTEMBER, Filters(), key)
    ]


def test_the_drill_down_into_a_category_counts_just_its_parts(hypermarket: Transaction) -> None:
    food, home = str(category("Food").pk), str(category("Home").pk)

    assert counted("spending", food) == [("INTERSPAR", Decimal("-50.00"), ["Groceries"])]
    assert counted("spending", home) == [
        ("INTERSPAR", Decimal("-30.00"), ["Furniture & household"])
    ]
    assert counted("spending", queries.AWAITING_REVIEW) == []
    assert counted("trends", f"{food}:2026-09") == [("INTERSPAR", Decimal("-50.00"), ["Groceries"])]


def test_the_drill_down_into_all_money_out_counts_every_part(
    hypermarket: Transaction, ana: Member
) -> None:
    every = [("INTERSPAR", Decimal("-80.00"), ["Groceries", "Furniture & household"])]

    assert counted("cashflow", "2026-09:out") == every
    assert counted("per_member", str(ana.pk)) == every
    assert counted("per_member", f"{ana.pk}:{category('Home').pk}") == [
        ("INTERSPAR", Decimal("-30.00"), ["Furniture & household"])
    ]


def test_the_drill_down_into_an_income_subcategory_counts_its_part(payslip: Transaction) -> None:
    salary = subcategory_named("Income", "Salary").pk

    assert counted("money_flow", f"in:{salary}") == [("Payslip", Decimal("200.00"), ["Salary"])]
    assert counted("money_flow", "in:awaiting") == []


def test_the_drill_down_total_sums_only_the_counted_parts(
    logged_in_client: Client, hypermarket: Transaction
) -> None:
    response = logged_in_client.get(
        "/spending/transactions/", request_params(period="2026-09", category=category("Food").pk)
    )

    assert response.context["total"] == Decimal("-50.00")


def test_an_unsplit_transaction_counts_whole_in_a_drill_down(ana: Member) -> None:
    groceries = subcategory_named("Food", "Groceries")
    add(
        make_account("Ana's N26", "n26", ana),
        date(2026, 9, 1),
        "-12.00",
        "Hofer",
        subcategory=groceries,
    )

    assert counted("spending", str(groceries.category_id)) == [("Hofer", Decimal("-12.00"), [])]


# The Transactions page


def choice(**params: object) -> Choice:
    query = QueryDict(mutable=True)
    for key, value in params.items():
        query[key] = str(value)
    return facets.Choice.from_query(query)


def shown(child: Choice) -> list[str]:
    return [transaction.description for transaction in facets.choice_transactions(child)]


def test_filtering_by_a_category_or_subcategory_includes_a_split_with_a_part_there(
    hypermarket: Transaction,
) -> None:
    groceries = subcategory_named("Food", "Groceries")

    assert shown(choice(outcome=f"subcategory-{groceries.pk}")) == ["INTERSPAR"]
    assert shown(choice(outcome=f"category-{groceries.category_id}")) == ["INTERSPAR"]
    assert shown(choice(outcome=f"category-{category('Home').pk}")) == ["INTERSPAR"]
    assert (
        shown(choice(outcome=f"subcategory-{subcategory_named('Food', 'Restaurants & cafés').pk}"))
        == []
    )
    assert shown(choice(outcome="unresolved")) == []


def test_a_category_filter_identifies_the_matching_parts(hypermarket: Transaction) -> None:
    [transaction] = facets.choice_transactions(choice(outcome=f"category-{category('Home').pk}"))

    assert transaction.counted == Decimal("-30.00")  # type: ignore[attr-defined]
    assert [(part.subcategory.name, part.counted) for part in transaction.parts.all()] == [  # type: ignore[attr-defined]
        ("Groceries", False),
        ("Furniture & household", True),
    ]


def test_a_split_with_two_parts_in_one_category_shows_once_under_it(ana: Member) -> None:
    transaction = add(make_account("Ana's N26", "n26", ana), date(2026, 9, 5), "-80.00", "Market")
    outcomes.split(
        transaction,
        [
            (subcategory_named("Food", "Groceries"), Decimal("-50.00")),
            (subcategory_named("Food", "Restaurants & cafés"), Decimal("-30.00")),
        ],
    )
    food = category("Food").pk

    assert shown(choice(outcome=f"category-{food}")) == ["Market"]
    assert facets.counts(choice())["outcome"][f"category-{food}"] == 1


def test_the_outcome_facet_counts_a_split_once_per_category_and_subcategory_it_touches(
    hypermarket: Transaction,
) -> None:
    by_outcome = facets.counts(choice())["outcome"]

    assert by_outcome == {
        "": 1,
        f"category-{category('Food').pk}": 1,
        f"category-{category('Home').pk}": 1,
        f"subcategory-{subcategory_named('Food', 'Groceries').pk}": 1,
        f"subcategory-{subcategory_named('Home', 'Furniture & household').pk}": 1,
    }


def test_amount_direction_and_source_use_the_whole_split_transaction(
    hypermarket: Transaction,
) -> None:
    assert shown(choice(min="60", max="100")) == ["INTERSPAR"]
    assert shown(choice(min="40", max="55")) == []
    assert shown(choice(dir="out")) == ["INTERSPAR"]
    assert facets.counts(choice())["source"] == {"": 1, Source.MANUAL: 1}


def test_the_drill_down_into_a_category_lists_a_split_with_two_parts_there_once(
    ana: Member,
) -> None:
    transaction = add(make_account("Ana's N26", "n26", ana), date(2026, 9, 5), "-80.00", "Market")
    outcomes.split(
        transaction,
        [
            (subcategory_named("Food", "Groceries"), Decimal("-50.00")),
            (subcategory_named("Food", "Restaurants & cafés"), Decimal("-30.00")),
        ],
    )

    assert counted("spending", str(category("Food").pk)) == [
        ("Market", Decimal("-80.00"), ["Groceries", "Restaurants & cafés"])
    ]


def test_the_summary_counts_only_the_parts_in_the_chosen_category_or_subcategory(
    hypermarket: Transaction, payslip: Transaction
) -> None:
    groceries = subcategory_named("Food", "Groceries")

    assert facets.totals(choice(outcome=f"category-{groceries.category_id}")) == (
        1,
        Decimal("50.00"),
        Decimal(0),
    )
    assert facets.totals(
        choice(outcome=f"subcategory-{subcategory_named('Income', 'Interest').pk}")
    ) == (
        1,
        Decimal(0),
        Decimal("100.00"),
    )
    assert facets.totals(choice()) == (2, Decimal("80.00"), Decimal("300.00"))
