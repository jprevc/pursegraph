"""Applying Rules to Transactions, and keeping the Rules' order.

At import, Rules categorize only unresolved Transactions. Applied to existing Transactions, a Rule
also overwrites outcomes other automatic processing set (`categorizer`, `rule`), never `manual`,
`iban`, `pairing` or `parser` ones, and pairs the Transfers it makes as import does."""

import unicodedata
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from django.db import transaction
from django.db.models import Min, QuerySet
from django.utils import timezone

from .models import Rule, Source, Transaction, TransactionQuerySet

if TYPE_CHECKING:
    from .transfers import Pairing

# The automatic outcomes a Rule applied to existing Transactions may overwrite.
OVERWRITABLE = [Source.CATEGORIZER, Source.RULE]

# Payment processors put the merchant after "*" ("PAYPAL *STEAMGAMES").
PROCESSORS = {"PAYPAL", "SUMUP", "SQ", "ZETTLE", "IZETTLE", "GOOGLE", "APPLE"}
# Towns in descriptions make a Rule store-specific, as store numbers do.
TOWNS = {
    "LJUBLJANA", "MARIBOR", "KRANJ", "CELJE", "KOPER", "NOVO", "MESTO", "VELENJE", "PTUJ", "TRBOVLJE",
    "KAMNIK", "JESENICE", "DOMZALE", "SKOFJA", "LOKA", "IZOLA", "PIRAN", "POSTOJNA", "NOVA", "GORICA",
    "MURSKA", "SOBOTA", "SLOVENJ", "GRADEC", "ZALEC", "BLED", "BOHINJ", "VRHNIKA", "LOGATEC", "LITIJA",
    "GROSUPLJE", "KOCEVJE", "BEZIGRAD", "SISKA", "VIC", "MOSTE", "CRNUCE", "TRNOVO", "BTC",
}  # fmt: skip


def apply_rules(transactions: TransactionQuerySet) -> int:
    """Categorizes the unresolved ones of `transactions` by the first Rule each matches. Returns how many."""
    count = 0
    for rule in Rule.objects.all():
        count += _set_outcome(transactions.unresolved().filter(rule.condition()), rule)
    return count


def overwritable_matches(rule: Rule) -> QuerySet[Transaction]:
    """The existing Transactions `rule` would categorize if applied to them."""
    matches = Transaction.objects.filter(rule.condition())
    return matches.unresolved() | matches.filter(source__in=OVERWRITABLE)


def apply_to_existing(rule: Rule) -> tuple[int, "Pairing"]:
    """Applies `rule` to the existing Transactions it matches, then pairs the Transfers it made, as at
    import. Returns how many it set, and what pairing did."""
    from .transfers import Pairing, pair  # transfers imports OVERWRITABLE from here

    with transaction.atomic():
        matches = overwritable_matches(rule)
        matched_pks = list(matches.values_list("pk", flat=True))
        count = _set_outcome(matches, rule)
        pairing = Pairing()
        if rule.subcategory_id is None:
            pairing = pair(Transaction.objects.filter(pk__in=matched_pks))
    return count, pairing


def _set_outcome(transactions: QuerySet[Transaction], rule: Rule) -> int:
    """Transaction.set_outcome() in bulk: leaving Transfer unpairs both sides."""
    with transaction.atomic():
        if rule.subcategory_id is not None:
            Transaction.objects.filter(counterpart__in=transactions).update(counterpart=None)
        return transactions.update(
            subcategory=rule.subcategory_id,
            is_transfer=rule.subcategory_id is None,
            source=Source.RULE,
            rule=rule,
            ambiguous_pairing=False,
            decided_at=timezone.now(),
            **({"counterpart": None} if rule.subcategory_id is not None else {}),
        )


@dataclass
class Preview:
    """The effect of saving a Rule on the existing Transactions it matches: whether the Rule has no condition yet
    (`empty`), and the matches, newest first, in the Rule page's groups (`change`, `set_by_hand`, `already`,
    `keep`). `taken_over` names the other Rules whose Transactions it would change, and `shadowed` the earlier
    Rules that win on some of its matches at import, each with how many."""

    empty: bool = False
    change: list[Transaction] = field(default_factory=list)
    set_by_hand: list[Transaction] = field(default_factory=list)
    already: list[Transaction] = field(default_factory=list)
    keep: list[Transaction] = field(default_factory=list)
    taken_over: list[tuple[Rule, int]] = field(default_factory=list)
    shadowed: list[tuple[Rule, int]] = field(default_factory=list)


def preview(rule: Rule, *, chosen: bool = True, made_from: Transaction | None = None) -> Preview:
    """What saving `rule`, saved or not, and applying it would do: the matches that would change, those set by hand
    to another outcome, those already its outcome and those that keep theirs. Without an outcome `chosen` yet,
    every match it may overwrite would change. `made_from` (Make a Rule's Transaction) comes first in its group."""
    if not rule.condition():
        return Preview(empty=True)
    result = Preview()
    matches = (
        Transaction.objects.filter(rule.condition())
        .select_related("account", "subcategory__category", "rule")
        .order_by("-date", "-pk")
    )
    change_counts: dict[int, int] = {}
    for matched_transaction in matches:
        same = chosen and (
            matched_transaction.subcategory_id == rule.subcategory_id
            if rule.subcategory_id
            else matched_transaction.is_transfer and not matched_transaction.subcategory_id
        )
        if not (matched_transaction.is_unresolved or matched_transaction.source in OVERWRITABLE):
            (
                result.set_by_hand
                if chosen and matched_transaction.source == Source.MANUAL and not same
                else result.keep
            ).append(matched_transaction)
        elif same:
            result.already.append(matched_transaction)
        else:
            result.change.append(matched_transaction)
            if matched_transaction.rule_id and matched_transaction.rule_id != rule.pk:
                change_counts[matched_transaction.rule_id] = (
                    change_counts.get(matched_transaction.rule_id, 0) + 1
                )
    result.taken_over = [
        (displaced_rule, change_counts[displaced_rule.pk])
        for displaced_rule in Rule.objects.filter(pk__in=change_counts)
    ]
    if rule.pk:
        result.shadowed = taken_above(rule)
    if made_from is not None:
        for group in (result.change, result.set_by_hand, result.already, result.keep):
            group.sort(key=lambda matched_transaction: matched_transaction.pk != made_from.pk)
    return result


def taken_above(rule: Rule) -> list[tuple[Rule, int]]:
    """The earlier Rules that win on some of `rule`'s matches at import, in order, each with how many."""
    taken = []
    matches = Transaction.objects.filter(rule.condition())
    for earlier in Rule.objects.all():
        if earlier.pk == rule.pk:
            break
        match_count = matches.filter(earlier.condition()).count()
        if match_count:
            taken.append((earlier, match_count))
        matches = matches.exclude(earlier.condition())
    return taken


def matched_span(description: str, contains: str) -> tuple[int, int] | None:
    """Where `contains` is in `description`, ignoring case and accents as a Rule does: its start and end."""
    if not contains.strip():
        return None
    folded, starts = "", []
    for i, character in enumerate(description):
        folded_character = fold(character)
        folded += folded_character
        starts += [i] * len(folded_character)
    match_start = folded.find(fold(contains.strip()))
    if match_start < 0:
        return None
    end = match_start + len(fold(contains.strip()))
    return starts[match_start], starts[end - 1] + 1


def fold(text: str) -> str:
    """`text` without accents, in capitals, as a Rule's description condition compares it."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(
        character for character in decomposed if not unicodedata.combining(character)
    ).upper()


def merchant_words(description: str) -> tuple[list[str], tuple[int, int] | None]:
    """The words of `description`, and the run of them that names its merchant, first to last: what Make a Rule
    pre-fills. Store numbers and towns are dropped, and after a payment processor the word after "*" is used."""
    words = description.split()
    if not words:
        return words, None
    head, star, tail = words[0].partition("*")
    if star and head and tail and fold(head) in PROCESSORS:
        words = [head, f"*{tail}", *words[1:]]
    bare = [fold(word).strip("*.,-") for word in words]
    first = 1 if len(words) > 1 and bare[0] in PROCESSORS else 0
    # At most two words, the second only while it is neither a number nor a town.
    second = first + 1
    named = second < len(words) and bare[second] and bare[second] not in TOWNS
    if named and not any(character.isdigit() for character in words[second]):
        return words, (first, second)
    return words, (first, first)


def words_text(words: list[str], run: tuple[int, int] | None) -> str:
    """The words of `run` as a description condition, without a processor's "*"."""
    return " ".join(words[run[0] : run[1] + 1]).lstrip("*") if run else ""


def run_of(words: list[str], text: str) -> tuple[int, int] | None:
    """The run of `words` that `text` names, as a description condition, ignoring case and accents."""
    wanted = fold(text.strip())
    for first in range(len(words)):
        for last in range(first, len(words)):
            if fold(words_text(words, (first, last))) == wanted:
                return first, last
    return None


def word_chips(description: str, contains: str) -> list[tuple[str, bool]]:
    """Make a Rule's word chips: the words of `description`, each with whether the condition `contains` uses it."""
    words, _suggested = merchant_words(description)
    run = run_of(words, contains)
    return [(word, bool(run and run[0] <= i <= run[1])) for i, word in enumerate(words)]


def places() -> dict[int, int]:
    """Each Rule's place in the order, from 1, by its id."""
    return {pk: place for place, pk in enumerate(Rule.objects.values_list("pk", flat=True), 1)}


def place_at_top(rule: Rule) -> None:
    """Puts a new Rule before every other one, then saves it."""
    first = Rule.objects.aggregate(first=Min("position"))["first"]
    rule.position = 0 if first is None else first - 1
    rule.save()


def reorder(rule_ids: list[int]) -> None:
    """Puts the Rules in the order of `rule_ids`; Rules missing from it follow in their current order."""
    rules = list(Rule.objects.all())
    rank = {pk: i for i, pk in enumerate(rule_ids)}
    rules.sort(key=lambda rule: rank.get(rule.pk, len(rule_ids)))
    _renumber(rules)


def move(rule: Rule, direction: str) -> None:
    """Swaps `rule` with its neighbour in `direction` ("up" or "down")."""
    rules = list(Rule.objects.all())
    index = rules.index(rule)
    neighbour_index = index - 1 if direction == "up" else index + 1
    if 0 <= neighbour_index < len(rules):
        rules[index], rules[neighbour_index] = rules[neighbour_index], rules[index]
        _renumber(rules)


def _renumber(rules: list[Rule]) -> None:
    for position, rule in enumerate(rules):
        rule.position = position
    with transaction.atomic():
        Rule.objects.bulk_update(rules, ["position"])
