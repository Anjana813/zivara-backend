"""Read-only referral oversight and controlled policy/reconciliation updates."""

from decimal import Decimal
import re

from django.conf import settings
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import IsAdminUser
from accounts.models import OTPVerification
from orders.models import Order
from orders.return_policy import get_return_window
from payments.services import get_verified_order_payment_totals

from .eligibility import evaluate_purchase
from .models import PendingReferral, ReferralReconciliation, ReferralReward, ReferralSettings
from .services import ReferralError, _validate_customer, get_referral_settings


class ActiveReferralAdmin(IsAdminUser):
    def has_permission(self, request, view):
        return super().has_permission(request, view) and not request.user.is_blocked


class ReferralAdminView(APIView):
    permission_classes = [ActiveReferralAdmin]


class ReferralPagePagination(PageNumberPagination):
    page_size = 20


class PolicySerializer(serializers.ModelSerializer):
    return_window_days = serializers.SerializerMethodField()

    class Meta:
        model = ReferralSettings
        fields = ["is_enabled", "reward_amount", "minimum_order_amount", "updated_at", "return_window_days"]
        read_only_fields = ["updated_at"]

    def get_return_window_days(self, instance):
        return settings.RETURN_WINDOW_DAYS


class PolicyUpdateSerializer(serializers.ModelSerializer):
    reward_amount = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=Decimal("0.01"))
    minimum_order_amount = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=Decimal("0.01"))

    class Meta:
        model = ReferralSettings
        fields = ["is_enabled", "reward_amount", "minimum_order_amount"]


class ReferralPolicyView(ReferralAdminView):
    def get(self, request):
        return Response(PolicySerializer(get_referral_settings()).data)

    @transaction.atomic
    def patch(self, request):
        policy = get_referral_settings(lock=True)
        serializer = PolicyUpdateSerializer(policy, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(PolicySerializer(policy).data)


class ReferralStatisticsView(ReferralAdminView):
    def get(self, request):
        stats = ReferralReward.objects.aggregate(
            total=Count("id"),
            **{status: Count("id", filter=Q(status=status)) for status in ("pending", "eligible", "credited", "ineligible")},
            credited_amount=Sum("reward_amount", filter=Q(status="credited", is_credited=True)),
            pending_amount=Sum("reward_amount", filter=Q(status__in=["pending", "eligible"])),
        )
        stats["credited_amount"] = str(stats["credited_amount"] or "0.00")
        stats["pending_amount"] = str(stats["pending_amount"] or "0.00")
        stats["outstanding_reconciliations"] = ReferralReconciliation.objects.filter(resolved_at__isnull=True).count()
        return Response(stats)


class RewardRowSerializer(serializers.ModelSerializer):
    referrer_name = serializers.CharField(source="referrer.full_name", read_only=True)
    customer_name = serializers.CharField(source="referred_user.full_name", read_only=True)
    code = serializers.CharField(source="referral_code.code", read_only=True)
    qualifying_order_number = serializers.CharField(source="qualifying_order.order_number", read_only=True, allow_null=True)
    registration_date = serializers.DateTimeField(source="referred_user.created_at", read_only=True)

    class Meta:
        model = ReferralReward
        fields = ["id", "referrer_name", "customer_name", "code", "created_at", "registration_date", "qualifying_order_number",
                  "reward_amount", "minimum_order_amount", "status", "eligible_at", "credited_at"]
        read_only_fields = fields


class ReferralFilters(serializers.Serializer):
    search = serializers.CharField(required=False, allow_blank=True, max_length=150)
    status = serializers.ChoiceField(choices=ReferralReward.Status.choices, required=False)
    date_from = serializers.DateField(required=False)
    date_to = serializers.DateField(required=False)
    sort = serializers.ChoiceField(choices=["newest", "oldest", "status", "amount_desc", "amount_asc"], required=False)

    def validate(self, attrs):
        if attrs.get("date_from") and attrs.get("date_to") and attrs["date_from"] > attrs["date_to"]:
            raise serializers.ValidationError("The end date must follow the start date.")
        return attrs


def reward_queryset():
    return ReferralReward.objects.select_related("referrer", "referred_user", "referral_code", "qualifying_order")


class ReferralListView(ReferralAdminView):
    def get(self, request):
        filters = ReferralFilters(data=request.query_params)
        filters.is_valid(raise_exception=True)
        values = filters.validated_data
        qs = reward_queryset()
        if term := values.get("search"):
            match = Q(referrer__full_name__icontains=term) | Q(referred_user__full_name__icontains=term) | Q(referral_code__code__icontains=term)
            if order_number := re.fullmatch(r"(?:ZIV-)?0*([1-9]\d{0,17})", term, re.IGNORECASE):
                match |= Q(qualifying_order_id=int(order_number.group(1)))
            qs = qs.filter(match)
        if values.get("status"):
            qs = qs.filter(status=values["status"])
        if values.get("date_from"):
            qs = qs.filter(referred_user__created_at__date__gte=values["date_from"])
        if values.get("date_to"):
            qs = qs.filter(referred_user__created_at__date__lte=values["date_to"])
        ordering = {"newest": ("-created_at", "-id"), "oldest": ("created_at", "id"),
                    "status": ("status", "-id"), "amount_desc": ("-reward_amount", "-id"),
                    "amount_asc": ("reward_amount", "id")}
        qs = qs.order_by(*ordering[values.get("sort", "newest")])
        paginator = ReferralPagePagination()
        page = paginator.paginate_queryset(qs, request, view=self)
        return paginator.get_paginated_response(RewardRowSerializer(page, many=True).data)


class ReferralDetailView(ReferralAdminView):
    def get(self, request, pk):
        reward = get_object_or_404(reward_queryset(), pk=pk)
        order = reward.qualifying_order
        if not order:
            # Show the first qualifying delivered purchase, or the latest delivered candidate.
            for candidate in Order.objects.filter(user=reward.referred_user, order_status="delivered").order_by("created_at", "id"):
                order = candidate
                if evaluate_purchase(candidate, reward.minimum_order_amount).eligible:
                    break
        result = evaluate_purchase(order, reward.minimum_order_amount) if order else None
        account_reason = ""
        try:
            _validate_customer(reward.referrer, role="Referrer")
            _validate_customer(reward.referred_user, role="Referred customer")
            if reward.referral_code.user_id != reward.referrer_id:
                raise ReferralError("Referral code ownership requires review.")
            if not (PendingReferral.objects.filter(referred_user_id=reward.referred_user_id, status="finalized").exists()
                    or OTPVerification.objects.filter(user_id=reward.referred_user_id, purpose="registration", is_verified=True).exists()):
                raise ReferralError("Customer verification requires review.")
        except ReferralError as exc:
            account_reason = str(exc)
        reason = (reward.ineligibility_reason or "Referral marked ineligible; no reason recorded.") if reward.status == "ineligible" else (
            account_reason or (result.reason if result else "No delivered purchase yet."))
        data = dict(RewardRowSerializer(reward).data)
        data.update({"wallet_transaction_reference": reward.wallet_transaction_reference,
                     "eligibility_reason": reason,
                     "purchase_eligible": bool(result and result.eligible),
                     "reward_eligible": bool(result and result.eligible and not account_reason and reward.status in ("pending", "eligible")),
                     "candidate_eligibility_at": result.eligible_at if result else None,
                     "automatic_credit_enabled": settings.REFERRAL_AUTO_CREDIT_ENABLED,
                     "candidate_order_number": order.order_number if order else None,
                     "return_deadline": get_return_window(order).deadline if order else None,
                     "retained_amount": str(result.retained_amount) if result and result.retained_amount is not None else None})
        if order:
            payments = list(order.payments.all())
            total, _, _ = get_verified_order_payment_totals(order, payments)
            data["payment"] = {"verified_total": str(total), "order_total": str(order.final_amount),
                               "records": [{"method": p.payment_method, "status": p.payment_status,
                                            "amount": str(p.amount), "paid_at": p.paid_at} for p in payments]}
        else:
            data["payment"] = None
        case = ReferralReconciliation.objects.filter(reward=reward).first()
        data["reconciliation"] = reconciliation_data(case) if case else None
        return Response(data)


def reconciliation_data(case):
    return {"id": case.pk, "reward_id": case.reward_id, "reason": case.reason,
            "retained_amount": str(case.retained_amount) if case.retained_amount is not None else None,
            "detected_at": case.detected_at, "resolved_at": case.resolved_at,
            "resolution_note": case.resolution_note,
            "reviewed_by": case.reviewed_by.full_name if case.reviewed_by_id else None}


class ReconciliationListView(ReferralAdminView):
    def get(self, request):
        state = request.query_params.get("state", "open")
        if state not in ("open", "resolved", "all"):
            raise serializers.ValidationError({"state": "Choose open, resolved or all."})
        qs = ReferralReconciliation.objects.select_related("reviewed_by").order_by("-detected_at", "-id")
        if state != "all":
            qs = qs.filter(resolved_at__isnull=state == "open")
        paginator = ReferralPagePagination()
        page = paginator.paginate_queryset(qs, request, view=self)
        return paginator.get_paginated_response([reconciliation_data(case) for case in page])


class ResolutionSerializer(serializers.Serializer):
    resolution_note = serializers.CharField(max_length=4000, trim_whitespace=True, allow_blank=False)


class ReconciliationResolveView(ReferralAdminView):
    @transaction.atomic
    def post(self, request, pk):
        serializer = ResolutionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        case = get_object_or_404(ReferralReconciliation.objects.select_for_update(), pk=pk)
        if case.resolved_at:
            return Response({"detail": "This case has already been resolved."}, status=409)
        case.resolution_note = serializer.validated_data["resolution_note"]
        case.resolved_at = timezone.now()
        case.reviewed_by = request.user
        case.save(update_fields=["resolution_note", "resolved_at", "reviewed_by"])
        return Response(reconciliation_data(case))
