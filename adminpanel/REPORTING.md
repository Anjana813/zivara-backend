# Admin dashboard reporting

GET /api/adminpanel/dashboard/overview/ requires an authenticated, active,
unblocked administrator. No writes or schema changes are made.

## Date parameters

Default `period=all`. Other values are `today`, `last_7_days`,
`last_30_days`, `month`, `year` and `custom`. Custom requires ISO
`start_date` and `end_date`, both inclusive. Presets include today.
Dates use Asia/Kolkata midnight boundaries, with the next midnight excluded.
Invalid ranges return HTTP 400.

## Metric definitions

* Verified tender: a positive Payment with paid_at and a settled or refund
  lifecycle status (paid, partially_refunded, refunded, refund_pending or
  refund_failed). COD additionally requires collection reference, timestamp
  and collector. Online requires a matching captured GatewayPaymentAttempt
  for the payment ID and amount, or the historical verification policy below.
  Wallet requires order-payment debit ledger
  amounts for the order's owner covering the wallet tender total.
* Gross verified payments: sum of verified tender amounts with paid_at in
  range. Each Payment contributes once; wallet debits and gateway attempts
  are evidence only. External collections = COD + Online; wallet-funded
  sales = Wallet. Neither reservations nor referral credits are sales.
* Successful refunds: successful RefundAttempt amounts by completed_at plus
  order-linked wallet credits for return_refund, cancellation_refund or
  payment_reversal by ledger created_at. Refund batches and portions are
  not added again. Legacy fully refunded online payments with a gateway
  refund ID and no successful attempt are included only in all-time totals,
  because Payment has no refund completion timestamp. Their amount is
  separately flagged for reconciliation. Net sales collections = gross
  verified payments minus successful refunds. This is not profit or external
  cash flow. A period may be negative when older orders are refunded.
* Pending refunds: current processing attempts, processing wallet portions
  and verified legacy online refund_pending payments without attempts.
  Uncertain refunds: current uncertain attempts and wallet portions. These
  snapshots are not deducted from net collections.
* Pending COD: sum pending COD amounts on non-cancelled orders created in
  range. It is an expected collection, not collected cash.
* Merchandise subtotal, coupon discounts, shipping charges and tax:
  sums of the saved Order fields for non-cancelled orders created in range
  whose verified tender total equals final_amount. These booked snapshots
  include returned orders and do not subtract returns. They use order dates,
  unlike collection and refund events.
* Order counts: distinct Order rows created in range, grouped by status.
* Customer total, active and blocked: current non-admin, non-staff,
  non-superuser accounts. Active means is_active and not blocked. New means
  those customers created in range.
* Product counts: current non-deleted products, grouped by is_active.
  Stock alerts count active variants of non-deleted products. Available =
  max(0, stock minus the sum of reserved_quantity_delta). Low means
  0 < available <= variant threshold; out of stock means available = 0.
* Incomplete payment evidence: orders created in range with a payment in
  a settled/refund lifecycle status whose verified tender total does not
  equal the saved final amount. These require investigation.

## Historical online compatibility

Migration `payments.0007_gatewaypaymentattempt` introduced the capture ledger
without backfilling it. A paid status, timestamp or payment ID alone does not
prove capture. For settled online payments created and paid before that
migration's recorded application time, with no attempt, the overview may
perform a read-only Razorpay payment fetch. The returned payment ID, order ID,
INR currency and amount in paise must match, `captured` must be true, and the
status must be captured or refunded. No ledger or payment record is created
or changed. Modern payments still require a matching captured attempt.
Missing migration history, unavailable credentials, gateway errors or mismatched
evidence do not establish capture.

At most 20 historical lookups are attempted per request, with a five-second
start budget and a three-second request timeout. Records beyond the budget
remain unreconciled. Large historical datasets need an offline, independently
audited reconciliation process before relying on complete totals. The overview
does not store fetched evidence, so gateway availability affects these figures.

`reconciliation.unreconciled_historical.online_payment_amount` is the recorded
online tender amount lacking verified capture, by paid date (undated amounts
appear only for all time). `orders` counts affected orders across all time.
Associated gateway and wallet refunds are order-linked amounts in the selected
refund-event window, held outside successful refunds and net collections while
the historical online tender is unresolved. They are not necessarily refunds
of the online portion of a mixed payment. Wallet credits remain the canonical
wallet refund records; refund batches and portions are not added again. Review
the original gateway capture and refund evidence before resolving these cases.
Verified historical payments retain their original paid dates and amounts.

Historical records without the required evidence cannot be treated as
verified. Undated legacy refunds cannot be assigned to a specific period.
The overview does not infer gateway fees, profit, or category history.

## Sales analytics

`GET /api/adminpanel/dashboard/analytics/` uses the same admin permissions,
period parameters, payment evidence and refund definitions as the overview.
Optional `group_by=daily|weekly|monthly` defaults to monthly for all/year and
daily otherwise. Weeks start Monday in Asia/Kolkata. Buckets include zero
values between the requested boundaries, or between the first and last event
for all time. Requests exceeding 3,660 buckets must use a coarser grouping.

```json
{
  "group_by": "daily",
  "trends": [
    {"date": "2026-12-17", "gross_collections": "100.00",
     "successful_refunds": "20.00", "net_collections": "80.00",
     "orders": 1, "new_customers": 0}
  ],
  "undated_refunds": "0.00"
}
```

The response also includes `range`, `financial`, `order_status_distribution`,
`payment_method_distribution`, `best_selling_products`,
`top_selling_categories`, `recent_orders`, `low_stock_products` and
`reconciliation`. Financial and status totals follow the overview exactly.
Undated legacy gateway refunds enter all-time financial totals but cannot be
placed in a chart bucket. Subtract `undated_refunds` from the sum of chart
net collections to reconcile to the overview. Pending and uncertain refunds
are shown in financial snapshots and never deducted from chart collections.
Historical capture lookups follow the overview policy and run once per
analytics request. Unverified historical amounts remain in reconciliation.

Product/category rankings use orders created in the selected period with
verified tenders equal to the saved final amount, excluding cancellations.
Rankings sort by net merchandise sales, then ID. Units sold and gross sales
use saved order items across all variants. Gross sales are before coupons;
discounts are allocated cumulatively in paise by item ID across the saved
merchandise subtotal. Net merchandise sales deduct allocated discounts and
the proportional value of inspected returned quantities. Shipping and tax
are excluded. Exchanges remove inspected original units; replacements do not
create additional sales. Returns reflect current inspection state for the
order cohort, regardless of return date. Rejected/cancelled requests do not
reduce sales. Inconsistent item totals or quantities are omitted and counted
in `invalid_merchandise_orders`. Product names, images and category assignments
use the current catalog because order items do not snapshot category history.

Recent orders are the latest five in the selected order-date range and
include payment records separately for mixed methods. Low-stock variants
are a current inventory snapshot with 0 < available <= threshold, independent
of the selected period. Image values are stored media paths, or null.

## Sales report

`GET /api/adminpanel/sales-report/` is read-only and requires an active,
unblocked administrator. No new tables are required.

Parameters:

* `period=today|last_7_days|last_30_days|month|year|all|custom` (default all).
  Custom requires inclusive ISO `start_date` and `end_date`. Boundaries use
  Asia/Kolkata, as in the overview.
* `order_status` accepts an Order status; `payment_method=cod|online|wallet|mixed`
  and `payment_status` accepts a Payment status or `mixed`. These match any
  recorded payment on the order. Mixed means multiple distinct recorded values.
* `search` matches the generated order number or customer name.
* `sort=date_desc|date_asc|amount_desc|amount_asc` defaults to date_desc.
  Amount means saved final order amount. `page` starts at 1; `page_size`
  defaults to 10 and must be between 1 and 50.

The response uses standard page-number fields `count`, `next`, `previous`
and `results`, plus `range`, `basis`, `summary` and `reconciliation`.
The count and rows use order creation date. Each row shows lifetime verified
collections and reportable successful refunds for that order, with the saved
coupon code and amounts. Mixed tenders are grouped into one order. A row's
net collected amount is verified paid minus reportable successful refunds,
including negative values where applicable.

The summary uses the same formulas as the dashboard. Order dimensions
(status, method, payment status and search) restrict the order population for
both rows and summary. Collections use payment paid_at, refunds use successful
refund completion or wallet credit timestamps, and booked merchandise,
discount, shipping and tax use order creation dates for fully verified,
non-cancelled orders. Thus a period summary need not equal the sum of the
displayed order-date rows. Total orders counts all matching orders, including
unpaid and cancelled orders. Pending and uncertain refunds are current
snapshots, never deducted from net collections. Pending COD uses order date.
Wallet-funded sales are separate from external collections. Historical
capture verification and reconciliation follow the overview policy above;
undated legacy refunds enter all-time totals only. Historical verification
runs once per request and is subject to the documented lookup budget.

Example response (abbreviated):

```json
{
  "count": 1, "next": null, "previous": null,
  "range": {"period": "all", "timezone": "Asia/Kolkata", "start_date": null, "end_date": null},
  "summary": {"total_orders": 1, "gross_verified_payments": "100.00",
              "successful_refunds": "20.00", "net_sales_collections": "80.00"},
  "results": [{"order_id": 1, "order_number": "ZIV-00000001",
               "verified_paid_amount": "100.00", "successful_refund_amount": "20.00",
               "net_collected_amount": "80.00"}],
  "reconciliation": {"orders_with_incomplete_payment_evidence": 0}
}
```

### Downloads

`GET /api/adminpanel/sales-report/export/pdf/` and
`GET /api/adminpanel/sales-report/export/excel/` require an unblocked
administrator. They accept the report filters and sorting above. Pagination
parameters are validated but do not limit exported rows. PDF exports are
limited to 1,000 orders and Excel exports to 5,000; narrow the filters if
the limit is exceeded. Requests fail explicitly rather than truncating data.
Files are generated read-only using the same payment verification, event-date
summary and order-date records as the report. Historical verification remains
subject to the overview lookup budget. Exports can contain reconciliation
warnings and negative net amounts.

Excel monetary cells are numeric, and untrusted text is escaped to prevent
spreadsheet formula execution. Both formats include the saved order amounts,
coupon, shipping, tax, payment breakdown and report reconciliation information.
