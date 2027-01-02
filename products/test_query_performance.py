from decimal import Decimal

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from categories.models import Category
from products.models import Product, ProductVariant


class CustomerProductQueryPerformanceTests(TestCase):
    def test_listing_query_count_does_not_grow_with_variant_count(self):
        category = Category.objects.create(name="Query Performance")
        product = Product.objects.create(
            category=category, name="Query Performance Ring", is_active=True
        )
        ProductVariant.objects.create(
            product=product, colour="Gold", price=Decimal("100.00"), stock=5
        )

        with CaptureQueriesContext(connection) as one_variant_queries:
            response = self.client.get("/api/products/shop/")
        self.assertEqual(response.status_code, 200)

        for index in range(2, 9):
            ProductVariant.objects.create(
                product=product,
                colour=f"Colour {index}",
                price=Decimal("100.00"),
                stock=5,
            )

        with CaptureQueriesContext(connection) as eight_variant_queries:
            response = self.client.get("/api/products/shop/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            len(eight_variant_queries),
            len(one_variant_queries),
            "Listing queries should use the prefetched reservation annotation.",
        )
