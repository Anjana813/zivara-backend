"""Read-only by default. No local or remote deletion is supported."""
from collections import Counter
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from config.media_migration import (
    Journal, MigrationProblem, checksum_and_validate, local_path, managed,
    migrate_one, migration_lock, scopes, verify_asset, unmanaged_cloud_reference,
)
from config.private_media import private_identity
from config.public_media import cloud_public_id


def journal():
    return Journal(Path(settings.BASE_DIR) / ".media-migration")


class Command(BaseCommand):
    help = "Inspect or explicitly migrate referenced local media. Defaults to read-only."

    def add_arguments(self, parser):
        parser.add_argument("--scope", choices=["all", *scopes()], default="all")
        parser.add_argument("--batch-size", type=int, default=200)
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--resume", action="store_true")
        parser.add_argument("--verify", action="store_true")

    def handle(self, *args, **options):
        apply = options["apply"]
        if apply and (options["dry_run"] or options["verify"]):
            raise CommandError("--apply cannot be combined with --dry-run or --verify.")
        if options["resume"] and not apply:
            raise CommandError("--resume requires --apply.")
        size = options["batch_size"]
        if not 1 <= size <= 1000:
            raise CommandError("--batch-size must be between 1 and 1000.")
        selected = list(scopes()) if options["scope"] == "all" else [options["scope"]]
        if apply:
            for scope in selected:
                enabled = (settings.CLOUDINARY_PRIVATE_MEDIA_ENABLED if scope in ("profiles", "return-evidence")
                           else settings.CLOUDINARY_PUBLIC_MEDIA_ENABLED)
                if not enabled:
                    raise CommandError(f"Cloud upload is disabled for {scope}.")
            if not all((settings.CLOUDINARY_CLOUD_NAME, settings.CLOUDINARY_API_KEY, settings.CLOUDINARY_API_SECRET)):
                raise CommandError("Cloudinary configuration is incomplete.")
            try:
                with migration_lock():
                    self.run_scopes(selected, size, apply, options["resume"], options["verify"])
            except MigrationProblem as exc:
                raise CommandError(str(exc)) from None
        else:
            self.run_scopes(selected, size, False, False, options["verify"])

    def run_scopes(self, selected, size, apply, resume, verify):
        log = journal()
        errors = 0
        if resume:
            # Recover commits that completed before the journal was finalized.
            for entry in log.entries():
                if entry.get("scope") not in selected or entry.get("status") not in ("prepared", "uploaded", "failed"):
                    continue
                model, field, *_ = scopes()[entry["scope"]]
                current = model.objects.filter(pk=entry["record_id"]).values_list(field, flat=True).first()
                if current == entry["new"]:
                    try:
                        if verify_asset(entry["public_id"], entry["delivery_type"], entry["checksum"]):
                            entry.update(status="migrated", error="")
                            log.write(entry)
                    except MigrationProblem:
                        pass
        for scope in selected:
            model, field, prefix, namespace, delivery = scopes()[scope]
            counts = Counter()
            referenced = set()
            rows = model.objects.exclude(**{field + "__isnull": True}).exclude(**{field: ""})
            for pk, ref in rows.order_by("pk").values_list("pk", field).iterator(chunk_size=size):
                if unmanaged_cloud_reference(ref):
                    counts["unmanaged_cloud_references"] += 1
                    if verify:
                        counts["verification_failed"] += 1
                    continue
                if managed(scope, ref):
                    counts["already_migrated"] += 1
                    if verify:
                        public_id = (private_identity(ref, namespace)[0] if delivery == "authenticated" else cloud_public_id(ref))
                        try:
                            if not verify_asset(public_id, delivery, None):
                                counts["verification_failed"] += 1
                        except MigrationProblem:
                            counts["verification_failed"] += 1
                    continue
                try:
                    path = local_path(scope, ref)
                    referenced.add(path)
                    counts["referenced_local"] += 1
                    checksum_and_validate(scope, ref)
                except MigrationProblem as exc:
                    counts["missing_files" if str(exc) == "missing_file" else "skipped"] += 1
                    continue
                counts["eligible"] += 1
                if apply:
                    try:
                        result = migrate_one(scope, pk, ref, log, resume)
                    except (MigrationProblem, OSError):
                        result = "failed"
                    counts[result] += 1
            root = Path(settings.MEDIA_ROOT).resolve() / prefix.rstrip("/")
            if root.is_dir() and not root.is_symlink():
                import os
                for directory, dirs, files in os.walk(root, followlinks=False):
                    dirs[:] = [d for d in dirs if not (Path(directory) / d).is_symlink()]
                    for name in files:
                        path = Path(directory) / name
                        if not path.is_symlink() and path.resolve() not in referenced:
                            counts["orphaned_local_files"] += 1
            counts["remaining"] = counts["eligible"] - counts["migrated"]
            for key in ("referenced_local", "already_migrated", "unmanaged_cloud_references", "missing_files", "orphaned_local_files",
                        "eligible", "migrated", "failed", "skipped", "verification_failed", "remaining"):
                counts.setdefault(key, 0)
            self.stdout.write(f"{scope}: " + ", ".join(f"{key}={value}" for key, value in counts.items()))
            errors += counts["verification_failed"] + counts["failed"]
        if errors:
            raise CommandError("Some assets failed. Review counts and the private journal before retrying.")
