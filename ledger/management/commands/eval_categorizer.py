"""The eval_categorizer command: freezes the gold labels into a private labelled set, and scores a Categorizer
against it."""

from datetime import date
from pathlib import Path
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from ledger import evaluation


class Command(BaseCommand):
    """Freezes the gold labels into a new, versioned labelled set, or scores a Categorizer against one."""

    help = "Freeze the gold labels into a private labelled set, and score a Categorizer against it."

    def add_arguments(self, parser: CommandParser) -> None:
        """Adds the `freeze` subcommand with its output folder, `--split-date` and `--source`, and the `score`
        subcommand with its set folder, `--categorizer`, `--split` and `--out`."""
        actions = parser.add_subparsers(dest="action", required=True)
        freeze = actions.add_parser("freeze", help="Write a new frozen set version into OUT.")
        freeze.add_argument("out", type=Path)
        freeze.add_argument("--split-date", required=True, type=date.fromisoformat)
        freeze.add_argument("--source", required=True)
        score = actions.add_parser(
            "score", help="Score a Categorizer against the frozen set in SET."
        )
        score.add_argument("set", type=Path)
        score.add_argument("--categorizer", required=True, type=Path)
        score.add_argument("--split", required=True, choices=["dev", "test"])
        score.add_argument("--out", required=True, type=Path)

    def handle(self, *args: str, **options: Any) -> None:
        """Runs the chosen subcommand and prints what it did.

        :raises CommandError: when the output folder exists; a frozen set or a run is never overwritten.
        """
        if options["action"] == "freeze":
            out: Path = options["out"]
            if out.exists():
                raise CommandError(f"{out} exists; a frozen set is never overwritten.")
            manifest = evaluation.freeze(out, options["split_date"], options["source"])
            self.stdout.write(f"Froze {manifest.counts} into {out}")
        elif options["action"] == "score":
            self._score(options["set"], options["categorizer"], options["split"], options["out"])

    def _score(self, set_path: Path, categorizer: Path, split: evaluation.Split, out: Path) -> None:
        """Scores the Categorizer in the file `categorizer` on one split of the frozen set in `set_path`, writes
        `predictions.jsonl` into the new folder `out`, and prints the accuracy.

        :raises CommandError: when `out` exists, `set_path` isn't a frozen set or its files don't match its
            manifest, or `categorizer` isn't a file or has no `suggest` function.
        """
        if out.exists():
            raise CommandError(f"{out} exists; a run is never overwritten.")
        if not (set_path / "manifest.json").is_file():
            raise CommandError(f"{set_path} isn't a frozen set: it has no manifest.json.")
        if not categorizer.is_file():
            raise CommandError(f"{categorizer} isn't a file.")

        try:
            labelled_set = evaluation.read_set(set_path)
        except ValueError as e:
            raise CommandError(str(e)) from e

        split_date = date.fromisoformat(labelled_set.manifest.split_date)
        split_transactions = evaluation.in_split(labelled_set.transactions, split_date, split)

        try:
            suggest_func = evaluation.load_categorizer(categorizer)
        except ValueError as e:
            raise CommandError(str(e)) from e

        out.mkdir(parents=True)

        predictions = evaluation.score(
            split_transactions,
            labelled_set.subcategories,
            suggest_func,
            out / "predictions.jsonl",
        )

        self.stdout.write(
            f"Accuracy: {evaluation.accuracy(predictions=predictions):.1%} on {len(predictions)} {split} Transactions"
        )
