"""Restore local references from the private migration journal without deleting assets."""
from django.core.management.base import BaseCommand, CommandError
from config.media_migration import MigrationProblem, migration_lock, rollback_entry
from products.management.commands.migrate_media_to_cloudinary import journal
from config.media_migration import scopes
from collections import Counter


class Command(BaseCommand):
    help = "Preview rollback by default. --apply --confirm ROLLBACK restores references."

    def add_arguments(self, parser):
        parser.add_argument("--scope", choices=["all", *scopes()], default="all")
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--confirm", default="")

    def handle(self, *args, **options):
        if options["apply"] and options["confirm"] != "ROLLBACK":
            raise CommandError("Rollback requires --apply --confirm ROLLBACK.")
        def process():
            counts = Counter()
            for entry in journal().entries():
                if options["scope"] != "all" and entry.get("scope") != options["scope"]:
                    continue
                try:
                    counts[rollback_entry(entry, journal(), options["apply"])] += 1
                except (MigrationProblem, KeyError, ValueError, OSError):
                    counts["failed"] += 1
            self.stdout.write(", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "No journal entries.")
        try:
            if options["apply"]:
                with migration_lock():
                    process()
            else:
                process()
        except MigrationProblem as exc:
            raise CommandError(str(exc)) from None

