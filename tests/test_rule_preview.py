"""What a Rule catches and does, as the Rules page and the Rule page show it (docs/design/rules.md)."""

import pytest

from ledger.models import Rule, Source, Subcategory, Transaction
from ledger.rules import matched_span, preview, taken_above
from tests.test_rules import make_transaction

pytestmark = pytest.mark.django_db


def make_subcategory(category: str, name: str) -> Subcategory:
    return Subcategory.objects.get(category__name=category, name=name)


def descriptions(transactions: list[Transaction]) -> list[str]:
    return [transaction.description for transaction in transactions]


def test_the_preview_groups_matches_by_what_saving_does() -> None:
    groceries, other = make_subcategory("Food", "Groceries"), make_subcategory("Food", "Other")
    make_transaction("HOFER waiting")
    make_transaction("HOFER by Categorizer", subcategory=other, source=Source.CATEGORIZER)
    make_transaction(
        "HOFER by hand", subcategory=make_subcategory("Leisure", "Travel"), source=Source.MANUAL
    )
    make_transaction("HOFER already", subcategory=groceries, source=Source.CATEGORIZER)
    make_transaction("HOFER by hand too", subcategory=groceries, source=Source.MANUAL)
    make_transaction("HOFER by parser", subcategory=other, source=Source.PARSER)
    make_transaction("Spar")

    preview_result = preview(Rule(description_contains="hofer", subcategory=groceries))

    assert sorted(descriptions(preview_result.change)) == ["HOFER by Categorizer", "HOFER waiting"]
    assert descriptions(preview_result.set_by_hand) == ["HOFER by hand"]
    assert descriptions(preview_result.already) == ["HOFER already"]
    assert sorted(descriptions(preview_result.keep)) == ["HOFER by hand too", "HOFER by parser"]


def test_a_transfer_rule_finds_the_transfers_already_made() -> None:
    make_transaction("Savings", is_transfer=True, source=Source.CATEGORIZER)

    preview_result = preview(Rule(description_contains="savings", subcategory=None))

    assert descriptions(preview_result.already) == ["Savings"]
    assert preview_result.change == []


def test_without_an_outcome_every_overwritable_match_would_change() -> None:
    make_transaction(
        "Shop", subcategory=make_subcategory("Food", "Groceries"), source=Source.CATEGORIZER
    )
    make_transaction(
        "Shop by hand", subcategory=make_subcategory("Food", "Other"), source=Source.MANUAL
    )

    preview_result = preview(Rule(description_contains="shop"), chosen=False)

    assert descriptions(preview_result.change) == ["Shop"]
    assert descriptions(preview_result.keep) == ["Shop by hand"]
    assert preview_result.set_by_hand == preview_result.already == []


def test_a_preview_without_a_condition_matches_nothing() -> None:
    make_transaction("Shop")

    preview_result = preview(Rule(subcategory=make_subcategory("Food", "Groceries")))

    assert preview_result.empty
    assert preview_result.change == []


def test_the_preview_says_which_rules_it_takes_transactions_over_from() -> None:
    spar = Rule.objects.create(
        description_contains="spar", subcategory=make_subcategory("Food", "Other")
    )
    for name in ("SPAR 1", "SPAR 2"):
        make_transaction(name, subcategory=spar.subcategory, source=Source.RULE, rule=spar)

    preview_result = preview(
        Rule(description_contains="spar", subcategory=make_subcategory("Food", "Groceries"))
    )

    assert preview_result.taken_over == [(spar, 2)]


def test_the_source_transaction_comes_first_in_its_group() -> None:
    make_transaction("Shop newest").save()
    source = make_transaction("Shop source")
    source.date = "2020-01-01"
    source.save()

    preview_result = preview(Rule(description_contains="shop"), chosen=False, made_from=source)

    assert descriptions(preview_result.change)[0] == "Shop source"


def test_matches_an_earlier_rule_takes_are_counted_by_that_rule() -> None:
    other = make_subcategory("Food", "Other")
    spar = Rule.objects.create(description_contains="spar", subcategory=other, position=0)
    fee = Rule.objects.create(description_contains="kasse", subcategory=other, position=1)
    broad = Rule.objects.create(description_contains="s", subcategory=other, position=2)
    for name in ("SPAR Bežigrad", "SPARKASSE fee", "Sparkasse fee", "Shop"):
        make_transaction(name)

    assert taken_above(broad) == [(spar, 3)]
    assert taken_above(fee) == [(spar, 2)]
    assert taken_above(spar) == []


@pytest.mark.parametrize(
    ("description", "contains", "span"),
    [
        ("SPAR Bežigrad", "spar", (0, 4)),
        ("Mercator Žalec", "zalec", (9, 14)),
        ("Hiša kave", "", None),
        ("Hiša kave", "nothing", None),
    ],
)
def test_the_matched_text_ignores_case_and_accents(
    description: str, contains: str, span: tuple[int, int] | None
) -> None:
    assert matched_span(description, contains) == span
