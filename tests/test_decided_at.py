"""Transaction.decided_at: when the outcome was set, whoever set it; none while unresolved."""

from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from ledger import categories, outcomes
from ledger.models import Category, Rule, Source, Subcategory, Transaction
from ledger.rules import apply_to_existing
from ledger.transfers import apply_iban_rule
from tests.conftest import make_account
from tests.test_rules import make_transaction
from tests.test_splits import groceries, household

pytestmark = pytest.mark.django_db


def fresh(transaction: Transaction) -> datetime | None:
    transaction.refresh_from_db()
    return transaction.decided_at


def stamped(transaction: Transaction) -> datetime:
    """When the Transaction's outcome was set; it has been."""
    decided_at = fresh(transaction)
    assert decided_at is not None
    return decided_at


def long_ago(transaction: Transaction) -> datetime:
    """Pretends the outcome was set a day ago, so a later stamp shows."""
    past = timezone.now() - timedelta(days=1)
    Transaction.objects.filter(pk=transaction.pk).update(decided_at=past)
    return past


def test_an_unresolved_transaction_has_no_decided_at() -> None:
    assert fresh(make_transaction("Shop")) is None


def test_setting_an_outcome_stamps_it_whatever_the_source() -> None:
    for source in (Source.MANUAL, Source.CATEGORIZER):
        transaction = make_transaction("Shop")
        before = timezone.now()
        transaction.set_outcome(groceries(), source=source)
        assert stamped(transaction) >= before


def test_choosing_transfer_stamps_it() -> None:
    transaction = make_transaction("Shop")
    transaction.set_outcome(None, source=Source.MANUAL)
    assert fresh(transaction) is not None


def test_reselecting_the_same_subcategory_moves_it() -> None:
    transaction = make_transaction("Shop", subcategory=groceries(), source=Source.MANUAL)
    past = long_ago(transaction)
    transaction.refresh_from_db()
    transaction.set_outcome(groceries(), source=Source.MANUAL)
    assert stamped(transaction) > past


def test_saving_a_split_stamps_it() -> None:
    transaction = make_transaction("INTERSPAR", "-80.00")
    outcomes.split(
        transaction, [(groceries(), Decimal("-50.00")), (household(), Decimal("-30.00"))]
    )
    assert fresh(transaction) is not None


def test_undo_stamps_a_restored_outcome_and_clears_a_restored_unresolved_one() -> None:
    transaction = make_transaction("Shop")
    unresolved = outcomes.snapshot(transaction)
    transaction.set_outcome(groceries(), source=Source.MANUAL)
    outcomes.restore(unresolved)
    assert fresh(transaction) is None

    transaction.set_outcome(groceries(), source=Source.MANUAL)
    manual = outcomes.snapshot(transaction)
    transaction.set_outcome(household(), source=Source.MANUAL)
    long_ago(transaction)
    outcomes.restore(manual)
    assert stamped(transaction) > timezone.now() - timedelta(hours=1)


def test_a_rule_applied_to_existing_transactions_stamps_them() -> None:
    transaction = make_transaction("Mercator")
    rule = Rule.objects.create(description_contains="mercator", subcategory=groceries())
    apply_to_existing(rule)
    assert fresh(transaction) is not None


def test_the_iban_rule_stamps_the_transfers_it_recognises() -> None:
    account = make_account("Joint", "other", ibans=["SI56000000000000001"])
    transaction = make_transaction("To joint", counterparty_iban=account.ibans.get().iban)
    apply_iban_rule(Transaction.objects.all())
    transaction.refresh_from_db()
    assert (transaction.source, transaction.decided_at is not None) == (Source.IBAN, True)


def test_a_converted_counterpart_is_stamped_by_pairing() -> None:
    from ledger.transfers import pair_by_hand

    outgoing = make_transaction("Out", "-10.00", is_transfer=True, source=Source.MANUAL)
    incoming = make_transaction("In", "10.00", subcategory=groceries(), source=Source.MANUAL)
    pair_by_hand(outgoing, incoming)
    assert fresh(incoming) is not None


def test_a_split_collapsed_to_one_part_is_stamped() -> None:
    category = categories.add_category("Home", Category.Kind.SPENDING)
    one = categories.add_subcategory(category, "One")
    two = category.subcategories.get(is_catch_all=True)
    transaction = make_transaction("INTERSPAR", "-80.00")
    outcomes.split(transaction, [(one, Decimal("-50.00")), (two, Decimal("-30.00"))])
    past = long_ago(transaction)

    categories.delete_subcategory(one)

    transaction.refresh_from_db()
    assert not transaction.is_split
    assert stamped(transaction) > past


def test_deleting_a_subcategory_leaves_decided_at_alone() -> None:
    transaction = make_transaction("Shop", subcategory=household(), source=Source.MANUAL)
    past = long_ago(transaction)

    categories.delete_subcategory(Subcategory.objects.get(pk=household().pk))

    transaction.refresh_from_db()
    assert transaction.subcategory
    assert transaction.subcategory.is_catch_all
    assert transaction.decided_at == past
