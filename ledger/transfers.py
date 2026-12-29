"""Recognising Transfers at import, and pairing their two sides.

The IBAN rule makes a new Transaction paying to or from any Household IBAN a Transfer. Pairing then
links each unpaired Transfer side with the Transaction in another Account that has the equal and
opposite amount within ±3 days; a side paying to a Household IBAN pairs only with a side in that
IBAN's Account, from either end. The closest pairs are linked first. Pairing works in either import
order: a side already imported finds its counterpart among the new Transactions, and a new side
finds it among the existing ones. A counterpart categorized by a Rule or a Categorizer becomes a
Transfer.

A tie, whether a side has several equally close candidates or a candidate several equally close
sides, leaves those sides unpaired and in the Review queue as ambiguous pairings, until a Member
picks a counterpart or sets the side's outcome by hand, or a later import brings a closer counterpart.

Manual outcomes are never changed: a manual Transfer may be paired, but a manually categorized
Transaction is never a counterpart.
"""

from collections import Counter
from dataclasses import dataclass
from datetime import timedelta
from itertools import groupby

from django.db import transaction
from django.db.models import Q, Subquery
from django.utils import timezone

from .models import UNRESOLVED, AccountIBAN, Source, Transaction, TransactionQuerySet
from .rules import OVERWRITABLE

WINDOW = timedelta(days=3)


@dataclass
class Pairing:
    """The counts of one pairing run: Transactions converted to Transfers and Transfer sides left ambiguous."""

    converted_count: int = 0
    """Categorized Transactions converted to Transfers to pair them."""
    ambiguous_count: int = 0
    """Transfer sides left in the Review queue for a tie between candidates."""


def apply_iban_rule(transactions: TransactionQuerySet) -> None:
    """Makes the unresolved ones of `transactions` whose counterparty IBAN is a Household IBAN Transfers."""
    transactions.unresolved().filter(
        counterparty_iban__in=Subquery(AccountIBAN.objects.values("iban"))
    ).update(is_transfer=True, source=Source.IBAN, decided_at=timezone.now())


def recognise_transfers_to(ibans: list[str]) -> None:
    """Makes the unresolved Transactions already imported that pay to or from `ibans`, Household IBANs just
    added, Transfers, and pairs them."""
    paying = Transaction.objects.unresolved().filter(counterparty_iban__in=ibans)
    transaction_pks = list(paying.values_list("pk", flat=True))
    apply_iban_rule(paying)
    pair(Transaction.objects.filter(pk__in=transaction_pks))


def pair(new_transactions: TransactionQuerySet) -> Pairing:
    """Pairs the unpaired Transfer sides among `new_transactions`, and those already imported that a Transaction of `new_transactions`
    could pair with, closest pairs first."""
    result = Pairing()
    new_pks = set(new_transactions.values_list("pk", flat=True))
    with transaction.atomic():
        # Every possible pair once, as (distance, side, candidate). Locking the candidates keeps a
        # concurrent import from pairing them too.
        possible: dict[frozenset[int], tuple[int, Transaction, Transaction]] = {}
        for side in _sides(new_transactions):
            for candidate in _candidates(side).select_for_update(of=("self",)):
                possible.setdefault(
                    frozenset((side.pk, candidate.pk)),
                    (_distance(side, candidate), side, candidate),
                )
        done: set[int] = set()
        ordered = sorted(
            possible.values(), key=lambda entry: (entry[0], entry[1].date, entry[1].pk, entry[2].pk)
        )
        for _, group in groupby(ordered, key=lambda entry: entry[0]):
            open_pairs = [
                (open_side, open_candidate)
                for _, open_side, open_candidate in group
                if open_side.pk not in done and open_candidate.pk not in done
            ]
            # How many open pairs at this distance each Transaction is in; more than one is a tie.
            ends = Counter(pair_member.pk for open_pair in open_pairs for pair_member in open_pair)
            for side, candidate in open_pairs:
                if ends[side.pk] == 1 and ends[candidate.pk] == 1:
                    converted = _link(side, candidate, source=Source.PAIRING)
                    # A new Transaction's Category was set by this very import, so isn't reported.
                    result.converted_count += converted and candidate.pk not in new_pks
                else:
                    for pair_member in (side, candidate):
                        if pair_member.is_transfer and not pair_member.ambiguous_pairing:
                            pair_member.ambiguous_pairing = True
                            pair_member.save(update_fields=["ambiguous_pairing"])
                            result.ambiguous_count += 1
                done |= {side.pk, candidate.pk}
    return result


def pair_by_hand(side: Transaction, counterpart: Transaction) -> None:
    """A Member's pick of one of an ambiguous side's closest candidates as its other side."""
    with transaction.atomic():
        _link(side, counterpart, source=Source.MANUAL)


def closest_candidates(side: Transaction) -> list[Transaction]:
    """The Transactions `side` could pair with that are closest to it in date: one, or several in a tie."""
    candidates = list(_candidates(side))
    if not candidates:
        return []
    nearest = min(_distance(side, candidate) for candidate in candidates)
    return [candidate for candidate in candidates if _distance(side, candidate) == nearest]


def _sides(new_transactions: TransactionQuerySet) -> list[Transaction]:
    unpaired = Transaction.objects.filter(is_transfer=True, counterpart__isnull=True)
    sides = set(unpaired.filter(pk__in=new_transactions.values("pk")))
    for new_transaction in new_transactions.filter(counterpart__isnull=True).filter(
        _counterpart_outcome()
    ):
        sides.update(unpaired.filter(_within_reach_of(new_transaction)))
    return list(sides)


def _candidates(side: Transaction) -> TransactionQuerySet:
    """Returns the Transactions that could be the other side of the Transfer's Transaction.

    These are the unpaired ones within reach of it. When it names a Household IBAN, only that Account's Transactions count,
    and one naming a Household IBAN of another Account never counts.
    """
    candidates = (
        Transaction.objects.filter(_within_reach_of(side), counterpart__isnull=True)
        .filter(_counterpart_outcome())
        .exclude(
            counterparty_iban__in=Subquery(
                AccountIBAN.objects.exclude(account_id=side.account_id).values("iban")
            )
        )
        .select_related("account")
    )
    # Paid to or from a Household IBAN: the other side can only be in that IBAN's Account.
    if side.counterparty_iban and (
        known := AccountIBAN.objects.filter(iban=side.counterparty_iban).first()
    ):
        candidates = candidates.filter(account_id=known.account_id)
    return candidates


def _within_reach_of(side: Transaction) -> Q:
    """The Transactions in another Account with the equal and opposite amount, within the window."""
    return Q(
        amount=-side.amount,
        date__range=(side.date - WINDOW, side.date + WINDOW),
    ) & ~Q(account_id=side.account_id)


def _counterpart_outcome() -> Q:
    """Outcomes a counterpart may have: a Transfer already, none, or a Category set by a Rule or a Categorizer."""
    return Q(is_transfer=True) | UNRESOLVED | Q(source__in=OVERWRITABLE)


def _distance(side: Transaction, candidate: Transaction) -> int:
    return abs((candidate.date - side.date).days)


def _link(side: Transaction, counterpart: Transaction, *, source: str) -> bool:
    """Pairs the two, settling any ambiguous pairing of either. A `counterpart` that isn't a Transfer yet
    becomes one, set by `source`. Returns whether it was categorized before."""
    converted = counterpart.subcategory_id is not None
    if not counterpart.is_transfer:
        counterpart.subcategory = None
        counterpart.is_transfer = True
        counterpart.source = source
        counterpart.rule = None
        counterpart.decided_at = timezone.now()
    counterpart.counterpart = side
    counterpart.ambiguous_pairing = False
    counterpart.save(
        update_fields=[
            "subcategory",
            "is_transfer",
            "source",
            "rule",
            "counterpart",
            "ambiguous_pairing",
            "decided_at",
        ]
    )
    side.counterpart = counterpart
    side.ambiguous_pairing = False
    side.save(update_fields=["counterpart", "ambiguous_pairing"])
    return converted
