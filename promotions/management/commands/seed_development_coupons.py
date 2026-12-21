from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db import IntegrityError, transaction
from django.utils import timezone

from promotions.models import Coupon


COUPONS = [
    ("WELCOME10", "A little sparkle for your first purchase.", "percentage", "10.00", "499.00", "150.00", "new"),
    ("ZIVARA100", "Discover jewellery worth falling for.", "fixed", "100.00", "1499.00", None, "all"),
    ("SHINE15", "More sparkle, more savings.", "percentage", "15.00", "1999.00", "250.00", "all"),
    ("COMEBACK10", "A special treat for our returning customers.", "percentage", "10.00", "799.00", "150.00", "returning"),
    ("LUXE200", "Indulge in timeless elegance.", "fixed", "200.00", "2499.00", None, "all"),
    ("GLOW5", "A little saving for your everyday sparkle.", "percentage", "5.00", "599.00", "75.00", "all"),
]


class Command(BaseCommand):
    help = "Create the six initial development coupons without overwriting existing records."

    def handle(self, *args, **options):
        created = skipped = 0
        for code, description, discount_type, value, minimum, maximum, customer_type in COUPONS:
            if Coupon.objects.filter(code__iexact=code).exists():
                skipped += 1
                continue
            now = timezone.now()
            try:
                with transaction.atomic():
                    Coupon.objects.create(
                        code=code, description=description, discount_type=discount_type,
                        discount_value=value, min_order_amount=minimum, max_discount=maximum,
                        usage_limit=100, per_user_limit=1, customer_type=customer_type,
                        start_date=now, expiry_date=now + timedelta(days=30), is_active=True,
                    )
                created += 1
            except IntegrityError:
                # Another seed process may have inserted this normalized code.
                skipped += 1
        self.stdout.write(self.style.SUCCESS(f"Created {created} coupon(s); left {skipped} existing coupon(s) unchanged."))
