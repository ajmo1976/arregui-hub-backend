import io
import logging
import zipfile
from datetime import datetime, date
from typing import Any, Dict, List, Optional
from xml.sax.saxutils import escape as xml_escape

from pypdf import PdfReader, PdfWriter
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import (
    BaseDocTemplate,
    Frame,
    HRFlowable,
    KeepTogether,
    PageTemplate,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from .accounting_pdf_service import (
    _append_asset_to_writer,
    _build_signature_stamp_flowable,
    _esc,
    _fmt_bs,
    _fmt_date,
    _fmt_money,
    _resolve_company_fiscal,
    _safe_filename,
)
from ..models.receivables_models import (
    Customer,
    CustomerCreditLedger,
    SalesInvoice,
    SalesReceipt,
    SalesReceiptBatch,
)

logger = logging.getLogger(__name__)


def _make_styles() -> Dict[str, ParagraphStyle]:
    base = getSampleStyleSheet()
    cell = ParagraphStyle(
        "ARCell",
        parent=base["Normal"],
        fontSize=8,
        leading=10.5,
        textColor=colors.HexColor("#111827"),
    )
    cell_bold = ParagraphStyle("ARCellBold", parent=cell, fontName="Helvetica-Bold")
    cell_right = ParagraphStyle("ARCellRight", parent=cell, alignment=2)
    cell_right_bold = ParagraphStyle("ARCellRightBold", parent=cell_bold, alignment=2)
    cell_center = ParagraphStyle("ARCellCenter", parent=cell, alignment=1)
    title = ParagraphStyle(
        "ARTitle",
        parent=base["Heading1"],
        fontSize=13.5,
        leading=16.5,
        textColor=colors.HexColor("#111827"),
        spaceAfter=2,
    )
    sub = ParagraphStyle(
        "ARSub",
        parent=base["Normal"],
        fontSize=8,
        leading=10.5,
        textColor=colors.HexColor("#4B5563"),
    )
    section = ParagraphStyle(
        "ARSection",
        parent=base["Heading2"],
        fontSize=9,
        leading=11.5,
        textColor=colors.HexColor("#1F2937"),
        spaceBefore=10,
        spaceAfter=4,
    )
    return {
        "cell": cell,
        "cell_bold": cell_bold,
        "cell_right": cell_right,
        "cell_right_bold": cell_right_bold,
        "cell_center": cell_center,
        "title": title,
        "sub": sub,
        "section": section,
    }


def _fmt_rate(val: float) -> str:
    v = float(val or 0.0)
    return f"{v:,.4f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _fmt_ve_num(val: float, decimals: int = 2) -> str:
    v = float(val or 0.0)
    return f"{v:,.{decimals}f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _fmt_qty(val: float) -> str:
    v = float(val or 0.0)
    if v == int(v):
        return str(int(v))
    s = f"{v:.3f}".rstrip("0").rstrip(".")
    return s.replace(".", ",")


IGTF_OBSERVATION_TEXT = (
    "En cumplimiento con la designación de Agentes de Percepción, según Providencia "
    "Administrativa N° SNAT/2022/000013, publicada en G.O. 42.339 del 17/03/2022. "
    "Todo pago recibido en moneda distinta a la de curso legal en el país, o en "
    "criptomonedas o criptoactivos diferentes a los emitidos por la República "
    "Bolivariana de Venezuela, sin mediación de instituciones financieras, generará "
    "un impuesto del 3% por IGTF."
)


# ==============================================================================
# 1. FACTURA DE VENTA PDF — FORMATO FORMA LIBRE (PAPEL PREIMPRESO)
# ==============================================================================
def build_sales_invoice_pdf(
    invoice: SalesInvoice,
    customer: Customer,
    company_fiscal: Optional[Dict[str, Any]] = None,
) -> bytes:
    """
    Genera la Factura de Venta optimizada para impresión sobre papel preimpreso
    Forma Libre (hoja Carta).
    - Respeta margen superior en blanco para el membrete y N° de Control preimpresos.
    - Respeta margen inferior en blanco para el pie de imprenta preimpreso.
    - Omite datos del emisor, N° de control, estado y bloques de firma.
    - Incluye Observaciones legales IGTF (SNAT/2022/000013) y desglose fiscal
      completo en bolívares a tasa BCV, anclados al pie junto a los totales.
    """
    _ = company_fiscal  # Membrete del emisor ya viene preimpreso en la Forma Libre
    base = getSampleStyleSheet()

    # Márgenes calibrados para Forma Libre Carta (8.5" x 11")
    page_w, page_h = letter
    left_m = 0.48 * inch
    right_m = 0.48 * inch
    top_m = 1.90 * inch      # ~4.83 cm: despeja membrete + FORMA LIBRE + N° de Control rojo
    bottom_m = 1.08 * inch   # ~2.74 cm: despeja leyenda y recuadro de imprenta autorizada
    content_w = page_w - left_m - right_m
    avail_h = page_h - top_m - bottom_m

    ink = colors.HexColor("#111111")
    fl_text = ParagraphStyle("FLText", parent=base["Normal"], fontName="Helvetica", fontSize=8.5, leading=11, textColor=ink)
    fl_bold = ParagraphStyle("FLBold", parent=fl_text, fontName="Helvetica-Bold")
    fl_right = ParagraphStyle("FLRight", parent=fl_text, alignment=2)
    fl_right_bold = ParagraphStyle("FLRightBold", parent=fl_bold, alignment=2)
    fl_center = ParagraphStyle("FLCenter", parent=fl_text, alignment=1)
    fl_th = ParagraphStyle("FLTh", parent=fl_text, fontName="Helvetica-Bold", fontSize=8.5, leading=10.5, alignment=1, textColor=ink)
    fl_obs = ParagraphStyle("FLObs", parent=base["Normal"], fontName="Helvetica", fontSize=7.5, leading=9.8, textColor=ink)

    cur = (invoice.currency or "USD").upper()
    cur_lbl = "Bs." if cur == "VES" else "USD"
    rate = float(invoice.exchange_rate or 0.0)

    # Resolver campo "Concepto" (prioridad: campo editable concept -> responsable servicio -> contacto)
    concepto_val = (getattr(invoice, "concept", None) or "").strip()
    notes_used_as_concepto = False
    raw_notes = (invoice.notes or "").strip()
    if not concepto_val and (invoice.source_type or "manual") == "service" and invoice.service_reference_data:
        sref = invoice.service_reference_data or {}
        concepto_val = (sref.get("responsible") or sref.get("cost_center") or "").strip()
    if not concepto_val and (customer.contact_person or "").strip():
        concepto_val = customer.contact_person.strip()

    # ------------------------------------------------------------------
    # BLOQUE 1: Datos del Cliente (izq.) + Metadatos de Factura (der.)
    # ------------------------------------------------------------------
    left_hdr_w = 5.04 * inch
    right_hdr_w = content_w - left_hdr_w

    client_sub_rows = [
        [Paragraph("Nombre o Razón Social:", fl_text), ""],
        [Paragraph(f"<b>{_esc(customer.legal_name, '')}</b>", fl_text), ""],
        [Paragraph("Rif N°:", fl_text), Paragraph(_esc(customer.rif, ""), fl_text)],
        [Paragraph("Domicilio<br/>Fiscal:", fl_text), Paragraph(_esc(customer.fiscal_address, ""), fl_text)],
        [Paragraph("Teléfonos:", fl_text), Paragraph(_esc(customer.phone, ""), fl_text)],
        [Paragraph("Concepto:", fl_text), Paragraph(_esc(concepto_val, ""), fl_text)],
    ]
    client_sub_tbl = Table(client_sub_rows, colWidths=[0.88 * inch, left_hdr_w - 0.88 * inch])
    client_sub_tbl.setStyle(TableStyle([
        ("SPAN", (0, 0), (1, 0)),
        ("SPAN", (0, 1), (1, 1)),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 1.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5),
        ("TOPPADDING", (0, 2), (-1, 2), 3),
        ("TOPPADDING", (0, 4), (-1, 4), 3),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))

    meta_sub_rows = [
        [Paragraph("<b>Factura:</b>", fl_bold), Paragraph(f"<b>{_esc(invoice.invoice_number, '')}</b>", fl_bold)],
        [Paragraph("Fecha Emisión:", fl_text), Paragraph(_fmt_date(invoice.issue_date), fl_text)],
        [Paragraph("Condic. Pago:", fl_text), Paragraph(_esc(customer.payment_condition, "Contado"), fl_text)],
    ]
    meta_sub_tbl = Table(meta_sub_rows, colWidths=[1.08 * inch, right_hdr_w - 1.08 * inch])
    meta_sub_tbl.setStyle(TableStyle([
        ("LEFTPADDING", (0, 0), (-1, -1), 2),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 1.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))

    header_wrap = Table([[client_sub_tbl, meta_sub_tbl]], colWidths=[left_hdr_w, right_hdr_w])
    header_wrap.setStyle(TableStyle([
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))

    # ------------------------------------------------------------------
    # BLOQUE 2: Tabla de Productos / Servicios (Valor Total SIN IVA)
    # ------------------------------------------------------------------
    col_qty = 0.72 * inch
    col_unit = 1.28 * inch
    col_tot = 1.28 * inch
    col_desc = content_w - col_qty - col_unit - col_tot

    item_rows: List[List[Any]] = [[
        Paragraph("Cantidad", fl_th),
        Paragraph("Descripción", fl_th),
        Paragraph(f"Valor Unitario {cur_lbl}", fl_th),
        Paragraph(f"Valor Total {cur_lbl}", fl_th),
    ]]
    for it in (invoice.items or []):
        qty_val = float(it.quantity or 0.0)
        unit_val = float(it.unit_price or 0.0)
        line_sub = float(it.subtotal) if float(it.subtotal or 0.0) > 0 else round(qty_val * unit_val, 2)
        desc_raw = (it.description or "").strip()
        if float(it.tax_percentage or 0.0) <= 0.0 and "(E)" not in desc_raw.upper():
            desc_raw = f"{desc_raw} (E)" if desc_raw else "(E)"
        item_rows.append([
            Paragraph(_fmt_qty(qty_val), fl_center),
            Paragraph(_esc(desc_raw, ""), fl_text),
            Paragraph(_fmt_ve_num(unit_val), fl_right),
            Paragraph(_fmt_ve_num(line_sub), fl_right),
        ])
    if len(item_rows) == 1:
        item_rows.append(["", Paragraph("Sin ítems registrados", fl_text), "", ""])

    items_tbl = Table(
        item_rows,
        colWidths=[col_qty, col_desc, col_unit, col_tot],
        repeatRows=1,
    )
    items_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F2F2F2")),
        ("BOX", (0, 0), (-1, 0), 0.6, ink),
        ("INNERGRID", (0, 0), (-1, 0), 0.45, ink),
        ("TOPPADDING", (0, 0), (-1, 0), 3.5),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 3.5),
        ("TOPPADDING", (0, 1), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 1), (-1, -1), 3),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))

    # ------------------------------------------------------------------
    # BLOQUE 3 (Anclado al pie): Observaciones IGTF/BCV + Totales
    # ------------------------------------------------------------------
    sub_exempt = round(float(invoice.subtotal_exempt or 0.0), 2)
    sub_tax16 = round(float(invoice.subtotal_taxable_16 or 0.0), 2)
    sub_tax8 = round(float(invoice.subtotal_taxable_8 or 0.0), 2)
    subtotal_net = round(sub_exempt + sub_tax16 + sub_tax8, 2)
    tax_amount = round(float(invoice.tax_amount or 0.0), 2)
    igtf_amount = round(float(invoice.igtf_amount or 0.0), 2) if invoice.apply_igtf else 0.0
    total_amount = round(float(invoice.total_amount or 0.0), 2)

    # Etiqueta de alícuota IVA para el bloque de totales
    if sub_tax16 > 0 and sub_tax8 > 0:
        iva_lbl = "16%/8%"
    elif sub_tax8 > 0 and sub_tax16 == 0:
        iva_lbl = "8%"
    else:
        iva_lbl = "16%"

    totals_rows: List[List[Any]] = [
        [Paragraph(f"Subtotal {cur_lbl}", fl_text), Paragraph(_fmt_ve_num(subtotal_net), fl_right)],
        [Paragraph(f"Monto Exento/Exonerado {cur_lbl}", fl_text), Paragraph(_fmt_ve_num(sub_exempt), fl_right)],
    ]
    if sub_tax16 > 0 or sub_tax8 == 0:
        totals_rows.append([
            Paragraph(f"Base Imponible {cur_lbl}", fl_text),
            Paragraph(_fmt_ve_num(sub_tax16), fl_right),
        ])
    if sub_tax8 > 0:
        totals_rows.append([
            Paragraph(f"Base Imponible 8% {cur_lbl}", fl_text),
            Paragraph(_fmt_ve_num(sub_tax8), fl_right),
        ])
    totals_rows.append([
        Paragraph(f"Impuesto IVA {iva_lbl} {cur_lbl}", fl_text),
        Paragraph(_fmt_ve_num(tax_amount), fl_right),
    ])
    if invoice.apply_igtf and igtf_amount > 0:
        totals_rows.append([
            Paragraph(f"IGTF 3% {cur_lbl}", fl_text),
            Paragraph(_fmt_ve_num(igtf_amount), fl_right),
        ])
    totals_rows.append([
        Paragraph(f"<b>Total Factura {cur_lbl}</b>", fl_bold),
        Paragraph(f"<b>{_fmt_ve_num(total_amount)}</b>", fl_right_bold),
    ])

    tot_lbl_w = 1.76 * inch
    tot_val_w = 0.88 * inch
    totals_w = tot_lbl_w + tot_val_w
    totals_tbl = Table(totals_rows, colWidths=[tot_lbl_w, tot_val_w])
    totals_tbl.setStyle(TableStyle([
        ("LEFTPADDING", (0, 0), (-1, -1), 2),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))

    # Observaciones izquierda: Cláusula IGTF + Desglose BCV en Bs.
    obs_lines: List[str] = [f"<b>OBSERVACIONES:</b> {IGTF_OBSERVATION_TEXT}"]
    if rate > 0:
        obs_lines.append(
            f"Tipo de cambio aplicado de acuerdo a publicación del BCV de fecha "
            f"{_fmt_date(invoice.issue_date)} Bs/USD: {_fmt_rate(rate)}"
        )
        if cur == "USD":
            exempt_bs = round(sub_exempt * rate, 2)
            base16_bs = round(sub_tax16 * rate, 2)
            base8_bs = round(sub_tax8 * rate, 2)
            # Calcular IVA en Bs. directamente sobre la Base Imponible en Bs. para
            # consistencia exacta con validaciones SENIAT (IVA = Base × alícuota)
            iva16_bs = round(base16_bs * 0.16, 2)
            iva8_bs = round(base8_bs * 0.08, 2)
            igtf_bs = round(igtf_amount * rate, 2) if (invoice.apply_igtf and igtf_amount > 0) else 0.0
            total_bs = round(exempt_bs + base16_bs + base8_bs + iva16_bs + iva8_bs + igtf_bs, 2)

            obs_lines.append(f"Total Exento Bs.: {_fmt_ve_num(exempt_bs)}")
            if base16_bs > 0 or base8_bs == 0:
                obs_lines.append(
                    f"Base Imponible Bs.: {_fmt_ve_num(base16_bs)} &nbsp;&nbsp;&nbsp; "
                    f"IVA 16% Bs.: {_fmt_ve_num(iva16_bs)}"
                )
            if base8_bs > 0:
                obs_lines.append(
                    f"Base Imponible (8%) Bs.: {_fmt_ve_num(base8_bs)} &nbsp;&nbsp;&nbsp; "
                    f"IVA 8% Bs.: {_fmt_ve_num(iva8_bs)}"
                )
            if igtf_bs > 0:
                obs_lines.append(f"IGTF 3% Bs.: {_fmt_ve_num(igtf_bs)}")
            obs_lines.append(f"<b>Total Bs.: {_fmt_ve_num(total_bs)}</b>")
        else:
            obs_lines.append(f"<b>Total Referencial USD: {_fmt_ve_num(invoice.total_amount_usd)}</b>")

    if (invoice.source_type or "manual") == "service":
        sref = invoice.service_reference_data or {}
        annex_ref = (sref.get("annex_reference") or f"REL-{invoice.invoice_number}").strip()
        obs_lines.append(f"<b>Se adjunta Relación Detallada de Servicios N° {_esc(annex_ref)}</b>")

    if raw_notes and not notes_used_as_concepto:
        obs_lines.append(f"<b>Nota:</b> {_esc(raw_notes)}")

    gap_w = 0.18 * inch
    obs_w = content_w - totals_w - gap_w
    obs_para = Paragraph("<br/>".join(obs_lines), fl_obs)

    footer_tbl = Table([[obs_para, "", totals_tbl]], colWidths=[obs_w, gap_w, totals_w])
    footer_tbl.setStyle(TableStyle([
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))

    footer_hr = HRFlowable(width="100%", thickness=0.6, color=ink, spaceBefore=0, spaceAfter=6)
    footer_flowables: List[Any] = [footer_hr, footer_tbl]

    # ------------------------------------------------------------------
    # Ensamblaje y anclaje inferior exacto dentro del área Forma Libre
    # ------------------------------------------------------------------
    top_flowables: List[Any] = [header_wrap, Spacer(1, 8), items_tbl]

    top_h = sum(f.wrap(content_w, avail_h)[1] for f in top_flowables)
    footer_h = sum(f.wrap(content_w, avail_h)[1] for f in footer_flowables) + 6  # +spaceAfter HR

    story: List[Any] = list(top_flowables)
    remaining_h = avail_h - top_h - footer_h - 4  # margen de seguridad de 4 pt para evitar página en blanco
    if remaining_h >= 12:
        story.append(Spacer(1, remaining_h))
        story.extend(footer_flowables)
    else:
        # Factura multipágina: mantener Observaciones + Totales juntos al final
        story.append(Spacer(1, 14))
        story.append(KeepTogether(footer_flowables))

    buf = io.BytesIO()
    frame = Frame(
        left_m,
        bottom_m,
        content_w,
        avail_h,
        leftPadding=0,
        rightPadding=0,
        topPadding=0,
        bottomPadding=0,
    )
    doc = BaseDocTemplate(buf, pagesize=letter)
    doc.addPageTemplates([PageTemplate(id="FormaLibre", frames=[frame])])
    doc.build(story)
    return buf.getvalue()



# ==============================================================================
# 2. RECIBO DE COBRO PDF (RC-AAAAMM-XXXXX)
# ==============================================================================
def build_sales_receipt_pdf(
    receipt: SalesReceipt,
    invoice: SalesInvoice,
    customer: Customer,
    company_fiscal: Optional[Dict[str, Any]] = None,
) -> bytes:
    comp = _resolve_company_fiscal(company_fiscal)
    st = _make_styles()
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=letter,
        leftMargin=0.55 * inch,
        rightMargin=0.55 * inch,
        topMargin=0.5 * inch,
        bottomMargin=0.5 * inch,
    )

    inv_cur = (invoice.currency or "USD").upper()
    pay_cur = (receipt.payment_currency or "VES").upper()
    story: List[Any] = []

    banner_data = [[
        Paragraph(
            f"<b>{_esc(comp['legal_name'])}</b><br/>"
            f"<font size=8 color='#374151'>RIF: {_esc(comp['rif'])} · {_esc(comp['fiscal_phone'])}</font><br/>"
            f"<font size=7.5 color='#6B7280'>{_esc(comp['fiscal_address'])}</font>",
            st["title"],
        ),
        Paragraph(
            f"<font size=11><b>RECIBO DE COBRO</b></font><br/>"
            f"<font size=10 color='#047857'><b>{_esc(receipt.receipt_number)}</b></font><br/>"
            f"<font size=8 color='#4B5563'>Fecha Cobro: <b>{_fmt_date(receipt.payment_date)}</b></font>",
            ParagraphStyle("RecRightH", parent=st["sub"], alignment=2, leading=12.5),
        ),
    ]]
    banner_tbl = Table(banner_data, colWidths=[4.7 * inch, 2.7 * inch])
    banner_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#ECFDF5")),
        ("BOX", (0, 0), (-1, -1), 0.75, colors.HexColor("#6EE7B7")),
        ("LEFTPADDING", (0, 0), (-1, -1), 10),
        ("RIGHTPADDING", (0, 0), (-1, -1), 10),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    story.append(banner_tbl)
    story.append(Spacer(1, 10))

    # Client & Invoice Meta
    meta_rows = [
        [
            Paragraph("<b>Recibido de (Cliente):</b>", st["cell_bold"]),
            Paragraph(_esc(customer.legal_name), st["cell"]),
            Paragraph("<b>RIF / C.I.:</b>", st["cell_bold"]),
            Paragraph(_esc(customer.rif), st["cell"]),
        ],
        [
            Paragraph("<b>Factura Aplicada:</b>", st["cell_bold"]),
            Paragraph(f"Factura #{_esc(invoice.invoice_number)} (Ctrl: {_esc(invoice.control_number)})", st["cell"]),
            Paragraph("<b>Fecha Emisión Fact.:</b>", st["cell_bold"]),
            Paragraph(_fmt_date(invoice.issue_date), st["cell"]),
        ],
        [
            Paragraph("<b>Banco / Caja Destino:</b>", st["cell_bold"]),
            Paragraph(_esc(receipt.destination_account), st["cell"]),
            Paragraph("<b>Método de Pago:</b>", st["cell_bold"]),
            Paragraph(_esc(receipt.payment_method), st["cell"]),
        ],
        [
            Paragraph("<b>N° de Referencia:</b>", st["cell_bold"]),
            Paragraph(_esc(receipt.reference_number), st["cell"]),
            Paragraph("<b>Tasa BCV del Cobro:</b>", st["cell_bold"]),
            Paragraph(f"Bs. {_fmt_rate(receipt.exchange_rate)} (Emisión: Bs. {_fmt_rate(invoice.exchange_rate)})", st["cell"]),
        ],
    ]
    meta_tbl = Table(meta_rows, colWidths=[1.4 * inch, 2.55 * inch, 1.35 * inch, 2.1 * inch])
    meta_tbl.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#E5E7EB")),
        ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#F9FAFB")),
        ("BACKGROUND", (2, 0), (2, -1), colors.HexColor("#F9FAFB")),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 4.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4.5),
    ]))
    story.append(meta_tbl)
    story.append(Spacer(1, 10))

    # Breakdown Table
    story.append(Paragraph("DETALLE DE LIQUIDACIÓN Y CONCILIACIÓN", st["section"]))
    rows = [[
        Paragraph("<b>Concepto</b>", st["cell_bold"]),
        Paragraph("<b>Referencia / Detalle</b>", st["cell_bold"]),
        Paragraph("<b>Monto</b>", st["cell_right_bold"]),
    ]]
    rows.append([
        Paragraph("Saldo Anterior de Factura", st["cell"]),
        Paragraph(f"Moneda de emisión: {inv_cur}", st["cell"]),
        Paragraph(_fmt_money(receipt.invoice_balance_before, inv_cur), st["cell_right"]),
    ])
    if float(receipt.amount_received or 0) > 0:
        equiv_txt = (
            f"Equiv. USD: {_fmt_money(receipt.amount_received_usd, 'USD')}"
            if pay_cur == "VES"
            else f"Equiv. Bs.: {_fmt_bs(receipt.amount_received_ves)}"
        )
        rows.append([
            Paragraph("<b>Ingreso Recibido en Banco / Caja</b>", st["cell_bold"]),
            Paragraph(f"{_esc(receipt.payment_method)} · {_esc(receipt.destination_account)} ({equiv_txt})", st["cell"]),
            Paragraph(_fmt_money(receipt.amount_received, pay_cur), st["cell_right_bold"]),
        ])
    if float(receipt.credit_balance_used or 0) > 0:
        rows.append([
            Paragraph("Aplicación de Saldo a Favor / Anticipo", st["cell"]),
            Paragraph("Descontado del saldo a favor del cliente", st["cell"]),
            Paragraph(_fmt_money(receipt.credit_balance_used, inv_cur), st["cell_right"]),
        ])
    if float(receipt.iva_retention_amount or 0) > 0:
        rows.append([
            Paragraph(f"Retención de IVA Recibida ({float(receipt.iva_retention_pct or 0):g}%)", st["cell"]),
            Paragraph(f"Comprobante SENIAT N°: <b>{_esc(receipt.iva_retention_number)}</b>", st["cell"]),
            Paragraph(_fmt_money(receipt.iva_retention_amount, inv_cur), st["cell_right"]),
        ])
    if float(receipt.islr_retention_amount or 0) > 0:
        rows.append([
            Paragraph(f"Retención de ISLR Recibida ({float(receipt.islr_retention_pct or 0):g}%)", st["cell"]),
            Paragraph(f"Comprobante ISLR N°: <b>{_esc(receipt.islr_retention_number)}</b>", st["cell"]),
            Paragraph(_fmt_money(receipt.islr_retention_amount, inv_cur), st["cell_right"]),
        ])
    if float(receipt.igtf_collected or 0) > 0:
        rows.append([
            Paragraph("IGTF Cobrado (3% Divisas)", st["cell"]),
            Paragraph("Impuesto a las Grandes Transacciones Financieras", st["cell"]),
            Paragraph(_fmt_money(receipt.igtf_collected, inv_cur), st["cell_right"]),
        ])
    if abs(float(receipt.exchange_diff_ves or 0)) >= 0.01:
        diff_v = float(receipt.exchange_diff_ves)
        diff_lbl = "Ajuste Diferencial Cambiario (Ganancia Cambiaria)" if diff_v > 0 else "Ajuste Diferencial Cambiario (Pérdida Cambiaria)"
        rows.append([
            Paragraph(diff_lbl, st["cell"]),
            Paragraph(f"Variación BCV emisión ({_fmt_rate(invoice.exchange_rate)}) vs. cobro ({_fmt_rate(receipt.exchange_rate)})", st["cell"]),
            Paragraph(f"{'+' if diff_v > 0 else ''}{_fmt_bs(diff_v)}", st["cell_right"]),
        ])
    if float(receipt.overpayment_amount or 0) > 0:
        rows.append([
            Paragraph("Excedente Acreditado a Saldo a Favor", st["cell"]),
            Paragraph(
                f"Disponible como anticipo ({_fmt_money(receipt.overpayment_usd, 'USD')} / {_fmt_bs(receipt.overpayment_ves)})",
                st["cell"],
            ),
            Paragraph(_fmt_money(receipt.overpayment_amount, pay_cur), st["cell_right"]),
        ])

    rows.append([
        Paragraph("<b>SALDO PENDIENTE RESTANTE DE LA FACTURA</b>", st["cell_bold"]),
        Paragraph(
            "<b>FACTURA CANCELADA TOTALMENTE</b>" if float(receipt.invoice_balance_after or 0) <= 0.009 else "Saldo abierto por cobrar",
            st["cell_bold"],
        ),
        Paragraph(f"<b>{_fmt_money(receipt.invoice_balance_after, inv_cur)}</b>", st["cell_right_bold"]),
    ])

    rec_tbl = Table(rows, colWidths=[2.5 * inch, 3.35 * inch, 1.55 * inch], repeatRows=1)
    rec_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F2937")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#D1D5DB")),
        ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#ECFDF5") if float(receipt.invoice_balance_after or 0) <= 0.009 else colors.HexColor("#FEF3C7")),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
    ]))
    story.append(rec_tbl)

    if receipt.observations:
        story.append(Spacer(1, 8))
        story.append(Paragraph(f"<b>Observaciones:</b> {_esc(receipt.observations)}", st["cell"]))

    sig_img = _build_signature_stamp_flowable(comp.get("signature_stamp_url"))
    story.append(Spacer(1, 20))
    if sig_img:
        story.append(sig_img)
    story.append(Table(
        [[Paragraph("___________________________________<br/><b>Administración y Cobranzas</b><br/>" + _esc(comp["legal_name"]), st["cell_center"])]],
        colWidths=[7.4 * inch],
    ))
    story.append(Spacer(1, 8))
    story.append(Paragraph(
        f"Constancia de ingreso generada por ArreguiHub · {datetime.now().strftime('%d/%m/%Y %H:%M')}",
        ParagraphStyle("RecFoot", parent=st["sub"], alignment=1, fontSize=7),
    ))

    doc.build(story)
    return buf.getvalue()


# ==============================================================================
# 2B. RECIBO DE COBRO CONSOLIDADO PDF (1-a-Muchos + Anexo Capture Bancario)
# ==============================================================================
def build_sales_receipt_batch_pdf(
    batch: SalesReceiptBatch,
    applications: List[Dict[str, Any]],
    customer: Customer,
    company_fiscal: Optional[Dict[str, Any]] = None,
    include_proof_attachment: bool = True,
) -> bytes:
    """
    Genera el PDF corporativo del Recibo de Cobro Consolidado (RC-AAAAMM-XXXXX):
    - Página 1: Cabecera del cliente y transacción bancaria única, tabla detallada de
      todas las facturas liquidadas en el lote y resumen de conciliación/diferencial/excedente.
    - Página 2+: Anexo automático del capture bancario compartido (cuando existe).
    """
    comp = _resolve_company_fiscal(company_fiscal)
    st = _make_styles()
    th_white = ParagraphStyle(
        "BatchThWhite",
        parent=st["cell_bold"],
        fontSize=7.5,
        leading=9.5,
        textColor=colors.white,
    )
    th_white_right = ParagraphStyle("BatchThWhiteRight", parent=th_white, alignment=2)
    th_white_center = ParagraphStyle("BatchThWhiteCenter", parent=th_white, alignment=1)
    cell_sm = ParagraphStyle("BatchCellSm", parent=st["cell"], fontSize=7.5, leading=9.5)
    cell_sm_bold = ParagraphStyle("BatchCellSmBold", parent=cell_sm, fontName="Helvetica-Bold")
    cell_sm_right = ParagraphStyle("BatchCellSmRight", parent=cell_sm, alignment=2)
    cell_sm_right_bold = ParagraphStyle("BatchCellSmRightBold", parent=cell_sm_bold, alignment=2)
    cell_sm_center = ParagraphStyle("BatchCellSmCenter", parent=cell_sm, alignment=1)

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=letter,
        leftMargin=0.5 * inch,
        rightMargin=0.5 * inch,
        topMargin=0.5 * inch,
        bottomMargin=0.5 * inch,
    )

    pay_cur = (batch.payment_currency or "VES").upper()
    inv_count = len(applications)
    doc_title = "RECIBO DE COBRO CONSOLIDADO" if inv_count > 1 else "RECIBO DE COBRO"
    story: List[Any] = []

    banner_data = [[
        Paragraph(
            f"<b>{_esc(comp['legal_name'])}</b><br/>"
            f"<font size=8 color='#374151'>RIF: {_esc(comp['rif'])} · {_esc(comp['fiscal_phone'])}</font><br/>"
            f"<font size=7.5 color='#6B7280'>{_esc(comp['fiscal_address'])}</font>",
            st["title"],
        ),
        Paragraph(
            f"<font size=10.5><b>{doc_title}</b></font><br/>"
            f"<font size=10 color='#047857'><b>{_esc(batch.receipt_number)}</b></font><br/>"
            f"<font size=8 color='#4B5563'>Fecha Cobro: <b>{_fmt_date(batch.payment_date)}</b> · "
            f"Facturas: <b>{inv_count}</b></font>",
            ParagraphStyle("BatchRecRightH", parent=st["sub"], alignment=2, leading=12.5),
        ),
    ]]
    banner_tbl = Table(banner_data, colWidths=[4.55 * inch, 2.95 * inch])
    banner_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#ECFDF5")),
        ("BOX", (0, 0), (-1, -1), 0.75, colors.HexColor("#6EE7B7")),
        ("LEFTPADDING", (0, 0), (-1, -1), 10),
        ("RIGHTPADDING", (0, 0), (-1, -1), 10),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    story.append(banner_tbl)
    story.append(Spacer(1, 10))

    # Datos maestros de la transacción bancaria
    equiv_deposit = (
        f"Equiv. USD: {_fmt_money(batch.total_amount_received_usd, 'USD')}"
        if pay_cur == "VES"
        else f"Equiv. Bs.: {_fmt_bs(batch.total_amount_received_ves)}"
    )
    meta_rows = [
        [
            Paragraph("<b>Recibido de (Cliente):</b>", st["cell_bold"]),
            Paragraph(_esc(customer.legal_name), st["cell"]),
            Paragraph("<b>RIF / C.I.:</b>", st["cell_bold"]),
            Paragraph(_esc(customer.rif), st["cell"]),
        ],
        [
            Paragraph("<b>Banco / Caja Destino:</b>", st["cell_bold"]),
            Paragraph(_esc(batch.destination_account), st["cell"]),
            Paragraph("<b>Método de Pago:</b>", st["cell_bold"]),
            Paragraph(_esc(batch.payment_method), st["cell"]),
        ],
        [
            Paragraph("<b>N° de Referencia:</b>", st["cell_bold"]),
            Paragraph(f"<b>{_esc(batch.reference_number)}</b>", st["cell"]),
            Paragraph("<b>Tasa BCV del Cobro:</b>", st["cell_bold"]),
            Paragraph(f"Bs. {_fmt_rate(batch.exchange_rate)}", st["cell"]),
        ],
        [
            Paragraph("<b>Total Depositado:</b>", st["cell_bold"]),
            Paragraph(
                f"<b>{_fmt_money(batch.total_amount_received, pay_cur)}</b> "
                f"<font size=7.5 color='#4B5563'>({equiv_deposit})</font>",
                st["cell"],
            ),
            Paragraph("<b>Moneda de Cobro:</b>", st["cell_bold"]),
            Paragraph("Bolívares (VES)" if pay_cur == "VES" else "Dólares (USD)", st["cell"]),
        ],
    ]
    meta_tbl = Table(meta_rows, colWidths=[1.4 * inch, 2.75 * inch, 1.35 * inch, 2.0 * inch])
    meta_tbl.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#E5E7EB")),
        ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#F9FAFB")),
        ("BACKGROUND", (2, 0), (2, -1), colors.HexColor("#F9FAFB")),
        ("BACKGROUND", (1, 3), (1, 3), colors.HexColor("#ECFDF5")),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 4.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4.5),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    story.append(meta_tbl)
    story.append(Spacer(1, 10))

    # Tabla detallada de facturas liquidadas en el lote
    story.append(Paragraph(f"DETALLE DE FACTURAS LIQUIDADAS ({inv_count})", st["section"]))
    app_rows: List[List[Any]] = [[
        Paragraph("N° Factura", th_white),
        Paragraph("Fecha", th_white_center),
        Paragraph("Total Factura", th_white_right),
        Paragraph("Ret. IVA + N° SENIAT", th_white),
        Paragraph("Ret. ISLR", th_white_right),
        Paragraph("Monto Aplicado", th_white_right),
        Paragraph("Saldo Restante", th_white_right),
    ]]

    same_cur_set = {(a.get("invoice_currency") or "USD").upper() for a in applications}
    single_inv_cur = list(same_cur_set)[0] if len(same_cur_set) == 1 else None
    sum_total_inv = 0.0
    sum_iva_ret = 0.0
    sum_islr_ret = 0.0
    sum_applied = 0.0
    sum_remaining = 0.0

    for app in applications:
        icur = (app.get("invoice_currency") or "USD").upper()
        inv_tot = float(app.get("invoice_total") or 0.0)
        iva_ret = float(app.get("iva_retention_amount") or 0.0)
        iva_num = (app.get("iva_retention_number") or "").strip()
        islr_ret = float(app.get("islr_retention_amount") or 0.0)
        applied = float(app.get("amount_applied_to_invoice") or 0.0)
        credit_used = float(app.get("credit_balance_used") or 0.0)
        bal_after = float(app.get("invoice_balance_after") or 0.0)

        sum_total_inv += inv_tot
        sum_iva_ret += iva_ret
        sum_islr_ret += islr_ret
        sum_applied += applied + credit_used
        sum_remaining += bal_after

        if iva_ret > 0:
            iva_cell_html = (
                f"<b>{_fmt_money(iva_ret, icur)}</b>"
                + (f"<br/><font size=6.5 color='#4B5563'>Comp: {_esc(iva_num)}</font>" if iva_num else "")
            )
        else:
            iva_cell_html = "<font color='#9CA3AF'>---</font>"

        islr_cell_html = _fmt_money(islr_ret, icur) if islr_ret > 0 else "<font color='#9CA3AF'>---</font>"
        applied_html = f"<b>{_fmt_money(applied + credit_used, icur)}</b>"
        if credit_used > 0.009:
            applied_html += f"<br/><font size=6.5 color='#0F766E'>(Inc. Ant. {_fmt_money(credit_used, icur)})</font>"

        rem_html = (
            f"<font color='#047857'><b>{_fmt_money(0.0, icur)}</b></font><br/><font size=6.5 color='#047857'>CANCELADA</font>"
            if bal_after <= 0.009
            else f"<font color='#B45309'><b>{_fmt_money(bal_after, icur)}</b></font>"
        )

        app_rows.append([
            Paragraph(f"<b>{_esc(app.get('invoice_number'))}</b>", cell_sm_bold),
            Paragraph(_fmt_date(app.get("issue_date")), cell_sm_center),
            Paragraph(_fmt_money(inv_tot, icur), cell_sm_right),
            Paragraph(iva_cell_html, cell_sm),
            Paragraph(islr_cell_html, cell_sm_right),
            Paragraph(applied_html, cell_sm_right),
            Paragraph(rem_html, cell_sm_right),
        ])

    if single_inv_cur:
        app_rows.append([
            Paragraph("<b>TOTALES DEL LOTE</b>", cell_sm_bold),
            Paragraph(f"<b>{inv_count} fact.</b>", cell_sm_center),
            Paragraph(f"<b>{_fmt_money(sum_total_inv, single_inv_cur)}</b>", cell_sm_right_bold),
            Paragraph(f"<b>{_fmt_money(sum_iva_ret, single_inv_cur)}</b>", cell_sm_bold),
            Paragraph(f"<b>{_fmt_money(sum_islr_ret, single_inv_cur)}</b>", cell_sm_right_bold),
            Paragraph(f"<b>{_fmt_money(sum_applied, single_inv_cur)}</b>", cell_sm_right_bold),
            Paragraph(f"<b>{_fmt_money(sum_remaining, single_inv_cur)}</b>", cell_sm_right_bold),
        ])

    app_tbl = Table(
        app_rows,
        colWidths=[0.95 * inch, 0.72 * inch, 0.96 * inch, 1.77 * inch, 0.85 * inch, 1.15 * inch, 1.10 * inch],
        repeatRows=1,
    )
    app_style = [
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F2937")),
        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#D1D5DB")),
        ("ROWBACKGROUNDS", (0, 1), (-1, -2 if single_inv_cur else -1), [colors.white, colors.HexColor("#F9FAFB")]),
        ("TOPPADDING", (0, 0), (-1, -1), 4.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4.5),
        ("LEFTPADDING", (0, 0), (-1, -1), 4.5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4.5),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]
    if single_inv_cur:
        app_style.append(("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#ECFDF5")))
    app_tbl.setStyle(TableStyle(app_style))
    story.append(app_tbl)
    story.append(Spacer(1, 10))

    # Resumen de Conciliación Bancaria del Lote
    conc_rows: List[List[Any]] = [
        [
            Paragraph("<b>Total Recibido en Banco / Caja:</b>", st["cell_bold"]),
            Paragraph(
                f"{_fmt_money(batch.total_amount_received, pay_cur)} "
                f"({_fmt_money(batch.total_amount_received_usd, 'USD')} / {_fmt_bs(batch.total_amount_received_ves)})",
                st["cell_right_bold"],
            ),
        ],
        [
            Paragraph("Total Neto Aplicado a Facturas:", st["cell"]),
            Paragraph(
                f"{_fmt_money(batch.total_applied_usd, 'USD')} / {_fmt_bs(batch.total_applied_ves)}",
                st["cell_right"],
            ),
        ],
    ]
    if float(batch.credit_balance_used_usd or 0.0) > 0.009:
        conc_rows.append([
            Paragraph("Saldo a Favor / Anticipo Aplicado:", st["cell"]),
            Paragraph(
                f"{_fmt_money(batch.credit_balance_used_usd, 'USD')} / {_fmt_bs(batch.credit_balance_used_ves)}",
                st["cell_right"],
            ),
        ])
    if abs(float(batch.total_exchange_diff_ves or 0.0)) >= 0.01:
        diff_v = float(batch.total_exchange_diff_ves)
        diff_lbl = "Diferencial Cambiario del Lote (Ganancia Cambiaria):" if diff_v > 0 else "Diferencial Cambiario del Lote (Pérdida Cambiaria):"
        conc_rows.append([
            Paragraph(diff_lbl, st["cell"]),
            Paragraph(f"{'+' if diff_v > 0 else ''}{_fmt_bs(diff_v)}", st["cell_right"]),
        ])
    if float(batch.overpayment_amount or 0.0) > 0.009:
        conc_rows.append([
            Paragraph("<b>Excedente Acreditado a Saldo a Favor del Cliente:</b>", st["cell_bold"]),
            Paragraph(
                f"<b>{_fmt_money(batch.overpayment_amount, pay_cur)}</b> "
                f"({_fmt_money(batch.overpayment_usd, 'USD')} / {_fmt_bs(batch.overpayment_ves)})",
                st["cell_right_bold"],
            ),
        ])

    conc_tbl = Table(conc_rows, colWidths=[3.5 * inch, 4.0 * inch])
    conc_tbl.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#D1D5DB")),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F3F4F6")),
        ("TOPPADDING", (0, 0), (-1, -1), 4.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4.5),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
    ]))
    story.append(conc_tbl)

    if batch.observations:
        story.append(Spacer(1, 8))
        story.append(Paragraph(f"<b>Observaciones:</b> {_esc(batch.observations)}", st["cell"]))

    sig_img = _build_signature_stamp_flowable(comp.get("signature_stamp_url"))
    story.append(Spacer(1, 18))
    if sig_img:
        story.append(sig_img)
    story.append(Table(
        [[Paragraph("___________________________________<br/><b>Administración y Cobranzas</b><br/>" + _esc(comp["legal_name"]), st["cell_center"])]],
        colWidths=[7.5 * inch],
    ))
    story.append(Spacer(1, 8))
    story.append(Paragraph(
        f"Constancia consolidada de cobro generada por ArreguiHub · {datetime.now().strftime('%d/%m/%Y %H:%M')}"
        + (" · Anexo capture bancario en página siguiente" if (include_proof_attachment and batch.proof_image_url) else ""),
        ParagraphStyle("BatchRecFoot", parent=st["sub"], alignment=1, fontSize=7),
    ))

    doc.build(story)
    page1_bytes = buf.getvalue()

    if include_proof_attachment and batch.proof_image_url:
        writer = PdfWriter()
        reader = PdfReader(io.BytesIO(page1_bytes))
        for p in reader.pages:
            writer.add_page(p)
        _append_asset_to_writer(
            writer,
            batch.proof_image_url,
            header_label=f"ANEXO · CAPTURE DE TRANSFERENCIA BANCARIA · {batch.receipt_number}",
            sub_label=(
                f"{customer.legal_name} · {batch.destination_account} · {batch.payment_method} · "
                f"Ref: {batch.reference_number or 'N/A'} · {_fmt_money(batch.total_amount_received, pay_cur)}"
            ),
        )
        out = io.BytesIO()
        writer.write(out)
        return out.getvalue()

    return page1_bytes


# ==============================================================================
# 3. EXPEDIENTE CONTABLE DE VENTA (CARPETA CONTABLE PDF UNIFICADO)
# ==============================================================================
def _build_sales_cover_pdf(
    invoice: SalesInvoice,
    customer: Customer,
    company_fiscal: Optional[Dict[str, Any]] = None,
) -> bytes:
    comp = _resolve_company_fiscal(company_fiscal)
    st = _make_styles()
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=letter,
        leftMargin=0.55 * inch,
        rightMargin=0.55 * inch,
        topMargin=0.5 * inch,
        bottomMargin=0.5 * inch,
    )

    cur = (invoice.currency or "USD").upper()
    story: List[Any] = []

    banner_tbl = Table([[
        Paragraph(
            f"<b>{_esc(comp['legal_name'])}</b><br/>"
            f"<font size=8 color='#4B5563'>RIF: {_esc(comp['rif'])} · Carpeta Contable de Ventas (CxC)</font>",
            st["title"],
        ),
        Paragraph(
            f"<b>EXPEDIENTE DE VENTA</b><br/><font size=8 color='#4B5563'>Generado: {datetime.now().strftime('%d/%m/%Y %H:%M')}</font>",
            ParagraphStyle("CovR", parent=st["sub"], alignment=2, fontSize=10),
        ),
    ]], colWidths=[4.5 * inch, 2.9 * inch])
    banner_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F3F4F6")),
        ("BOX", (0, 0), (-1, -1), 0.75, colors.HexColor("#D1D5DB")),
        ("LEFTPADDING", (0, 0), (-1, -1), 10),
        ("RIGHTPADDING", (0, 0), (-1, -1), 10),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    story.append(banner_tbl)
    story.append(Spacer(1, 10))

    meta_rows = [
        [Paragraph("<b>Factura N°:</b>", st["cell_bold"]), Paragraph(_esc(invoice.invoice_number), st["cell"]),
         Paragraph("<b>N° Control:</b>", st["cell_bold"]), Paragraph(_esc(invoice.control_number), st["cell"])],
        [Paragraph("<b>Cliente:</b>", st["cell_bold"]), Paragraph(_esc(customer.legal_name), st["cell"]),
         Paragraph("<b>RIF:</b>", st["cell_bold"]), Paragraph(_esc(customer.rif), st["cell"])],
        [Paragraph("<b>Emisión / Venc.:</b>", st["cell_bold"]), Paragraph(f"{_fmt_date(invoice.issue_date)} → {_fmt_date(invoice.due_date)}", st["cell"]),
         Paragraph("<b>Estado:</b>", st["cell_bold"]), Paragraph(f"<b>{_esc(invoice.status)}</b>", st["cell"])],
        [Paragraph("<b>Moneda / BCV Emisión:</b>", st["cell_bold"]), Paragraph(f"{cur} · Bs. {_fmt_rate(invoice.exchange_rate)}", st["cell"]),
         Paragraph("<b>Dif. Cambiario Acum.:</b>", st["cell_bold"]), Paragraph(_fmt_bs(invoice.exchange_diff_ves), st["cell"])],
    ]
    meta_tbl = Table(meta_rows, colWidths=[1.45 * inch, 2.35 * inch, 1.45 * inch, 2.15 * inch])
    meta_tbl.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#E5E7EB")),
        ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#F9FAFB")),
        ("BACKGROUND", (2, 0), (2, -1), colors.HexColor("#F9FAFB")),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    story.append(meta_tbl)
    story.append(Spacer(1, 10))

    # Liquidation Summary Strip
    liq_headers = ["Total Factura", "Cobrado Banco", "Anticipos", "Ret. IVA", "Ret. ISLR", "Saldo Pendiente"]
    liq_vals = [
        _fmt_money(invoice.total_amount, cur),
        _fmt_money(max(0.0, float(invoice.amount_collected or 0) - float(invoice.credit_applied or 0)), cur),
        _fmt_money(invoice.credit_applied, cur),
        _fmt_money(invoice.iva_retained, cur),
        _fmt_money(invoice.islr_retained, cur),
        _fmt_money(invoice.balance_due, cur),
    ]
    liq_tbl = Table([liq_headers, liq_vals], colWidths=[1.23 * inch] * 6)
    liq_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F2937")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 1), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, 0), 7.5),
        ("FONTSIZE", (0, 1), (-1, 1), 8),
        ("ALIGN", (0, 0), (-1, -1), "RIGHT"),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#D1D5DB")),
        ("BACKGROUND", (-1, 1), (-1, 1), colors.HexColor("#ECFDF5") if float(invoice.balance_due or 0) <= 0.009 else colors.HexColor("#FEF2F2")),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
    ]))
    story.append(liq_tbl)
    story.append(Spacer(1, 10))

    # Receipts list
    receipts = invoice.receipts or []
    story.append(Paragraph(f"COBROS Y RETENCIONES REGISTRADAS ({len(receipts)})", st["section"]))
    rec_rows = [[
        Paragraph("<b>Recibo</b>", st["cell_bold"]),
        Paragraph("<b>Fecha</b>", st["cell_bold"]),
        Paragraph("<b>Banco / Método</b>", st["cell_bold"]),
        Paragraph("<b>Ref. / Comp. SENIAT</b>", st["cell_bold"]),
        Paragraph("<b>Ingreso</b>", st["cell_right_bold"]),
        Paragraph("<b>Retenciones</b>", st["cell_right_bold"]),
        Paragraph("<b>Dif. Camb. Bs.</b>", st["cell_right_bold"]),
    ]]
    for r in receipts:
        ret_tot = float(r.iva_retention_amount or 0) + float(r.islr_retention_amount or 0)
        ref_parts = []
        if r.reference_number:
            ref_parts.append(f"Ref: {r.reference_number}")
        if r.iva_retention_number:
            ref_parts.append(f"IVA: {r.iva_retention_number}")
        if r.islr_retention_number:
            ref_parts.append(f"ISLR: {r.islr_retention_number}")
        rec_rows.append([
            Paragraph(_esc(r.receipt_number), st["cell_bold"]),
            Paragraph(_fmt_date(r.payment_date), st["cell"]),
            Paragraph(f"{_esc(r.destination_account)}<br/><font size=7 color='#6B7280'>{_esc(r.payment_method)}</font>", st["cell"]),
            Paragraph("<br/>".join(ref_parts) or "---", st["cell"]),
            Paragraph(_fmt_money(r.amount_received, r.payment_currency), st["cell_right"]),
            Paragraph(_fmt_money(ret_tot, cur), st["cell_right"]),
            Paragraph(_fmt_bs(r.exchange_diff_ves), st["cell_right"]),
        ])
    if len(rec_rows) == 1:
        rec_rows.append([Paragraph("Sin cobros registrados", st["cell"]), "", "", "", "", "", ""])

    rec_tbl = Table(
        rec_rows,
        colWidths=[1.15 * inch, 0.72 * inch, 1.38 * inch, 1.35 * inch, 0.95 * inch, 0.9 * inch, 0.95 * inch],
        repeatRows=1,
    )
    rec_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#ECFDF5")),
        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#D1D5DB")),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))
    story.append(rec_tbl)
    story.append(Spacer(1, 10))

    # Index of annexed pages
    proof_cnt = sum(1 for r in receipts if r.proof_image_url)
    iva_cnt = sum(1 for r in receipts if r.iva_retention_proof_url)
    islr_cnt = sum(1 for r in receipts if r.islr_retention_proof_url)
    svc_annex = f" · Anexo Relación Detallada de Servicios (N° REL-{_esc(invoice.invoice_number)})" if (invoice.source_type or "manual") == "service" else ""
    story.append(Paragraph(
        f"<b>Contenido del Expediente Unificado:</b> Carátula de Liquidación · Factura de Venta #{_esc(invoice.invoice_number)} · "
        f"{len(receipts)} Recibo(s) de Cobro · {proof_cnt} Capture(s) Bancario(s) · {iva_cnt} Comprobante(s) IVA · {islr_cnt} Comprobante(s) ISLR{svc_annex}.",
        st["sub"],
    ))

    doc.build(story)
    return buf.getvalue()



def build_service_delivery_order_pdf(
    invoice: SalesInvoice,
    customer: Customer,
    company_fiscal: Optional[Dict[str, Any]] = None,
) -> bytes:
    """
    Anexo operativo: Orden de Servicio / Control de Entrega para el Expediente Contable de Venta
    cuando la factura proviene del módulo de Servicios (Catering y Eventos).
    """
    comp = _resolve_company_fiscal(company_fiscal)
    st = _make_styles()
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=letter,
        leftMargin=0.55 * inch,
        rightMargin=0.55 * inch,
        topMargin=0.5 * inch,
        bottomMargin=0.5 * inch,
    )

    sref = invoice.service_reference_data or {}
    summaries = sref.get("services_summary") or []
    s_ids = sref.get("service_ids") or invoice.service_event_ids or []
    story: List[Any] = []

    banner_tbl = Table([[
        Paragraph(
            f"<b>{_esc(comp['legal_name'])}</b><br/>"
            f"<font size=8 color='#374151'>RIF: {_esc(comp['rif'])} · Soporte Operativo de Facturación</font>",
            st["title"],
        ),
        Paragraph(
            f"<font size=10.5><b>ORDEN DE SERVICIO / CONTROL DE ENTREGA</b></font><br/>"
            f"<font size=8.5 color='#047857'><b>Factura #{_esc(invoice.invoice_number)}</b></font><br/>"
            f"<font size=8 color='#4B5563'>Servicio(s): {', '.join(f'#{i}' for i in s_ids) or 'N/A'}</font>",
            ParagraphStyle("OrdRightH", parent=st["sub"], alignment=2, leading=12),
        ),
    ]], colWidths=[4.2 * inch, 3.2 * inch])
    banner_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#ECFDF5")),
        ("BOX", (0, 0), (-1, -1), 0.75, colors.HexColor("#6EE7B7")),
        ("LEFTPADDING", (0, 0), (-1, -1), 10),
        ("RIGHTPADDING", (0, 0), (-1, -1), 10),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    story.append(banner_tbl)
    story.append(Spacer(1, 10))

    meta_tbl = Table([
        [Paragraph("<b>Cliente:</b>", st["cell_bold"]), Paragraph(_esc(customer.legal_name), st["cell"]),
         Paragraph("<b>RIF:</b>", st["cell_bold"]), Paragraph(_esc(customer.rif), st["cell"])],
        [Paragraph("<b>Centro de Costo:</b>", st["cell_bold"]), Paragraph(_esc(sref.get("cost_center")), st["cell"]),
         Paragraph("<b>Responsable / Solicita:</b>", st["cell_bold"]), Paragraph(_esc(sref.get("responsible")), st["cell"])],
        [Paragraph("<b>Fecha(s) del Evento:</b>", st["cell_bold"]), Paragraph(_esc(sref.get("event_date")), st["cell"]),
         Paragraph("<b>Ubicación(es):</b>", st["cell_bold"]), Paragraph(_esc(sref.get("location")), st["cell"])],
    ], colWidths=[1.35 * inch, 2.35 * inch, 1.45 * inch, 2.25 * inch])
    meta_tbl.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#D1D5DB")),
        ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#F9FAFB")),
        ("BACKGROUND", (2, 0), (2, -1), colors.HexColor("#F9FAFB")),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    story.append(meta_tbl)
    story.append(Spacer(1, 10))

    for svc in summaries:
        story.append(Paragraph(
            f"SERVICIO #{svc.get('event_id')} — {_esc(svc.get('title'))} "
            f"(Solicita: {_esc(svc.get('responsible'))} · C.C.: {_esc(svc.get('cost_center'))})",
            st["section"],
        ))
        for idx, det in enumerate(svc.get("details") or [], start=1):
            hdr_txt = (
                f"<b>Jornada {idx}:</b> {_esc(det.get('service_date_fmt') or det.get('service_date'))} · "
                f"Hora: {_esc(det.get('service_time'))} · "
                f"Ubicación: {_esc(det.get('location'))} · "
                f"PAX: <b>{int(det.get('attendees') or 0)}</b>"
            )
            det_rows = [[Paragraph(hdr_txt, st["cell_bold"]), "", ""]]
            det_rows.append([
                Paragraph("<b>Ítem / Menú Entregado</b>", st["cell_bold"]),
                Paragraph("<b>Cantidad</b>", st["cell_center"]),
                Paragraph("<b>Unidad</b>", st["cell_center"]),
            ])
            s_items = det.get("selected_items") or []
            if s_items:
                for it in s_items:
                    det_rows.append([
                        Paragraph(_esc(it.get("name")), st["cell"]),
                        Paragraph(f"{float(it.get('quantity') or 1):g}", st["cell_center"]),
                        Paragraph(_esc(it.get("unit") or "Unidad"), st["cell_center"]),
                    ])
            else:
                det_rows.append([Paragraph("Servicio integral según contrato", st["cell"]), "1", "Servicio"])

            if det.get("additional_requirements") or det.get("observations"):
                extra = []
                if det.get("additional_requirements"):
                    extra.append(f"<b>Logística:</b> {_esc(det.get('additional_requirements'))}")
                if det.get("observations"):
                    extra.append(f"<b>Observaciones:</b> {_esc(det.get('observations'))}")
                det_rows.append([Paragraph(" · ".join(extra), st["cell"]), "", ""])

            det_tbl = Table(det_rows, colWidths=[4.9 * inch, 1.2 * inch, 1.3 * inch], repeatRows=2)
            t_style = [
                ("SPAN", (0, 0), (-1, 0)),
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F3F4F6")),
                ("BACKGROUND", (0, 1), (-1, 1), colors.HexColor("#1F2937")),
                ("TEXTCOLOR", (0, 1), (-1, 1), colors.white),
                ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#D1D5DB")),
                ("LEFTPADDING", (0, 0), (-1, -1), 5),
                ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                ("TOPPADDING", (0, 0), (-1, -1), 3.5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5),
            ]
            if det.get("additional_requirements") or det.get("observations"):
                t_style.append(("SPAN", (0, -1), (-1, -1)))
                t_style.append(("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#FFFBEB")))
            det_tbl.setStyle(TableStyle(t_style))
            story.append(det_tbl)
            story.append(Spacer(1, 6))

    story.append(Spacer(1, 18))
    story.append(Table([[
        Paragraph("_______________________________<br/><b>Entregado por (Operaciones)</b><br/>" + _esc(comp["legal_name"]), st["cell_center"]),
        Paragraph("_______________________________<br/><b>Recibido Conforme en Sitio</b><br/>Nombre / C.I. / Firma", st["cell_center"]),
    ]], colWidths=[3.7 * inch, 3.7 * inch]))

    doc.build(story)
    return buf.getvalue()


def build_service_annex_pdf(
    invoice: SalesInvoice,
    customer: Customer,
    company_fiscal: Optional[Dict[str, Any]] = None,
) -> bytes:
    """
    Anexo de Relación Detallada de Servicios (papel blanco carta, sin N° de Control).
    Complemento detallado de una Factura de Venta emitida en Modo Resumido (o Detallado)
    sobre Forma Libre de 1 hoja. Desglosa cada servicio incluido con fecha, hora, ubicación,
    PAX, responsable y todos los productos/platos consumidos, cuadrando al centavo con la factura.
    """
    comp = _resolve_company_fiscal(company_fiscal)
    st = _make_styles()
    th_white = ParagraphStyle(
        "AnnexThWhite",
        parent=st["cell_bold"],
        fontSize=7.5,
        leading=9.5,
        textColor=colors.white,
    )
    th_white_right = ParagraphStyle("AnnexThWhiteRight", parent=th_white, alignment=2)
    th_white_center = ParagraphStyle("AnnexThWhiteCenter", parent=th_white, alignment=1)
    cell_sm = ParagraphStyle("AnnexCellSm", parent=st["cell"], fontSize=7.8, leading=10)
    cell_sm_bold = ParagraphStyle("AnnexCellSmBold", parent=cell_sm, fontName="Helvetica-Bold")
    cell_sm_right = ParagraphStyle("AnnexCellSmRight", parent=cell_sm, alignment=2)
    cell_sm_right_bold = ParagraphStyle("AnnexCellSmRightBold", parent=cell_sm_bold, alignment=2)
    cell_sm_center = ParagraphStyle("AnnexCellSmCenter", parent=cell_sm, alignment=1)

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=letter,
        leftMargin=0.5 * inch,
        rightMargin=0.5 * inch,
        topMargin=0.5 * inch,
        bottomMargin=0.5 * inch,
    )

    cur = (invoice.currency or "USD").upper()
    rate = float(invoice.exchange_rate or 0.0)
    cur_factor = rate if cur == "VES" and rate > 0 else 1.0
    sref = invoice.service_reference_data or {}
    summaries = sref.get("services_summary") or []
    s_ids = sref.get("service_ids") or invoice.service_event_ids or []
    annex_ref = (sref.get("annex_reference") or f"REL-{invoice.invoice_number}").strip()
    cost_center_lbl = (sref.get("cost_center") or "N/A").strip()

    story: List[Any] = []

    # Encabezado corporativo (papel blanco estándar, SIN N° de Control)
    banner_tbl = Table([[
        Paragraph(
            f"<b>{_esc(comp['legal_name'])}</b><br/>"
            f"<font size=8 color='#374151'><b>RIF:</b> {_esc(comp['rif'])}"
            + (f" · <b>Tel:</b> {_esc(comp['fiscal_phone'])}" if comp.get("fiscal_phone") else "")
            + f"</font><br/><font size=7.5 color='#6B7280'>{_esc(comp['fiscal_address'])}</font>",
            st["title"],
        ),
        Paragraph(
            f"<font size=10><b>ANEXO · RELACIÓN DE SERVICIOS</b></font><br/>"
            f"<font size=9.5 color='#1E40AF'><b>N° {_esc(annex_ref)}</b></font><br/>"
            f"<font size=8 color='#374151'>Factura Asociada: <b>{_esc(invoice.invoice_number)}</b></font><br/>"
            f"<font size=7.5 color='#6B7280'>Fecha Emisión: {_fmt_date(invoice.issue_date)}</font>",
            ParagraphStyle("AnnexRightH", parent=st["sub"], alignment=2, leading=12),
        ),
    ]], colWidths=[4.55 * inch, 2.95 * inch])
    banner_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F8FAFC")),
        ("BOX", (0, 0), (-1, -1), 0.75, colors.HexColor("#CBD5E1")),
        ("LEFTPADDING", (0, 0), (-1, -1), 10),
        ("RIGHTPADDING", (0, 0), (-1, -1), 10),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    story.append(banner_tbl)
    story.append(Spacer(1, 8))

    # Datos del Cliente y Referencia General
    meta_rows = [
        [
            Paragraph("<b>Cliente / Razón Social:</b>", st["cell_bold"]),
            Paragraph(_esc(customer.legal_name), st["cell"]),
            Paragraph("<b>RIF:</b>", st["cell_bold"]),
            Paragraph(_esc(customer.rif), st["cell"]),
        ],
        [
            Paragraph("<b>Factura Asociada:</b>", st["cell_bold"]),
            Paragraph(f"<b>{_esc(invoice.invoice_number)}</b>", st["cell"]),
            Paragraph("<b>Centro de Costo:</b>", st["cell_bold"]),
            Paragraph(f"<b>{_esc(cost_center_lbl)}</b>", st["cell"]),
        ],
        [
            Paragraph("<b>Servicios Incluidos:</b>", st["cell_bold"]),
            Paragraph(
                f"{len(s_ids) or len(summaries)} servicio(s): {', '.join(f'#{i}' for i in s_ids) or 'N/A'}",
                st["cell"],
            ),
            Paragraph("<b>Moneda / Tasa BCV:</b>", st["cell_bold"]),
            Paragraph(f"{cur} · Bs. {_fmt_rate(rate)}", st["cell"]),
        ],
    ]
    meta_tbl = Table(meta_rows, colWidths=[1.4 * inch, 2.85 * inch, 1.3 * inch, 1.95 * inch])
    meta_tbl.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#E5E7EB")),
        ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#F9FAFB")),
        ("BACKGROUND", (2, 0), (2, -1), colors.HexColor("#F9FAFB")),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    story.append(meta_tbl)
    story.append(Spacer(1, 10))

    # Bloque desglosado por cada servicio facturado
    for svc in summaries:
        ev_id = svc.get("event_id")
        svc_title = svc.get("title") or "Servicio de Catering / Alimentación"
        svc_resp = svc.get("responsible") or "N/A"
        svc_cc = svc.get("cost_center") or cost_center_lbl
        details_list = svc.get("details") or []

        svc_dates = []
        svc_times = []
        svc_locs = []
        svc_pax = 0
        for d in details_list:
            df = d.get("service_date_fmt") or d.get("service_date") or ""
            if df and df not in svc_dates:
                svc_dates.append(df)
            tm = (d.get("service_time") or "").strip()
            if tm and tm not in svc_times:
                svc_times.append(tm)
            lc = (d.get("location") or "").strip()
            if lc and lc != "N/A" and lc not in svc_locs:
                svc_locs.append(lc)
            svc_pax += int(d.get("attendees") or 0)

        svc_hdr = Table([[
            Paragraph(
                f"<b>Servicio #{ev_id} — {_esc(svc_title)}</b><br/>"
                f"<font size=7.5 color='#374151'>"
                f"Fecha: <b>{_esc(', '.join(svc_dates) or '---')}</b>"
                + (f" · Hora: <b>{_esc(', '.join(svc_times))}</b>" if svc_times else "")
                + f" · Ubicación: <b>{_esc(', '.join(svc_locs) or 'N/A')}</b>"
                + f" · <b>{svc_pax} PAX</b>"
                + f" · Solicita: <b>{_esc(svc_resp)}</b>"
                + f" · CC: <b>{_esc(svc_cc)}</b></font>",
                ParagraphStyle("SvcBlkHdr", parent=st["cell"], fontSize=8.5, leading=11, textColor=colors.HexColor("#1E3A8A")),
            )
        ]], colWidths=[7.5 * inch])
        svc_hdr.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#EFF6FF")),
            ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#93C5FD")),
            ("LEFTPADDING", (0, 0), (-1, -1), 7),
            ("RIGHTPADDING", (0, 0), (-1, -1), 7),
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ]))

        item_rows: List[List[Any]] = [[
            Paragraph("Descripción / Producto Consumido", th_white),
            Paragraph("Unidad", th_white_center),
            Paragraph("Cant.", th_white_right),
            Paragraph(f"Precio Unit. ({cur})", th_white_right),
            Paragraph(f"Subtotal ({cur})", th_white_right),
        ]]

        svc_sub_total = 0.0
        for d in details_list:
            det_tag = ""
            if len(details_list) > 1:
                df = d.get("service_date_fmt") or d.get("service_date") or ""
                tm = d.get("service_time") or ""
                det_tag = f"[{df} {tm}] ".strip() + " "

            raw_items = d.get("selected_items") or []
            if raw_items:
                for s_item in raw_items:
                    qty = float(s_item.get("quantity") or 1.0)
                    unit = (s_item.get("unit") or "Unidad").strip()
                    by_case = bool(s_item.get("is_sold_by_case"))
                    units_per_case = int(s_item.get("units_per_case") or 1)
                    mult = units_per_case if (unit == "Caja" and by_case) else 1
                    unit_price_usd = float(s_item.get("price") or 0.0) * mult
                    unit_price_doc = round(unit_price_usd * cur_factor, 2)
                    line_sub = round(qty * unit_price_doc, 2)
                    svc_sub_total = round(svc_sub_total + line_sub, 2)

                    item_rows.append([
                        Paragraph(f"{_esc(det_tag, '')}{_esc(s_item.get('name') or 'Ítem de Servicio')}", cell_sm),
                        Paragraph(_esc(unit), cell_sm_center),
                        Paragraph(_fmt_qty(qty), cell_sm_right),
                        Paragraph(_fmt_money(unit_price_doc, cur), cell_sm_right),
                        Paragraph(_fmt_money(line_sub, cur), cell_sm_right_bold),
                    ])
            else:
                est_doc = round(float(d.get("estimated_amount") or 0.0) * cur_factor, 2)
                svc_sub_total = round(svc_sub_total + est_doc, 2)
                item_rows.append([
                    Paragraph(f"{_esc(det_tag, '')}{_esc(svc_title)} ({int(d.get('attendees') or 0)} PAX)", cell_sm),
                    Paragraph("Servicio", cell_sm_center),
                    Paragraph("1", cell_sm_right),
                    Paragraph(_fmt_money(est_doc, cur), cell_sm_right),
                    Paragraph(_fmt_money(est_doc, cur), cell_sm_right_bold),
                ])

        item_rows.append([
            Paragraph(f"<b>Subtotal Servicio #{ev_id}</b>", cell_sm_bold),
            "",
            "",
            "",
            Paragraph(f"<b>{_fmt_money(svc_sub_total, cur)}</b>", cell_sm_right_bold),
        ])

        svc_tbl = Table(
            item_rows,
            colWidths=[3.75 * inch, 0.85 * inch, 0.65 * inch, 1.10 * inch, 1.15 * inch],
            repeatRows=1,
        )
        svc_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F2937")),
            ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#D1D5DB")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -2), [colors.white, colors.HexColor("#F9FAFB")]),
            ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#F3F4F6")),
            ("SPAN", (0, -1), (3, -1)),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ]))

        story.append(KeepTogether([svc_hdr, svc_tbl, Spacer(1, 10)]))

    # Cuadro de Totales Generales (cuadra al centavo con la Factura Fiscal)
    sub_exempt = round(float(invoice.subtotal_exempt or 0.0), 2)
    sub_tax16 = round(float(invoice.subtotal_taxable_16 or 0.0), 2)
    sub_tax8 = round(float(invoice.subtotal_taxable_8 or 0.0), 2)
    subtotal_net = round(sub_exempt + sub_tax16 + sub_tax8, 2)
    tax_amount = round(float(invoice.tax_amount or 0.0), 2)
    igtf_amount = round(float(invoice.igtf_amount or 0.0), 2) if invoice.apply_igtf else 0.0
    total_amount = round(float(invoice.total_amount or 0.0), 2)

    tot_rows: List[List[Any]] = [
        [Paragraph("Subtotal Servicios:", st["cell"]), Paragraph(_fmt_money(subtotal_net, cur), st["cell_right"])],
        [Paragraph("Monto Exento (0%):", st["cell"]), Paragraph(_fmt_money(sub_exempt, cur), st["cell_right"])],
    ]
    if sub_tax16 > 0 or sub_tax8 == 0:
        tot_rows.append([Paragraph("Base Imponible (16%):", st["cell"]), Paragraph(_fmt_money(sub_tax16, cur), st["cell_right"])])
    if sub_tax8 > 0:
        tot_rows.append([Paragraph("Base Imponible (8%):", st["cell"]), Paragraph(_fmt_money(sub_tax8, cur), st["cell_right"])])
    tot_rows.append([Paragraph("IVA:", st["cell"]), Paragraph(_fmt_money(tax_amount, cur), st["cell_right"])])
    if invoice.apply_igtf and igtf_amount > 0:
        tot_rows.append([Paragraph("IGTF (3%):", st["cell"]), Paragraph(_fmt_money(igtf_amount, cur), st["cell_right"])])
    tot_rows.append([
        Paragraph("<b>TOTAL GENERAL FACTURA:</b>", st["cell_bold"]),
        Paragraph(f"<b>{_fmt_money(total_amount, cur)}</b>", st["cell_right_bold"]),
    ])

    tot_tbl = Table(tot_rows, colWidths=[1.95 * inch, 1.35 * inch])
    tot_tbl.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#CBD5E1")),
        ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#ECFDF5")),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
    ]))

    if cur == "USD" and rate > 0:
        annex_exempt_bs = round(sub_exempt * rate, 2)
        annex_base16_bs = round(sub_tax16 * rate, 2)
        annex_base8_bs = round(sub_tax8 * rate, 2)
        annex_iva16_bs = round(annex_base16_bs * 0.16, 2)
        annex_iva8_bs = round(annex_base8_bs * 0.08, 2)
        annex_igtf_bs = round(igtf_amount * rate, 2) if (invoice.apply_igtf and igtf_amount > 0) else 0.0
        annex_total_bs = round(
            annex_exempt_bs + annex_base16_bs + annex_base8_bs + annex_iva16_bs + annex_iva8_bs + annex_igtf_bs,
            2,
        )
        equiv_str = f"Equivalente en Bolívares (Tasa BCV Bs. {_fmt_rate(rate)}): <b>{_fmt_bs(annex_total_bs)}</b>"
    else:
        equiv_str = f"Equivalente Referencial USD (Tasa BCV Bs. {_fmt_rate(rate)}): <b>{_fmt_money(invoice.total_amount_usd, 'USD')}</b>"
    note_box = Table([[
        Paragraph(
            f"<b>Soporte Detallado de Facturación (Sin valor fiscal)</b><br/>"
            f"Este documento constituye el desglose operativo de los servicios agrupados en la "
            f"Factura N° <b>{_esc(invoice.invoice_number)}</b>.<br/><br/>"
            f"{equiv_str}",
            st["cell"],
        )
    ]], colWidths=[4.0 * inch])
    note_box.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F8FAFC")),
        ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 7),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))

    summary_wrap = Table([[note_box, "", tot_tbl]], colWidths=[4.0 * inch, 0.2 * inch, 3.3 * inch])
    summary_wrap.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))
    story.append(KeepTogether([summary_wrap, Spacer(1, 14)]))

    story.append(Paragraph(
        f"Anexo N° {_esc(annex_ref)} · Documento de soporte sin N° de Control fiscal · Generado por ArreguiHub el {datetime.now().strftime('%d/%m/%Y %H:%M')}",
        ParagraphStyle("AnnexFoot", parent=st["sub"], alignment=1, fontSize=7),
    ))

    doc.build(story)
    return buf.getvalue()



def build_sales_accounting_packet_pdf(
    invoice: SalesInvoice,
    customer: Customer,
    company_fiscal: Optional[Dict[str, Any]] = None,
    include_cover: bool = True,
    include_invoice: bool = True,
    include_receipts: bool = True,
    include_attachments: bool = True,
    batch_lookup: Optional[Dict[int, Dict[str, Any]]] = None,
) -> bytes:
    writer = PdfWriter()

    def _add_pdf_bytes(raw: bytes):
        reader = PdfReader(io.BytesIO(raw))
        for p in reader.pages:
            writer.add_page(p)

    if include_cover:
        _add_pdf_bytes(_build_sales_cover_pdf(invoice, customer, company_fiscal))

    if include_invoice:
        _add_pdf_bytes(build_sales_invoice_pdf(invoice, customer, company_fiscal))

    rendered_batch_ids = set()
    for r in (invoice.receipts or []):
        batch_entry = (batch_lookup or {}).get(r.batch_id) if r.batch_id else None
        if batch_entry and r.batch_id not in rendered_batch_ids:
            rendered_batch_ids.add(r.batch_id)
            batch_obj: SalesReceiptBatch = batch_entry["batch"]
            batch_apps: List[Dict[str, Any]] = batch_entry["applications"]
            if include_receipts:
                _add_pdf_bytes(
                    build_sales_receipt_batch_pdf(
                        batch_obj,
                        batch_apps,
                        customer,
                        company_fiscal,
                        include_proof_attachment=False,
                    )
                )
            if include_attachments and batch_obj.proof_image_url:
                _append_asset_to_writer(
                    writer,
                    batch_obj.proof_image_url,
                    header_label=f"CAPTURE DE COBRO CONSOLIDADO · {batch_obj.receipt_number} · Factura #{invoice.invoice_number}",
                    sub_label=(
                        f"{batch_obj.destination_account} · {batch_obj.payment_method} · "
                        f"Ref: {batch_obj.reference_number or 'N/A'} · "
                        f"{_fmt_money(batch_obj.total_amount_received, batch_obj.payment_currency)}"
                    ),
                )
        elif not batch_entry:
            if include_receipts:
                _add_pdf_bytes(build_sales_receipt_pdf(r, invoice, customer, company_fiscal))
            if include_attachments and r.proof_image_url:
                _append_asset_to_writer(
                    writer,
                    r.proof_image_url,
                    header_label=f"CAPTURE DE COBRO · {r.receipt_number} · Factura #{invoice.invoice_number}",
                    sub_label=f"{r.destination_account} · {r.payment_method} · Ref: {r.reference_number or 'N/A'} · {_fmt_money(r.amount_received, r.payment_currency)}",
                )

        if include_attachments:
            if r.iva_retention_proof_url:
                _append_asset_to_writer(
                    writer,
                    r.iva_retention_proof_url,
                    header_label=f"COMPROBANTE RETENCIÓN IVA · N° {r.iva_retention_number or 'N/A'}",
                    sub_label=f"Cliente: {customer.legal_name} · Factura #{invoice.invoice_number} · {_fmt_money(r.iva_retention_amount, invoice.currency)}",
                )
            if r.islr_retention_proof_url:
                _append_asset_to_writer(
                    writer,
                    r.islr_retention_proof_url,
                    header_label=f"COMPROBANTE RETENCIÓN ISLR · N° {r.islr_retention_number or 'N/A'}",
                    sub_label=f"Cliente: {customer.legal_name} · Factura #{invoice.invoice_number} · {_fmt_money(r.islr_retention_amount, invoice.currency)}",
                )

    # Automatically annex Relación Detallada de Servicios when originated from Services
    if (invoice.source_type or "manual") == "service" and invoice.service_reference_data:
        _add_pdf_bytes(build_service_annex_pdf(invoice, customer, company_fiscal))

    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


# ==============================================================================
# 4. ESTADO DE CUENTA POR CLIENTE (PDF)
# ==============================================================================
def build_customer_statement_pdf(
    customer: Customer,
    kpis: Dict[str, Any],
    open_invoices: List[Dict[str, Any]],
    credit_entries: List[CustomerCreditLedger],
    company_fiscal: Optional[Dict[str, Any]] = None,
    latest_bcv_rate: float = 0.0,
) -> bytes:
    comp = _resolve_company_fiscal(company_fiscal)
    st = _make_styles()
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=letter,
        leftMargin=0.5 * inch,
        rightMargin=0.5 * inch,
        topMargin=0.5 * inch,
        bottomMargin=0.5 * inch,
    )

    story: List[Any] = []
    today_str = date.today().strftime("%d/%m/%Y")

    banner_tbl = Table([[
        Paragraph(
            f"<b>{_esc(comp['legal_name'])}</b><br/>"
            f"<font size=8 color='#4B5563'>RIF: {_esc(comp['rif'])} · {_esc(comp['fiscal_phone'])}</font>",
            st["title"],
        ),
        Paragraph(
            f"<font size=11><b>ESTADO DE CUENTA</b></font><br/>"
            f"<font size=8 color='#4B5563'>Fecha de Corte: <b>{today_str}</b></font><br/>"
            + (f"<font size=7.5 color='#1E40AF'>Tasa BCV Ref.: Bs. {_fmt_rate(latest_bcv_rate)}</font>" if latest_bcv_rate > 0 else ""),
            ParagraphStyle("StmtRightH", parent=st["sub"], alignment=2, leading=12),
        ),
    ]], colWidths=[4.5 * inch, 3.0 * inch])
    banner_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F3F4F6")),
        ("BOX", (0, 0), (-1, -1), 0.75, colors.HexColor("#D1D5DB")),
        ("LEFTPADDING", (0, 0), (-1, -1), 10),
        ("RIGHTPADDING", (0, 0), (-1, -1), 10),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    story.append(banner_tbl)
    story.append(Spacer(1, 8))

    # Client info
    c_rows = [
        [Paragraph("<b>Cliente:</b>", st["cell_bold"]), Paragraph(_esc(customer.legal_name), st["cell"]),
         Paragraph("<b>RIF / C.I.:</b>", st["cell_bold"]), Paragraph(_esc(customer.rif), st["cell"])],
        [Paragraph("<b>Dirección Fiscal:</b>", st["cell_bold"]), Paragraph(_esc(customer.fiscal_address), st["cell"]),
         Paragraph("<b>Condición Pago:</b>", st["cell_bold"]), Paragraph(f"{_esc(customer.payment_condition)} ({customer.credit_days} días)", st["cell"])],
        [Paragraph("<b>Condición IVA:</b>", st["cell_bold"]), Paragraph(_esc(customer.iva_condition), st["cell"]),
         Paragraph("<b>Límite Crédito:</b>", st["cell_bold"]), Paragraph(_fmt_money(customer.credit_limit_usd, "USD"), st["cell"])],
    ]
    c_tbl = Table(c_rows, colWidths=[1.2 * inch, 3.2 * inch, 1.25 * inch, 1.85 * inch])
    c_tbl.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#E5E7EB")),
        ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#F9FAFB")),
        ("BACKGROUND", (2, 0), (2, -1), colors.HexColor("#F9FAFB")),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    story.append(c_tbl)
    story.append(Spacer(1, 8))

    # KPI Summary Strip
    net_usd = round(
        float(kpis.get("total_receivable_usd", 0.0))
        - float(kpis.get("credit_balance_usd", 0.0)),
        2,
    )
    kpi_headers = ["Saldo Por Cobrar", "Saldo Vencido", "Ret. Pendientes", "Saldo a Favor", "Saldo Neto"]
    kpi_vals = [
        f"{_fmt_money(kpis.get('total_receivable_usd', 0), 'USD')}\n{_fmt_bs(kpis.get('total_receivable_ves', 0))}",
        f"{_fmt_money(kpis.get('overdue_balance_usd', 0), 'USD')}\n({kpis.get('overdue_invoices_count', 0)} fact.)",
        f"{_fmt_money(kpis.get('pending_retentions_usd', 0), 'USD')}\n{_fmt_bs(kpis.get('pending_retentions_ves', 0))}",
        f"{_fmt_money(kpis.get('credit_balance_usd', 0), 'USD')}\n{_fmt_bs(kpis.get('credit_balance_ves', 0))}",
        _fmt_money(net_usd, "USD"),
    ]
    kpi_tbl = Table([kpi_headers, kpi_vals], colWidths=[1.5 * inch] * 5)
    kpi_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F2937")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 1), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, 0), 7.5),
        ("FONTSIZE", (0, 1), (-1, 1), 8),
        ("ALIGN", (0, 0), (-1, -1), "RIGHT"),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#D1D5DB")),
        ("BACKGROUND", (1, 1), (1, 1), colors.HexColor("#FEF2F2")),
        ("BACKGROUND", (3, 1), (3, 1), colors.HexColor("#ECFDF5")),
        ("BACKGROUND", (4, 1), (4, 1), colors.HexColor("#EFF6FF")),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
    ]))
    story.append(kpi_tbl)
    story.append(Spacer(1, 8))

    # Aging Table (Antigüedad de Saldos)
    story.append(Paragraph("ANTIGÜEDAD DE SALDOS (USD EQUIVALENTE)", st["section"]))
    aging_tbl = Table([
        ["Vigente (Por Vencer)", "Mora 0 - 15 días", "Mora 16 - 30 días", "Mora +30 días", "Total Abierto"],
        [
            _fmt_money(kpis.get("aging_current_usd", 0), "USD"),
            _fmt_money(kpis.get("aging_0_15_usd", 0), "USD"),
            _fmt_money(kpis.get("aging_16_30_usd", 0), "USD"),
            _fmt_money(kpis.get("aging_over_30_usd", 0), "USD"),
            _fmt_money(kpis.get("total_receivable_usd", 0), "USD"),
        ],
    ], colWidths=[1.5 * inch] * 5)
    aging_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F3F4F6")),
        ("FONTNAME", (0, 0), (-1, 1), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, 1), 8),
        ("ALIGN", (0, 0), (-1, -1), "RIGHT"),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#D1D5DB")),
        ("TEXTCOLOR", (3, 1), (3, 1), colors.HexColor("#DC2626")),
        ("TOPPADDING", (0, 0), (-1, -1), 4.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4.5),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
    ]))
    story.append(aging_tbl)
    story.append(Spacer(1, 8))

    # Open Invoices Table
    story.append(Paragraph(f"FACTURAS ABIERTAS ({len(open_invoices)})", st["section"]))
    inv_rows = [[
        Paragraph("<b>Factura</b>", st["cell_bold"]),
        Paragraph("<b>Emisión</b>", st["cell_bold"]),
        Paragraph("<b>Vencim.</b>", st["cell_bold"]),
        Paragraph("<b>Mora</b>", st["cell_center"]),
        Paragraph("<b>Total</b>", st["cell_right_bold"]),
        Paragraph("<b>Cobrado/Ret.</b>", st["cell_right_bold"]),
        Paragraph("<b>Ret. Pend.</b>", st["cell_right_bold"]),
        Paragraph("<b>Saldo</b>", st["cell_right_bold"]),
        Paragraph("<b>Estado</b>", st["cell_center"]),
    ]]
    for inv in open_invoices:
        cur = inv["currency"]
        mora = int(inv.get("days_overdue", 0) or 0)
        cob_ret = float(inv.get("amount_collected", 0)) + float(inv.get("iva_retained", 0)) + float(inv.get("islr_retained", 0))
        ret_pend = max(0.0, (float(inv.get("expected_iva_retention", 0)) - float(inv.get("iva_retained", 0)))) + max(
            0.0, (float(inv.get("expected_islr_retention", 0)) - float(inv.get("islr_retained", 0)))
        )
        inv_rows.append([
            Paragraph(f"{_esc(inv['invoice_number'])}<br/><font size=6.5 color='#6B7280'>{cur}</font>", st["cell_bold"]),
            Paragraph(_fmt_date(inv["issue_date"]), st["cell"]),
            Paragraph(_fmt_date(inv["due_date"]), st["cell"]),
            Paragraph(f"{mora}d" if mora > 0 else "Al día", st["cell_center"]),
            Paragraph(_fmt_money(inv["total_amount"], cur), st["cell_right"]),
            Paragraph(_fmt_money(cob_ret, cur), st["cell_right"]),
            Paragraph(_fmt_money(ret_pend, cur), st["cell_right"]),
            Paragraph(_fmt_money(inv["balance_due"], cur), st["cell_right_bold"]),
            Paragraph(_esc(inv["status"]), st["cell_center"]),
        ])
    if len(inv_rows) == 1:
        inv_rows.append([Paragraph("El cliente no posee facturas pendientes.", st["cell"]), "", "", "", "", "", "", "", ""])

    inv_tbl = Table(
        inv_rows,
        colWidths=[0.98 * inch, 0.72 * inch, 0.72 * inch, 0.48 * inch, 0.92 * inch, 0.92 * inch, 0.85 * inch, 0.95 * inch, 0.96 * inch],
        repeatRows=1,
    )
    inv_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F2937")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#D1D5DB")),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F9FAFB")]),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("LEFTPADDING", (0, 0), (-1, -1), 3.5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 3.5),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    story.append(inv_tbl)

    if credit_entries:
        story.append(Spacer(1, 8))
        story.append(Paragraph(f"MOVIMIENTOS DE SALDO A FAVOR / ANTICIPOS ({len(credit_entries)})", st["section"]))
        cr_rows = [[
            Paragraph("<b>Fecha</b>", st["cell_bold"]),
            Paragraph("<b>Tipo</b>", st["cell_bold"]),
            Paragraph("<b>Descripción</b>", st["cell_bold"]),
            Paragraph("<b>Monto USD</b>", st["cell_right_bold"]),
            Paragraph("<b>Monto Bs.</b>", st["cell_right_bold"]),
        ]]
        for ce in credit_entries[:20]:
            sign = "+" if ce.entry_type == "CREDIT" else "-"
            cr_rows.append([
                Paragraph(_fmt_date(ce.entry_date), st["cell"]),
                Paragraph("Abono / Excedente" if ce.entry_type == "CREDIT" else "Aplicado a Factura", st["cell"]),
                Paragraph(_esc(ce.description), st["cell"]),
                Paragraph(f"{sign}{_fmt_money(ce.amount_usd, 'USD')}", st["cell_right"]),
                Paragraph(f"{sign}{_fmt_bs(ce.amount_ves)}", st["cell_right"]),
            ])
        cr_tbl = Table(cr_rows, colWidths=[0.85 * inch, 1.3 * inch, 3.15 * inch, 1.1 * inch, 1.1 * inch], repeatRows=1)
        cr_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#ECFDF5")),
            ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#D1D5DB")),
            ("TOPPADDING", (0, 0), (-1, -1), 3.5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5),
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ]))
        story.append(cr_tbl)

    story.append(Spacer(1, 12))
    story.append(Paragraph(
        f"Estado de Cuenta generado automáticamente por ArreguiHub · {datetime.now().strftime('%d/%m/%Y %H:%M')}",
        ParagraphStyle("StmtFoot", parent=st["sub"], alignment=1, fontSize=7),
    ))
    doc.build(story)
    return buf.getvalue()



# ==============================================================================
# 5. ESTADO DE CUENTA POR CLIENTE (EXCEL .XLSX NATIVO SIN DEPENDENCIAS EXTERNAS)
# ==============================================================================
def _col_letter(col_idx: int) -> str:
    res = ""
    n = col_idx
    while n > 0:
        n, rem = divmod(n - 1, 26)
        res = chr(65 + rem) + res
    return res


def _build_sheet_xml(rows: List[List[Any]], header_row_indices: List[int], col_widths: List[float]) -> str:
    cols_xml = "".join(
        f'<col min="{i}" max="{i}" width="{w}" customWidth="1"/>'
        for i, w in enumerate(col_widths, start=1)
    )
    rows_xml_parts = []
    for r_idx, row in enumerate(rows, start=1):
        is_hdr = r_idx in header_row_indices
        cells = []
        for c_idx, val in enumerate(row, start=1):
            ref = f"{_col_letter(c_idx)}{r_idx}"
            if val is None or val == "":
                continue
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                style = "2" if is_hdr else "3"
                cells.append(f'<c r="{ref}" s="{style}"><v>{val}</v></c>')
            else:
                style = "1" if is_hdr else "0"
                safe = xml_escape(str(val))
                cells.append(f'<c r="{ref}" t="inlineStr" s="{style}"><is><t>{safe}</t></is></c>')
        rows_xml_parts.append(f'<row r="{r_idx}">{"".join(cells)}</row>')

    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"<cols>{cols_xml}</cols>"
        f'<sheetData>{"".join(rows_xml_parts)}</sheetData>'
        "</worksheet>"
    )


def build_customer_statement_xlsx(
    customer: Customer,
    kpis: Dict[str, Any],
    open_invoices: List[Dict[str, Any]],
    credit_entries: List[CustomerCreditLedger],
    company_fiscal: Optional[Dict[str, Any]] = None,
    latest_bcv_rate: float = 0.0,
) -> bytes:
    comp = _resolve_company_fiscal(company_fiscal)
    net_usd = round(float(kpis.get("total_receivable_usd", 0.0)) - float(kpis.get("credit_balance_usd", 0.0)), 2)

    sheet1_rows: List[List[Any]] = [
        [comp["legal_name"], f"RIF: {comp['rif']}", "", "ESTADO DE CUENTA DE CLIENTE", f"Corte: {date.today().strftime('%d/%m/%Y')}"],
        ["Cliente", customer.legal_name, "RIF", customer.rif, f"Condición IVA: {customer.iva_condition}"],
        ["Dirección Fiscal", customer.fiscal_address, "Condición Pago", f"{customer.payment_condition} ({customer.credit_days}d)", f"Tasa BCV Ref.: {round(latest_bcv_rate, 4)}"],
        [],
        ["RESUMEN EJECUTIVO", "Límite Crédito USD", "Crédito Disponible USD", "Saldo Por Cobrar USD", "Saldo Vencido USD", "Retenciones Pend. USD", "Saldo a Favor USD", "Saldo Neto USD"],
        [
            "Totales",
            round(float(kpis.get("credit_limit_usd", 0)), 2),
            round(float(kpis.get("available_credit_usd", 0)), 2),
            round(float(kpis.get("total_receivable_usd", 0)), 2),
            round(float(kpis.get("overdue_balance_usd", 0)), 2),
            round(float(kpis.get("pending_retentions_usd", 0)), 2),
            round(float(kpis.get("credit_balance_usd", 0)), 2),
            net_usd,
        ],
        [],
        ["ANTIGÜEDAD DE SALDOS (USD)", "Vigente (Por Vencer)", "Mora 0 - 15 días", "Mora 16 - 30 días", "Mora +30 días", "Total Abierto USD"],
        [
            "Distribución",
            round(float(kpis.get("aging_current_usd", 0)), 2),
            round(float(kpis.get("aging_0_15_usd", 0)), 2),
            round(float(kpis.get("aging_16_30_usd", 0)), 2),
            round(float(kpis.get("aging_over_30_usd", 0)), 2),
            round(float(kpis.get("total_receivable_usd", 0)), 2),
        ],
        [],
        [
            "N° Factura", "N° Control", "Fecha Emisión", "Fecha Vencimiento", "Días Mora",
            "Moneda", "Tasa BCV", "Total Factura", "Cobrado", "Ret. IVA Recibida",
            "Ret. ISLR Recibida", "Ret. Pendiente", "Saldo Pendiente", "Estado",
        ],
    ]
    for inv in open_invoices:
        ret_pend = max(0.0, float(inv.get("expected_iva_retention", 0)) - float(inv.get("iva_retained", 0))) + max(
            0.0, float(inv.get("expected_islr_retention", 0)) - float(inv.get("islr_retained", 0))
        )
        sheet1_rows.append([
            inv["invoice_number"],
            inv.get("control_number") or "",
            _fmt_date(inv["issue_date"]),
            _fmt_date(inv["due_date"]),
            int(inv.get("days_overdue", 0) or 0),
            inv["currency"],
            round(float(inv.get("exchange_rate", 0)), 4),
            round(float(inv.get("total_amount", 0)), 2),
            round(float(inv.get("amount_collected", 0)), 2),
            round(float(inv.get("iva_retained", 0)), 2),
            round(float(inv.get("islr_retained", 0)), 2),
            round(ret_pend, 2),
            round(float(inv.get("balance_due", 0)), 2),
            inv["status"],
        ])

    sheet2_rows: List[List[Any]] = [
        ["Fecha", "Tipo Movimiento", "Moneda", "Monto", "Equiv. USD", "Equiv. Bs.", "Tasa BCV", "Descripción"],
    ]
    for ce in credit_entries:
        sign = 1 if ce.entry_type == "CREDIT" else -1
        sheet2_rows.append([
            _fmt_date(ce.entry_date),
            "Excedente / Anticipo (+)" if ce.entry_type == "CREDIT" else "Aplicado a Factura (-)",
            ce.currency,
            round(sign * float(ce.amount or 0), 2),
            round(sign * float(ce.amount_usd or 0), 2),
            round(sign * float(ce.amount_ves or 0), 2),
            round(float(ce.exchange_rate or 0), 4),
            ce.description,
        ])

    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<fonts count="2">'
        '<font><sz val="10"/><name val="Calibri"/></font>'
        '<font><b/><sz val="10"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>'
        '</fonts>'
        '<fills count="3">'
        '<fill><patternFill patternType="none"/></fill>'
        '<fill><patternFill patternType="gray125"/></fill>'
        '<fill><patternFill patternType="solid"><fgColor rgb="FF1F2937"/></patternFill></fill>'
        '</fills>'
        '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="4">'
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
        '<xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/>'
        '<xf numFmtId="4" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1" applyNumberFormat="1"/>'
        '<xf numFmtId="4" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
        '</cellXfs>'
        '</styleSheet>'
    )

    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        '</Types>'
    )

    root_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        '</Relationships>'
    )

    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets>'
        '<sheet name="Estado de Cuenta" sheetId="1" r:id="rId1"/>'
        '<sheet name="Anticipos y Saldos" sheetId="2" r:id="rId2"/>'
        '</sheets>'
        '</workbook>'
    )

    workbook_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/>'
        '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        '</Relationships>'
    )

    s1_xml = _build_sheet_xml(
        sheet1_rows,
        header_row_indices=[1, 5, 8, 11],
        col_widths=[18, 16, 15, 16, 11, 10, 12, 15, 15, 16, 16, 15, 16, 18],
    )
    s2_xml = _build_sheet_xml(
        sheet2_rows,
        header_row_indices=[1],
        col_widths=[14, 24, 10, 14, 14, 16, 12, 42],
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types_xml)
        zf.writestr("_rels/.rels", root_rels_xml)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels_xml)
        zf.writestr("xl/styles.xml", styles_xml)
        zf.writestr("xl/worksheets/sheet1.xml", s1_xml)
        zf.writestr("xl/worksheets/sheet2.xml", s2_xml)

    return buf.getvalue()
