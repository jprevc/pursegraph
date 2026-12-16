"""The eval_categorizer command: freezes the gold labels into a private labelled set for scoring Categorizers."""

from datetime import date
from pathlib import Path
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from ledger import evaluation


class Command(BaseCommand):
    """Freezes the gold labels into a new, versioned labelled set."""

    help = "Freeze the gold labels into a private labelled set, and score a Categorizer against it."

    def add_arguments(self, parser: CommandParser) -> None:
        """Adds the `freeze` subcommand with its output folder, `--split-date` and `--source`."""
        actions = parser.add_subparsers(dest="action", required=True)
        freeze = actions.add_parser("freeze", help="Write a new frozen set version into OUT.")
        freeze.add_argument("out", type=Path)
        freeze.add_argument("--split-date", required=True, type=date.fromisoformat)
        freeze.add_argument("--source", required=True)

    def handle(self, *args: str, **options: Any) -> None:
        """Runs the chosen subcommand and prints what it did.

        :raises CommandError: when the output folder exists; a frozen set is never overwritten.
        """
        if options["action"] == "freeze":
            out: Path = options["out"]
            if out.exists():
                raise CommandError(f"{out} exists; a frozen set is never overwritten.")
            manifest = evaluation.freeze(out, options["split_date"], options["source"])
            self.stdout.write(f"Froze {manifest.counts} into {out}")
