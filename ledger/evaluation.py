import hashlib
import json
from datetime import date
from pathlib import Path

from django.core.serializers.json import DjangoJSONEncoder
from django.utils import timezone

from ledger.models import Source, Subcategory, Transaction
from ledger.suggestions import detail

VERSION = 1
FIELDS = [
    "id",
    "date",
    "amount",
    "description",
    "counterparty_name",
    "subcategory_id",
    "confidence",
    "suggested_subcategory_id",
]


def freeze(out: str, split_date: str, source: str) -> dict:
    golden = Transaction.objects.filter(source=Source.MANUAL, subcategory__isnull=False).order_by(
        "date", "id"
    )
    subcategory_list = list(
        Subcategory.objects.values(
            "category__name",
            "name",
            "id",
            "is_catch_all",
        ).order_by("id")
    )

    golden_subcategories = set([x.subcategory_id for x in golden])
    subcategory_ids = {x["id"] for x in subcategory_list}

    if missing := golden_subcategories - subcategory_ids:
        raise RuntimeError(
            f"Some golden subcategories are not found in subcategories list. Missing: {missing}"
        )

    split = date.fromisoformat(split_date)
    counts = {"total": 0, "dev": 0, "test": 0}

    out_path = Path(out)
    out_path.mkdir(exist_ok=False, parents=True)

    labelled_path = out_path / "labelled.jsonl"
    with labelled_path.open("w", encoding="utf-8") as f:
        for t in golden:
            row = {field: getattr(t, field) for field in FIELDS}
            row["detail"] = detail(t)
            f.write(json.dumps(row, cls=DjangoJSONEncoder) + "\n")
            counts["total"] += 1
            counts["dev" if t.date < split else "test"] += 1

    subcategories_path = out_path / "subcategories.json"
    with subcategories_path.open("w", encoding="utf-8") as f:
        json.dump(subcategory_list, f, indent=2)

    with (out_path / "manifest.json").open("w", encoding="utf-8") as f:
        manifest = {
            "version": VERSION,
            "split_date": split_date,
            "fields": FIELDS + ["detail"],
            "frozen_at": timezone.localdate().isoformat(),
            "source": source,
            "gold_rule": str(golden.query),
            "split_rule": "dev: date < split_date; test: date >= split_date",
            "counts": counts,
            "labelled_hash": hashlib.sha256(labelled_path.read_bytes()).hexdigest(),
            "subcategories_hash": hashlib.sha256(subcategories_path.read_bytes()).hexdigest(),
        }
        json.dump(manifest, f, indent=2)

    return manifest
