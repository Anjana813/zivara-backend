from django.core.management.base import BaseCommand
from django.utils import timezone

from accounts.models import AuthRateLimit


class Command(BaseCommand):
    help = "Remove expired authentication rate-limit counters."

    def handle(self, *args, **options):
        total = 0
        while True:
            keys = list(AuthRateLimit.objects.filter(expires_at__lte=timezone.now())
                        .values_list("pk", flat=True)[:1000])
            if not keys:
                break
            deleted, _ = AuthRateLimit.objects.filter(
                pk__in=keys, expires_at__lte=timezone.now()
            ).delete()
            total += deleted
        self.stdout.write(f"Removed {total} expired counters.")
