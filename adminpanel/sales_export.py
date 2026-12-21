"""Read-only, bounded PDF and XLSX exports for the sales report."""
from datetime import datetime
from decimal import Decimal
from itertools import islice
from pathlib import Path
from tempfile import SpooledTemporaryFile
from xml.sax.saxutils import escape
import os

from django.utils import timezone
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import LongTable, Paragraph, SimpleDocTemplate, Spacer, TableStyle
from rest_framework.exceptions import ValidationError

from .reporting import REPORT_TZ, reporting_payment_context
from .sales_report import sales_rows, sales_summary

EXPORT_LIMITS = {"pdf": 1000, "excel": 5000}
BATCH_SIZE = 100
SAGE = "526B59"
BEIGE = "F3EFE5"
DARK = "303D34"
MONEY_FORMAT = '"₹" #,##,##0.00;[Red]-"₹" #,##,##0.00'
SUMMARY_LABELS = {
    "total_orders": "Total orders", "gross_merchandise_subtotal": "Gross merchandise subtotal",
    "gross_verified_payments": "Gross verified payments", "coupon_discounts": "Coupon discounts",
    "shipping_charges": "Shipping charges", "tax_amount": "Tax amount",
    "successful_refunds": "Successful refunds", "pending_refunds": "Pending refunds",
    "uncertain_refunds": "Uncertain refunds", "net_sales_collections": "Net sales collections",
    "pending_cod_collections": "Pending COD collections", "external_collections": "External collections",
    "wallet_funded_sales": "Wallet-funded sales",
}
RECORD_COLUMNS = (
    ("Order ID", "order_id", False), ("Order number", "order_number", False),
    ("Order date (IST)", "order_date", False), ("Customer", "customer_name", False),
    ("Quantity", "product_quantity", False), ("Merchandise subtotal", "merchandise_subtotal", True),
    ("Coupon code", "coupon_code", False), ("Discount", "coupon_discount", True),
    ("Shipping", "shipping_charge", True), ("Tax", "tax_amount", True),
    ("Final amount", "final_amount", True), ("Payment method", "payment_method", False),
    ("Payment status", "payment_status", False), ("Recorded payment breakdown", "payment_breakdown", False),
    ("Verified paid", "verified_paid_amount", True), ("Successful refund", "successful_refund_amount", True),
    ("Net collected", "net_collected_amount", True), ("Order status", "order_status", False),
    ("Reconciliation required", "requires_reconciliation", False),
)


def format_money(value):
    return f"INR {Decimal(str(value)):,.2f}"


def local_date(value):
    return datetime.fromisoformat(value).astimezone(REPORT_TZ).strftime("%d %b %Y %H:%M")


def filter_description(params):
    keys = ("period", "start_date", "end_date", "order_status", "payment_method", "payment_status", "search", "sort")
    return " | ".join(f"{key}: {params[key]}" for key in keys if params.get(key))


def flatten(prefix, value):
    if isinstance(value, dict):
        for key, child in value.items():
            yield from flatten(f"{prefix} / {key}" if prefix else key, child)
    else:
        yield prefix, value


def iter_sales_rows(records, context, limit):
    iterator = records.iterator(chunk_size=BATCH_SIZE)
    count = 0
    while batch := list(islice(iterator, BATCH_SIZE)):
        count += len(batch)
        if count > limit:
            raise ValidationError({"detail": "Too many records for this export. Narrow the filters and try again."})
        yield from sales_rows(batch, context)


def safe_text(value):
    text = ILLEGAL_CHARACTERS_RE.sub("", str("" if value is None else value))[:32767]
    if text.lstrip().startswith(("=", "+", "-", "@")) or text.startswith(("\t", "\r", "\n")):
        return "'" + text
    return text


def breakdown_text(rows):
    return "; ".join(f"{p.get('method') or 'Unknown'} / {p.get('status') or 'Unknown'} / {format_money(p['amount'])}" for p in rows)


def excel_report(output, summary, params, rows, now):
    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet("Summary")
    sheet.freeze_panes = "B2"
    sheet.column_dimensions["A"].width = 39
    sheet.column_dimensions["B"].width = 85
    header_fill = PatternFill("solid", fgColor=SAGE)
    header_font = Font(name="Calibri", bold=True, color="FFFFFF")
    def header(ws, values):
        cells = []
        for value in values:
            cell = WriteOnlyCell(ws, value=value)
            cell.fill, cell.font = header_fill, header_font
            cell.alignment = Alignment(vertical="center")
            cells.append(cell)
        ws.append(cells)
    def numeric(ws, value):
        cell = WriteOnlyCell(ws, value=Decimal(str(value)))
        cell.number_format = MONEY_FORMAT
        return cell
    header(sheet, ["ZIVARA Sales Report", "Value"])
    sheet.append(["Reporting period", safe_text(summary["range"]["period"])])
    sheet.append(["Timezone", "Asia/Kolkata"])
    sheet.append(["Start date", safe_text(summary["range"]["start_date"] or "All time")])
    sheet.append(["End date", safe_text(summary["range"]["end_date"] or "All time")])
    sheet.append(["Generated (IST)", now.astimezone(REPORT_TZ).strftime("%Y-%m-%d %H:%M:%S")])
    sheet.append(["Applied filters", safe_text(filter_description(params))])
    sheet.append(["Basis", "Collections/refunds by event date; records by order date with lifetime amounts."])
    for key, title in SUMMARY_LABELS.items():
        value = summary["summary"][key]
        sheet.append([title, value if key == "total_orders" else numeric(sheet, value)])
    for method, amount in summary["summary"]["payment_method_breakdown"].items():
        sheet.append([f"Verified {method}", numeric(sheet, amount)])
    for key, value in flatten("Reconciliation", summary["reconciliation"]):
        sheet.append([safe_text(key), safe_text(value)])
    records = workbook.create_sheet("Sales Records")
    records.freeze_panes = "B2"
    widths = (12, 20, 22, 28, 12, 23, 18, 17, 17, 17, 20, 20, 22, 50, 20, 20, 20, 20, 23)
    for index, width in enumerate(widths, 1):
        records.column_dimensions[get_column_letter(index)].width = width
    header(records, [title for title, _, _ in RECORD_COLUMNS])
    count = 0
    for row in rows:
        values = []
        for _, key, monetary in RECORD_COLUMNS:
            value = row[key]
            if monetary:
                values.append(numeric(records, value))
            elif key == "payment_breakdown":
                values.append(safe_text(breakdown_text(value)))
            elif key == "order_date":
                values.append(local_date(value))
            elif isinstance(value, (int, bool)):
                values.append(value)
            else:
                values.append(safe_text(value))
        records.append(values)
        count += 1
    records.auto_filter.ref = f"A1:{get_column_letter(len(RECORD_COLUMNS))}{count + 1}"
    workbook.save(output)


def pdf_font():
    name = "ZivaraReportSans"
    if name in pdfmetrics.getRegisteredFontNames():
        return name
    paths = [
        Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / "arial.ttf",
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
    ]
    for path in paths:
        if path.is_file():
            try:
                pdfmetrics.registerFont(TTFont(name, str(path)))
                return name
            except Exception:
                continue
    return "Helvetica"


def pdf_report(output, summary, params, rows, now):
    font = pdf_font()
    sage, beige, dark = (colors.HexColor("#" + c) for c in (SAGE, BEIGE, DARK))
    doc = SimpleDocTemplate(output, pagesize=landscape(A4), leftMargin=28, rightMargin=28,
                            topMargin=53, bottomMargin=38, title="ZIVARA Sales Report", author="ZIVARA")
    body = ParagraphStyle("body", fontName=font, fontSize=8, leading=11, textColor=dark,
                          splitLongWords=True, wordWrap="CJK")
    heading = ParagraphStyle("heading", parent=body, fontSize=15, leading=19, textColor=sage, spaceAfter=8)
    def para(text, style=body):
        return Paragraph(escape(str(text if text is not None else "—")).replace("\n", "<br/>"), style)
    def page(canvas, document):
        canvas.saveState()
        canvas.setFillColor(sage)
        canvas.setFont(font, 11)
        canvas.drawString(28, landscape(A4)[1] - 28, "ZIVARA  /  Sales Report")
        canvas.setFont(font, 8)
        canvas.drawRightString(landscape(A4)[0] - 28, 20, f"Page {document.page}")
        canvas.restoreState()
    story = [para("Sales Report", heading), para(f"Generated {now.astimezone(REPORT_TZ):%d %b %Y %H:%M:%S} IST"),
             para(f"Period: {summary['range']['period']} · {summary['range']['start_date'] or 'All time'} — {summary['range']['end_date'] or 'All time'}"),
             para("Filters: " + filter_description(params)),
             para("Summary uses event dates for collections and refunds. Records use order dates and lifetime amounts."),
             Spacer(1, 10)]
    metrics = []
    for key, title in SUMMARY_LABELS.items():
        value = summary["summary"][key]
        metrics.append(f"{title}: {value if key == 'total_orders' else format_money(value)}")
    for method, value in summary["summary"]["payment_method_breakdown"].items():
        metrics.append(f"{method}: {format_money(value)}")
    story.extend([para("Financial summary", heading), para("  |  ".join(metrics)), Spacer(1, 8),
                  para("Reconciliation: " + " | ".join(f"{key}: {value}" for key, value in flatten("", summary["reconciliation"]))),
                  Spacer(1, 12), para("Sales records", heading)])
    table_rows = [[para(t) for t in ("Order / date", "Customer", "Merchandise / charges", "Payment details", "Refund / net", "Status")]]
    for row in rows:
        details = (f"Qty {row['product_quantity']} · Subtotal {format_money(row['merchandise_subtotal'])}\n"
                   f"Coupon {row['coupon_code'] or '—'} · Discount {format_money(row['coupon_discount'])}\n"
                   f"Shipping {format_money(row['shipping_charge'])} · Tax {format_money(row['tax_amount'])}\n"
                   f"Final {format_money(row['final_amount'])}")
        payment = (f"{row['payment_method'] or '—'} / {row['payment_status'] or '—'}\n"
                   f"{breakdown_text(row['payment_breakdown'])}\nVerified {format_money(row['verified_paid_amount'])}")
        table_rows.append([para(f"{row['order_number']}\n{local_date(row['order_date'])}"), para(row["customer_name"]),
                           para(details), para(payment),
                           para(f"Refund {format_money(row['successful_refund_amount'])}\nNet {format_money(row['net_collected_amount'])}"),
                           para(f"{row['order_status']}" + ("\nReview required" if row["requires_reconciliation"] else ""))])
    if len(table_rows) == 1:
        story.append(para("No matching orders."))
    else:
        table = LongTable(table_rows, colWidths=[88, 115, 180, 150, 133, 120], repeatRows=1, splitInRow=1, hAlign="LEFT")
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), beige), ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LINEBELOW", (0, 0), (-1, 0), 0.7, sage), ("LINEBELOW", (0, 1), (-1, -1), 0.3, beige),
            ("LEFTPADDING", (0, 0), (-1, -1), 5), ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ]))
        story.append(table)
    doc.build(story, onFirstPage=page, onLaterPages=page)


def export_report(kind, params, scope, records, *, now):
    context = reporting_payment_context()
    summary = sales_summary(params, scope, context, now=now)
    rows = iter_sales_rows(records, context, EXPORT_LIMITS[kind])
    output = SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode="w+b")
    try:
        (pdf_report if kind == "pdf" else excel_report)(output, summary, params, rows, now)
        output.seek(0)
        return output
    except Exception:
        output.close()
        raise
