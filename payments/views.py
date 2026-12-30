import logging
import json
import hmac
import hashlib

from django.conf import settings

from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework.exceptions import PermissionDenied
from rest_framework import status
from rest_framework.permissions import AllowAny

from .models import Payment
from .services import process_captured_payment

from .serializers import (
    CreateOnlinePaymentSerializer,
    VerifyOnlinePaymentSerializer,
    CancelOnlinePaymentSerializer,
    RetryOnlinePaymentSerializer,
)

from .services import (
    create_razorpay_order,
    verify_online_payment,
    process_online_refund,
    cancel_online_payment,
    apply_verified_refund_webhook,
    retry_online_payment,
    record_failed_online_attempt,
    release_online_retry,
    DuplicateCapturedPayment,
)


logger = logging.getLogger(__name__)


class RetryOnlinePaymentView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        user = request.user
        if not user.is_active or user.is_blocked or user.is_admin or user.is_staff or user.is_superuser:
            raise PermissionDenied("You cannot retry customer payments.")
        serializer = RetryOnlinePaymentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        payment = retry_online_payment(user, serializer.validated_data["order_id"], retry_token=serializer.validated_data["retry_token"])
        return Response({"payment": payment}, status=status.HTTP_200_OK)


class ReleaseOnlineRetryView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        user = request.user
        if not user.is_active or user.is_blocked or user.is_admin or user.is_staff or user.is_superuser:
            raise PermissionDenied("You cannot release customer payments.")
        serializer = RetryOnlinePaymentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        release_online_retry(user, serializer.validated_data["order_id"], serializer.validated_data["retry_token"])
        return Response({"message": "Payment window released."})


# ==========================================
# 1. CREATE ONLINE PAYMENT VIEW
# ==========================================

class CreateOnlinePaymentView(APIView):

    permission_classes = [IsAuthenticated]

    def post(self, request):

        user = request.user

        # ==================================
        # VALIDATE CUSTOMER ACCESS
        # ==================================

        if (
            not user.is_active
            or user.is_blocked
            or user.is_admin
            or user.is_staff
            or user.is_superuser
        ):

            raise PermissionDenied(
                "You cannot initiate customer payments."
            )

        # ==================================
        # VALIDATE REQUEST DATA
        # ==================================

        serializer = CreateOnlinePaymentSerializer(
            data=request.data
        )

        serializer.is_valid(
            raise_exception=True
        )

        # ==================================
        # CREATE RAZORPAY ORDER
        # ==================================

        payment_data = create_razorpay_order(
            user=user,

            address_id=serializer.validated_data[
                "address_id"
            ],

            idempotency_key=serializer.validated_data[
                "idempotency_key"
            ],

            coupon_code=serializer.validated_data.get("coupon_code") or None,
            wallet_amount=serializer.validated_data.get("wallet_amount", 0),
            direct_purchase=serializer.validated_data.get("direct_purchase"),
        )

        # ==================================
        # RETURN PAYMENT RESPONSE
        # ==================================

        return Response(
            {
                "message": (
                    "Online payment initialized successfully."
                ),

                "payment": payment_data,
            },

            status=status.HTTP_200_OK
        )


# ==========================================
# 2. VERIFY ONLINE PAYMENT VIEW
# ==========================================

class VerifyOnlinePaymentView(APIView):

    permission_classes = [IsAuthenticated]

    def post(self, request):

        user = request.user

        # ==================================
        # VALIDATE CUSTOMER ACCESS
        # ==================================

        if (
            not user.is_active
            or user.is_blocked
            or user.is_admin
            or user.is_staff
            or user.is_superuser
        ):

            raise PermissionDenied(
                "You cannot verify customer payments."
            )

        # ==================================
        # VALIDATE REQUEST DATA
        # ==================================

        serializer = VerifyOnlinePaymentSerializer(
            data=request.data
        )

        serializer.is_valid(
            raise_exception=True
        )

        # ==================================
        # VERIFY ONLINE PAYMENT
        # ==================================

        payment_data = verify_online_payment(
            user=user,

            order_id=serializer.validated_data[
                "order_id"
            ],

            razorpay_order_id=serializer.validated_data[
                "razorpay_order_id"
            ],

            razorpay_payment_id=serializer.validated_data[
                "razorpay_payment_id"
            ],

            razorpay_signature=serializer.validated_data[
                "razorpay_signature"
            ],
        )

        # ==================================
        # PROCESS AUTOMATIC REFUND
        # ==================================

        if payment_data["payment_status"] == "refund_pending":

            try:

                payment_data = process_online_refund(
                    payment_id=payment_data["payment_id"]
                )

            except Exception:

                logger.exception(
                    "Automatic refund requires reconciliation."
                )

                # Preserve refund_pending status.
                # Do not report an unconfirmed refund
                # as successful.

        # ==================================
        # CHECK PAYMENT AND ORDER STATUS
        # ==================================

        payment_status = payment_data["payment_status"]

        order_status = payment_data["order_status"]

        # ==================================
        # SUCCESSFUL PAYMENT
        # ==================================

        if (
            payment_status == "paid"
            and order_status == "confirmed"
        ):

            message = (
                "Payment verified successfully. "
                "Your order is confirmed."
            )

        # ==================================
        # REFUND PENDING
        # ==================================

        elif payment_status == "refund_pending":

            message = (
                "Payment received, but the order "
                "could not be completed. "
                "Refund is pending."
            )

        # ==================================
        # REFUND FAILED
        # ==================================

        elif payment_status == "refund_failed":

            message = (
                "Refund processing failed. "
                "Please contact customer support."
            )

        # ==================================
        # REFUND COMPLETED
        # ==================================

        elif payment_status == "refunded":

            message = (
                "Payment has been refunded."
            )

        # ==================================
        # OTHER PAYMENT STATUS
        # ==================================

        else:

            message = (
                "Payment status retrieved successfully."
            )

        # ==================================
        # RETURN PAYMENT VERIFICATION RESULT
        # ==================================

        return Response(
            {
                "message": message,

                "payment": payment_data,
            },

            status=status.HTTP_200_OK
        )

# ==========================================
# 3. CANCEL ONLINE PAYMENT VIEW
# ==========================================

class CancelOnlinePaymentView(APIView):

    permission_classes = [IsAuthenticated]

    def post(self, request):

        user = request.user

        # ==================================
        # VALIDATE CUSTOMER ACCESS
        # ==================================

        if (
            not user.is_active
            or user.is_blocked
            or user.is_admin
            or user.is_staff
            or user.is_superuser
        ):

            raise PermissionDenied(
                "You cannot cancel customer payments."
            )

        # ==================================
        # VALIDATE REQUEST DATA
        # ==================================

        serializer = CancelOnlinePaymentSerializer(
            data=request.data
        )

        serializer.is_valid(
            raise_exception=True
        )

        # ==================================
        # CANCEL ONLINE PAYMENT
        # ==================================

        payment_data = cancel_online_payment(
            user=user,
            intent="change_method",

            idempotency_key=serializer.validated_data[
                "idempotency_key"
            ],
        )

        # ==================================
        # RETURN RESPONSE
        # ==================================

        return Response(
            {
                "message": (
                    "Pending online payment cancelled."
                ),

                "payment": payment_data,
            },

            status=status.HTTP_200_OK
        )


    # ==========================================
# 4. RAZORPAY WEBHOOK VIEW
# ==========================================

class RazorpayWebhookView(APIView):

    authentication_classes = []

    permission_classes = [AllowAny]

    def post(self, request):

        # ==================================
        # GET WEBHOOK SECRET
        # ==================================

        webhook_secret = settings.RAZORPAY_WEBHOOK_SECRET

        if not webhook_secret:

            logger.error(
                "Razorpay webhook secret is missing."
            )

            return Response(
                {
                    "detail": "Webhook not configured."
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE
            )

        # ==================================
        # GET RAW BODY AND SIGNATURE
        # ==================================

        raw_body = request.body

        signature = request.headers.get(
            "X-Razorpay-Signature",
            ""
        )

        if not signature:

            return Response(
                {
                    "detail": "Webhook signature missing."
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        # ==================================
        # VERIFY WEBHOOK SIGNATURE
        # ==================================

        expected_signature = hmac.new(

            webhook_secret.encode("utf-8"),

            raw_body,

            hashlib.sha256

        ).hexdigest()

        if not hmac.compare_digest(
            expected_signature,
            signature
        ):

            return Response(
                {
                    "detail": "Invalid webhook signature."
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        # ==================================
        # PARSE WEBHOOK PAYLOAD
        # ==================================

        try:

            webhook_data = json.loads(raw_body)

        except (ValueError, UnicodeDecodeError):

            return Response(
                {
                    "detail": "Invalid webhook payload."
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        event = webhook_data.get("event")

        if event == "payment.failed":
            entity = webhook_data.get("payload", {}).get("payment", {}).get("entity", {})
            if not record_failed_online_attempt(entity):
                return Response({"detail": "Payment reconciliation required."}, status=status.HTTP_409_CONFLICT)
            return Response({"message": "Failed attempt recorded."}, status=status.HTTP_200_OK)

        if event in ("refund.processed", "refund.failed"):
            refund_entity = (
                webhook_data.get("payload", {})
                .get("refund", {})
                .get("entity", {})
            )
            if not apply_verified_refund_webhook(refund_entity, event=event):
                return Response(
                    {"detail": "Refund reconciliation required."},
                    status=status.HTTP_409_CONFLICT,
                )
            return Response({"message": "Refund status verified and recorded."}, status=status.HTTP_200_OK)

        # ==================================
        # HANDLE CAPTURED PAYMENT EVENTS
        # ==================================

        if event != "payment.captured":

            return Response(
                {
                    "message": "Event ignored."
                },
                status=status.HTTP_200_OK
            )

        # ==================================
        # EXTRACT PAYMENT DETAILS
        # ==================================

        payment_entity = (
            webhook_data.get("payload", {})
            .get("payment", {})
            .get("entity", {})
        )

        razorpay_order_id = payment_entity.get(
            "order_id"
        )

        razorpay_payment_id = payment_entity.get(
            "id"
        )

        if (
            not razorpay_order_id
            or not razorpay_payment_id
        ):

            return Response(
                {
                    "detail": "Payment details missing."
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        # ==================================
        # FIND LOCAL PAYMENT RECORD
        # ==================================

        payment = (
            Payment.objects.select_related(
                "order",
                "order__user"
            )
            .filter(
                razorpay_order_id=razorpay_order_id,
                payment_method="Online"
            )
            .first()
        )

        if not payment:

            logger.warning(
                "Webhook payment requires reconciliation: %s",
                razorpay_order_id
            )

            return Response(
                {
                    "detail": "Payment reconciliation required."
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE
            )

        # ==================================
        # PROCESS CAPTURED PAYMENT
        # ==================================

        try:

            payment_data = process_captured_payment(

                user=payment.order.user,

                order=payment.order,

                payment=payment,

                razorpay_payment_id=razorpay_payment_id,

            )

            # ==================================
            # PROCESS REFUND IF REQUIRED
            # ==================================

            if payment_data["payment_status"] == "refund_pending":

                payment_data = process_online_refund(
                    payment_id=payment_data["payment_id"]
                )

            if payment_data["payment_status"] in (
                "refund_pending",
                "refund_failed",
            ):

                logger.warning(
                    "Refund requires reconciliation: %s",
                    payment_data["payment_id"]
                )

        except DuplicateCapturedPayment:
            return Response({"message": "Duplicate capture recorded for reconciliation."}, status=status.HTTP_200_OK)

        except Exception:

            logger.exception(
                "Razorpay webhook processing failed."
            )

            return Response(
                {
                    "detail": "Webhook processing failed."
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE
            )

        # ==================================
        # RETURN SUCCESS RESPONSE
        # ==================================

        return Response(
            {
                "message": "Webhook processed successfully."
            },
            status=status.HTTP_200_OK
        )
