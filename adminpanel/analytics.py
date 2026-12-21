"""Read-only dashboard analytics using the overview's accounting evidence."""
from calendar import monthrange
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal
from itertools import groupby

from django.db.models import Count, DecimalField, F, OuterRef, Subquery, Sum
from django.db.models.functions import TruncDay, TruncWeek, TruncMonth
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from accounts.models import User
from config.public_media import public_reference_url
from orders.models import Order, OrderItem, ReturnItem
from products.models import ProductImage
from .reporting import (
    REPORT_TZ, ZERO, dashboard_overview, in_window, inventory_snapshot, money,
    reporting_payment_context, reporting_refund_events, reporting_window,
)

TRUNC = {"daily": TruncDay, "weekly": TruncWeek, "monthly": TruncMonth}


def bucket_date(day, grouping):
    if grouping == "weekly":
        return day - timedelta(days=day.weekday())
    if grouping == "monthly":
        return day.replace(day=1)
    return day


def next_bucket(day, grouping):
    if grouping == "monthly":
        return day + timedelta(days=monthrange(day.year, day.month)[1])
    return day + timedelta(days=7 if grouping == "weekly" else 1)


def bucket_values(queryset, field, grouping, start, stop, *, amount=False):
    qs = in_window(queryset, field, start, stop).order_by().annotate(
        bucket=TRUNC[grouping](field, tzinfo=REPORT_TZ)
    ).values("bucket")
    rows = qs.annotate(total=Sum("amount")) if amount else qs.annotate(total=Count("pk"))
    return {row["bucket"].date(): row["total"] for row in rows}


def trends(payments, attempts, credits, orders, customers, grouping, start, stop):
    collections = bucket_values(payments, "paid_at", grouping, start, stop, amount=True)
    gateway = bucket_values(attempts, "completed_at", grouping, start, stop, amount=True)
    wallet = bucket_values(credits, "created_at", grouping, start, stop, amount=True)
    order_counts = bucket_values(orders, "created_at", grouping, start, stop)
    customer_counts = bucket_values(customers, "created_at", grouping, start, stop)
    keys = set(collections) | set(gateway) | set(wallet) | set(order_counts) | set(customer_counts)
    if start:
        first = bucket_date(start.date(), grouping)
        last = bucket_date((stop - timedelta(days=1)).date(), grouping)
    elif keys:
        first, last = min(keys), max(keys)
    else:
        return []
    result = []
    day = first
    while day <= last:
        if len(result) >= 3660:
            raise ValidationError({"group_by": "Too many chart periods. Choose a coarser grouping or shorter range."})
        gross = collections.get(day, ZERO)
        refunds = gateway.get(day, ZERO) + wallet.get(day, ZERO)
        result.append({"date": day.isoformat(), "gross_collections": money(gross),
                       "successful_refunds": money(refunds), "net_collections": money(gross - refunds),
                       "orders": order_counts.get(day, 0), "new_customers": customer_counts.get(day, 0)})
        if day == last:
            break
        day = next_bucket(day, grouping)
    return result


def primary_image(product_field):
    return Subquery(ProductImage.objects.filter(product_id=OuterRef(product_field)).order_by(
        "-is_primary", "id"
    ).values("image")[:1])


def merchandise_rankings(booked):
    # Only inspected returns reduce units. Exchange replacements have no new
    # paid OrderItem, so they are not counted as additional merchandise sales.
    returned = {r["order_item_id"]: r["qty"] for r in ReturnItem.objects.filter(
        order_item__order_id__in=booked.values("pk"),
        return_request__inspected_at__isnull=False,
    ).exclude(return_request__status__in=("rejected", "cancelled")).order_by().values(
        "order_item_id"
    ).annotate(qty=Sum("quantity"))}
    items = OrderItem.objects.filter(order_id__in=booked.values("pk")).annotate(
        image=primary_image("variant__product_id")
    ).values("id", "order_id", "quantity", "unit_price", "total_price", "order__total_amount",
             "order__coupon_discount", "variant__product_id", "variant__product__name",
             "variant__product__category_id", "variant__product__category__name", "image").order_by("order_id", "id")
    products, categories = {}, {}
    invalid = booked.filter(items__isnull=True).count()
    for _, group in groupby(items.iterator(), key=lambda row: row["order_id"]):
        rows = list(group)
        subtotal = rows[0]["order__total_amount"]
        discount = rows[0]["order__coupon_discount"]
        if (subtotal <= 0 or not ZERO <= discount <= subtotal
                or sum((r["total_price"] for r in rows), ZERO) != subtotal
                or any(r["quantity"] < 1 or r["unit_price"] < 0
                       or r["unit_price"] * r["quantity"] != r["total_price"]
                       or returned.get(r["id"], 0) > r["quantity"] for r in rows)):
            invalid += 1
            continue
        cumulative = allocated = 0
        for row in rows:
            cumulative += int(row["total_price"] * 100)
            next_allocation = int((subtotal - discount) * 100) * cumulative // int(subtotal * 100)
            item_net_paise = next_allocation - allocated
            allocated = next_allocation
            qty, back = row["quantity"], returned.get(row["id"], 0)
            gross = row["total_price"]
            net_before = Decimal(item_net_paise) / 100
            returned_value = Decimal(item_net_paise * back // qty) / 100
            pid, cid = row["variant__product_id"], row["variant__product__category_id"]
            p = products.setdefault(pid, {"product_id": pid, "product_name": row["variant__product__name"],
                "product_image": public_reference_url(row["image"]), "category_id": cid,
                "category_name": row["variant__product__category__name"], "units_sold": 0,
                "returned_quantity": 0, "net_units_sold": 0, "gross_merchandise_sales": ZERO,
                "allocated_discounts": ZERO, "net_merchandise_sales": ZERO})
            p["units_sold"] += qty
            p["returned_quantity"] += back
            p["net_units_sold"] += qty - back
            p["gross_merchandise_sales"] += gross
            p["allocated_discounts"] += gross - net_before
            p["net_merchandise_sales"] += net_before - returned_value
            c = categories.setdefault(cid, {"category_id": cid, "category_name": row["variant__product__category__name"],
                                            "units_sold": 0, "net_units_sold": 0, "net_merchandise_sales": ZERO})
            c["units_sold"] += qty
            c["net_units_sold"] += qty - back
            c["net_merchandise_sales"] += net_before - returned_value
    def ranked(values, id_field):
        result = sorted(values, key=lambda r: (-r["net_merchandise_sales"], r[id_field]))[:10]
        return [{k: money(v) if isinstance(v, Decimal) else v for k, v in row.items()} for row in result]
    return ranked(products.values(), "product_id"), ranked(categories.values(), "category_id"), invalid


def dashboard_analytics(params, *, now=None):
    now = now or timezone.now()
    period, start, stop = reporting_window(params, now=now)
    grouping = params.get("group_by", "monthly" if period in ("all", "year") else "daily")
    if grouping not in TRUNC:
        raise ValidationError({"group_by": "Choose daily, weekly or monthly."})
    context = reporting_payment_context()
    payments, unresolved = context
    overview = dashboard_overview(params, now=now, payment_context=context)
    attempts, credits, _, _, _ = reporting_refund_events(payments, unresolved)
    orders = Order.objects.all()
    customers = User.objects.filter(is_admin=False, is_staff=False, is_superuser=False)
    verified_total = payments.filter(order_id=OuterRef("pk")).order_by().values("order_id").annotate(
        total=Sum("amount")
    ).values("total")[:1]
    booked = in_window(orders, "created_at", start, stop).annotate(
        verified_total=Subquery(verified_total, output_field=DecimalField(max_digits=20, decimal_places=2))
    ).filter(verified_total=F("final_amount")).exclude(order_status="cancelled")
    products, categories, invalid = merchandise_rankings(booked)
    recent = in_window(orders, "created_at", start, stop).select_related("user").prefetch_related("payments")[:5]
    recent_rows = []
    for order in recent:
        methods = [{"method": p.payment_method, "status": p.payment_status} for p in order.payments.all()]
        method_names = {p["method"] for p in methods if p["method"]}
        statuses = {p["status"] for p in methods}
        recent_rows.append({"order_id": order.pk, "order_number": order.order_number,
                            "customer_name": order.user.full_name, "order_date": order.created_at.isoformat(),
                            "final_amount": money(order.final_amount), "payments": methods,
                            "payment_method": next(iter(method_names)) if len(method_names) == 1 else "Mixed" if method_names else None,
                            "payment_status": next(iter(statuses)) if len(statuses) == 1 else "mixed" if statuses else None,
                            "order_status": order.order_status})
    low = inventory_snapshot().filter(available__gt=0, available__lte=F("low_stock_threshold")).annotate(
        image=primary_image("product_id")
    ).order_by("available", "pk").values("product_id", "product__name", "colour", "available",
                                        "low_stock_threshold", "image")
    low_rows = [{"product_id": r["product_id"], "product_name": r["product__name"], "product_image": public_reference_url(r["image"]),
                 "colour": r["colour"], "available_stock": r["available"], "low_stock_threshold": r["low_stock_threshold"]}
                for r in low]
    return {"range": overview["range"], "group_by": grouping,
            "trends": trends(payments, attempts, credits, orders, customers, grouping, start, stop),
            "financial": overview["financial"], "order_status_distribution": overview["orders"],
            "payment_method_distribution": overview["financial"]["payment_method_breakdown"],
            "best_selling_products": products, "top_selling_categories": categories,
            "recent_orders": recent_rows, "low_stock_products": low_rows,
            "reconciliation": {**overview["reconciliation"], "invalid_merchandise_orders": invalid},
            "undated_refunds": overview["reconciliation"]["undated_legacy_gateway_refund_amount"] if period == "all" else "0.00"}
