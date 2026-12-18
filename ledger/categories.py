"""Editing the two-level Category list while keeping its invariants: every Category has exactly one
catch-all Subcategory, listed last; a catch-all can't be deleted; a Category is deleted only when empty."""

from django.db import transaction
from django.db.models import Count, F, Max, Prefetch, Sum
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from . import webhooks
from .models import Category, Part, Rule, Source, Subcategory, Transaction


def with_counts() -> list[Category]:
    """The Categories in order, their Subcategories prefetched, each with the `transaction_count` and `rule_count`
    that deleting it would move to the catch-all. A Split Transaction counts in each Subcategory it has a Part in."""
    subcategories = Subcategory.objects.annotate(
        outcome_count=Count("transactions", distinct=True),
        part_count=Count("parts", distinct=True),
        transaction_count=F("outcome_count") + F("part_count"),
        rule_count=Count("rules", distinct=True),
    ).order_by("is_catch_all", "position", "id")  # an aggregate leaves out Meta.ordering
    return list(
        Category.objects.prefetch_related(Prefetch("subcategories", queryset=subcategories))
    )


class CategoryEditRefused(Exception):
    """The change would break an invariant. The message is shown to the admin."""


def add_category(name: str, kind: str) -> Category:
    """Returns a new Category of that kind, last in its list, with its catch-all Subcategory."""
    with transaction.atomic():
        category = Category.objects.create(
            name=name, kind=kind, position=_next_position(Category.objects.all())
        )
        # Stored data, so not translated; named like the seeded catch-alls.
        catch_all = "Other income" if kind == Category.Kind.INCOME else "Other"
        Subcategory.objects.create(category=category, name=catch_all, is_catch_all=True)
    return category


def add_subcategory(category: Category, name: str) -> Subcategory:
    """Creates and returns a Subcategory at the end of the Category's list."""
    position = _next_position(category.subcategories.filter(is_catch_all=False))
    return Subcategory.objects.create(category=category, name=name, position=position)


def rename(item: Category | Subcategory, name: str) -> None:
    """Gives the Category or Subcategory the new name."""
    item.name = name
    item.save(update_fields=["name"])


def _next_position(siblings) -> int:
    last = siblings.aggregate(last=Max("position"))["last"]
    return 0 if last is None else last + 1


def move_category(category: Category, direction: str) -> None:
    """Moves the Category one place in the given direction."""
    _move(list(Category.objects.all()), category, direction)


def move_subcategory(subcategory: Subcategory, direction: str) -> None:
    """Moves the Subcategory one place in the given direction among its Category's Subcategories, unless it is the catch-all."""
    if not subcategory.is_catch_all:
        _move(
            list(subcategory.category.subcategories.filter(is_catch_all=False)),
            subcategory,
            direction,
        )


def _move(siblings, item, direction):
    """Swaps `item` with its neighbour in `direction` ("up" or "down") and renumbers the siblings."""
    index = siblings.index(item)
    neighbour_index = index - 1 if direction == "up" else index + 1
    if not 0 <= neighbour_index < len(siblings):
        return
    siblings[index], siblings[neighbour_index] = siblings[neighbour_index], siblings[index]
    for position, sibling in enumerate(siblings):
        sibling.position = position
    type(item).objects.bulk_update(siblings, ["position"])


def delete_subcategory(subcategory: Subcategory) -> Subcategory:
    """Moves its Transactions, Parts and Rules to the Category's catch-all, keeping the Transactions' source, and
    calls the Webhooks if Transactions wait for a Suggestion then. Returns the catch-all.

    Parts of one Split that end up in the catch-all become one Part; a Split left with a single Part becomes a plain
    outcome in the catch-all, still set by hand."""
    if subcategory.is_catch_all:
        raise CategoryEditRefused(_("A catch-all Subcategory can't be deleted."))
    with transaction.atomic():
        catch_all = subcategory.category.subcategories.get(is_catch_all=True)
        subcategory.transactions.update(subcategory=catch_all)
        _move_parts(subcategory, catch_all)
        subcategory.rules.update(subcategory=catch_all)
        # Its suggestions are cleared, so the Categorizers are asked again.
        Transaction.objects.filter(suggested_subcategory=subcategory).update(
            suggested_subcategory=None, confidence=None
        )
        subcategory.delete()
        webhooks.fire_if_waiting()
    return catch_all


def _move_parts(subcategory: Subcategory, catch_all: Subcategory) -> None:
    """Moves a Subcategory's Parts into its Category's catch-all Subcategory.

    Parts of one Split that end up in the same Subcategory are merged. A Split left with one Part
    becomes a plain Transaction in that Part's Subcategory, decided by a Member.
    """
    split_pks = list(subcategory.parts.values_list("transaction", flat=True))
    if not split_pks:
        return
    # Into a Part already in the catch-all, or the moved Part becomes that Part.
    merged = Part.objects.filter(
        transaction__in=split_pks, subcategory__in=[subcategory, catch_all]
    )
    totals = list(merged.values("transaction").annotate(total=Sum("amount")))
    merged.delete()
    Part.objects.bulk_create(
        Part(
            transaction_id=merged_total["transaction"],
            subcategory=catch_all,
            amount=merged_total["total"],
        )
        for merged_total in totals
    )
    alone = (
        Part.objects.filter(transaction__in=split_pks)
        .values("transaction")
        .annotate(n=Count("id"))
        .filter(n=1)
        .values("transaction")
    )
    plain = list(Transaction.objects.filter(pk__in=alone))
    for plain_transaction in plain:
        part = plain_transaction.parts.get()
        part.delete()
        Transaction.objects.filter(pk=plain_transaction.pk).update(
            subcategory=part.subcategory,
            is_split=False,
            source=Source.MANUAL,
            decided_at=timezone.now(),
        )


def delete_category(category: Category) -> None:
    """Deletes the Category.

    :raises CategoryEditRefused: when Transactions or Rules still use it.
    """
    if (
        Transaction.objects.filter(subcategory__category=category).exists()
        or Part.objects.filter(subcategory__category=category).exists()
    ):
        raise CategoryEditRefused(
            _("%(category)s still has Transactions, so it can't be deleted.")
            % {"category": category.name}
        )
    if Rule.objects.filter(subcategory__category=category).exists():
        raise CategoryEditRefused(
            _("Rules still categorize into %(category)s, so it can't be deleted.")
            % {"category": category.name}
        )
    category.delete()


def deletion_refused(category: Category) -> str:
    """Why a Category from `with_counts` can't be deleted, in the Categories page's words; "" when nothing uses it."""
    subcategories = list(category.subcategories.all())
    transactions = sum(subcategory.transaction_count for subcategory in subcategories)  # type: ignore[attr-defined]
    rules = sum(subcategory.rule_count for subcategory in subcategories)  # type: ignore[attr-defined]
    if transactions:
        catch_all = next(subcategory for subcategory in subcategories if subcategory.is_catch_all)
        return ngettext(
            "%(category)s still has %(count)d Transaction. Delete its Subcategories first, then recategorize what "
            "is left in %(catch_all)s.",
            "%(category)s still has %(count)d Transactions. Delete its Subcategories first, then recategorize what "
            "is left in %(catch_all)s.",
            transactions,
        ) % {"category": category.name, "count": transactions, "catch_all": catch_all.name}
    if rules:
        return ngettext(
            "%(count)d Rule still categorizes into %(category)s.",
            "%(count)d Rules still categorize into %(category)s.",
            rules,
        ) % {"category": category.name, "count": rules}
    return ""
