"""What the Transaction row offers and keeps around a manual outcome: the Household's Most used outcomes, a Split
into Parts, and the outcomes a save replaced, so that Undo can put them back."""

from decimal import Decimal

from django.db import IntegrityError
from django.db import transaction as db_transaction
from django.db.models import Count
from django.utils import timezone
from django.utils.translation import gettext as _

from pursegraph import figures

from .models import Category, Part, Rule, Source, Subcategory, Transaction

CENT = Decimal("0.01")

MOST_USED = 5


def most_used_outcomes() -> list[Subcategory]:
    """The Household's most used Subcategories, most Transactions first, ties in the Categories' own order."""
    return list(
        Subcategory.objects.annotate(used=Count("transactions"))
        .filter(used__gt=0)
        .select_related("category")
        .order_by("-used", "category__position", "category_id", "is_catch_all", "position", "id")[
            :MOST_USED
        ]
    )


def picker() -> dict:
    """What every Transaction row's outcome control offers: `categories` with their Subcategories, and
    `most_used`."""
    return {
        "categories": list(Category.objects.prefetch_related("subcategories")),
        "most_used": most_used_outcomes(),
    }


def snapshot(*transactions: Transaction | None) -> list[dict]:
    """The outcomes of the Transactions a save is about to change: the one saved, and the sides it pairs with or
    leaves. Kept in the session (so plain ids), for `restore`."""
    return [
        {
            "pk": transaction.pk,
            "subcategory": transaction.subcategory_id,
            "is_transfer": transaction.is_transfer,
            "is_split": transaction.is_split,
            # (Subcategory id, amount) of each Part, the amount as text.
            "parts": [[part.subcategory_id, str(part.amount)] for part in transaction.parts.all()],
            "source": transaction.source,
            "rule": transaction.rule_id,
            "counterpart": transaction.counterpart_id,
            "ambiguous_pairing": transaction.ambiguous_pairing,
        }
        for transaction in transactions
        if transaction is not None
    ]


class UndoRefused(Exception):
    """What the save replaced can't come back as it was, as something it pointed at has gone or changed since."""


def restore(states: list[dict]) -> None:
    """Puts back the outcomes `snapshot` kept, pairings, Parts and the Rules that set them included: all of them, or
    none. Refused once a Subcategory, Rule or other side they name is gone."""
    transaction_pks = [state["pk"] for state in states]
    try:
        with db_transaction.atomic():
            for model, named in (
                (
                    Subcategory,
                    {state["subcategory"] for state in states if state["subcategory"]}
                    | {
                        subcategory_id
                        for state in states
                        for subcategory_id, _amount in state.get("parts", [])
                    },
                ),
                (Rule, {state["rule"] for state in states if state["rule"]}),
                (Transaction, {state["counterpart"] for state in states if state["counterpart"]}),
            ):
                if model.objects.select_for_update().filter(pk__in=named).count() != len(named):
                    raise UndoRefused
            # Unlinked first, so that each pairing can be put back whichever side comes first.
            Transaction.objects.filter(pk__in=transaction_pks).update(counterpart=None)
            Part.objects.filter(transaction__in=transaction_pks).delete()
            for state in states:
                Transaction.objects.filter(pk=state["pk"]).update(
                    subcategory_id=state["subcategory"],
                    is_transfer=state["is_transfer"],
                    is_split=state.get("is_split", False),
                    source=state["source"],
                    rule_id=state["rule"],
                    counterpart_id=state["counterpart"],
                    ambiguous_pairing=state["ambiguous_pairing"],
                    decided_at=timezone.now() if state["source"] else None,
                )
                Part.objects.bulk_create(
                    Part(
                        transaction_id=state["pk"],
                        subcategory_id=subcategory_id,
                        amount=Decimal(amount),
                    )
                    for subcategory_id, amount in state.get("parts", [])
                )
    except IntegrityError as error:
        raise UndoRefused from error


class SplitRefused(Exception):
    """The Parts don't make a Split of the Transaction. The message says why, for the Member."""


def split(transaction: Transaction, parts: list[tuple[Subcategory, Decimal]]) -> list[dict]:
    """Makes `transaction`'s outcome a Split into `parts`, by hand, replacing whatever it was: it leaves Transfer as
    picking a Subcategory does, and the Review queue. Returns what Undo needs to put back, as `snapshot` does.

    Refused, with nothing changed, unless there are at least two Parts, each in a different Subcategory, none zero,
    all in the Transaction's direction, all spending or all income, adding up to its amount to the cent."""
    _check_split(transaction, parts)
    with db_transaction.atomic():
        transaction = Transaction.objects.select_for_update().get(pk=transaction.pk)
        if transaction.amount != sum((amount for _subcategory, amount in parts), Decimal(0)):
            raise SplitRefused(_("The Transaction's amount changed meanwhile."))
        before = snapshot(transaction, transaction.counterpart)
        if transaction.counterpart_id:
            Transaction.objects.filter(pk=transaction.counterpart_id).update(counterpart=None)
        transaction.parts.all().delete()
        Transaction.objects.filter(pk=transaction.pk).update(
            subcategory=None,
            is_transfer=False,
            is_split=True,
            source=Source.MANUAL,
            rule=None,
            counterpart=None,
            ambiguous_pairing=False,
            decided_at=timezone.now(),
        )
        Part.objects.bulk_create(
            Part(transaction=transaction, subcategory=subcategory, amount=amount)
            for subcategory, amount in parts
        )
    return before


def _check_split(transaction: Transaction, parts: list[tuple[Subcategory, Decimal]]) -> None:
    """Checks that the Parts make a valid Split of the Transaction.

    :raises SplitRefused: unless there are at least two, each in its own Subcategory, in the
        Transaction's direction, to the cent and not zero, all spending or all income, and adding up
        to the Transaction's amount.
    """
    if len(parts) < 2:
        raise SplitRefused(_("A Split needs at least two Parts."))
    subcategories = [subcategory for subcategory, _amount in parts]
    if len({subcategory.pk for subcategory in subcategories}) < len(subcategories):
        raise SplitRefused(_("Each Part needs a Subcategory of its own."))
    amounts = [amount for _subcategory, amount in parts]
    if any(amount != amount.quantize(CENT) for amount in amounts):
        raise SplitRefused(_("Each Part is an amount to the cent."))
    if any(amount == 0 for amount in amounts):
        raise SplitRefused(_("A Part can't be zero."))
    if any((amount > 0) != (transaction.amount > 0) for amount in amounts):
        raise SplitRefused(
            _("Every Part is money in, as the Transaction is.")
            if transaction.amount > 0
            else _("Every Part is money out, as the Transaction is.")
        )
    if len({subcategory.category.kind for subcategory in subcategories}) > 1:
        raise SplitRefused(_("A Split's Parts are all spending or all income."))
    total = sum(amounts, Decimal(0))
    if total != transaction.amount:
        raise SplitRefused(
            _("The Parts add up to %(total)s, not the Transaction's %(amount)s.")
            % {"total": figures.money(abs(total)), "amount": figures.money(abs(transaction.amount))}
        )
