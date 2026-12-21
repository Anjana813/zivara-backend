"""Read-only order-cohort sales rows and shared event-date financial totals."""
from django.db.models import (
    CharField, Count, Exists, OuterRef, Q, Sum, Value,
)
from django.db.models.functions import Cast, Concat, Greatest, Length, LPad
from rest_framework import serializers
from rest_framework.pagination import PageNumberPagination

from orders.models import Order, OrderItem
from payments.models import Payment
from .reporting import (
    SETTLED, ZERO, dashboard_overview, in_window, money, reporting_payment_context,
    reporting_refund_events, reporting_window,
)


class SalesReportParameters(serializers.Serializer):
    period = serializers.ChoiceField(choices=("today", "last_7_days", "last_30_days", "month", "year", "all", "custom"), default="all")
    start_date = serializers.CharField(required=False, max_length=10)
    end_date = serializers.CharField(required=False, max_length=10)
    order_status = serializers.ChoiceField(choices=[key for key, _ in Order.ORDER_STATUS], required=False)
    payment_method = serializers.ChoiceField(choices=("cod", "online", "wallet", "mixed"), required=False)
    payment_status = serializers.ChoiceField(choices=[key for key, _ in Payment.PAYMENT_STATUS] + ["mixed"], required=False)
    search = serializers.CharField(required=False, max_length=100, allow_blank=True, trim_whitespace=True)
    sort = serializers.ChoiceField(choices=("date_desc", "date_asc", "amount_desc", "amount_asc"), default="date_desc")
    page = serializers.IntegerField(min_value=1, max_value=1000000, default=1)
    page_size = serializers.IntegerField(min_value=1, max_value=50, default=10)

    def validate(self, attrs):
        reporting_window(attrs)
        return attrs


class SalesReportPagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = "page_size"
    max_page_size = 50


def report_order_scope(params):
    orders = Order.objects.all()
    if params.get("order_status"):
        orders = orders.filter(order_status=params["order_status"])
    for param, field in (("payment_method", "payment_method"), ("payment_status", "payment_status")):
        value = params.get(param)
        if not value:
            continue
        related = Payment.objects.filter(order_id=OuterRef("pk"))
        if value == "mixed":
            related = related.exclude(**{field + "__isnull": True}).order_by().values("order_id").annotate(
                distinct_values=Count(field, distinct=True)
            ).filter(distinct_values__gt=1)
        else:
            actual = {"cod": "COD", "online": "Online", "wallet": "Wallet"}.get(value, value) if param == "payment_method" else value
            related = related.filter(**{field: actual})
        orders = orders.filter(Exists(related))
    if params.get("search"):
        term = params["search"]
        pk_text = Cast("pk", CharField())
        orders = orders.annotate(report_number=Concat(
            Value("ZIV-"), LPad(pk_text, Greatest(Value(8), Length(pk_text)), Value("0"))
        )).filter(Q(report_number__icontains=term) | Q(user__full_name__icontains=term))
    return orders


def totals_by_order(queryset, field, order_field, ids):
    return {
        row[order_field]: row["total"] or ZERO
        for row in queryset.filter(**{order_field + "__in": ids}).order_by().values(order_field).annotate(total=Sum(field))
    }


def sales_rows(orders, context):
    """Aggregate each independent ledger once per page without joining ledgers."""
    orders = list(orders)
    if not orders:
        return []
    ids = [order.pk for order in orders]
    payments, unresolved = context
    attempts, credits, legacy, _, _ = reporting_refund_events(payments, unresolved)
    paid = totals_by_order(payments, "amount", "order_id", ids)
    gateway = totals_by_order(attempts, "amount", "payment__order_id", ids)
    wallet = totals_by_order(credits, "amount", "order_id", ids)
    old_refunds = totals_by_order(legacy, "amount", "order_id", ids)
    quantities = totals_by_order(OrderItem.objects.all(), "quantity", "order_id", ids)
    methods = {}
    for row in Payment.objects.filter(order_id__in=ids).order_by("id").values("order_id", "payment_method", "payment_status", "amount"):
        methods.setdefault(row["order_id"], []).append({"method": row["payment_method"], "status": row["payment_status"],
                                                      "amount": money(row["amount"])})
    held = set(unresolved.filter(order_id__in=ids).values_list("order_id", flat=True))
    result = []
    for order in orders:
        tenders = methods.get(order.pk, [])
        names = {p["method"] for p in tenders if p["method"]}
        statuses = {p["status"] for p in tenders}
        refund = gateway.get(order.pk, ZERO) + wallet.get(order.pk, ZERO) + old_refunds.get(order.pk, ZERO)
        verified = paid.get(order.pk, ZERO)
        result.append({
            "order_id": order.pk, "order_number": order.order_number,
            "order_date": order.created_at.isoformat(), "customer_name": order.user.full_name,
            "product_quantity": quantities.get(order.pk, 0),
            "merchandise_subtotal": money(order.total_amount), "coupon_code": order.coupon_code_snapshot or None,
            "coupon_discount": money(order.coupon_discount), "shipping_charge": money(order.shipping_charge),
            "tax_amount": money(order.tax_amount), "final_amount": money(order.final_amount),
            "payment_method": next(iter(names)) if len(names) == 1 else "Mixed" if names else None,
            "payment_status": next(iter(statuses)) if len(statuses) == 1 else "mixed" if statuses else None,
            "payment_breakdown": tenders, "verified_paid_amount": money(verified),
            "successful_refund_amount": money(refund), "net_collected_amount": money(verified - refund),
            "order_status": order.order_status,
            "requires_reconciliation": order.pk in held or refund > verified or (bool(tenders) and
                any(p["status"] in SETTLED for p in tenders) and verified != order.final_amount),
        })
    return result


def sales_summary(params, scope, context, *, now=None):
    overview = dashboard_overview(params, now=now, payment_context=context, order_scope=scope)
    f = overview["financial"]
    return {
        "range": overview["range"],
        "basis": {**overview["basis"], "records": "order_created_at_with_lifetime_collections_and_refunds",
                  "filters": "order_dimensions_applied_to_rows_and_summary"},
        "summary": {
            "total_orders": overview["orders"]["total"],
            "gross_merchandise_subtotal": f["merchandise_subtotal"],
            **{key: f[key] for key in (
                "gross_verified_payments", "coupon_discounts", "shipping_charges", "tax_amount", "payment_method_breakdown",
                "successful_refunds", "pending_refunds", "uncertain_refunds", "net_sales_collections",
                "pending_cod_collections", "external_collections", "wallet_funded_sales",
            )},
        },
        "reconciliation": overview["reconciliation"],
    }


def ordered_sales_records(params, scope, *, now=None):
    _, start, stop = reporting_window(params, now=now)
    ordering = {
        "date_desc": ("-created_at", "-pk"), "date_asc": ("created_at", "pk"),
        "amount_desc": ("-final_amount", "-pk"), "amount_asc": ("final_amount", "pk"),
    }
    return in_window(scope, "created_at", start, stop).select_related("user").order_by(*ordering[params["sort"]])


def parse_sales_parameters(query):
    from rest_framework.exceptions import ValidationError
    serializer = SalesReportParameters(data=query)
    unknown = set(query) - set(serializer.fields)
    repeated = [key for key in query if len(query.getlist(key)) != 1]
    if unknown or repeated:
        raise ValidationError({"query": "Unknown or repeated query parameters."})
    serializer.is_valid(raise_exception=True)
    return serializer.validated_data
