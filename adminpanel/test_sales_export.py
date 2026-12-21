from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO
import re
from unittest.mock import patch
from uuid import uuid4

from django.test import SimpleTestCase
from openpyxl import load_workbook
from rest_framework.test import APITestCase

from accounts.models import User
from orders.models import Order, ReturnRequest
from payments.models import GatewayPaymentAttempt, Payment, RefundAttempt
from payments.test_support import record_test_capture
from wallet.models import Wallet, WalletTransaction
from .sales_export import SUMMARY_LABELS, excel_report, pdf_report


def example_summary():
    return {
        "range": {"period": "all", "start_date": None, "end_date": None},
        "summary": {**{key: "0.00" for key in SUMMARY_LABELS}, "total_orders": 1,
                    "net_sales_collections": "-20.00", "payment_method_breakdown": {"Online": "10.00"}},
        "reconciliation": {"orders_with_incomplete_payment_evidence": 1},
    }


def example_row():
    return {
        "order_id": 1, "order_number": "ZIV-00000001", "order_date": "2026-12-17T10:00:00+00:00",
        "customer_name": '=HYPERLINK("https://example.test")', "product_quantity": 2,
        "merchandise_subtotal": "100.00", "coupon_code": "SAVE", "coupon_discount": "5.00",
        "shipping_charge": "10.00", "tax_amount": "2.00", "final_amount": "107.00",
        "payment_method": "Mixed", "payment_status": "paid",
        "payment_breakdown": [{"method": "Online", "status": "paid", "amount": "10.00"}],
        "verified_paid_amount": "10.00", "successful_refund_amount": "30.00",
        "net_collected_amount": "-20.00", "order_status": "delivered", "requires_reconciliation": True,
    }


class ExportRenderingTests(SimpleTestCase):
    def test_excel_numeric_and_formula_safety(self):
        output = BytesIO()
        excel_report(output, example_summary(), {"period": "all"}, [example_row()], datetime.now(timezone.utc))
        output.seek(0)
        workbook = load_workbook(output)
        self.assertEqual(workbook.sheetnames, ["Summary", "Sales Records"])
        sheet = workbook["Sales Records"]
        headers = {cell.value: cell.column for cell in sheet[1]}
        customer = sheet.cell(2, headers["Customer"])
        self.assertEqual(customer.data_type, "s")
        self.assertTrue(customer.value.startswith("'="))
        amount = sheet.cell(2, headers["Net collected"])
        self.assertEqual(amount.value, -20)
        self.assertEqual(amount.data_type, "n")
        self.assertEqual(sheet.freeze_panes, "B2")
        self.assertTrue(sheet.auto_filter.ref.endswith("2"))

    def test_pdf_paginates_and_empty_exports_render(self):
        output = BytesIO()
        pdf_report(output, example_summary(), {}, (example_row() for _ in range(55)), datetime.now(timezone.utc))
        self.assertTrue(output.getvalue().startswith(b"%PDF-"))
        self.assertGreater(len(re.findall(rb"/Type\s*/Page\b", output.getvalue())), 1)
        for render in (pdf_report, excel_report):
            output = BytesIO()
            render(output, example_summary(), {}, [], datetime.now(timezone.utc))
            self.assertGreater(len(output.getvalue()), 100)


class SalesExportTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(email="export-admin@example.test", full_name="Admin", is_admin=True)
        self.customer = User.objects.create_user(email="export-customer@example.test", full_name="=Anika")
        self.client.force_authenticate(self.admin)
        self.now = datetime.now(timezone.utc)

    def order(self, amount):
        return Order.objects.create(user=self.customer, total_amount=amount, final_amount=amount, order_status="delivered")

    def fetch(self, kind, **params):
        return self.client.get(f"/api/adminpanel/sales-report/export/{kind}/", params)

    def test_access_validation_and_empty_downloads(self):
        self.client.force_authenticate(None)
        self.assertIn(self.fetch("pdf").status_code, (401, 403))
        self.client.force_authenticate(self.customer)
        self.assertEqual(self.fetch("excel").status_code, 403)
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.fetch("pdf", sort="invalid").status_code, 400)
        for kind, content_type, extension in (
            ("pdf", "application/pdf", "pdf"),
            ("excel", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "xlsx"),
        ):
            response = self.fetch(kind)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["Content-Type"], content_type)
            self.assertIn("." + extension, response["Content-Disposition"])
            self.assertIn("attachment", response["Content-Disposition"])
            self.assertGreater(len(b"".join(response.streaming_content)), 100)

    def test_filtered_all_rows_and_summary_match_report(self):
        wallet, _ = Wallet.objects.get_or_create(user=self.customer)
        first, second = self.order("100"), self.order("200")
        for order, amount in ((first, "100"), (second, "200")):
            Payment.objects.create(order=order, payment_method="COD", amount=amount, payment_status="paid",
                paid_at=self.now, cash_collection_reference=uuid4().hex, cash_collected_at=self.now,
                cash_collected_by=self.admin)
        WalletTransaction.objects.create(wallet=wallet, order=first, amount="20", transaction_type="credit", purpose="return_refund")
        params = {"period": "all", "search": "Anika", "sort": "amount_desc", "payment_method": "cod"}
        report = self.client.get("/api/adminpanel/sales-report/", {**params, "page_size": 1})
        self.assertEqual(report.status_code, 200)
        response = self.fetch("excel", **params, page_size=1)
        workbook = load_workbook(BytesIO(b"".join(response.streaming_content)))
        records = list(workbook["Sales Records"].values)
        self.assertEqual(len(records), 3)
        self.assertEqual(records[1][0], second.pk)
        summary = dict(workbook["Summary"].values)
        self.assertEqual(Decimal(str(summary["Net sales collections"])), Decimal(report.data["summary"]["net_sales_collections"]))
        self.assertEqual(Decimal(str(summary["Successful refunds"])), Decimal("20"))

    def test_export_limit_is_explicit(self):
        self.order("100")
        with patch.dict("adminpanel.sales_export.EXPORT_LIMITS", {"pdf": 0}):
            self.assertEqual(self.fetch("pdf").status_code, 400)

    @patch("adminpanel.reporting.legacy_capture_cutoff")
    @patch("payments.services.get_razorpay_client")
    def test_historical_mixed_refund_matches_report(self, gateway, cutoff):
        cutoff.return_value = self.now - timedelta(days=1)
        wallet, _ = Wallet.objects.get_or_create(user=self.customer)
        order = self.order("100")
        online = Payment.objects.create(order=order, payment_method="Online", amount="60", payment_status="paid",
            paid_at=self.now - timedelta(days=2), razorpay_payment_id="pay_test", razorpay_order_id="order_test")
        Payment.objects.filter(pk=online.pk).update(created_at=self.now - timedelta(days=2))
        Payment.objects.create(order=order, payment_method="Wallet", amount="40", payment_status="paid", paid_at=self.now)
        WalletTransaction.objects.create(wallet=wallet, order=order, amount="40", transaction_type="debit", purpose="order_payment")
        WalletTransaction.objects.create(wallet=wallet, order=order, amount="25", transaction_type="credit", purpose="return_refund")
        gateway.return_value.payment.fetch.return_value = {
            "id": "pay_test", "order_id": "order_test", "amount": 6000, "currency": "INR",
            "captured": True, "status": "captured",
        }
        response = self.fetch("excel")
        self.assertEqual(response.status_code, 200)
        workbook = load_workbook(BytesIO(b"".join(response.streaming_content)))
        rows = list(workbook["Sales Records"].values)
        headers = rows[0]
        self.assertEqual(Decimal(str(rows[1][headers.index("Verified paid")])), Decimal("100"))
        self.assertEqual(Decimal(str(rows[1][headers.index("Net collected")])), Decimal("75"))
        self.assertEqual(gateway.return_value.payment.fetch.call_count, 1)

    def test_modern_capture_and_refund_are_not_duplicated(self):
        order = self.order("100")
        payment = Payment.objects.create(order=order, payment_method="Online", amount="100",
            payment_status="paid", paid_at=self.now, razorpay_payment_id="pay_modern", razorpay_order_id="order_modern")
        record_test_capture(payment)
        request = ReturnRequest.objects.create(order=order, reason="Test")
        RefundAttempt.objects.create(payment=payment, return_request=request, amount="30", status="successful",
            completed_at=self.now, receipt=uuid4().hex[:30], operation_reference=uuid4())
        response = self.fetch("excel")
        self.assertEqual(response.status_code, 200)
        workbook = load_workbook(BytesIO(b"".join(response.streaming_content)))
        rows = list(workbook["Sales Records"].values)
        self.assertEqual(Decimal(str(rows[1][rows[0].index("Successful refund")])), Decimal("30"))
        self.assertEqual(Decimal(str(rows[1][rows[0].index("Net collected")])), Decimal("70"))
