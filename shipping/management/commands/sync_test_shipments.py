from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from django.utils import timezone

from shipping.models import Shipment
from shipping.services import sync_shipment_tracking


class Command(BaseCommand):
    help = "Synchronize eligible Shippo test tracking records without booking shipments."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=100)
        parser.add_argument("--shipment-id", type=int)

    def handle(self, *args, **options):
        limit = options["limit"]
        if limit < 1 or limit > 1000:
            raise CommandError("--limit must be between 1 and 1000.")

        eligible_statuses = (
            "pending", "created", "pickup_scheduled", "picked_up",
            "in_transit", "out_for_delivery",
        )
        queryset = Shipment.objects.filter(
            is_test=True,
            provider="shippo",
            carrier_name="shippo",
            tracking_number__gt="",
            status__in=eligible_statuses,
        ).filter(
            Q(last_synced_at__isnull=True)
            | Q(last_synced_at__lte=timezone.now() - timedelta(minutes=5))
        ).order_by("last_synced_at", "id")

        if options["shipment_id"]:
            queryset = queryset.filter(pk=options["shipment_id"])

        synced = skipped = failed = 0
        for shipment_id in queryset.values_list("id", flat=True)[:limit]:
            try:
                result = sync_shipment_tracking(
                    shipment_id,
                    min_interval_seconds=300,
                )
                if result["synced"]:
                    synced += 1
                    self.stdout.write(f"SYNCED shipment={shipment_id}")
                else:
                    skipped += 1
                    self.stdout.write(
                        f"SKIPPED shipment={shipment_id} reason={result['skip_reason']}"
                    )
            except Exception as exc:  # a provider error must not stop later records
                failed += 1
                self.stderr.write(
                    f"FAILED shipment={shipment_id} error={str(exc)[:200]}"
                )

        self.stdout.write(
            self.style.SUCCESS(
                f"Summary: synced={synced}, skipped={skipped}, failed={failed}"
            )
        )
