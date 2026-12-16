"""Freezes the gold labels into a versioned labelled set, for scoring a Categorizer offline."""

import hashlib
import json
from dataclasses import asdict, dataclass, fields
from datetime import date
from decimal import Decimal
from pathlib import Path

from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import QuerySet
from django.utils import timezone

from ledger.models import Source, Subcategory, Transaction
from ledger.suggestions import detail

VERSION = 1
SPLIT_RULE = "dev: date < split_date; test: date >= split_date"


@dataclass(frozen=True)
class FrozenTransaction:
    """One gold label, as a line of `labelled.jsonl`: the Transaction's id, booking date, signed amount,
    description and counterparty, the Subcategory a Member chose, the Categorizer's earlier Suggestion and its
    confidence (None when there was none), and `detail` as the Categorizer API sends it."""

    id: int
    date: date
    amount: Decimal
    description: str
    counterparty_name: str
    subcategory_id: int
    confidence: float | None
    suggested_subcategory_id: int | None
    detail: str


@dataclass(frozen=True)
class FrozenSubcategory:
    """One Subcategory a Categorizer may choose, as an entry of `subcategories.json`: its Category's name, its
    own name, its id, and whether it is its Category's catch-all."""

    category_name: str
    name: str
    id: int
    is_catch_all: bool

    def to_json(self) -> dict[str, str | int | bool]:
        """Returns the entry as it is written to `subcategories.json`."""
        return {
            "category__name": self.category_name,
            "name": self.name,
            "id": self.id,
            "is_catch_all": self.is_catch_all,
        }


@dataclass(frozen=True)
class SplitCounts:
    """How many gold labels a frozen set holds: in all, in dev and in test."""

    total: int
    dev: int
    test: int


@dataclass(frozen=True)
class Manifest:
    """What a frozen set is, as `manifest.json`: its format version, split date, record fields, the day it was
    frozen, the dump it came from, the gold query and split rule, its counts, and the SHA-256 of each data
    file."""

    version: int
    split_date: str
    fields: list[str]
    frozen_at: str
    source: str
    gold_rule: str
    split_rule: str
    counts: SplitCounts
    labelled_hash: str
    subcategories_hash: str


FIELDS = [field.name for field in fields(FrozenTransaction)]


def freeze(out: Path, split_date: date, source: str) -> Manifest:
    """Writes the gold labels, the Subcategories and their manifest as a new frozen set in `out`, and returns the
    manifest. Gold labels are the Transactions a Member categorized by hand into a Subcategory.

    :param out: the folder for the new set; it must not exist yet.
    :param split_date: the first day of the test split; earlier Transactions are dev.
    :param source: what the database was restored from, such as the dump's file name.
    :returns: the manifest, as written to `out / "manifest.json"`.
    :raises RuntimeError: when a gold label's Subcategory isn't among the Subcategories.
    :raises FileExistsError: when `out` exists; a frozen set is never overwritten.
    """
    gold = _gold_transactions()
    subcategories = _subcategories()
    gold_ids = {t.subcategory_id for t in gold if t.subcategory_id is not None}
    if missing := gold_ids - {s.id for s in subcategories}:
        raise RuntimeError(
            f"Some gold Subcategories aren't among the Subcategories: {sorted(missing)}"
        )

    out.mkdir(exist_ok=False, parents=True)
    labelled_path = out / "labelled.jsonl"
    with labelled_path.open("w", encoding="utf-8") as f:
        for t in gold:
            f.write(json.dumps(asdict(_frozen(t)), cls=DjangoJSONEncoder) + "\n")
    subcategories_path = out / "subcategories.json"
    with subcategories_path.open("w", encoding="utf-8") as f:
        json.dump([s.to_json() for s in subcategories], f, indent=2)

    dev = sum(1 for t in gold if t.date < split_date)
    manifest = Manifest(
        version=VERSION,
        split_date=split_date.isoformat(),
        fields=FIELDS,
        frozen_at=timezone.localdate().isoformat(),
        source=source,
        gold_rule=str(gold.query),
        split_rule=SPLIT_RULE,
        counts=SplitCounts(total=len(gold), dev=dev, test=len(gold) - dev),
        labelled_hash=_sha256(labelled_path),
        subcategories_hash=_sha256(subcategories_path),
    )
    with (out / "manifest.json").open("w", encoding="utf-8") as f:
        json.dump(asdict(manifest), f, indent=2)
    return manifest


def _gold_transactions() -> "QuerySet[Transaction]":
    """Returns the gold labels, manual outcomes that are a Subcategory, in booking order and already fetched, so
    the check, the file and the counts all see the same rows."""
    gold = Transaction.objects.filter(source=Source.MANUAL, subcategory__isnull=False).order_by(
        "date", "id"
    )
    list(gold)  # fills the QuerySet's result cache
    return gold


def _subcategories() -> list[FrozenSubcategory]:
    """Returns every Subcategory, by id."""
    return [
        FrozenSubcategory(
            category_name=s.category.name, name=s.name, id=s.pk, is_catch_all=s.is_catch_all
        )
        for s in Subcategory.objects.select_related("category").order_by("id")
    ]


def _frozen(t: Transaction) -> FrozenTransaction:
    """Returns the gold label `t` as a frozen record."""
    if t.subcategory_id is None:
        raise ValueError(f"Transaction {t.pk} has no Subcategory, so it isn't a gold label.")
    return FrozenTransaction(
        id=t.pk,
        date=t.date,
        amount=t.amount,
        description=t.description,
        counterparty_name=t.counterparty_name,
        subcategory_id=t.subcategory_id,
        confidence=t.confidence,
        suggested_subcategory_id=t.suggested_subcategory_id,
        detail=detail(t),
    )


def _sha256(path: Path) -> str:
    """Returns the SHA-256 of the file at `path`, in hex."""
    return hashlib.sha256(path.read_bytes()).hexdigest()
