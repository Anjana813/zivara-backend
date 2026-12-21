"""Create an explicitly requested private reference snapshot without changing records."""
import json
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from config.media_migration import MigrationProblem, local_path, scopes


class Command(BaseCommand):
    help = "Write a private local-reference snapshot before migration."

    def add_arguments(self, parser):
        parser.add_argument("--scope", choices=["all", *scopes()], default="all")

    def handle(self, *args, **options):
        import os
        root = Path(settings.BASE_DIR) / ".media-migration"
        if root.is_symlink():
            raise CommandError("Unsafe snapshot directory.")
        root.mkdir(mode=0o700, exist_ok=True)
        name = "snapshot-" + timezone.now().strftime("%Y%m%dT%H%M%S%f") + ".jsonl"
        path = root / name
        selected = scopes() if options["scope"] == "all" else {options["scope"]: scopes()[options["scope"]]}
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        count = 0
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            for scope, (model, field, *_) in selected.items():
                rows = model.objects.exclude(**{field + "__isnull": True}).exclude(**{field: ""})
                for pk, ref in rows.values_list("pk", field).iterator(chunk_size=200):
                    try:
                        local_path(scope, ref)
                    except MigrationProblem:
                        continue
                    output.write(json.dumps({"scope": scope, "model": model._meta.label, "id": pk,
                                             "field": field, "original": ref}) + "\n")
                    count += 1
            output.flush()
            os.fsync(output.fileno())
        self.stdout.write(f"Private snapshot {name}: {count} references.")
