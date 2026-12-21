from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import skipUnless
from uuid import uuid4

from django.db import close_old_connections, connection
from django.test import TestCase, TransactionTestCase
from rest_framework.exceptions import ValidationError

from categories.models import Category
from products.inventory import adjust_stock
from products.models import Product, ProductVariant, StockMovement


class InventoryFixture:
    def setUp(self):
        super().setUp()
        category = Category.objects.create(name="Integrity category")
        product = Product.objects.create(name="Integrity product", category=category)
        self.variant = ProductVariant.objects.create(product=product, colour="Gold", price=100, stock=5)
        self.other = ProductVariant.objects.create(product=product, colour="Silver", price=100, stock=5)


class InventoryIntegrityTests(InventoryFixture, TestCase):
    def test_reference_must_match_variant_quantity_and_type(self):
        args = dict(variant_id=self.variant.pk, change=2, reference="stock-ref", kind="addition", reason="Test")
        first = adjust_stock(**args)
        self.assertEqual(adjust_stock(**args).pk, first.pk)
        for changes in ({"variant_id": self.other.pk}, {"change": 3}, {"kind": "adjustment"}):
            with self.assertRaises(ValidationError):
                adjust_stock(**{**args, **changes})
        self.variant.refresh_from_db()
        self.other.refresh_from_db()
        self.assertEqual((self.variant.stock, self.other.stock), (7, 5))
        self.assertEqual(StockMovement.objects.filter(operation_reference="stock-ref").count(), 1)

    def test_invalid_movement_rolls_back_stock(self):
        with self.assertRaises(ValidationError):
            adjust_stock(variant_id=self.variant.pk, change=2, reference="bad-kind",
                         kind="deduction", reason="Test")
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock, 5)
        self.assertFalse(StockMovement.objects.filter(operation_reference="bad-kind").exists())


@skipUnless(connection.vendor == "postgresql", "Requires PostgreSQL row locks")
class ConcurrentInventoryIntegrityTests(InventoryFixture, TransactionTestCase):
    def test_competing_reductions_and_repeated_reference(self):
        barrier = Barrier(2)
        def worker(args):
            reference, change = args
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                try:
                    return adjust_stock(variant_id=self.variant.pk, change=change, reference=reference,
                                        kind="reduction", reason="Race").pk
                except ValidationError:
                    return None
            finally:
                close_old_connections()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(worker, [(f"race:{uuid4()}", -4), (f"race:{uuid4()}", -4)]))
        self.assertEqual(sum(result is not None for result in results), 1)
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock, 1)
        self.assertEqual(StockMovement.objects.filter(variant=self.variant).count(), 1)
        barrier = Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            repeated = list(pool.map(worker, [("same-reference", -1), ("same-reference", -1)]))
        self.assertIsNotNone(repeated[0])
        self.assertEqual(repeated[0], repeated[1])
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock, 0)
