from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone

from .models import Wallet, WalletReservation, WalletTransaction

CENT = Decimal("0.01")


def _amount(value):
    try:
        amount = Decimal(str(value)).quantize(CENT)
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError("Enter a valid monetary amount.")
    if not amount.is_finite() or amount <= 0:
        raise ValueError("Amount must be greater than zero.")
    return amount


def get_or_create_wallet(user):
    if _is_admin_account(user):
        raise ValueError("Wallets are available to customer accounts only.")
    try:
        wallet, _ = Wallet.objects.get_or_create(user=user)
        return wallet
    except IntegrityError:
        return Wallet.objects.get(user=user)


def _is_admin_account(user):
    return bool(user.is_staff or user.is_superuser or getattr(user, "is_admin", False))


def _locked_wallet(user=None, wallet_id=None):
    if wallet_id is None:
        get_or_create_wallet(user)
    query = Wallet.objects.select_for_update()
    wallet = query.get(user=user) if wallet_id is None else query.get(pk=wallet_id)
    if _is_admin_account(wallet.user):
        raise ValueError("Wallets are available to customer accounts only.")
    return wallet


def _validate_order_owner(wallet, order):
    if order is not None:
        from orders.models import Order
        if not order.pk or not Order.objects.filter(pk=order.pk, user_id=wallet.user_id).exists():
            raise ValueError("Wallet does not belong to the order customer.")


def get_available_balance(wallet_or_user):
    wallet = wallet_or_user if isinstance(wallet_or_user, Wallet) else get_or_create_wallet(wallet_or_user)
    # Callers may hold a Wallet instance loaded before a credit/debit. Read the
    # persisted balance so reservations are subtracted from the current ledger
    # balance rather than that potentially stale in-memory value.
    balance = Wallet.objects.filter(pk=wallet.pk).values_list("balance", flat=True).get()
    reserved = WalletReservation.objects.filter(wallet=wallet, status="reserved").aggregate(value=Sum("amount"))["value"] or Decimal("0.00")
    return (balance - reserved).quantize(CENT)


def _existing_transaction(reference, *, wallet, amount, transaction_type, purpose, order):
    existing = WalletTransaction.objects.filter(operation_reference=reference).first()
    if not existing:
        return None
    if (existing.wallet_id != wallet.pk or existing.amount != amount or existing.transaction_type != transaction_type
            or existing.purpose != purpose or existing.order_id != getattr(order, "pk", None)):
        raise ValueError("Operation reference was already used for a different wallet transaction.")
    return existing


@transaction.atomic
def _change_balance(*, user=None, wallet_id=None, amount, transaction_type, purpose, operation_reference,
                    description="", order=None):
    amount = _amount(amount)
    if transaction_type not in (WalletTransaction.CREDIT, WalletTransaction.DEBIT):
        raise ValueError("Invalid wallet transaction type.")
    if purpose not in dict(WalletTransaction.PURPOSES):
        raise ValueError("Invalid wallet transaction purpose.")
    expected = {"order_payment": "debit", "return_refund": "credit",
                "cancellation_refund": "credit", "payment_reversal": "credit", "referral_reward": "credit"}
    if purpose in expected and transaction_type != expected[purpose]:
        raise ValueError("Wallet transaction type does not match its purpose.")
    reference = str(operation_reference or "").strip()
    if not reference or len(reference) > 128:
        raise ValueError("A unique operation reference is required.")
    wallet = _locked_wallet(user=user, wallet_id=wallet_id)
    _validate_order_owner(wallet, order)
    existing = _existing_transaction(reference, wallet=wallet, amount=amount, transaction_type=transaction_type, purpose=purpose, order=order)
    if existing:
        return existing
    if purpose == "order_payment" and order is not None and WalletTransaction.objects.filter(
        order=order, transaction_type="debit", purpose="order_payment"
    ).exists():
        raise ValueError("This order already has a wallet payment; reconcile before another debit.")
    if transaction_type == WalletTransaction.DEBIT and get_available_balance(wallet) < amount:
        raise ValueError("Insufficient available wallet balance.")
    wallet.balance = wallet.balance + amount if transaction_type == WalletTransaction.CREDIT else wallet.balance - amount
    wallet.save(update_fields=["balance", "updated_at"])
    try:
        with transaction.atomic():
            return WalletTransaction.objects.create(wallet=wallet, order=order, amount=amount,
                transaction_type=transaction_type, purpose=purpose, operation_reference=reference,
                balance_after=wallet.balance, description=description)
    except IntegrityError:
        raise ValueError("Wallet operation reference is already in use.") from None


def credit_wallet(user, amount, *, purpose="return_refund", operation_reference, description="", order=None):
    return _change_balance(user=user, amount=amount, transaction_type=WalletTransaction.CREDIT,
        purpose=purpose, operation_reference=operation_reference, description=description, order=order)


def debit_wallet(user, amount, *, purpose="order_payment", operation_reference, description="", order=None):
    return _change_balance(user=user, amount=amount, transaction_type=WalletTransaction.DEBIT,
        purpose=purpose, operation_reference=operation_reference, description=description, order=order)


@transaction.atomic
def reserve_wallet_balance(user, amount, *, order, operation_reference, expires_at=None):
    amount = _amount(amount)
    reference = str(operation_reference or "").strip()
    if not reference or len(reference) > 128:
        raise ValueError("A unique operation reference is required.")
    wallet = _locked_wallet(user=user)
    _validate_order_owner(wallet, order)
    existing = WalletReservation.objects.filter(order=order).first()
    if existing:
        if existing.wallet_id != wallet.pk or existing.amount != amount or existing.operation_reference != reference:
            raise ValueError("This order already has a different wallet reservation.")
        return existing
    if get_available_balance(wallet) < amount:
        raise ValueError("Insufficient available wallet balance.")
    try:
        with transaction.atomic():
            return WalletReservation.objects.create(wallet=wallet, order=order, amount=amount,
                operation_reference=reference, expires_at=expires_at)
    except IntegrityError:
        existing = WalletReservation.objects.filter(operation_reference=reference).first()
        if existing and existing.wallet_id == wallet.pk and existing.amount == amount and existing.order_id == order.pk:
            return existing
        raise ValueError("Wallet reservation reference already exists.")


@transaction.atomic
def capture_wallet_reservation(reservation_or_id, *, operation_reference=None, description="Wallet payment captured."):
    reservation_id = getattr(reservation_or_id, "pk", reservation_or_id)
    wallet_id = WalletReservation.objects.only("wallet_id").get(pk=reservation_id).wallet_id
    wallet = _locked_wallet(wallet_id=wallet_id)
    reservation = WalletReservation.objects.select_for_update().get(pk=reservation_id)
    _validate_order_owner(wallet, reservation.order)
    reference = operation_reference or f"{reservation.operation_reference}:capture"
    if reservation.status == "captured":
        existing = _existing_transaction(reference, wallet=wallet, amount=reservation.amount,
            transaction_type=WalletTransaction.DEBIT, purpose="order_payment", order=reservation.order)
        if not existing:
            raise ValueError("Captured wallet reservation requires reconciliation.")
        return existing
    if reservation.status != "reserved":
        raise ValueError("Wallet reservation is no longer available to capture.")
    # Captured reservations stop reducing the available balance before their debit
    # is recorded; both state changes commit or roll back together.
    reservation.status = "captured"
    reservation.save(update_fields=["status", "updated_at"])
    tx = _change_balance(wallet_id=wallet.pk, amount=reservation.amount, transaction_type=WalletTransaction.DEBIT,
        purpose="order_payment", operation_reference=reference, description=description, order=reservation.order)
    return tx


@transaction.atomic
def release_wallet_reservation(reservation_or_id, *, operation_reference=None):
    reservation_id = getattr(reservation_or_id, "pk", reservation_or_id)
    wallet_id = WalletReservation.objects.only("wallet_id").get(pk=reservation_id).wallet_id
    wallet = _locked_wallet(wallet_id=wallet_id)
    reservation = WalletReservation.objects.select_for_update().get(pk=reservation_id)
    _validate_order_owner(wallet, reservation.order)
    if operation_reference and operation_reference != reservation.operation_reference:
        raise ValueError("Reservation reference does not match.")
    if reservation.status == "released":
        return reservation
    if reservation.status == "captured":
        raise ValueError("A captured wallet reservation cannot be released.")
    reservation.status = "released"
    reservation.save(update_fields=["status", "updated_at"])
    return reservation


@transaction.atomic
def restore_wallet_reservation_for_retry(order, *, expires_at):
    """Reacquire the original amount only if it is still available."""
    reservation = WalletReservation.objects.filter(order=order).first()
    if not reservation:
        return None
    wallet = _locked_wallet(wallet_id=reservation.wallet_id)
    reservation = WalletReservation.objects.select_for_update().get(pk=reservation.pk)
    _validate_order_owner(wallet, order)
    if reservation.status == "captured":
        raise ValueError("Wallet payment has already been captured.")
    if reservation.status == "released":
        if get_available_balance(wallet) < reservation.amount:
            raise ValueError("Insufficient wallet balance to retry this order.")
        reservation.status = "reserved"
    reservation.expires_at = expires_at
    reservation.save(update_fields=["status", "expires_at", "updated_at"])
    return reservation


@transaction.atomic
def expire_wallet_reservations(*, now=None):
    now = now or timezone.now()
    candidate_ids = list(WalletReservation.objects.filter(status="reserved", expires_at__lte=now).values_list("id", flat=True))
    count = 0
    for reservation_id in candidate_ids:
        reservation = WalletReservation.objects.select_related("order").get(pk=reservation_id)
        payment_states = list(reservation.order.payments.exclude(payment_method="Wallet").values_list("payment_status", flat=True))
        if payment_states and all(state in ("failed", "cancelled") for state in payment_states):
            release_wallet_reservation(reservation_id)
            count += 1
    return count


@transaction.atomic
def process_return_wallet_refund(*, return_id, amount, operation_reference, administrator):
    from django.conf import settings
    from orders.models import Order, ReturnRequest, ReturnTracking
    from payments.models import Payment
    from orders.return_admin import eligible_refund_amount

    request = ReturnRequest.objects.select_for_update().filter(pk=return_id).first()
    if not request:
        raise ValueError("Return request not found.")
    order = Order.objects.select_for_update().select_related("user").get(pk=request.order_id)
    payments = list(Payment.objects.select_for_update().filter(order=order).order_by("id"))
    if request.return_type != "refund":
        raise ValueError("Only inspected refund returns can be processed.")
    if request.refund_method != "wallet":
        raise ValueError("This return request is not designated for wallet refund.")
    amount = _amount(amount)
    reference = str(operation_reference or "").strip()
    if not reference:
        raise ValueError("A unique refund operation reference is required.")
    previous = WalletTransaction.objects.filter(operation_reference=reference).first()
    if previous:
        if (previous.order_id != order.pk or previous.wallet.user_id != order.user_id
                or previous.amount != amount or previous.purpose != "return_refund"
                or previous.transaction_type != WalletTransaction.CREDIT):
            raise ValueError("Refund operation reference was already used for a different transaction.")
        return request, previous
    if request.status not in ("inspected", "refund_failed", "partially_refunded"):
        raise ValueError("Only inspected refund returns can be processed.")
    from payments.services import get_verified_order_payment_totals
    verified_paid_total, remaining_capacity, payment_methods = get_verified_order_payment_totals(order, payments)
    supported_tenders = (
        {"COD"}, {"Wallet"}, {"COD", "Wallet"}, {"Online"}, {"Online", "Wallet"},
    )
    if (not payments or payment_methods not in supported_tenders
            or verified_paid_total != order.final_amount):
        raise ValueError("Every original payment portion must be verified before a wallet refund.")
    if "Online" in payment_methods and not settings.ONLINE_WALLET_RETURN_REFUNDS_ENABLED:
        raise ValueError("Online payment provider terms have not been approved for Wallet refunds.")
    if not request.wallet_refund_agreement:
        raise ValueError("The customer did not explicitly choose and agree to a ZIVARA Wallet refund.")
    if amount > remaining_capacity:
        raise ValueError("Refund amount exceeds the remaining verified paid amount.")
    eligible = eligible_refund_amount(request)
    if amount > eligible:
        raise ValueError("Refund amount exceeds the remaining eligible refund.")
    transaction_record = credit_wallet(order.user, amount, purpose="return_refund",
        operation_reference=reference, description=f"Return refund for {order.order_number}.", order=order)
    refunded_before = request.refunded_amount or Decimal("0.00")
    request.approved_refund_amount = refunded_before + amount
    request.refunded_amount = refunded_before + amount
    remaining = max(Decimal("0.00"), eligible - amount)
    request.refund_status = "partially_refunded" if remaining > 0 else "refunded"
    # A merchant-issued Wallet credit is not a completed Razorpay refund.
    # Keep the original Online payment records as captured; the ReturnRequest
    # and wallet ledger separately record the selected destination and credit.
    if "Online" not in payment_methods:
        for payment in payments:
            payment.payment_status = "partially_refunded" if remaining > 0 else "refunded"
            payment.save(update_fields=["payment_status", "updated_at"])
    request.refund_transaction_id = reference
    request.refund_initiated_at = request.refund_initiated_at or timezone.now()
    request.refunded_at = timezone.now()
    request.status = "partially_refunded" if request.refund_status == "partially_refunded" else "refunded"
    request.save(update_fields=["approved_refund_amount", "refunded_amount", "refund_status", "refund_transaction_id", "refund_initiated_at", "refunded_at", "status", "updated_at"])
    ReturnTracking.objects.create(return_request=request, status=request.status,
        description=(f"INR {amount} credited to ZIVARA Wallet by {administrator.full_name} "
                     f"(administrator {administrator.pk}); transaction {transaction_record.operation_reference}."))
    from referrals.eligibility import schedule_referral_evaluation
    schedule_referral_evaluation(request.order.user_id)
    return request, transaction_record
