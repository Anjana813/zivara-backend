from django.urls import path
from config.private_views import PrivateReturnEvidenceView

from .views import (
    CheckoutView, PlaceCODOrderView, MyOrdersListView, OrderDetailView,
    CancelOrderView, ReturnRefundView, InvoiceDownloadView, ReturnStatusView,
    ReorderView,
)

urlpatterns = [
    path("private-evidence/<int:image_id>/", PrivateReturnEvidenceView.as_view(), name="private-return-evidence"),
    path("checkout/", CheckoutView.as_view(), name="checkout"),
    path("place-cod-order/", PlaceCODOrderView.as_view(), name="place_cod_order"),
    path("my-orders/", MyOrdersListView.as_view(), name="my_orders"),
    path("my-orders/<int:order_id>/", OrderDetailView.as_view(), name="order_detail"),
    path("my-orders/<int:order_id>/cancel/", CancelOrderView.as_view(), name="cancel_order"),
    path("my-orders/<int:order_id>/reorder/", ReorderView.as_view(), name="reorder"),
    path("my-orders/<int:order_id>/return-refund/", ReturnRefundView.as_view(), name="return_refund"),
    path("my-orders/<int:order_id>/return-status/", ReturnStatusView.as_view(), name="return_status"),
    path("my-orders/<int:order_id>/invoice/", InvoiceDownloadView.as_view(), name="download_invoice"),
]
