from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from ledger import evaluation


class Command(BaseCommand):
    help = "Freeze the gold labels into a private labelled set, and score a Categorizer against it."

    def add_arguments(self, parser):
        actions = parser.add_subparsers(dest="action", required=True)
        freeze = actions.add_parser("freeze", help="Write a new frozen set version into OUT.")
        freeze.add_argument("out", type=Path)
        freeze.add_argument("--split-date", required=True)
        freeze.add_argument("--source", required=True)

    def handle(self, *args, **options):
        if options["action"] == "freeze":
            out = options["out"]
            if out.exists():
                raise CommandError(f"{out} exists; a frozen set is never overwritten.")
            manifest = evaluation.freeze(
                out, split_date=options["split_date"], source=options["source"]
            )
            self.stdout.write(f"Froze {manifest['counts']} into {out}")
