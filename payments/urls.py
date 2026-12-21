from django.urls import path

from .views import (
    CreateOnlinePaymentView,
    VerifyOnlinePaymentView,
    CancelOnlinePaymentView,
    RazorpayWebhookView,
    RetryOnlinePaymentView,
    ReleaseOnlineRetryView,
)


# ==========================================
# PAYMENT URLS
# ==========================================

urlpatterns = [

    path("retry-online-payment/", RetryOnlinePaymentView.as_view(), name="retry_online_payment"),
    path("release-online-retry/", ReleaseOnlineRetryView.as_view(), name="release_online_retry"),

    # Create online payment
    path(
        "create-online-payment/",
        CreateOnlinePaymentView.as_view(),
        name="create_online_payment"
    ),

    # Verify online payment
    path(
        "verify-online-payment/",
        VerifyOnlinePaymentView.as_view(),
        name="verify_online_payment"
    ),

    # Cancel online payment
    path(
        "cancel-online-payment/",
        CancelOnlinePaymentView.as_view(),
        name="cancel_online_payment"
    ),

    # Razorpay webhook
    path(
        "razorpay-webhook/",
        RazorpayWebhookView.as_view(),
        name="razorpay_webhook"
    ),

]
