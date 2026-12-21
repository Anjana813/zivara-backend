"""Inspect managed assets; explicit flags are required to queue or delete."""
from datetime import datetime, timedelta

import cloudinary.api
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from config.public_media import PREFIX, TAG, cleanup_public_image, cloud_public_id, has_public_references
from products.models import PublicImageCleanup


class Command(BaseCommand):
    help = "Report managed public-image cleanup jobs and optionally reconcile tagged orphan assets."

    def add_arguments(self, parser):
        parser.add_argument("--scan-orphans", action="store_true")
        parser.add_argument("--queue-orphans", action="store_true")
        parser.add_argument("--retry-cleanup", action="store_true")

    def handle(self, *args, **options):
        if options["queue_orphans"] and not options["scan_orphans"]:
            raise CommandError("--queue-orphans requires --scan-orphans.")
        if options["retry_cleanup"] and not settings.CLOUDINARY_PUBLIC_MEDIA_ENABLED:
            raise CommandError("Enable public cloud media before retrying cleanup.")
        if options["scan_orphans"]:
            if not settings.CLOUDINARY_PUBLIC_MEDIA_ENABLED:
                raise CommandError("Enable public cloud media before scanning.")
            cursor = None
            found = 0
            cutoff = timezone.now() - timedelta(hours=24)
            while True:
                try:
                    kwargs = {"resource_type": "image", "type": "upload", "max_results": 100}
                    if cursor:
                        kwargs["next_cursor"] = cursor
                    page = cloudinary.api.resources_by_tag(TAG, **kwargs)
                except Exception:
                    raise CommandError("Cloud asset inventory could not be read.") from None
                for asset in page.get("resources", []):
                    name = PREFIX + asset.get("public_id", "")
                    if not cloud_public_id(name):
                        continue
                    try:
                        created = datetime.fromisoformat(asset["created_at"].replace("Z", "+00:00"))
                        if created.tzinfo is None or created > cutoff:
                            continue
                    except (KeyError, TypeError, ValueError):
                        continue
                    if has_public_references(name):
                        continue
                    found += 1
                    if options["queue_orphans"]:
                        PublicImageCleanup.objects.get_or_create(name=name)
                cursor = page.get("next_cursor")
                if not cursor:
                    break
            self.stdout.write(f"Unreferenced managed assets older than 24 hours: {found}")
        jobs = PublicImageCleanup.objects.exclude(status="deleted")
        if options["retry_cleanup"]:
            from collections import Counter
            counts = Counter(cleanup_public_image(pk) for pk in jobs.values_list("pk", flat=True).iterator())
            self.stdout.write(f"Cleanup results: {dict(counts)}")
        else:
            self.stdout.write(f"Outstanding cleanup records: {jobs.count()}")
