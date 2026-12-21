from django.urls import path

from .views import CustomerShipmentView
from .admin_views import AdminShipmentListCreateView, AdminShipmentSyncView


urlpatterns = [

    path(
        "admin/shipments/",
        AdminShipmentListCreateView.as_view(),
        name="admin_shipment_list_create",
    ),
    path(
        "admin/shipments/<int:shipment_id>/sync/",
        AdminShipmentSyncView.as_view(),
        name="admin_shipment_sync",
    ),

    path(
        "my-orders/<int:order_id>/",
        CustomerShipmentView.as_view(),
        name="customer_shipments"
    ),

]
