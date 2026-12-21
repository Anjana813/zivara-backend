from decimal import Decimal

from django.db.models import Count, Q, Sum, F, OuterRef, Subquery, Value, DecimalField
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from rest_framework import generics, serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import IsAdminUser
from accounts.models import User
from .models import Wallet, WalletReservation, WalletTransaction
from .services import get_available_balance, get_or_create_wallet


class WalletPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 100


class WalletTransactionSerializer(serializers.ModelSerializer):
    order_number = serializers.CharField(source="order.order_number", read_only=True, allow_null=True)
    transaction_reference = serializers.CharField(source="operation_reference", read_only=True)

    class Meta:
        model = WalletTransaction
        fields = ["id", "transaction_reference", "transaction_type", "purpose", "amount", "balance_after", "description", "order", "order_number", "created_at"]


class CustomerWalletView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        if not user.is_active or getattr(user, "is_blocked", False) or user.is_admin or user.is_staff or user.is_superuser:
            raise PermissionDenied("Customer wallet access is not available for this account.")
        wallet = get_or_create_wallet(user)
        totals = wallet.transactions.aggregate(
            credits=Sum("amount", filter=Q(transaction_type="credit")),
            debits=Sum("amount", filter=Q(transaction_type="debit")),
        )
        reserved = WalletReservation.objects.filter(wallet=wallet, status="reserved").aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
        return Response({"id": wallet.pk, "balance": str(wallet.balance), "available_balance": str(get_available_balance(wallet)),
            "reserved_balance": str(reserved), "total_credits": str(totals["credits"] or 0),
            "total_debits": str(totals["debits"] or 0)})


class CustomerWalletTransactionListView(generics.ListAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = WalletTransactionSerializer
    pagination_class = WalletPagination

    def get_queryset(self):
        user = self.request.user
        if not user.is_active or getattr(user, "is_blocked", False) or user.is_admin or user.is_staff or user.is_superuser:
            raise PermissionDenied("Customer wallet access is not available for this account.")
        wallet = get_or_create_wallet(user)
        queryset = WalletTransaction.objects.filter(wallet=wallet).select_related("order")
        transaction_type = self.request.query_params.get("type", "all").lower()
        if transaction_type not in ("all", "credit", "debit"):
            raise serializers.ValidationError({"type": "Use all, credit or debit."})
        if transaction_type != "all":
            queryset = queryset.filter(transaction_type=transaction_type)
        return queryset.order_by("-created_at", "-id")


class AdminWalletListView(generics.ListAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = serializers.Serializer
    pagination_class = WalletPagination

    @staticmethod
    def customer_wallets():
        return Wallet.objects.filter(
            user__is_staff=False,
            user__is_superuser=False,
            user__is_admin=False,
        )

    def get_queryset(self):
        latest = WalletTransaction.objects.filter(wallet_id=OuterRef("pk")).order_by("-created_at", "-id").values("created_at")[:1]
        queryset = self.customer_wallets().select_related("user").annotate(last_transaction_at=Subquery(latest),
            reserved_amount=Coalesce(Sum("reservations__amount", filter=Q(reservations__status="reserved")), Value(Decimal("0.00")), output_field=DecimalField(max_digits=10, decimal_places=2)))
        search = self.request.query_params.get("search", "").strip()
        if search:
            queryset = queryset.filter(Q(user__full_name__icontains=search) | Q(user__email__icontains=search) | Q(user__phone__icontains=search))
        sort = self.request.query_params.get("sort", "newest")
        ordering = {"newest": ("-updated_at", "-id"), "oldest": ("updated_at", "id"),
            "balance_desc": ("-balance", "-id"), "balance_asc": ("balance", "id"),
            "transaction_desc": ("-last_transaction_at", "-id"), "transaction_asc": ("last_transaction_at", "id")}
        if sort not in ordering:
            raise serializers.ValidationError({"sort": "Invalid wallet sorting option."})
        return queryset.order_by(*ordering[sort])

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(queryset)
        rows = page if page is not None else queryset
        data = [{"id": w.pk, "customer_name": w.user.full_name, "customer_email": w.user.email,
                 "customer_phone": w.user.phone, "balance": str(w.balance), "reserved_balance": str(w.reserved_amount),
                 "available_balance": str(w.balance - w.reserved_amount), "updated_at": w.updated_at,
                 "last_transaction_at": w.last_transaction_at} for w in rows]
        if page is not None:
            return self.get_paginated_response(data)
        return Response(data)


class AdminWalletStatisticsView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        customer_wallets = AdminWalletListView.customer_wallets()
        totals = customer_wallets.aggregate(wallets=Count("id"), balance=Sum("balance"))
        transactions = WalletTransaction.objects.filter(wallet__in=customer_wallets).aggregate(
            credits=Sum("amount", filter=Q(transaction_type="credit")),
            debits=Sum("amount", filter=Q(transaction_type="debit")))
        reservations = WalletReservation.objects.filter(wallet__in=customer_wallets, status="reserved").aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
        return Response({"wallet_count": totals["wallets"] or 0, "total_balance": str(totals["balance"] or 0),
            "total_credits": str(transactions["credits"] or 0), "total_debits": str(transactions["debits"] or 0),
            "reserved_balance": str(reservations)})


class AdminWalletDetailView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request, wallet_id):
        wallet = get_object_or_404(
            AdminWalletListView.customer_wallets().select_related("user"), pk=wallet_id
        )
        queryset = WalletTransaction.objects.filter(wallet=wallet).select_related("order")
        transaction_type = request.query_params.get("type", "all").lower()
        if transaction_type not in ("all", "credit", "debit"):
            raise serializers.ValidationError({"type": "Use all, credit or debit."})
        if transaction_type != "all":
            queryset = queryset.filter(transaction_type=transaction_type)
        purpose = request.query_params.get("purpose", "")
        if purpose:
            if purpose not in dict(WalletTransaction.PURPOSES):
                raise serializers.ValidationError({"purpose": "Invalid transaction purpose."})
            queryset = queryset.filter(purpose=purpose)
        pager = WalletPagination()
        page = pager.paginate_queryset(queryset.order_by("-created_at", "-id"), request, view=self)
        reserved = WalletReservation.objects.filter(wallet=wallet, status="reserved").aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
        result = {"wallet": {"id": wallet.pk, "customer_name": wallet.user.full_name, "customer_email": wallet.user.email,
            "customer_phone": wallet.user.phone, "balance": str(wallet.balance), "reserved_balance": str(reserved),
            "available_balance": str(wallet.balance-reserved)}, "transactions": WalletTransactionSerializer(page, many=True).data}
        response = {"wallet": result["wallet"], "transactions": result["transactions"]}
        if page is not None:
            response.update({"count": pager.page.paginator.count,
                "next": pager.get_next_link(), "previous": pager.get_previous_link()})
        return Response(response)
