from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from django.db import close_old_connections, connection
from django.test import TestCase, TransactionTestCase
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import User
from orders.models import Order
from .models import Wallet, WalletReservation, WalletTransaction
from .services import (
    capture_wallet_reservation,
    credit_wallet,
    debit_wallet,
    get_available_balance,
    get_or_create_wallet,
    release_wallet_reservation,
    reserve_wallet_balance,
)
from wallet.utils import credit_wallet as legacy_credit_wallet


class WalletServiceTests(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user(email="wallet-customer@example.test", full_name="Wallet Customer", password="test")

    def test_credit_and_debit_are_atomic_idempotent_and_snapshotted(self):
        credit = credit_wallet(self.customer, "100.00", purpose="referral_reward", operation_reference="reward:test:1")
        again = credit_wallet(self.customer, "100.00", purpose="referral_reward", operation_reference="reward:test:1")
        self.assertEqual(credit.pk, again.pk)
        debit = debit_wallet(self.customer, "35.25", operation_reference="order:test:1")
        self.assertEqual(debit.balance_after, Decimal("64.75"))
        self.assertEqual(get_or_create_wallet(self.customer).balance, Decimal("64.75"))
        with self.assertRaises(ValueError):
            credit_wallet(self.customer, "101.00", purpose="referral_reward", operation_reference="reward:test:1")

    def test_invalid_and_insufficient_wallet_changes_are_rejected(self):
        get_or_create_wallet(self.customer)
        for amount in ("0", "-1", "not-money"):
            with self.assertRaises(ValueError):
                credit_wallet(self.customer, amount, operation_reference=f"invalid:{amount}")
        with self.assertRaises(ValueError):
            debit_wallet(self.customer, "0.01", operation_reference="debit:insufficient")

    def test_reservation_capture_and_release_are_idempotent(self):
        wallet = get_or_create_wallet(self.customer)
        credit_wallet(self.customer, "100.00", purpose="referral_reward", operation_reference="reward:reserve")
        # `wallet` predates the credit and still carries the old in-memory value.
        self.assertEqual(wallet.balance, Decimal("0.00"))
        self.assertEqual(get_available_balance(wallet), Decimal("100.00"))
        order = Order.objects.create(user=self.customer, total_amount="80.00", final_amount="80.00", order_status="pending")
        reservation = reserve_wallet_balance(self.customer, "60.00", order=order, operation_reference="reserve:order:1")
        self.assertEqual(get_available_balance(wallet), Decimal("40.00"))
        transaction_record = capture_wallet_reservation(reservation.pk)
        self.assertEqual(capture_wallet_reservation(reservation.pk).pk, transaction_record.pk)
        self.assertEqual(wallet.__class__.objects.get(pk=wallet.pk).balance, Decimal("40.00"))
        self.assertEqual(get_available_balance(wallet), Decimal("40.00"))
        self.assertEqual(WalletTransaction.objects.filter(wallet=wallet).count(), 2)

        second_order = Order.objects.create(user=self.customer, total_amount="30.00", final_amount="30.00", order_status="pending")
        second = reserve_wallet_balance(self.customer, "20.00", order=second_order, operation_reference="reserve:order:2")
        release_wallet_reservation(second.pk)
        release_wallet_reservation(second.pk)
        self.assertEqual(get_available_balance(wallet), Decimal("40.00"))

    def test_releasing_reservation_restores_availability_without_credit(self):
        wallet = get_or_create_wallet(self.customer)
        credit_wallet(self.customer, "100.00", purpose="referral_reward", operation_reference="reward:release")
        order = Order.objects.create(user=self.customer, total_amount="80.00", final_amount="80.00", order_status="pending")

        reservation = reserve_wallet_balance(self.customer, "60.00", order=order, operation_reference="reserve:release")
        self.assertEqual(get_available_balance(wallet), Decimal("40.00"))
        release_wallet_reservation(reservation.pk)
        release_wallet_reservation(reservation.pk)

        wallet.refresh_from_db()
        self.assertEqual(wallet.balance, Decimal("100.00"))
        self.assertEqual(get_available_balance(wallet), Decimal("100.00"))
        self.assertEqual(WalletTransaction.objects.filter(wallet=wallet).count(), 1)

    def test_customer_wallet_endpoints_are_owner_scoped_and_read_only(self):
        other = User.objects.create_user(email="wallet-other@example.test", full_name="Other", password="test")
        get_or_create_wallet(self.customer)
        get_or_create_wallet(other)
        client = APIClient()
        client.force_authenticate(self.customer)
        self.assertEqual(client.get("/api/wallet/").status_code, status.HTTP_200_OK)
        self.assertEqual(client.get("/api/wallet/transactions/").status_code, status.HTTP_200_OK)
        self.assertEqual(client.post("/api/wallet/", {"amount": "500"}, format="json").status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    def test_wallet_admin_endpoints_require_admin(self):
        customer = User.objects.create_user(email="wallet-ordinary@example.test", full_name="Ordinary", password="test")
        client = APIClient()
        client.force_authenticate(customer)
        self.assertEqual(client.get("/api/adminpanel/wallets/").status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(client.get("/api/adminpanel/wallets/statistics/").status_code, status.HTTP_403_FORBIDDEN)

    def test_admin_wallets_are_excluded_from_listing_statistics_search_and_details(self):
        customer = User.objects.create_user(email="wallet-visible@example.test", full_name="Visible Customer", password="test")
        customer_wallet = Wallet.objects.create(user=customer, balance="12.00")
        WalletTransaction.objects.create(wallet=customer_wallet, amount="12.00", transaction_type="credit", purpose="referral_reward", operation_reference="visible-wallet-credit")

        admin_accounts = [
            User.objects.create_user(email="wallet-staff@example.test", full_name="Staff Account", password="test", is_staff=True, is_admin=True),
            User.objects.create_user(email="wallet-superuser@example.test", full_name="Superuser Account", password="test", is_staff=True, is_superuser=True, is_admin=True),
            User.objects.create_user(email="wallet-admin-flag@example.test", full_name="Admin Flag Account", password="test", is_admin=True),
        ]
        admin_wallets = []
        for index, account in enumerate(admin_accounts):
            wallet = Wallet.objects.create(user=account, balance=Decimal("100.00") + index)
            WalletTransaction.objects.create(wallet=wallet, amount=wallet.balance, transaction_type="credit", purpose="legacy", operation_reference=f"admin-wallet-credit-{index}")
            admin_wallets.append(wallet)

        client = APIClient()
        client.force_authenticate(admin_accounts[0])
        listing = client.get("/api/adminpanel/wallets/", {"page_size": 1, "sort": "balance_desc"})
        self.assertEqual(listing.status_code, status.HTTP_200_OK)
        self.assertEqual(listing.data["count"], 1)
        self.assertEqual(listing.data["results"][0]["id"], customer_wallet.pk)
        self.assertEqual(client.get("/api/adminpanel/wallets/", {"search": "Staff Account"}).data["count"], 0)

        summary = client.get("/api/adminpanel/wallets/statistics/")
        self.assertEqual(summary.status_code, status.HTTP_200_OK)
        self.assertEqual(summary.data["wallet_count"], 1)
        self.assertEqual(Decimal(summary.data["total_balance"]), Decimal("12.00"))
        self.assertEqual(Decimal(summary.data["total_credits"]), Decimal("12.00"))
        for wallet in admin_wallets:
            self.assertEqual(client.get(f"/api/adminpanel/wallets/{wallet.pk}/").status_code, status.HTTP_404_NOT_FOUND)
            wallet.refresh_from_db()
            self.assertTrue(WalletTransaction.objects.filter(wallet=wallet).exists())

    def test_admin_accounts_cannot_create_or_use_customer_wallets(self):
        staff = User.objects.create_user(email="wallet-no-create@example.test", full_name="No Wallet Admin", password="test", is_staff=True, is_admin=True)
        for operation in (
            lambda: get_or_create_wallet(staff),
            lambda: credit_wallet(staff, "10.00", purpose="referral_reward", operation_reference="admin-credit-modern"),
            lambda: legacy_credit_wallet(staff, "10.00", tx_type="credit"),
        ):
            with self.assertRaises(ValueError):
                operation()
        self.assertFalse(Wallet.objects.filter(user=staff).exists())

        # A pre-existing admin wallet and its ledger are preserved; service
        # access is blocked without deleting or changing their records.
        existing = Wallet.objects.create(user=staff, balance="25.00")
        ledger = WalletTransaction.objects.create(wallet=existing, amount="25.00", transaction_type="credit", purpose="legacy", operation_reference="preserved-admin-ledger")
        with self.assertRaises(ValueError):
            debit_wallet(staff, "1.00", operation_reference="admin-debit-modern")
        existing.refresh_from_db()
        self.assertEqual(existing.balance, Decimal("25.00"))
        self.assertTrue(WalletTransaction.objects.filter(pk=ledger.pk).exists())


class WalletConcurrencyTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        self.customer = User.objects.create_user(email="wallet-concurrency@example.test", full_name="Concurrent", password="test")
        credit_wallet(self.customer, "100.00", purpose="referral_reward", operation_reference="concurrency:seed")

    def test_concurrent_debits_cannot_overspend(self):
        if connection.vendor != "postgresql":
            self.skipTest("Wallet row-lock concurrency test requires PostgreSQL.")
        barrier = Barrier(2)
        customer_id = self.customer.pk

        def spend(reference):
            close_old_connections()
            try:
                customer = User.objects.get(pk=customer_id)
                barrier.wait(timeout=10)
                debit_wallet(customer, "70.00", operation_reference=reference)
                return "success"
            except ValueError:
                return "insufficient"
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(spend, ("concurrency:1", "concurrency:2")))
        self.assertEqual(results.count("success"), 1)
        self.assertEqual(Wallet.objects.get(user_id=customer_id).balance, Decimal("30.00"))

