from django.core.management.base import BaseCommand

from wallet.services import expire_wallet_reservations


class Command(BaseCommand):
    help = "Release expired wallet reservations only after their payment records are confirmed failed or cancelled."

    def handle(self, *args, **options):
        released = expire_wallet_reservations()
        self.stdout.write(self.style.SUCCESS(f"Released {released} verified expired wallet reservation(s)."))
