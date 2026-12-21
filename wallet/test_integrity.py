from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import skipUnless
from uuid import uuid4

from django.db import close_old_connections, connection, transaction
from django.db.models.deletion import ProtectedError
from django.test import TestCase, TransactionTestCase

from accounts.models import User
from orders.models import Order
from wallet.models import Wallet, WalletTransaction
from wallet.services import credit_wallet, debit_wallet, reserve_wallet_balance


class WalletIntegrityTests(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user(email="integrity-wallet@example.test", full_name="Customer")
        self.other = User.objects.create_user(email="integrity-other@example.test", full_name="Other")
        self.order = Order.objects.create(user=self.customer, total_amount=100, final_amount=100)

    def test_cross_customer_and_wrong_purpose_are_rejected(self):
        credit_wallet(self.other, 100, purpose="legacy", operation_reference="seed")
        with self.assertRaises(ValueError):
            debit_wallet(self.other, 10, order=self.order, operation_reference="foreign")
        with self.assertRaises(ValueError):
            credit_wallet(self.other, 10, order=self.order, operation_reference="foreign-refund")
        with self.assertRaises(ValueError):
            reserve_wallet_balance(self.other, 10, order=self.order, operation_reference="foreign-hold")
        with self.assertRaises(ValueError):
            credit_wallet(self.other, 10, purpose="order_payment", operation_reference="wrong-purpose")
        self.assertEqual(WalletTransaction.objects.count(), 1)
        self.assertEqual(Wallet.objects.get(user=self.other).balance, 100)

    def test_financial_history_protects_wallet_and_customer(self):
        entry = credit_wallet(self.customer, 10, purpose="legacy", operation_reference="history")
        with self.assertRaises(ProtectedError), transaction.atomic():
            entry.wallet.delete()
        with self.assertRaises(ProtectedError), transaction.atomic():
            self.customer.delete()
        with self.assertRaises(ProtectedError), transaction.atomic():
            WalletTransaction.objects.filter(pk=entry.pk).delete()
        self.assertTrue(WalletTransaction.objects.filter(pk=entry.pk).exists())


@skipUnless(connection.vendor == "postgresql", "Requires PostgreSQL row locks")
class ConcurrentWalletIntegrityTests(TransactionTestCase):
    def test_same_reference_credits_once_and_debits_cannot_overspend(self):
        user = User.objects.create_user(email="wallet-race@example.test", full_name="Race")
        credit_wallet(user, 100, purpose="legacy", operation_reference="race-seed")

        def race(operation):
            barrier = Barrier(2)
            def worker(_):
                close_old_connections()
                try:
                    barrier.wait(timeout=10)
                    return operation()
                finally:
                    close_old_connections()
            with ThreadPoolExecutor(max_workers=2) as pool:
                return list(pool.map(worker, range(2)))

        ids = race(lambda: credit_wallet(user, 10, purpose="legacy", operation_reference="race-credit").pk)
        self.assertEqual(ids[0], ids[1])
        def spend():
            try:
                debit_wallet(user, 80, purpose="legacy", operation_reference=f"race-debit:{uuid4()}")
                return True
            except ValueError:
                return False
        self.assertEqual(sorted(race(spend)), [False, True])
        self.assertEqual(Wallet.objects.get(user=user).balance, 30)
