from django.urls import path

from .views import CustomerWalletView, CustomerWalletTransactionListView

urlpatterns = [
    path("", CustomerWalletView.as_view(), name="customer_wallet"),
    path("transactions/", CustomerWalletTransactionListView.as_view(), name="customer_wallet_transactions"),
]
