from io import BytesIO
from xml.sax.saxutils import escape

from django.utils import timezone

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.enums import TA_CENTER, TA_RIGHT
from reportlab.lib.styles import (
    getSampleStyleSheet,
    ParagraphStyle,
)

from reportlab.platypus import (
    SimpleDocTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
)


# ==========================================
# GENERATE ORDER INVOICE PDF
# ==========================================

def generate_order_invoice(order):

    buffer = BytesIO()

    # ======================================
    # BRAND COLOURS
    # ======================================

    sage_green = colors.HexColor("#526B59")
    cream = colors.HexColor("#F7F5ED")
    dark = colors.HexColor("#303D34")
    border = colors.HexColor("#D9DFD7")

    # ======================================
    # DOCUMENT CONFIGURATION
    # ======================================

    document = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        rightMargin=40,
        leftMargin=40,
        topMargin=40,
        bottomMargin=40,
        title=f"ZIVARA Invoice - {order.order_number}",
        author="ZIVARA",
    )

    elements = []

    styles = getSampleStyleSheet()

    styles.add(ParagraphStyle(
        name="Brand",
        fontName="Times-Roman",
        fontSize=32,
        leading=38,
        alignment=TA_CENTER,
        textColor=dark,
    ))

    styles.add(ParagraphStyle(
        name="Tagline",
        fontSize=9,
        leading=14,
        alignment=TA_CENTER,
        textColor=sage_green,
    ))

    styles.add(ParagraphStyle(
        name="InvoiceTitle",
        fontSize=18,
        leading=24,
        alignment=TA_CENTER,
        textColor=sage_green,
    ))

    styles.add(ParagraphStyle(
        name="InvoiceBody",
        fontSize=10,
        leading=16,
        textColor=dark,
    ))

    styles.add(ParagraphStyle(
        name="InvoiceRight",
        fontSize=10,
        leading=16,
        alignment=TA_RIGHT,
        textColor=dark,
    ))

    def paragraph(value, style="InvoiceBody"):
        return Paragraph(
            escape(str(value or "")),
            styles[style]
        )

    def money(value):
        return f"Rs. {value:,.2f}"

    # ======================================
    # BRAND HEADER
    # ======================================

    elements.append(
        Paragraph("ZIVARA", styles["Brand"])
    )

    elements.append(
        Paragraph(
            "TIMELESS ELEGANCE",
            styles["Tagline"]
        )
    )

    elements.append(Spacer(1, 25))

    elements.append(
        Paragraph(
            "ORDER INVOICE",
            styles["InvoiceTitle"]
        )
    )

    elements.append(Spacer(1, 20))

    # ======================================
    # ORDER INFORMATION
    # ======================================

    payments = list(order.payments.order_by("id"))

    order_date = timezone.localtime(
        order.created_at
    ).strftime("%d %B %Y")

    invoice_details = [

        [
            "Invoice Number",
            f"INV-{order.id:08d}"
        ],

        [
            "Order Number",
            order.order_number
        ],

        [
            "Order Date",
            order_date
        ],

        [
            "Order Status",
            order.order_status.replace(
                "_", " "
            ).title()
        ],

        [
            "Payment Method",
            " + ".join(payment.payment_method for payment in payments)
            if payments else "N/A"
        ],

        [
            "Payment Status",
            " + ".join(payment.payment_status.replace("_", " ").title() for payment in payments)
            if payments else "N/A"
        ],
    ]

    details_table = Table(
        invoice_details,
        colWidths=[155, 360]
    )

    details_table.setStyle(TableStyle([

        ("BACKGROUND", (0, 0), (0, -1), cream),

        ("FONTNAME", (0, 0), (0, -1),
         "Helvetica-Bold"),

        ("FONTSIZE", (0, 0), (-1, -1), 10),

        ("TEXTCOLOR", (0, 0), (-1, -1), dark),

        ("BOTTOMPADDING", (0, 0), (-1, -1), 9),

        ("TOPPADDING", (0, 0), (-1, -1), 9),

        ("GRID", (0, 0), (-1, -1), 0.5, border),

    ]))

    elements.append(details_table)

    elements.append(Spacer(1, 20))

    # ======================================
    # SHIPPING ADDRESS
    # ======================================

    elements.append(
        Paragraph(
            "<b>SHIPPING ADDRESS</b>",
            styles["InvoiceBody"]
        )
    )

    elements.append(Spacer(1, 6))

    address = getattr(
        order,
        "shipping_address",
        None
    )

    if address:

        for value in [
            address.full_name,
            address.mobile,
            address.street_address,
            address.city,
            address.state,
            address.postal_code,
        ]:

            if value:
                elements.append(paragraph(value))

    else:

        elements.append(
            paragraph("Address unavailable")
        )

    elements.append(Spacer(1, 20))

    # ======================================
    # ORDER ITEMS
    # ======================================

    item_data = [
        [
            "Product",
            "Colour",
            "Qty",
            "Unit Price",
            "Total",
        ]
    ]

    for item in order.items.all():

        item_data.append([
            paragraph(item.product_name),

            paragraph(
                item.variant_details or "-"
            ),

            str(item.quantity),

            paragraph(
                money(item.unit_price),
                "InvoiceRight"
            ),

            paragraph(
                money(item.total_price),
                "InvoiceRight"
            ),
        ])

    items_table = Table(
        item_data,
        colWidths=[175, 80, 40, 110, 110],
        repeatRows=1,
    )

    items_table.setStyle(TableStyle([

        ("BACKGROUND", (0, 0), (-1, 0),
         sage_green),

        ("TEXTCOLOR", (0, 0), (-1, 0),
         colors.white),

        ("FONTNAME", (0, 0), (-1, 0),
         "Helvetica-Bold"),

        ("FONTSIZE", (0, 0), (-1, -1), 10),

        ("ALIGN", (2, 1), (2, -1), "CENTER"),

        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),

        ("TOPPADDING", (0, 0), (-1, -1), 12),

        ("BOTTOMPADDING", (0, 0), (-1, -1), 12),

        ("ROWBACKGROUNDS", (0, 1), (-1, -1),
         [colors.white, cream]),

        ("GRID", (0, 0), (-1, -1),
         0.5, border),

    ]))

    elements.append(items_table)

    elements.append(Spacer(1, 20))

    # ======================================
    # ORDER TOTAL
    # ======================================

    wallet_paid = sum((payment.amount for payment in payments if payment.payment_method == "Wallet" and payment.payment_status not in ("pending", "failed", "cancelled")), 0)
    online_paid = sum((payment.amount for payment in payments if payment.payment_method == "Online" and payment.payment_status not in ("pending", "failed", "cancelled")), 0)
    cod_collected = sum((payment.amount for payment in payments if payment.payment_method == "COD" and payment.payment_status in ("paid", "partially_refunded", "refunded")), 0)
    gross_paid = wallet_paid + online_paid + cod_collected

    totals = [

        ["Subtotal", money(order.total_amount)],

        ["Coupon Discount",
         f"{order.coupon_code_snapshot + ' · ' if order.coupon_code_snapshot else ''}- {money(order.coupon_discount)}"],

        ["Shipping Charge",
         money(order.shipping_charge)],

        ["Tax", money(order.tax_amount)],

        ["Grand Total", money(order.final_amount)],

        ["Wallet Paid", money(wallet_paid)],

        ["Razorpay Paid", money(online_paid)],

        ["COD Collected", money(cod_collected)],

        ["Total Paid", money(gross_paid)],

        ["Outstanding", money(max(0, order.final_amount - gross_paid))],

    ]

    totals_table = Table(
        totals,
        colWidths=[150, 140],
        hAlign="RIGHT",
    )

    totals_table.setStyle(TableStyle([

        ("FONTSIZE", (0, 0), (-1, -1), 10),

        ("ALIGN", (1, 0), (1, -1), "RIGHT"),

("TOPPADDING", (0, 0), (-1, -1), 6),
("BOTTOMPADDING", (0, 0), (-1, -1), 6),

        ("BACKGROUND", (0, -1), (-1, -1),
         sage_green),

        ("TEXTCOLOR", (0, -1), (-1, -1),
         colors.white),

        ("FONTNAME", (0, -1), (-1, -1),
         "Helvetica-Bold"),

    ]))

    elements.append(totals_table)

    # ======================================
    # FOOTER
    # ======================================

    elements.append(Spacer(1, 35))

    elements.append(
        Paragraph(
            "Thank you for shopping with ZIVARA!",
            styles["Tagline"]
        )
    )

    elements.append(
        Paragraph(
            "Timeless jewellery for every occasion.",
            styles["Tagline"]
        )
    )

    # ======================================
    # BUILD PDF
    # ======================================

    document.build(elements)

    buffer.seek(0)

    return buffer
