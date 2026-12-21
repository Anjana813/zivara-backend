from urllib.parse import urlencode

from django.conf import settings
from django.db.models import Count, Q, Sum
from rest_framework.exceptions import PermissionDenied
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import ReferralReward, ReferralSettings
from .services import ReferralError, _validate_customer, get_or_generate_referral_code


class IsReferralCustomer(BasePermission):
    def has_permission(self, request, view):
        try:
            _validate_customer(request.user, role="Customer")
        except ReferralError:
            return False
        return True


class ReferralCustomerView(APIView):
    permission_classes = [IsAuthenticated, IsReferralCustomer]


class ReferralSummaryView(ReferralCustomerView):
    def get(self, request):
        policy = ReferralSettings.get_solo()
        code = None
        if policy.is_enabled:
            try:
                code = get_or_generate_referral_code(request.user).code
            except ReferralError as exc:
                raise PermissionDenied(str(exc)) from exc
        stats = ReferralReward.objects.filter(referrer=request.user).aggregate(
            total=Count("id"),
            pending=Count("id", filter=Q(status__in=["pending", "eligible"])),
            credited=Count("id", filter=Q(status="credited", is_credited=True)),
            earned=Sum("reward_amount", filter=Q(status="credited", is_credited=True)),
        )
        return Response({
            "is_enabled": policy.is_enabled,
            "reward_amount": str(policy.reward_amount),
            "minimum_order_amount": str(policy.minimum_order_amount),
            "return_window_days": settings.RETURN_WINDOW_DAYS,
            "code": code,
            "share_path": "/register?" + urlencode({"ref": code}) if code else None,
            "statistics": {"total": stats["total"], "pending": stats["pending"],
                           "successful": stats["credited"], "total_earned": str(stats["earned"] or "0.00")},
        })


class ReferralHistoryPagination(PageNumberPagination):
    page_size = 10


class ReferralHistoryView(ReferralCustomerView):
    def get(self, request):
        rewards = ReferralReward.objects.filter(referrer=request.user).order_by("-created_at", "-id")
        paginator = ReferralHistoryPagination()
        page = paginator.paginate_queryset(rewards, request, view=self)
        # No referred-user identifiers or contact details are included.
        rows = [{"id": reward.pk, "status": reward.status, "reward_amount": str(reward.reward_amount),
                 "created_at": reward.created_at, "credited_at": reward.credited_at} for reward in page]
        return paginator.get_paginated_response(rows)
