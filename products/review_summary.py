from django.db.models import Count
from rest_framework import serializers

from .models import ProductReview


def review_summaries(product_ids):
    summaries = {pk: {"average_rating": None, "review_count": 0,
                      "rating_distribution": {str(n): 0 for n in range(1, 6)}} for pk in product_ids}
    rows = ProductReview.objects.filter(product_id__in=summaries, status="approved").values(
        "product_id", "rating").annotate(count=Count("id"))
    totals = {}
    for row in rows:
        pk, rating, count = row["product_id"], row["rating"], row["count"]
        summaries[pk]["rating_distribution"][str(rating)] = count
        summaries[pk]["review_count"] += count
        totals[pk] = totals.get(pk, 0) + rating * count
    for pk, total in totals.items():
        summaries[pk]["average_rating"] = round(total / summaries[pk]["review_count"], 2)
    return summaries


class ProductReviewSummaryListSerializer(serializers.ListSerializer):
    def to_representation(self, data):
        items = list(data.all() if hasattr(data, "all") else data)
        self.context["review_summaries"] = review_summaries([item.pk for item in items]) if items else {}
        return super().to_representation(items)
