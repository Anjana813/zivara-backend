from django.urls import path

from .views import (
    CustomerListView,
    BlockCustomerView,
    UnblockCustomerView,
    AdminOrderListView, AdminOrderDetailView, AdminOrderStatusView,
    AdminOrderCancelView, InventoryListView, InventoryStatisticsView,
    InventoryStockView, InventoryMovementListView,
    AdminReturnListView, AdminReturnDetailView, AdminReturnTransitionView,
    AdminReturnRefundView, AdminReturnEvidenceView, ShippingSettingsView, DashboardOverviewView, DashboardAnalyticsView, SalesReportView, SalesReportExportView,
)
from promotions.views import AdminCouponListView, AdminCouponDetailView
from wallet.views import AdminWalletListView, AdminWalletStatisticsView, AdminWalletDetailView
from products.review_views import AdminReviewListView, AdminReviewStatisticsView, AdminReviewModerationView
from referrals.admin_views import (ReferralPolicyView, ReferralStatisticsView, ReferralListView,
    ReferralDetailView, ReconciliationListView, ReconciliationResolveView)


urlpatterns = [
    path("dashboard/overview/", DashboardOverviewView.as_view(), name="admin_dashboard_overview"),
    path("dashboard/analytics/", DashboardAnalyticsView.as_view(), name="admin_dashboard_analytics"),
    path("sales-report/", SalesReportView.as_view(), name="admin_sales_report"),
    path("sales-report/export/pdf/", SalesReportExportView.as_view(export_format="pdf"), name="admin_sales_report_pdf"),
    path("sales-report/export/excel/", SalesReportExportView.as_view(export_format="excel"), name="admin_sales_report_excel"),

    path("reviews/", AdminReviewListView.as_view()),
    path("reviews/statistics/", AdminReviewStatisticsView.as_view()),
    path("reviews/<int:pk>/moderate/", AdminReviewModerationView.as_view()),

    path("referrals/statistics/", ReferralStatisticsView.as_view()),
    path("referrals/settings/", ReferralPolicyView.as_view()),
    path("referrals/reconciliations/", ReconciliationListView.as_view()),
    path("referrals/reconciliations/<int:pk>/resolve/", ReconciliationResolveView.as_view()),
    path("referrals/", ReferralListView.as_view()),
    path("referrals/<int:pk>/", ReferralDetailView.as_view()),

    path("wallets/", AdminWalletListView.as_view(), name="admin_wallet_list"),
    path("wallets/statistics/", AdminWalletStatisticsView.as_view(), name="admin_wallet_statistics"),
    path("wallets/<int:wallet_id>/", AdminWalletDetailView.as_view(), name="admin_wallet_detail"),

    path("coupons/", AdminCouponListView.as_view(), name="admin_coupon_list"),
    path("coupons/<int:pk>/", AdminCouponDetailView.as_view(), name="admin_coupon_detail"),

    path("orders/", AdminOrderListView.as_view(), name="admin_order_list"),
    path("orders/<int:order_id>/", AdminOrderDetailView.as_view(), name="admin_order_detail"),
    path("orders/<int:order_id>/status/", AdminOrderStatusView.as_view(), name="admin_order_status"),
    path("orders/<int:order_id>/cancel/", AdminOrderCancelView.as_view(), name="admin_order_cancel"),
    path("inventory/", InventoryListView.as_view(), name="admin_inventory_list"),
    path("inventory/statistics/", InventoryStatisticsView.as_view(), name="admin_inventory_statistics"),
    path("inventory/<int:variant_id>/stock/", InventoryStockView.as_view(), name="admin_inventory_stock"),
    path("inventory/<int:variant_id>/movements/", InventoryMovementListView.as_view(), name="admin_inventory_movements"),
    path("returns/", AdminReturnListView.as_view(), name="admin_return_list"),
    path("returns/<int:return_id>/", AdminReturnDetailView.as_view(), name="admin_return_detail"),
    path("returns/<int:return_id>/status/", AdminReturnTransitionView.as_view(), name="admin_return_status"),
    path("returns/<int:return_id>/refund/", AdminReturnRefundView.as_view(), name="admin_return_refund"),
    path("returns/evidence/<int:image_id>/", AdminReturnEvidenceView.as_view(), name="admin_return_evidence"),

    path(
        "customers/",
        CustomerListView.as_view(),
        name="customer_list"
    ),

    path(
        "customers/<int:pk>/block/",
        BlockCustomerView.as_view(),
        name="block_customer"
    ),

    path(
        "customers/<int:pk>/unblock/",
        UnblockCustomerView.as_view(),
        name="unblock_customer"
    ),

    path(
    "shipping-settings/",
    ShippingSettingsView.as_view(),
    name="shipping-settings"
),

]
