from django.urls import path

from .views import ReferralHistoryView, ReferralSummaryView

urlpatterns = [
    path("", ReferralSummaryView.as_view(), name="customer-referral-summary"),
    path("history/", ReferralHistoryView.as_view(), name="customer-referral-history"),
]
