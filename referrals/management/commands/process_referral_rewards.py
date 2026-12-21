from collections import Counter

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from referrals.eligibility import process_referral_reward
from referrals.models import ReferralReward


class Command(BaseCommand):
    help = "Evaluate pending referral rewards and review changes to credited purchases."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Report decisions without writing or crediting.")
        parser.add_argument("--batch-size", type=int, default=200, help="Database iterator chunk size.")

    def handle(self, *args, **options):
        if options["batch_size"] < 1:
            raise CommandError("Batch size must be positive.")
        rewards = ReferralReward.objects.filter(
            Q(status__in=[ReferralReward.Status.PENDING, ReferralReward.Status.ELIGIBLE])
            | Q(status=ReferralReward.Status.CREDITED, qualifying_order__isnull=False)
        ).order_by("pk").values_list("pk", flat=True)
        counts = Counter()
        for reward_id in rewards.iterator(chunk_size=options["batch_size"]):
            try:
                counts[process_referral_reward(reward_id, dry_run=options["dry_run"])] += 1
            except Exception as exc:
                counts["error"] += 1
                self.stderr.write(f"Reward {reward_id} could not be processed ({type(exc).__name__}).")
        self.stdout.write(" ".join(f"{key}={value}" for key, value in sorted(counts.items())) or "No rewards to process.")
        if counts["error"]:
            raise CommandError("Some rewards require investigation.")
