from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from threading import Barrier

from django.core.management import call_command
from django.db import close_old_connections, connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from accounts.models import OTPVerification, User
from categories.models import Category
from orders.models import Order, OrderItem, OrderTracking, ReturnItem, ReturnRequest
from payments.models import Payment
from payments.services import record_verified_gateway_capture
from products.models import Product, ProductVariant
from wallet.models import Wallet, WalletTransaction
from wallet.services import capture_wallet_reservation, credit_wallet, debit_wallet, reserve_wallet_balance

from .eligibility import evaluate_purchase, process_referral_reward
from .models import ReferralCode, ReferralReconciliation, ReferralReward, ReferralSettings
from .services import create_referral_association


class ReferralPurchaseFixtures:
    def setUp(self):
        super().setUp()
        self.policy = ReferralSettings.get_solo()
        self.referrer = User.objects.create_user(email="referrer@example.test", full_name="Referrer")
        self.customer = User.objects.create_user(email="buyer@example.test", full_name="Buyer")
        self.admin = User.objects.create_user(email="admin@example.test", full_name="Admin", is_admin=True)
        self.code = ReferralCode.objects.create(user=self.referrer, code="ZIV-TEST1234")
        self.reward = create_referral_association(referred_user=self.customer, code=self.code.code)
        OTPVerification.objects.create(user=self.customer, purpose="registration", is_verified=True,
                                       expires_at=timezone.now())
        category = Category.objects.create(name="Referral test")
        product = Product.objects.create(name="Bracelet", category=category, is_active=True)
        self.variant = ProductVariant.objects.create(product=product, colour="Gold", price="2500.00", stock=10)

    def make_order(self, *, total="5000.00", quantity=2, discount="0.00", tax="0.00", shipping="0.00",
                   method="COD", days_ago=8, status="delivered", paid=True):
        total, discount, tax, shipping = map(Decimal, (total, discount, tax, shipping))
        final = total - discount + tax + shipping
        order = Order.objects.create(user=self.customer, total_amount=total, coupon_discount=discount,
                                     tax_amount=tax, shipping_charge=shipping, final_amount=final,
                                     order_status=status, stock_deducted=True)
        item = OrderItem.objects.create(order=order, variant=self.variant, product_name="Bracelet",
                                        quantity=quantity, unit_price=total / quantity, total_price=total)
        if status == "delivered":
            OrderTracking.objects.create(order=order, status="delivered", updated_at=timezone.now() - timedelta(days=days_ago))
        wallet = final if method == "Wallet" else Decimal("400.00") if "+" in method else Decimal("0.00")
        if wallet:
            credit_wallet(self.customer, wallet, purpose="legacy", operation_reference=f"seed:{order.pk}")
            if method == "Wallet+Online":
                reservation = reserve_wallet_balance(self.customer, wallet, order=order, operation_reference=f"reserve:{order.pk}")
                capture_wallet_reservation(reservation)
            else:
                debit_wallet(self.customer, wallet, purpose="order_payment", operation_reference=f"pay:{order.pk}", order=order)
            Payment.objects.create(order=order, payment_method="Wallet", amount=wallet,
                                   payment_status="paid" if paid else "pending", paid_at=timezone.now() if paid else None)
        external = method.split("+")[-1] if method != "Wallet" else None
        if external:
            payment = Payment.objects.create(order=order, payment_method=external, amount=final-wallet,
                payment_status="paid" if paid else "pending", paid_at=timezone.now() if paid else None,
                cash_collection_reference=f"cash:{order.pk}" if external == "COD" and paid else None,
                cash_collected_at=timezone.now() if external == "COD" and paid else None,
                cash_collected_by=self.admin if external == "COD" and paid else None,
                razorpay_order_id=f"order_{order.pk}" if external == "Online" else None,
                razorpay_payment_id=f"pay_{order.pk}" if external == "Online" and paid else None)
            if external == "Online" and paid:
                record_verified_gateway_capture(payment.pk, payment.razorpay_payment_id, gateway_response={
                    "id": payment.razorpay_payment_id, "order_id": payment.razorpay_order_id,
                    "amount": int(payment.amount * 100), "currency": "INR", "status": "captured",
                })
        return order, item

    def returned(self, order, item, quantity, *, status="refunded"):
        request = ReturnRequest.objects.create(order=order, reason="Return", product_condition="unused",
            status=status, refund_status="refunded" if status == "refunded" else "not_initiated",
            inspected_at=timezone.now() if status == "refunded" else None)
        amount = item.unit_price * quantity
        ReturnItem.objects.create(return_request=request, order_item=item, quantity=quantity, refund_amount=amount)
        if status == "refunded":
            credit_wallet(self.customer, amount, purpose="return_refund", operation_reference=f"refund:{order.pk}", order=order)
            order.payments.update(payment_status="refunded")
        return request


@override_settings(RETURN_WINDOW_DAYS=7, REFERRAL_AUTO_CREDIT_ENABLED=True)
class ReferralEligibilityTests(ReferralPurchaseFixtures, TestCase):
    def test_qualifying_purchase_credits_once_to_referrer(self):
        order, _ = self.make_order()
        self.assertEqual(process_referral_reward(self.reward.pk), "credited")
        self.assertEqual(process_referral_reward(self.reward.pk), "already_credited")
        self.reward.refresh_from_db()
        self.assertEqual(self.reward.qualifying_order_id, order.pk)
        self.assertEqual(self.reward.status, ReferralReward.Status.CREDITED)
        self.assertEqual(Wallet.objects.get(user=self.referrer).balance, Decimal("100.00"))
        entry = WalletTransaction.objects.get(operation_reference=f"referral-reward:{self.reward.pk}")
        self.assertEqual((entry.purpose, entry.balance_after), ("referral_reward", Decimal("100.00")))
        self.assertEqual(WalletTransaction.objects.filter(purpose="referral_reward").count(), 1)

    def test_below_threshold_and_later_qualifying_purchase(self):
        self.make_order(total="1400.00")
        self.assertEqual(process_referral_reward(self.reward.pk), "pending")
        later, _ = self.make_order(total="2500.00")
        self.assertEqual(process_referral_reward(self.reward.pk), "credited")
        self.reward.refresh_from_db()
        self.assertEqual(self.reward.qualifying_order_id, later.pk)

    def test_unpaid_partial_and_cancelled_orders_do_not_qualify(self):
        unpaid, _ = self.make_order(method="Online", paid=False)
        mixed, _ = self.make_order(method="Wallet+Online")
        mixed.payments.filter(payment_method="Online").update(payment_status="pending", paid_at=None)
        cancelled, _ = self.make_order(status="cancelled")
        for order in (unpaid, mixed, cancelled):
            self.assertFalse(evaluate_purchase(order, self.reward.minimum_order_amount).eligible)
        self.assertEqual(process_referral_reward(self.reward.pk), "pending")

    def test_return_window_and_unconfigured_policy(self):
        order, _ = self.make_order(days_ago=6)
        self.assertFalse(evaluate_purchase(order, self.reward.minimum_order_amount).eligible)
        with override_settings(RETURN_WINDOW_DAYS=0):
            self.assertIn("delivery time", evaluate_purchase(order, self.reward.minimum_order_amount).reason)
        self.assertEqual(process_referral_reward(self.reward.pk), "pending")

    def test_referral_uses_exact_customer_return_deadline(self):
        from orders.return_policy import get_return_window
        order, item = self.make_order(days_ago=1)
        deadline = get_return_window(order).deadline
        self.assertFalse(evaluate_purchase(order, self.reward.minimum_order_amount,
                                          now=deadline - timedelta(microseconds=1)).eligible)
        self.assertTrue(evaluate_purchase(order, self.reward.minimum_order_amount, now=deadline).eligible)
        self.returned(order, item, 1, status="pending")
        self.assertFalse(evaluate_purchase(order, self.reward.minimum_order_amount, now=deadline).eligible)
        self.assertFalse(WalletTransaction.objects.filter(purpose="referral_reward").exists())

    @override_settings(REFERRAL_AUTO_CREDIT_ENABLED=False)
    def test_automatic_credit_stays_disabled_even_after_window(self):
        self.make_order()
        self.assertEqual(process_referral_reward(self.reward.pk), "pending")
        self.assertFalse(WalletTransaction.objects.filter(purpose="referral_reward").exists())

    def test_minimum_is_inclusive(self):
        order, _ = self.make_order(total="1500.00")
        self.assertTrue(evaluate_purchase(order, self.reward.minimum_order_amount).eligible)

    def test_unresolved_and_fully_returned_orders_do_not_qualify(self):
        order, item = self.make_order()
        self.returned(order, item, 2, status="pending")
        self.assertFalse(evaluate_purchase(order, self.reward.minimum_order_amount).eligible)
        fully_returned, item = self.make_order()
        self.returned(fully_returned, item, 2)
        self.assertFalse(evaluate_purchase(fully_returned, self.reward.minimum_order_amount).eligible)
        self.assertEqual(process_referral_reward(self.reward.pk), "pending")
        later, _ = self.make_order()
        self.assertEqual(process_referral_reward(self.reward.pk), "credited")
        self.reward.refresh_from_db()
        self.assertEqual(self.reward.qualifying_order_id, later.pk)

    def test_partial_returns_use_retained_discounted_merchandise(self):
        above, item = self.make_order(total="5000.00", discount="500.00", tax="450.00", shipping="50.00")
        self.returned(above, item, 1)
        result = evaluate_purchase(above, Decimal("1500.00"))
        self.assertTrue(result.eligible, result.reason)
        self.assertEqual(result.retained_amount, Decimal("2250.00"))
        below, item = self.make_order(total="3000.00", discount="200.00", tax="300.00", shipping="50.00")
        self.returned(below, item, 1)
        result = evaluate_purchase(below, Decimal("1500.00"))
        self.assertFalse(result.eligible)
        self.assertEqual(result.retained_amount, Decimal("1400.00"))

    def test_all_verified_payment_methods(self):
        for method in ("COD", "Online", "Wallet", "Wallet+COD", "Wallet+Online"):
            with self.subTest(method=method):
                order, _ = self.make_order(method=method)
                self.assertTrue(evaluate_purchase(order, Decimal("1500.00")).eligible)

    def test_unverified_cod_and_wallet_debit_are_rejected(self):
        cod, _ = self.make_order()
        cod.payments.update(cash_collected_by=None)
        wallet, _ = self.make_order(method="Wallet")
        WalletTransaction.objects.filter(order=wallet, transaction_type="debit").update(purpose="legacy")
        self.assertFalse(evaluate_purchase(cod, Decimal("1500.00")).eligible)
        self.assertFalse(evaluate_purchase(wallet, Decimal("1500.00")).eligible)

    def test_missing_gateway_capture_or_account_verification_prevents_credit(self):
        online, _ = self.make_order(method="Online")
        online.payments.get().gateway_attempts.all().update(status="failed")
        self.assertFalse(evaluate_purchase(online, Decimal("1500.00")).eligible)
        self.make_order()
        OTPVerification.objects.filter(user=self.customer, purpose="registration").update(is_verified=False)
        self.assertEqual(process_referral_reward(self.reward.pk), "pending")

    def test_policy_snapshot_and_shipping_tax_exclusion(self):
        self.policy.reward_amount = Decimal("900.00")
        self.policy.minimum_order_amount = Decimal("100.00")
        self.policy.save()
        order, _ = self.make_order(total="1700.00", discount="300.00", tax="500.00", shipping="100.00")
        result = evaluate_purchase(order, self.reward.minimum_order_amount)
        self.assertEqual(result.retained_amount, Decimal("1400.00"))
        self.assertEqual(process_referral_reward(self.reward.pk), "pending")

    def test_blocked_or_admin_referrer_cannot_receive_credit(self):
        self.make_order()
        for field in ("is_blocked", "is_admin", "is_staff", "is_superuser"):
            with self.subTest(field=field):
                User.objects.filter(pk=self.referrer.pk).update(**{field: True})
                self.assertEqual(process_referral_reward(self.reward.pk), "pending")
                User.objects.filter(pk=self.referrer.pk).update(**{field: False})
        self.assertFalse(WalletTransaction.objects.filter(purpose="referral_reward").exists())

    def test_late_return_creates_review_without_wallet_debit(self):
        order, item = self.make_order()
        process_referral_reward(self.reward.pk)
        self.returned(order, item, 2, status="pending")
        self.assertEqual(process_referral_reward(self.reward.pk), "review")
        self.assertTrue(ReferralReconciliation.objects.filter(reward=self.reward).exists())
        self.assertEqual(Wallet.objects.get(user=self.referrer).balance, Decimal("100.00"))
        self.assertFalse(WalletTransaction.objects.filter(wallet__user=self.referrer, transaction_type="debit").exists())

    def test_command_dry_run_does_not_credit(self):
        self.make_order()
        output = StringIO()
        call_command("process_referral_rewards", "--dry-run", stdout=output)
        self.assertIn("would_credit=1", output.getvalue())
        self.reward.refresh_from_db()
        self.assertFalse(self.reward.is_credited)
        self.assertFalse(WalletTransaction.objects.filter(purpose="referral_reward").exists())


@override_settings(RETURN_WINDOW_DAYS=7, REFERRAL_AUTO_CREDIT_ENABLED=True)
class ConcurrentReferralCreditTests(ReferralPurchaseFixtures, TransactionTestCase):
    def test_concurrent_workers_credit_once(self):
        self.make_order()
        barrier = Barrier(2)

        def run_worker():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                return process_referral_reward(self.reward.pk)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: run_worker(), range(2)))
        self.assertCountEqual(results, ["credited", "already_credited"])
        self.assertEqual(Wallet.objects.get(user=self.referrer).balance, Decimal("100.00"))
        self.assertEqual(WalletTransaction.objects.filter(purpose="referral_reward").count(), 1)
