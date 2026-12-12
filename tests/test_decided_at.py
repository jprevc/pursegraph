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


def fresh(t: Transaction) -> datetime | None:
    t.refresh_from_db()
    return t.decided_at


def stamped(t: Transaction) -> datetime:
    """When the Transaction's outcome was set; it has been."""
    decided_at = fresh(t)
    assert decided_at is not None
    return decided_at


def long_ago(t: Transaction) -> datetime:
    """Pretends the outcome was set a day ago, so a later stamp shows."""
    past = timezone.now() - timedelta(days=1)
    Transaction.objects.filter(pk=t.pk).update(decided_at=past)
    return past


def test_an_unresolved_transaction_has_no_decided_at() -> None:
    assert fresh(make_transaction("Shop")) is None


def test_setting_an_outcome_stamps_it_whatever_the_source() -> None:
    for source in (Source.MANUAL, Source.CATEGORIZER):
        t = make_transaction("Shop")
        before = timezone.now()
        t.set_outcome(groceries(), source=source)
        assert stamped(t) >= before


def test_choosing_transfer_stamps_it() -> None:
    t = make_transaction("Shop")
    t.set_outcome(None, source=Source.MANUAL)
    assert fresh(t) is not None


def test_reselecting_the_same_subcategory_moves_it() -> None:
    t = make_transaction("Shop", subcategory=groceries(), source=Source.MANUAL)
    past = long_ago(t)
    t.refresh_from_db()
    t.set_outcome(groceries(), source=Source.MANUAL)
    assert stamped(t) > past


def test_saving_a_split_stamps_it() -> None:
    t = make_transaction("INTERSPAR", "-80.00")
    outcomes.split(t, [(groceries(), Decimal("-50.00")), (household(), Decimal("-30.00"))])
    assert fresh(t) is not None


def test_undo_stamps_a_restored_outcome_and_clears_a_restored_unresolved_one() -> None:
    t = make_transaction("Shop")
    unresolved = outcomes.snapshot(t)
    t.set_outcome(groceries(), source=Source.MANUAL)
    outcomes.restore(unresolved)
    assert fresh(t) is None

    t.set_outcome(groceries(), source=Source.MANUAL)
    manual = outcomes.snapshot(t)
    t.set_outcome(household(), source=Source.MANUAL)
    long_ago(t)
    outcomes.restore(manual)
    assert stamped(t) > timezone.now() - timedelta(hours=1)


def test_a_rule_applied_to_existing_transactions_stamps_them() -> None:
    t = make_transaction("Mercator")
    rule = Rule.objects.create(description_contains="mercator", subcategory=groceries())
    apply_to_existing(rule)
    assert fresh(t) is not None


def test_the_iban_rule_stamps_the_transfers_it_recognises() -> None:
    account = make_account("Joint", "other", ibans=["SI56000000000000001"])
    t = make_transaction("To joint", counterparty_iban=account.ibans.get().iban)
    apply_iban_rule(Transaction.objects.all())
    t.refresh_from_db()
    assert (t.source, t.decided_at is not None) == (Source.IBAN, True)


def test_a_converted_counterpart_is_stamped_by_pairing() -> None:
    from ledger.transfers import pair_by_hand

    a = make_transaction("Out", "-10.00", is_transfer=True, source=Source.MANUAL)
    b = make_transaction("In", "10.00", subcategory=groceries(), source=Source.MANUAL)
    pair_by_hand(a, b)
    assert fresh(b) is not None


def test_a_split_collapsed_to_one_part_is_stamped() -> None:
    category = categories.add_category("Home", Category.Kind.SPENDING)
    one = categories.add_subcategory(category, "One")
    two = category.subcategories.get(is_catch_all=True)
    t = make_transaction("INTERSPAR", "-80.00")
    outcomes.split(t, [(one, Decimal("-50.00")), (two, Decimal("-30.00"))])
    past = long_ago(t)

    categories.delete_subcategory(one)

    t.refresh_from_db()
    assert not t.is_split
    assert stamped(t) > past


def test_deleting_a_subcategory_leaves_decided_at_alone() -> None:
    t = make_transaction("Shop", subcategory=household(), source=Source.MANUAL)
    past = long_ago(t)

    categories.delete_subcategory(Subcategory.objects.get(pk=household().pk))

    t.refresh_from_db()
    assert t.subcategory
    assert t.subcategory.is_catch_all
    assert t.decided_at == past
