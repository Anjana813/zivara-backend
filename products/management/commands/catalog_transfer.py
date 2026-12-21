from collections import Counter

from django.db import connection
from django.core.management.base import BaseCommand, CommandError

from products.catalog_transfer import import_catalog, read_export, verify_catalog, write_export


class Command(BaseCommand):
    help = "Export or import a catalog-only snapshot. Imports require an empty target."

    def add_arguments(self, parser):
        parser.add_argument("action", choices=("export", "import", "verify"))
        parser.add_argument("file")
        parser.add_argument("--confirm-target", help="Exact target database name; required for import.")

    def handle(self, *args, **options):
        action, filename = options["action"], options["file"]
        try:
            if action == "export":
                data = write_export(filename)
            else:
                data = read_export(filename)
                if action == "import":
                    if options["confirm_target"] != str(connection.settings_dict["NAME"]):
                        raise ValueError("Pass --confirm-target with the exact empty target database name.")
                    import_catalog(data)
                else:
                    verify_catalog(data)
        except (ValueError, OSError, KeyError, TypeError) as exc:
            raise CommandError(str(exc)) from None
        counts = Counter(row["model"] for row in data["rows"])
        self.stdout.write(f"{action} complete: {dict(counts)}; opening balances: {len(data['stock'])}")
