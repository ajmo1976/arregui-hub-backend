import csv
import io
import logging
import os
import re
import zipfile
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from xml.sax.saxutils import escape as xml_escape

import requests
from PIL import Image, ImageOps
from pypdf import PdfReader, PdfWriter
from reportlab.lib import colors
from reportlab.lib.pagesizes import landscape, letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas as rl_canvas
from reportlab.platypus import Image as RLImage, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from ..models.inventory_models import InventoryPurchase, InventoryPayment
from ..utils.s3 import download_bytes_from_s3, extract_s3_bucket_and_key

logger = logging.getLogger(__name__)

VET_TZ = timezone(timedelta(hours=-4))


def _now_vet() -> datetime:
    return datetime.now(VET_TZ)

PAGE_W, PAGE_H = letter  # 612 x 792 pt

DEFAULT_COMPANY_FISCAL: Dict[str, Any] = {
    "legal_name": "INVERSIONES ARREGUI, C.A.",
    "rif": "J-00206701-2",
    "fiscal_address": "Avenida Los Palos Grandes 3ra, entre tercera y cuarta transversal, quinta Naranjal N° 27, Sector Los Palos Grandes, Municipio Chacao, Estado Miranda, Caracas, Venezuela.",
    "fiscal_phone": "(0212) 202.37.60",
    "signature_stamp_url": None,
}


def _resolve_company_fiscal(company_fiscal: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    src = company_fiscal or {}
    return {
        "legal_name": (src.get("legal_name") or "").strip() or DEFAULT_COMPANY_FISCAL["legal_name"],
        "rif": (src.get("rif") or "").strip() or DEFAULT_COMPANY_FISCAL["rif"],
        "fiscal_address": (src.get("fiscal_address") or "").strip() or DEFAULT_COMPANY_FISCAL["fiscal_address"],
        "fiscal_phone": (src.get("fiscal_phone") or "").strip() or DEFAULT_COMPANY_FISCAL["fiscal_phone"],
        "signature_stamp_url": (src.get("signature_stamp_url") or "").strip() or None,
    }


def _esc(text: Optional[str], fallback: str = "---") -> str:
    val = (text or "").strip()
    return xml_escape(val if val else fallback)


def _fmt_pct_ve(val: float, decimals: int = 2) -> str:
    v = float(val or 0.0)
    return f"{v:,.{decimals}f}%".replace(",", "X").replace(".", ",").replace("X", ".")


def _fmt_bs(amount: float) -> str:
    val = float(amount or 0.0)
    s = f"{val:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"Bs. {s}"


def can_generate_retention_certificate(purchase: InventoryPurchase) -> bool:
    """
    Indica si una factura aplica para generar el Comprobante de Retención oficial (IVA y/o ISLR):
    requiere retención de IVA > 0 o ISLR > 0, y al menos un pago registrado o correlativo asignado.
    """
    if (purchase.document_type or "Factura") != "Factura":
        return False
    has_ret = float(purchase.iva_retention or 0.0) > 0.0 or float(purchase.islr_retention or 0.0) > 0.0
    if not has_ret:
        return False
    has_payment = bool(purchase.payments)
    has_correlative = bool((purchase.iva_retention_number or "").strip())
    return has_payment or has_correlative


def _fmt_money(amount: float, currency: Optional[str] = "USD") -> str:
    val = float(amount or 0.0)
    if (currency or "USD").upper() == "VES":
        s = f"{val:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
        return f"Bs. {s}"
    return f"${val:,.2f}"


def _fmt_date(dt_val) -> str:
    if not dt_val:
        return "---"
    try:
        return dt_val.strftime("%d/%m/%Y")
    except Exception:
        return str(dt_val)[:10]


def _safe_filename(text: str, max_len: int = 36) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", (text or "").strip())
    return cleaned.strip("_")[:max_len] or "DOC"


def _load_asset_bytes(url: Optional[str]) -> Optional[Tuple[bytes, str]]:
    """
    Loads file bytes from:
      1. Private project S3 bucket via boto3 (direct authenticated get_object),
      2. External HTTP(S) URL via requests, or
      3. Local `static/...` path (development fallback).
    Returns (bytes, extension_lower) or None if unavailable.
    """
    if not url:
        return None
    url_clean = url.strip()
    if not url_clean:
        return None

    # 1. Direct authenticated read from private ArreguiHub S3 bucket
    if extract_s3_bucket_and_key(url_clean):
        return download_bytes_from_s3(url_clean)

    ext = os.path.splitext(url_clean.split("?")[0])[1].lower()

    # 2. External HTTP(S) URL
    if url_clean.startswith("http://") or url_clean.startswith("https://"):
        try:
            resp = requests.get(url_clean, timeout=20)
            resp.raise_for_status()
            if not ext:
                ct = (resp.headers.get("Content-Type") or "").lower()
                if "pdf" in ct:
                    ext = ".pdf"
                elif "png" in ct:
                    ext = ".png"
                else:
                    ext = ".jpg"
            return resp.content, ext
        except Exception as e:
            logger.warning(f"No se pudo descargar anexo remoto {url_clean}: {e}")
            return None

    # 3. Local static path (relative to backend/ working directory)
    rel_path = url_clean.split("?")[0].lstrip("/")
    candidates = [
        rel_path,
        os.path.join("backend", rel_path),
    ]
    for path in candidates:
        if os.path.exists(path) and os.path.isfile(path):
            try:
                with open(path, "rb") as f:
                    return f.read(), ext or ".bin"
            except Exception as e:
                logger.warning(f"No se pudo leer anexo local {path}: {e}")
                return None

    logger.warning(f"Archivo adjunto no encontrado en disco: {url_clean}")
    return None


def _image_bytes_to_pdf_page(
    img_bytes: bytes,
    header_label: Optional[str] = None,
    sub_label: Optional[str] = None,
) -> bytes:
    """
    Converts a single image (JPG/PNG/WEBP/HEIC-converted) to a clean Letter-sized PDF page,
    fixing EXIF orientation and preserving aspect ratio with optional top accounting header.
    """
    img = Image.open(io.BytesIO(img_bytes))
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "P"):
        bg = Image.new("RGB", img.size, (255, 255, 255))
        if img.mode == "P":
            img = img.convert("RGBA")
        bg.paste(img, mask=img.split()[-1] if img.mode in ("RGBA", "LA") else None)
        img = bg
    elif img.mode != "RGB":
        img = img.convert("RGB")

    # Downscale giant phone photos gently to keep PDF fast & crisp for printing (max ~1800px)
    max_dim = 1800
    if max(img.size) > max_dim:
        img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)

    jpeg_buf = io.BytesIO()
    img.save(jpeg_buf, format="JPEG", quality=88, optimize=True)
    jpeg_buf.seek(0)

    out_buf = io.BytesIO()
    c = rl_canvas.Canvas(out_buf, pagesize=letter)
    margin_x = 0.45 * inch
    margin_bottom = 0.45 * inch
    top_reserved = 0.45 * inch

    if header_label:
        top_reserved = 0.85 * inch
        c.setFillColor(colors.HexColor("#F3F4F6"))
        c.roundRect(margin_x, PAGE_H - 0.72 * inch, PAGE_W - 2 * margin_x, 0.44 * inch, 6, fill=1, stroke=0)
        c.setFillColor(colors.HexColor("#111827"))
        c.setFont("Helvetica-Bold", 9.5)
        c.drawString(margin_x + 10, PAGE_H - 0.46 * inch, header_label[:105])
        if sub_label:
            c.setFillColor(colors.HexColor("#4B5563"))
            c.setFont("Helvetica", 8)
            c.drawString(margin_x + 10, PAGE_H - 0.62 * inch, sub_label[:125])

    avail_w = PAGE_W - 2 * margin_x
    avail_h = PAGE_H - top_reserved - margin_bottom
    iw, ih = img.size
    scale = min(avail_w / float(iw), avail_h / float(ih))
    draw_w = iw * scale
    draw_h = ih * scale
    x = (PAGE_W - draw_w) / 2.0
    y = margin_bottom + (avail_h - draw_h) / 2.0

    c.drawImage(ImageReader(jpeg_buf), x, y, width=draw_w, height=draw_h)
    c.showPage()
    c.save()
    return out_buf.getvalue()


def merge_uploads_to_pdf(file_tuples: List[Tuple[bytes, str]]) -> bytes:
    """
    Merges multiple uploaded images and/or PDFs into a single unified PDF document.
    Used when uploading multi-photo invoices or payment proofs so no page is lost.
    """
    writer = PdfWriter()
    for raw_bytes, mime in file_tuples:
        if mime == "application/pdf":
            reader = PdfReader(io.BytesIO(raw_bytes))
            for page in reader.pages:
                writer.add_page(page)
        else:
            page_pdf = _image_bytes_to_pdf_page(raw_bytes)
            reader = PdfReader(io.BytesIO(page_pdf))
            for page in reader.pages:
                writer.add_page(page)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def _append_loaded_asset_to_writer(
    writer: PdfWriter,
    loaded: Optional[Tuple[bytes, str]],
    url_ref: Optional[str],
    header_label: str,
    sub_label: Optional[str] = None,
) -> bool:
    if not loaded:
        return False
    raw_bytes, ext = loaded
    try:
        is_pdf = ext == ".pdf" or raw_bytes[:4] == b"%PDF"
        if is_pdf:
            reader = PdfReader(io.BytesIO(raw_bytes))
            for page in reader.pages:
                writer.add_page(page)
            return True
        else:
            img_pdf = _image_bytes_to_pdf_page(raw_bytes, header_label=header_label, sub_label=sub_label)
            reader = PdfReader(io.BytesIO(img_pdf))
            for page in reader.pages:
                writer.add_page(page)
            return True
    except Exception as e:
        logger.warning(f"No se pudo anexar archivo {url_ref} al PDF contable: {e}")
        return False


def _append_asset_to_writer(
    writer: PdfWriter,
    url: Optional[str],
    header_label: str,
    sub_label: Optional[str] = None,
) -> bool:
    loaded = _load_asset_bytes(url)
    return _append_loaded_asset_to_writer(writer, loaded, url, header_label=header_label, sub_label=sub_label)


def _build_cover_sheet_pdf(
    purchase: InventoryPurchase,
    linked_notes: List[InventoryPurchase],
    company_fiscal: Optional[Dict[str, Any]] = None,
    invoice_loaded: Optional[bool] = None,
    payment_loaded_map: Optional[Dict[int, bool]] = None,
    missing_labels: Optional[List[str]] = None,
) -> bytes:
    """
    Builds Page 1 (Carátula / Resumen Contable) for the accounting folder.
    """
    comp = _resolve_company_fiscal(company_fiscal)
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=letter,
        leftMargin=0.55 * inch,
        rightMargin=0.55 * inch,
        topMargin=0.5 * inch,
        bottomMargin=0.5 * inch,
    )
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "CoverTitle",
        parent=styles["Heading1"],
        fontSize=14,
        leading=17,
        textColor=colors.HexColor("#111827"),
        spaceAfter=2,
    )
    sub_style = ParagraphStyle(
        "CoverSub",
        parent=styles["Normal"],
        fontSize=8.5,
        leading=11,
        textColor=colors.HexColor("#4B5563"),
    )
    section_style = ParagraphStyle(
        "SectionHeading",
        parent=styles["Heading2"],
        fontSize=9.5,
        leading=12,
        textColor=colors.HexColor("#1F2937"),
        spaceBefore=10,
        spaceAfter=4,
    )
    cell_style = ParagraphStyle(
        "Cell",
        parent=styles["Normal"],
        fontSize=8,
        leading=10,
        textColor=colors.HexColor("#111827"),
    )
    cell_bold = ParagraphStyle(
        "CellBold",
        parent=cell_style,
        fontName="Helvetica-Bold",
    )

    cur = (purchase.currency or "USD").upper()
    is_expense = (purchase.purchase_type or "Inventario") == "Gasto / Servicio"
    prov_name = purchase.provider.name if purchase.provider else "N/A"
    prov_ruc = (purchase.provider.ruc if purchase.provider else None) or "No registrado"
    total_amt = float(purchase.total_amount or 0.0)
    paid_amt = float(purchase.amount_paid or 0.0)
    due_amt = max(0.0, total_amt - paid_amt)

    story = []

    # Top Header Banner
    banner_data = [[
        Paragraph(
            f"<b>{_esc(comp['legal_name'])}</b><br/>"
            f"<font size=8 color='#4B5563'>RIF: {_esc(comp['rif'])} · Carpeta Contable</font>",
            title_style,
        ),
        Paragraph(
            f"<b>EXPEDIENTE CONTABLE</b><br/><font size=8 color='#4B5563'>Emitido: {_now_vet().strftime('%d/%m/%Y %H:%M')}</font>",
            ParagraphStyle("RightH", parent=sub_style, alignment=2, fontSize=10),
        ),
    ]]
    banner_tbl = Table(banner_data, colWidths=[4.2 * inch, 3.2 * inch])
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

    # Document Info Grid
    origen_label = f"Gasto / Servicio ({purchase.expense_category or 'General'})" if is_expense else "Compra de Inventario"
    meta_rows = [
        [
            Paragraph("<b>Documento:</b>", cell_bold),
            Paragraph(f"{purchase.document_type or 'Factura'} #{purchase.invoice_number}", cell_style),
            Paragraph("<b>N° Control:</b>", cell_bold),
            Paragraph(purchase.control_number or "---", cell_style),
        ],
        [
            Paragraph("<b>Proveedor / Emisor:</b>", cell_bold),
            Paragraph(prov_name, cell_style),
            Paragraph("<b>RIF / C.I.:</b>", cell_bold),
            Paragraph(prov_ruc, cell_style),
        ],
        [
            Paragraph("<b>Fecha Emisión:</b>", cell_bold),
            Paragraph(_fmt_date(purchase.invoice_date), cell_style),
            Paragraph("<b>Moneda / Estado:</b>", cell_bold),
            Paragraph(f"{'Bolívares (VES)' if cur == 'VES' else 'Dólares (USD)'} · <b>{purchase.payment_status or 'Pendiente'}</b>", cell_style),
        ],
        [
            Paragraph("<b>Clasificación:</b>", cell_bold),
            Paragraph(origen_label, cell_style),
            Paragraph("<b>Tasa Ref. (opcional):</b>", cell_bold),
            Paragraph(f"Bs. {float(purchase.exchange_rate):,.2f}" if purchase.exchange_rate else "---", cell_style),
        ],
        [
            Paragraph("<b>N° Retención IVA (SENIAT):</b>", cell_bold),
            Paragraph(
                f"<b>{purchase.iva_retention_number}</b>"
                + (f" ({float(purchase.iva_retention_percentage or 0):g}%)" if float(purchase.iva_retention_percentage or 0) > 0 else "")
                if purchase.iva_retention_number
                else (
                    f"Pendiente al pagar ({float(purchase.iva_retention_percentage or 0):g}%)"
                    if float(purchase.iva_retention or 0) > 0
                    else "No aplica"
                ),
                cell_style,
            ),
            Paragraph("<b>Fecha Ret. IVA:</b>", cell_bold),
            Paragraph(_fmt_date(purchase.iva_retention_date) if purchase.iva_retention_date else "---", cell_style),
        ],
    ]
    meta_tbl = Table(meta_rows, colWidths=[1.25 * inch, 2.55 * inch, 1.3 * inch, 2.3 * inch])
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
    story.append(Spacer(1, 8))

    # Compute Fiscal Summary (works for both Inventory & Expense)
    if is_expense:
        exempt_val = float(purchase.subtotal_exempt or 0.0)
        taxable_val = float(purchase.subtotal_taxable or 0.0)
        tax_val = float(purchase.tax_amount or 0.0)
        islr_val = float(purchase.islr_retention or 0.0)
        iva_ret_val = float(purchase.iva_retention or 0.0)
    else:
        all_movs = list(purchase.items or [])
        for ln in linked_notes:
            all_movs.extend(ln.items or [])
        exempt_val = sum(float(m.quantity or 0) * float(m.cost_at_time or 0) for m in all_movs if float(m.tax_percentage or 0) == 0)
        taxable_val = sum(float(m.quantity or 0) * float(m.cost_at_time or 0) for m in all_movs if float(m.tax_percentage or 0) > 0)
        tax_val = sum(float(m.quantity or 0) * float(m.cost_at_time or 0) * (float(m.tax_percentage or 0) / 100.0) for m in all_movs if float(m.tax_percentage or 0) > 0)
        islr_val = float(purchase.islr_retention or 0.0)
        iva_ret_val = float(purchase.iva_retention or 0.0)

    fiscal_headers = ["Monto Exento", "Base Imponible", "IVA", "Ret. ISLR / IVA", "Total Neto", "Pagado", "Saldo"]
    fiscal_vals = [
        _fmt_money(exempt_val, cur),
        _fmt_money(taxable_val, cur),
        _fmt_money(tax_val, cur),
        _fmt_money(islr_val + iva_ret_val, cur),
        _fmt_money(total_amt, cur),
        _fmt_money(paid_amt, cur),
        _fmt_money(due_amt, cur),
    ]
    fiscal_tbl = Table([fiscal_headers, fiscal_vals], colWidths=[1.05 * inch] * 7)
    fiscal_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F2937")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, 0), 7.5),
        ("FONTNAME", (0, 1), (-1, 1), "Helvetica-Bold"),
        ("FONTSIZE", (0, 1), (-1, 1), 8),
        ("ALIGN", (0, 0), (-1, -1), "RIGHT"),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#D1D5DB")),
        ("BACKGROUND", (4, 1), (4, 1), colors.HexColor("#ECFDF5")),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
    ]))
    story.append(fiscal_tbl)

    # SENIAT Bolívares equivalent strip when invoice is in USD and has BCV exchange rate
    ref_bcv = float(purchase.exchange_rate or 0.0)
    if cur == "USD" and ref_bcv > 0:
        gross_usd = round(exempt_val + taxable_val + tax_val, 2)
        ret_total_usd = round(islr_val + iva_ret_val, 2)
        bs_headers = [
            f"Ref. SENIAT (BCV {ref_bcv:,.4f})",
            "Exento Bs.",
            "Base Imponible Bs.",
            "IVA Bs.",
            "Retenciones Bs.",
            "Total Factura Bs.",
        ]
        bs_vals = [
            "Equivalente Bs.",
            _fmt_money(round(exempt_val * ref_bcv, 2), "VES"),
            _fmt_money(round(taxable_val * ref_bcv, 2), "VES"),
            _fmt_money(round(tax_val * ref_bcv, 2), "VES"),
            _fmt_money(round(ret_total_usd * ref_bcv, 2), "VES"),
            _fmt_money(round(gross_usd * ref_bcv, 2), "VES"),
        ]
        bs_tbl = Table([bs_headers, bs_vals], colWidths=[1.45 * inch, 1.18 * inch, 1.25 * inch, 1.15 * inch, 1.12 * inch, 1.20 * inch])
        bs_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#EFF6FF")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#1E40AF")),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, 0), 7),
            ("FONTNAME", (0, 1), (-1, 1), "Helvetica-Bold"),
            ("FONTSIZE", (0, 1), (-1, 1), 7.5),
            ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
            ("ALIGN", (0, 0), (0, -1), "LEFT"),
            ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#BFDBFE")),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ("LEFTPADDING", (0, 0), (-1, -1), 4),
            ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ]))
        story.append(Spacer(1, 5))
        story.append(bs_tbl)

    # Items / Concepts Section
    story.append(Paragraph("DETALLE DE ÍTEMS / CONCEPTOS", section_style))
    has_item_islr = is_expense and any(it.get("applies_islr") is True for it in (purchase.expense_items or []))
    if has_item_islr:
        item_rows = [[
            Paragraph("<b>Descripción / Producto</b>", cell_bold),
            Paragraph("<b>Cant.</b>", cell_bold),
            Paragraph("<b>Unitario</b>", cell_bold),
            Paragraph("<b>IVA</b>", cell_bold),
            Paragraph("<b>ISLR</b>", cell_bold),
            Paragraph("<b>Total</b>", cell_bold),
        ]]
    else:
        item_rows = [[
            Paragraph("<b>Descripción / Producto</b>", cell_bold),
            Paragraph("<b>Cant.</b>", cell_bold),
            Paragraph("<b>Unitario</b>", cell_bold),
            Paragraph("<b>IVA</b>", cell_bold),
            Paragraph("<b>Total</b>", cell_bold),
        ]]
    if is_expense:
        for it in (purchase.expense_items or []):
            qty = float(it.get("quantity", 1) or 1)
            unit_p = float(it.get("unit_price", 0) or 0)
            tax_p = float(it.get("tax_percentage", 0) or 0)
            tot_p = float(it.get("total", qty * unit_p * (1 + tax_p / 100.0)) or 0)
            row_cells = [
                Paragraph(str(it.get("description") or "---"), cell_style),
                Paragraph(f"{qty:g}", cell_style),
                Paragraph(_fmt_money(unit_p, cur), cell_style),
                Paragraph("Exento" if tax_p == 0 else f"{tax_p:g}%", cell_style),
            ]
            if has_item_islr:
                row_cells.append(Paragraph("<b>Sí</b>" if it.get("applies_islr") else "No", cell_style))
            row_cells.append(Paragraph(_fmt_money(tot_p, cur), cell_bold))
            item_rows.append(row_cells)
    else:
        all_movs = list(purchase.items or [])
        for ln in linked_notes:
            all_movs.extend(ln.items or [])
        for m in all_movs:
            prod_name = m.product.name if m.product else f"Producto #{m.product_id}"
            sku = f" [{m.product.sku}]" if (m.product and m.product.sku) else ""
            qty = float(m.quantity or 0)
            unit_p = float(m.cost_at_time or 0)
            tax_p = float(m.tax_percentage or 0)
            tot_p = qty * unit_p * (1.0 + tax_p / 100.0)
            item_rows.append([
                Paragraph(f"{prod_name}{sku}", cell_style),
                Paragraph(f"{qty:g}", cell_style),
                Paragraph(_fmt_money(unit_p, cur), cell_style),
                Paragraph("Exento" if tax_p == 0 else f"{tax_p:g}%", cell_style),
                Paragraph(_fmt_money(tot_p, cur), cell_bold),
            ])

    if len(item_rows) == 1:
        empty_cols = ["", "", "", "", ""] if has_item_islr else ["", "", "", ""]
        item_rows.append([Paragraph("Sin líneas registradas", cell_style), *empty_cols])

    item_col_widths = (
        [3.05 * inch, 0.6 * inch, 1.1 * inch, 0.65 * inch, 0.65 * inch, 1.35 * inch]
        if has_item_islr
        else [3.5 * inch, 0.65 * inch, 1.15 * inch, 0.7 * inch, 1.4 * inch]
    )
    items_tbl = Table(item_rows, colWidths=item_col_widths, repeatRows=1)
    items_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F3F4F6")),
        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#E5E7EB")),
        ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
        ("TOPPADDING", (0, 0), (-1, -1), 3.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))
    story.append(items_tbl)

    # Payments Section
    story.append(Paragraph(f"PAGOS Y COMPROBANTES REGISTRADOS ({len(purchase.payments or [])})", section_style))
    pay_rows = [[
        Paragraph("<b>Fecha</b>", cell_bold),
        Paragraph("<b>Método</b>", cell_bold),
        Paragraph("<b>Banco</b>", cell_bold),
        Paragraph("<b>Referencia</b>", cell_bold),
        Paragraph("<b>Anexo</b>", cell_bold),
        Paragraph("<b>Monto</b>", cell_bold),
    ]]
    for pay in (purchase.payments or []):
        if pay.proof_image_url:
            if payment_loaded_map is not None and not payment_loaded_map.get(pay.id, True):
                anexo_txt = "<font color='#B45309'><b>No disponible</b></font>"
            else:
                anexo_txt = "Sí"
        else:
            anexo_txt = "No"
        pay_rows.append([
            Paragraph(_fmt_date(pay.payment_date), cell_style),
            Paragraph(pay.payment_method or "---", cell_style),
            Paragraph(pay.bank_name or "---", cell_style),
            Paragraph(pay.reference_number or "---", cell_style),
            Paragraph(anexo_txt, cell_style),
            Paragraph(_fmt_money(pay.amount, pay.currency or cur), cell_bold),
        ])
    if len(pay_rows) == 1:
        pay_rows.append([Paragraph("Sin pagos registrados hasta la fecha", cell_style), "", "", "", "", ""])

    pay_tbl = Table(pay_rows, colWidths=[0.85 * inch, 1.2 * inch, 1.35 * inch, 1.6 * inch, 0.7 * inch, 1.7 * inch], repeatRows=1)
    pay_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#ECFDF5")),
        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#D1D5DB")),
        ("ALIGN", (5, 1), (5, -1), "RIGHT"),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
    ]))
    story.append(pay_tbl)

    # Linked Delivery Notes Summary
    if linked_notes:
        story.append(Paragraph(f"NOTAS DE ENTREGA SOPORTE ({len(linked_notes)})", section_style))
        notes_text = ", ".join([f"Nota #{n.invoice_number} ({_fmt_date(n.invoice_date)})" for n in linked_notes])
        story.append(Paragraph(notes_text, cell_style))

    # Notes & Checklist footer
    if purchase.notes:
        story.append(Spacer(1, 6))
        story.append(Paragraph(f"<b>Observaciones:</b> {purchase.notes}", cell_style))

    story.append(Spacer(1, 10))
    if purchase.invoice_image_url:
        if invoice_loaded is False:
            inv_attach_str = "<font color='#B45309'><b>NO DISPONIBLE (requiere re-carga)</b></font>"
        else:
            inv_attach_str = "SÍ"
    else:
        inv_attach_str = "NO"

    payments_list = purchase.payments or []
    if payment_loaded_map is not None:
        attached_pays = sum(1 for p in payments_list if p.proof_image_url and payment_loaded_map.get(p.id, False))
    else:
        attached_pays = sum(1 for p in payments_list if p.proof_image_url)

    attachments_summary = [
        f"Factura original adjunta: {inv_attach_str}",
        f"Comprobante(s) de pago adjuntos: {attached_pays} de {len(payments_list)}",
    ]
    story.append(Paragraph(" · ".join(attachments_summary), sub_style))

    if missing_labels:
        story.append(Spacer(1, 8))
        warn_items = ", ".join(_esc(lbl) for lbl in missing_labels)
        warn_tbl = Table(
            [[
                Paragraph(
                    f"<b>Aviso de respaldos faltantes:</b> No se encontraron en almacenamiento los siguientes anexos: "
                    f"{warn_items}. Por favor vuelve a adjuntarlos desde el detalle de la factura para regenerar el expediente completo.",
                    ParagraphStyle("WarnBox", parent=cell_style, fontSize=7.8, leading=10.5, textColor=colors.HexColor("#92400E")),
                )
            ]],
            colWidths=[7.4 * inch],
        )
        warn_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#FFFBEB")),
            ("BOX", (0, 0), (-1, -1), 0.75, colors.HexColor("#F59E0B")),
            ("LEFTPADDING", (0, 0), (-1, -1), 8),
            ("RIGHTPADDING", (0, 0), (-1, -1), 8),
            ("TOPPADDING", (0, 0), (-1, -1), 6),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ]))
        story.append(warn_tbl)

    doc.build(story)
    return buf.getvalue()


def _build_signature_stamp_flowable(
    url: Optional[str],
    max_w: float = 2.0 * inch,
    max_h: float = 0.78 * inch,
) -> Optional[RLImage]:
    """
    Loads the configured digital signature/stamp PNG (preserving alpha transparency)
    and returns a proportionally scaled ReportLab Image flowable.
    """
    if not url:
        return None
    loaded = _load_asset_bytes(url)
    if not loaded:
        return None
    raw_bytes, _ = loaded
    try:
        img = Image.open(io.BytesIO(raw_bytes))
        img = ImageOps.exif_transpose(img)
        if img.mode not in ("RGBA", "RGB"):
            img = img.convert("RGBA")
        iw, ih = img.size
        if iw <= 0 or ih <= 0:
            return None
        scale = min(max_w / float(iw), max_h / float(ih))
        draw_w = iw * scale
        draw_h = ih * scale

        png_buf = io.BytesIO()
        img.save(png_buf, format="PNG")
        png_buf.seek(0)
        rl_img = RLImage(png_buf, width=draw_w, height=draw_h, mask="auto")
        rl_img.hAlign = "CENTER"
        return rl_img
    except Exception as e:
        logger.warning(f"No se pudo renderizar imagen de firma/sello digital ({url}): {e}")
        return None


def _compute_purchase_fiscal_breakdown(
    purchase: InventoryPurchase,
    linked_notes: List[InventoryPurchase],
    fallback_bcv_rate: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Computes normalized fiscal amounts (exempt, taxable, tax, gross, IVA ret, ISLR ret)
    in Bolívares (VES) as legally required for SENIAT withholding certificates, falling back
    cleanly to the document currency only if a USD invoice has no exchange rate available.
    """
    cur = (purchase.currency or "USD").upper()
    stored_ex = float(purchase.subtotal_exempt or 0.0)
    stored_tx = float(purchase.subtotal_taxable or 0.0)
    stored_iva = float(purchase.tax_amount or 0.0)

    if stored_ex > 0 or stored_tx > 0 or stored_iva > 0:
        exempt_orig = stored_ex
        taxable_orig = stored_tx
        tax_orig = stored_iva
    else:
        all_movs = list(purchase.items or [])
        for ln in linked_notes:
            all_movs.extend(ln.items or [])
        exempt_orig = round(
            sum(float(m.quantity or 0) * float(m.cost_at_time or 0) for m in all_movs if float(m.tax_percentage or 0) <= 0),
            2,
        )
        taxable_orig = round(
            sum(float(m.quantity or 0) * float(m.cost_at_time or 0) for m in all_movs if float(m.tax_percentage or 0) > 0),
            2,
        )
        tax_orig = round(
            sum(
                float(m.quantity or 0) * float(m.cost_at_time or 0) * (float(m.tax_percentage or 0) / 100.0)
                for m in all_movs
                if float(m.tax_percentage or 0) > 0
            ),
            2,
        )

    iva_ret_orig = float(purchase.iva_retention or 0.0)
    islr_ret_orig = float(purchase.islr_retention or 0.0)
    gross_orig = (
        round(exempt_orig + taxable_orig + tax_orig, 2)
        if (exempt_orig > 0 or taxable_orig > 0 or tax_orig > 0)
        else round(float(purchase.total_amount or 0.0) + iva_ret_orig + islr_ret_orig, 2)
    )

    # Determine conversion factor to Bolívares (SENIAT legal currency)
    pay_rate = 0.0
    for pay in (purchase.payments or []):
        if float(pay.exchange_rate or 0.0) > 0.0:
            pay_rate = float(pay.exchange_rate)
            break
    eff_bcv = float(purchase.exchange_rate or 0.0) or pay_rate or float(fallback_bcv_rate or 0.0)

    if cur == "VES":
        factor = 1.0
        display_cur = "VES"
        used_rate = eff_bcv
    elif eff_bcv > 0:
        factor = eff_bcv
        display_cur = "VES"
        used_rate = eff_bcv
    else:
        factor = 1.0
        display_cur = cur
        used_rate = 0.0

    exempt_val = round(exempt_orig * factor, 2)
    taxable_val = round(taxable_orig * factor, 2)
    tax_val = round(tax_orig * factor, 2)
    gross_val = round(exempt_val + taxable_val + tax_val, 2) if (exempt_val > 0 or taxable_val > 0 or tax_val > 0) else round(gross_orig * factor, 2)
    iva_ret_val = round(iva_ret_orig * factor, 2)
    islr_ret_val = round(islr_ret_orig * factor, 2)

    aliquot_pct = 16.0
    if taxable_orig > 0 and tax_orig > 0:
        derived_aliquot = round((tax_orig / taxable_orig) * 100.0, 2)
        if abs(derived_aliquot - 16.0) < 0.35:
            aliquot_pct = 16.0
        elif abs(derived_aliquot - 8.0) < 0.35:
            aliquot_pct = 8.0
        else:
            aliquot_pct = derived_aliquot

    iva_ret_pct = float(purchase.iva_retention_percentage or 0.0)
    if iva_ret_pct <= 0 and tax_orig > 0 and iva_ret_orig > 0:
        derived_ret_pct = round((iva_ret_orig / tax_orig) * 100.0, 2)
        if abs(derived_ret_pct - 75.0) < 0.5:
            iva_ret_pct = 75.0
        elif abs(derived_ret_pct - 100.0) < 0.5:
            iva_ret_pct = 100.0
        else:
            iva_ret_pct = derived_ret_pct

    # Determine official emission/retention date (prefer iva_retention_date, else latest payment date, else invoice_date)
    payments_sorted = sorted(
        [p for p in (purchase.payments or []) if p.payment_date],
        key=lambda p: p.payment_date,
    )
    ret_date = purchase.iva_retention_date or (payments_sorted[-1].payment_date if payments_sorted else None) or purchase.invoice_date or _now_vet()

    # Compute ISLR base: when expense items explicitly mark applies_islr=True, use only those items' net base
    islr_base_val = (
        round(exempt_val + taxable_val, 2)
        if (exempt_val > 0 or taxable_val > 0)
        else max(0.0, round(gross_val - tax_val, 2))
    )
    if (purchase.purchase_type or "") == "Gasto / Servicio" and purchase.expense_items:
        marked_islr_items = [it for it in purchase.expense_items if it.get("applies_islr") is True]
        if marked_islr_items:
            islr_base_orig = sum(
                max(
                    0.0,
                    float(it.get("quantity", 1) or 0) * float(it.get("unit_price", 0) or 0)
                    - float(it.get("discount", 0) or 0),
                )
                for it in marked_islr_items
            )
            islr_base_val = round(islr_base_orig * factor, 2)

    return {
        "orig_cur": cur,
        "display_cur": display_cur,
        "used_rate": used_rate,
        "exempt": exempt_val,
        "taxable": taxable_val,
        "tax": tax_val,
        "gross": gross_val,
        "iva_ret": iva_ret_val,
        "iva_ret_pct": iva_ret_pct,
        "aliquot_pct": aliquot_pct,
        "islr_ret": islr_ret_val,
        "islr_base": islr_base_val,
        "ret_date": ret_date,
    }


def _build_retention_entities_blocks(
    comp: Dict[str, Any],
    purchase: InventoryPurchase,
    styles: Dict[str, ParagraphStyle],
    usable_w: float,
) -> Table:
    """
    Renders the side-by-side 'Agente de Retención' and 'Sujeto Retenido' boxes
    used identically on both IVA and ISLR official withholding certificates.
    """
    prov = purchase.provider
    prov_name = prov.name if prov else "N/A"
    prov_ruc = (prov.ruc if prov else None) or "No registrado"
    prov_addr = (prov.address if prov else None) or "Dirección fiscal no registrada"
    prov_phone = (prov.phone if prov else None) or ""

    left_header = Paragraph("<b>1. DATOS DEL AGENTE DE RETENCIÓN</b>", styles["box_hdr"])
    right_header = Paragraph("<b>2. DATOS DEL SUJETO RETENIDO (PROVEEDOR)</b>", styles["box_hdr"])

    agent_body = Paragraph(
        f"<b>Razón Social:</b> {_esc(comp['legal_name'])}<br/>"
        f"<b>RIF:</b> {_esc(comp['rif'])}"
        + (f"&nbsp;&nbsp;&nbsp;<b>Teléfono:</b> {_esc(comp['fiscal_phone'])}" if comp.get("fiscal_phone") else "")
        + f"<br/><b>Dirección Fiscal:</b> {_esc(comp['fiscal_address'])}",
        styles["box_body"],
    )
    supplier_body = Paragraph(
        f"<b>Nombre o Razón Social:</b> {_esc(prov_name)}<br/>"
        f"<b>RIF / C.I.:</b> {_esc(prov_ruc)}"
        + (f"&nbsp;&nbsp;&nbsp;<b>Teléfono:</b> {_esc(prov_phone)}" if prov_phone else "")
        + f"<br/><b>Dirección Fiscal:</b> {_esc(prov_addr)}",
        styles["box_body"],
    )

    gap_w = 0.2 * inch
    col_w = (usable_w - gap_w) / 2.0

    tbl = Table(
        [
            [left_header, "", right_header],
            [agent_body, "", supplier_body],
        ],
        colWidths=[col_w, gap_w, col_w],
    )
    tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (0, 0), colors.HexColor("#1F2937")),
        ("BACKGROUND", (2, 0), (2, 0), colors.HexColor("#1F2937")),
        ("BACKGROUND", (0, 1), (0, 1), colors.HexColor("#F9FAFB")),
        ("BACKGROUND", (2, 1), (2, 1), colors.HexColor("#F9FAFB")),
        ("BOX", (0, 0), (0, 1), 0.6, colors.HexColor("#D1D5DB")),
        ("BOX", (2, 0), (2, 1), 0.6, colors.HexColor("#D1D5DB")),
        ("LEFTPADDING", (0, 0), (0, 1), 8),
        ("RIGHTPADDING", (0, 0), (0, 1), 8),
        ("LEFTPADDING", (2, 0), (2, 1), 8),
        ("RIGHTPADDING", (2, 0), (2, 1), 8),
        ("TOPPADDING", (0, 0), (-1, 0), 5),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 5),
        ("TOPPADDING", (0, 1), (-1, 1), 6),
        ("BOTTOMPADDING", (0, 1), (-1, 1), 6),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))
    return tbl


def _build_retention_signatures_block(
    comp: Dict[str, Any],
    purchase: InventoryPurchase,
    styles: Dict[str, ParagraphStyle],
    usable_w: float,
    legal_note: str,
    include_signatures: bool = True,
) -> List[Any]:
    """
    Renders the corporate two-column signature/stamp footer (when include_signatures=True) + SENIAT legal note.
    Left column displays the configured digital signature/stamp PNG (if available).
    """
    note_box = Table(
        [[Paragraph(f"<i>{xml_escape(legal_note)}</i>", styles["legal_note"])]],
        colWidths=[usable_w],
    )
    note_box.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F3F4F6")),
        ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#D1D5DB")),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))

    if not include_signatures:
        return [note_box]

    prov = purchase.provider
    prov_name = prov.name if prov else "Proveedor / Sujeto Retenido"
    prov_ruc = (prov.ruc if prov else None) or ""

    stamp_flowable = _build_signature_stamp_flowable(comp.get("signature_stamp_url"), max_w=2.3 * inch, max_h=0.82 * inch)
    left_visual: Any = stamp_flowable if stamp_flowable is not None else Spacer(1, 0.72 * inch)
    right_visual = Spacer(1, 0.72 * inch)

    gap_w = 0.6 * inch
    col_w = (usable_w - gap_w) / 2.0

    sig_rows = [
        [left_visual, "", right_visual],
        [
            Paragraph("________________________________________________", styles["sig_center"]),
            "",
            Paragraph("________________________________________________", styles["sig_center"]),
        ],
        [
            Paragraph(
                f"<b>Firma y Sello del Agente de Retención</b><br/>"
                f"{_esc(comp['legal_name'])}<br/>"
                f"<font size=7.5 color='#4B5563'>RIF: {_esc(comp['rif'])}</font>",
                styles["sig_center"],
            ),
            "",
            Paragraph(
                f"<b>Recibido Conforme — Sujeto Retenido (Proveedor)</b><br/>"
                f"{_esc(prov_name)}"
                + (f" ({_esc(prov_ruc)})" if prov_ruc else "")
                + "<br/><font size=7.5 color='#4B5563'>Firma: ___________________ &nbsp; C.I./RIF: ______________ &nbsp; Fecha: ____/____/______</font>",
                styles["sig_center"],
            ),
        ],
    ]

    sig_tbl = Table(sig_rows, colWidths=[col_w, gap_w, col_w])
    sig_tbl.setStyle(TableStyle([
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, 0), "BOTTOM"),
        ("VALIGN", (0, 1), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
    ]))

    return [sig_tbl, Spacer(1, 10), note_box]


def _get_retention_styles() -> Dict[str, ParagraphStyle]:
    base = getSampleStyleSheet()
    return {
        "title": ParagraphStyle(
            "RetTitle",
            parent=base["Heading1"],
            fontName="Helvetica-Bold",
            fontSize=12.5,
            leading=15,
            textColor=colors.HexColor("#111827"),
            spaceAfter=2,
        ),
        "subtitle": ParagraphStyle(
            "RetSub",
            parent=base["Normal"],
            fontSize=8.5,
            leading=11,
            textColor=colors.HexColor("#4B5563"),
        ),
        "hdr_right": ParagraphStyle(
            "RetHdrRight",
            parent=base["Normal"],
            fontSize=8.5,
            leading=12,
            alignment=2,
            textColor=colors.HexColor("#111827"),
        ),
        "box_hdr": ParagraphStyle(
            "RetBoxHdr",
            parent=base["Normal"],
            fontName="Helvetica-Bold",
            fontSize=8,
            leading=10,
            textColor=colors.white,
        ),
        "box_body": ParagraphStyle(
            "RetBoxBody",
            parent=base["Normal"],
            fontSize=8,
            leading=11.5,
            textColor=colors.HexColor("#111827"),
        ),
        "th": ParagraphStyle(
            "RetTh",
            parent=base["Normal"],
            fontName="Helvetica-Bold",
            fontSize=7,
            leading=8.5,
            alignment=1,
            textColor=colors.white,
        ),
        "td_c": ParagraphStyle(
            "RetTdC",
            parent=base["Normal"],
            fontSize=7.5,
            leading=9.5,
            alignment=1,
            textColor=colors.HexColor("#111827"),
        ),
        "td_l": ParagraphStyle(
            "RetTdL",
            parent=base["Normal"],
            fontSize=7.5,
            leading=9.5,
            alignment=0,
            textColor=colors.HexColor("#111827"),
        ),
        "td_r": ParagraphStyle(
            "RetTdR",
            parent=base["Normal"],
            fontSize=7.5,
            leading=9.5,
            alignment=2,
            textColor=colors.HexColor("#111827"),
        ),
        "td_r_bold": ParagraphStyle(
            "RetTdRBold",
            parent=base["Normal"],
            fontName="Helvetica-Bold",
            fontSize=7.8,
            leading=9.5,
            alignment=2,
            textColor=colors.HexColor("#111827"),
        ),
        "td_l_bold": ParagraphStyle(
            "RetTdLBold",
            parent=base["Normal"],
            fontName="Helvetica-Bold",
            fontSize=7.8,
            leading=9.5,
            alignment=0,
            textColor=colors.HexColor("#111827"),
        ),
        "sig_center": ParagraphStyle(
            "RetSigC",
            parent=base["Normal"],
            fontSize=8,
            leading=11,
            alignment=1,
            textColor=colors.HexColor("#111827"),
        ),
        "legal_note": ParagraphStyle(
            "RetLegal",
            parent=base["Normal"],
            fontSize=7.5,
            leading=10,
            alignment=1,
            textColor=colors.HexColor("#374151"),
        ),
    }


def _build_iva_retention_page_pdf(
    purchase: InventoryPurchase,
    fiscal: Dict[str, Any],
    comp: Dict[str, Any],
    include_signatures: bool = True,
) -> bytes:
    """
    Página 1 del Comprobante de Retención oficial:
    COMPROBANTE DE RETENCIÓN DE IMPUESTO AL VALOR AGREGADO (Providencia Administrativa N° SNAT/2015/0049).
    """
    buf = io.BytesIO()
    page_size = landscape(letter)  # 792 x 612 pt (11 x 8.5 in)
    margin_x = 0.4 * inch
    usable_w = page_size[0] - 2 * margin_x  # 10.2 in

    doc = SimpleDocTemplate(
        buf,
        pagesize=page_size,
        leftMargin=margin_x,
        rightMargin=margin_x,
        topMargin=0.38 * inch,
        bottomMargin=0.38 * inch,
    )
    st = _get_retention_styles()
    ret_dt = fiscal["ret_date"]
    period_str = ret_dt.strftime("%Y-%m") if hasattr(ret_dt, "strftime") else str(ret_dt)[:7]
    correlative = (purchase.iva_retention_number or "").strip() or "PENDIENTE"
    cur = fiscal["display_cur"]
    iva_pct_lbl = f"{fiscal['iva_ret_pct']:g}%" if fiscal["iva_ret_pct"] > 0 else "75%"
    aliquot_lbl = f"{fiscal['aliquot_pct']:g}%"

    story: List[Any] = []

    # Top Corporate Banner
    rate_note = ""
    if fiscal["orig_cur"] == "USD" and fiscal["used_rate"] > 0:
        rate_note = f" · Expresado en Bs. (Ref. BCV {fiscal['used_rate']:,.4f})"
    banner_data = [[
        Paragraph(
            "<b>COMPROBANTE DE RETENCIÓN DE IMPUESTO AL VALOR AGREGADO</b><br/>"
            f"<font size=8.5 color='#4B5563'>Providencia Administrativa N° SNAT/2015/0049{xml_escape(rate_note)}</font>",
            st["title"],
        ),
        Paragraph(
            f"<b>N° de Comprobante:</b> <font color='#065F46'><b>{_esc(correlative)}</b></font><br/>"
            f"<b>Fecha de Emisión:</b> {_fmt_date(ret_dt)}<br/>"
            f"<b>Período Fiscal:</b> {xml_escape(period_str)}",
            st["hdr_right"],
        ),
    ]]
    banner_tbl = Table(banner_data, colWidths=[usable_w * 0.66, usable_w * 0.34])
    banner_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#ECFDF5")),
        ("BOX", (0, 0), (-1, -1), 0.9, colors.HexColor("#10B981")),
        ("LEFTPADDING", (0, 0), (-1, -1), 11),
        ("RIGHTPADDING", (0, 0), (-1, -1), 11),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    story.append(banner_tbl)
    story.append(Spacer(1, 10))

    # Entities Blocks (Agent + Supplier)
    story.append(_build_retention_entities_blocks(comp, purchase, st, usable_w))
    story.append(Spacer(1, 12))

    # 12-column SENIAT Detail Table
    headers = [
        Paragraph("Oper.<br/>N°", st["th"]),
        Paragraph("Fecha de la<br/>Factura", st["th"]),
        Paragraph("N° de<br/>Factura", st["th"]),
        Paragraph("N° de<br/>Control", st["th"]),
        Paragraph("N° Nota<br/>Déb./Créd.", st["th"]),
        Paragraph("Tipo de<br/>Transacción", st["th"]),
        Paragraph("Total Compras<br/>incluyendo IVA", st["th"]),
        Paragraph("Compras sin der.<br/>a crédito IVA", st["th"]),
        Paragraph("Base<br/>Imponible", st["th"]),
        Paragraph("%<br/>Alícuota", st["th"]),
        Paragraph("Impuesto<br/>IVA", st["th"]),
        Paragraph(f"IVA Retenido<br/>({xml_escape(iva_pct_lbl)})", st["th"]),
    ]

    row_1 = [
        Paragraph("1", st["td_c"]),
        Paragraph(_fmt_date(purchase.invoice_date), st["td_c"]),
        Paragraph(_esc(purchase.invoice_number), st["td_c"]),
        Paragraph(_esc(purchase.control_number), st["td_c"]),
        Paragraph("N/A", st["td_c"]),
        Paragraph("01-Registro", st["td_c"]),
        Paragraph(_fmt_money(fiscal["gross"], cur), st["td_r"]),
        Paragraph(_fmt_money(fiscal["exempt"], cur), st["td_r"]),
        Paragraph(_fmt_money(fiscal["taxable"], cur), st["td_r"]),
        Paragraph(aliquot_lbl, st["td_c"]),
        Paragraph(_fmt_money(fiscal["tax"], cur), st["td_r"]),
        Paragraph(f"<b>{_fmt_money(fiscal['iva_ret'], cur)}</b>", st["td_r_bold"]),
    ]

    totals_row = [
        Paragraph("<b>TOTALES</b>", st["td_l_bold"]),
        "", "", "", "", "",
        Paragraph(f"<b>{_fmt_money(fiscal['gross'], cur)}</b>", st["td_r_bold"]),
        Paragraph(f"<b>{_fmt_money(fiscal['exempt'], cur)}</b>", st["td_r_bold"]),
        Paragraph(f"<b>{_fmt_money(fiscal['taxable'], cur)}</b>", st["td_r_bold"]),
        "",
        Paragraph(f"<b>{_fmt_money(fiscal['tax'], cur)}</b>", st["td_r_bold"]),
        Paragraph(f"<b>{_fmt_money(fiscal['iva_ret'], cur)}</b>", st["td_r_bold"]),
    ]

    col_widths = [
        0.42 * inch,  # 1. Oper N°
        0.72 * inch,  # 2. Fecha Factura
        0.78 * inch,  # 3. N° Factura
        0.80 * inch,  # 4. N° Control
        0.62 * inch,  # 5. Nota Deb/Cred
        0.68 * inch,  # 6. Tipo Transaccion
        1.12 * inch,  # 7. Total Compras incl. IVA
        1.04 * inch,  # 8. Compras sin derecho a credito IVA
        1.08 * inch,  # 9. Base Imponible
        0.56 * inch,  # 10. % Alicuota
        1.12 * inch,  # 11. Impuesto IVA
        1.26 * inch,  # 12. IVA Retenido
    ]

    detail_tbl = Table([headers, row_1, totals_row], colWidths=col_widths)
    detail_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F2937")),
        ("BACKGROUND", (0, 1), (-1, 1), colors.white),
        ("BACKGROUND", (11, 1), (11, 1), colors.HexColor("#ECFDF5")),
        ("BACKGROUND", (0, 2), (-1, 2), colors.HexColor("#F3F4F6")),
        ("BACKGROUND", (11, 2), (11, 2), colors.HexColor("#D1FAE5")),
        ("SPAN", (0, 2), (5, 2)),
        ("GRID", (0, 0), (-1, -1), 0.45, colors.HexColor("#9CA3AF")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, 0), 6),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 6),
        ("TOPPADDING", (0, 1), (-1, 2), 6),
        ("BOTTOMPADDING", (0, 1), (-1, 2), 6),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
    ]))
    story.append(detail_tbl)
    story.append(Spacer(1, 28 if include_signatures else 16))

    # Footer Signatures + Legal Note
    story.extend(
        _build_retention_signatures_block(
            comp=comp,
            purchase=purchase,
            styles=st,
            usable_w=usable_w,
            legal_note="Este comprobante se emite en función a lo establecido en el artículo 16 de la Providencia Administrativa N° SNAT/2015/0049.",
            include_signatures=include_signatures,
        )
    )

    doc.build(story)
    return buf.getvalue()


def _build_islr_retention_page_pdf(
    purchase: InventoryPurchase,
    fiscal: Dict[str, Any],
    comp: Dict[str, Any],
    include_signatures: bool = True,
) -> bytes:
    """
    Página 2 del Comprobante de Retención oficial:
    COMPROBANTE DE RETENCIÓN DE IMPUESTO SOBRE LA RENTA (Decreto N° 1.808).
    """
    buf = io.BytesIO()
    page_size = landscape(letter)
    margin_x = 0.4 * inch
    usable_w = page_size[0] - 2 * margin_x  # 10.2 in

    doc = SimpleDocTemplate(
        buf,
        pagesize=page_size,
        leftMargin=margin_x,
        rightMargin=margin_x,
        topMargin=0.38 * inch,
        bottomMargin=0.38 * inch,
    )
    st = _get_retention_styles()
    ret_dt = fiscal["ret_date"]
    period_str = ret_dt.strftime("%Y-%m") if hasattr(ret_dt, "strftime") else str(ret_dt)[:7]
    ym_compact = ret_dt.strftime("%Y%m") if hasattr(ret_dt, "strftime") else _now_vet().strftime("%Y%m")
    islr_code = f"ISLR-{ym_compact}-{int(purchase.id or 0):05d}"
    cur = fiscal["display_cur"]

    prov = purchase.provider
    islr_concept = prov.islr_concept if prov else None
    islr_base = fiscal["islr_base"]
    islr_ret_net = fiscal["islr_ret"]

    if islr_concept:
        concept_text = f"[{islr_concept.code}] {islr_concept.description}"
        ret_pct = float(islr_concept.retention_percentage or 0.0)
        sustraendo_bs = float(islr_concept.sustraendo or 0.0)
        sustraendo_val = sustraendo_bs if cur == "VES" else (
            round(sustraendo_bs / fiscal["used_rate"], 2) if fiscal["used_rate"] > 0 else 0.0
        )
    else:
        concept_text = "Retención de ISLR aplicable (Decreto N° 1.808)"
        ret_pct = round((islr_ret_net / islr_base) * 100.0, 2) if islr_base > 0 else 0.0
        sustraendo_val = 0.0

    story: List[Any] = []

    rate_note = ""
    if fiscal["orig_cur"] == "USD" and fiscal["used_rate"] > 0:
        rate_note = f" · Expresado en Bs. (Ref. BCV {fiscal['used_rate']:,.4f})"
    banner_data = [[
        Paragraph(
            "<b>COMPROBANTE DE RETENCIÓN DE IMPUESTO SOBRE LA RENTA</b><br/>"
            f"<font size=8.5 color='#4B5563'>Decreto N° 1.808 · Reglamento Parcial de la Ley de ISLR en Materia de Retenciones{xml_escape(rate_note)}</font>",
            st["title"],
        ),
        Paragraph(
            f"<b>N° de Comprobante:</b> <font color='#3730A3'><b>{_esc(islr_code)}</b></font><br/>"
            f"<b>Fecha de Emisión:</b> {_fmt_date(ret_dt)}<br/>"
            f"<b>Período Fiscal:</b> {xml_escape(period_str)}",
            st["hdr_right"],
        ),
    ]]
    banner_tbl = Table(banner_data, colWidths=[usable_w * 0.66, usable_w * 0.34])
    banner_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#EEF2FF")),
        ("BOX", (0, 0), (-1, -1), 0.9, colors.HexColor("#6366F1")),
        ("LEFTPADDING", (0, 0), (-1, -1), 11),
        ("RIGHTPADDING", (0, 0), (-1, -1), 11),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    story.append(banner_tbl)
    story.append(Spacer(1, 10))

    # Entities Blocks
    story.append(_build_retention_entities_blocks(comp, purchase, st, usable_w))
    story.append(Spacer(1, 12))

    # 7-column ISLR Detail Table
    headers = [
        Paragraph("Fecha de<br/>Factura", st["th"]),
        Paragraph("N° de Factura y<br/>N° de Control", st["th"]),
        Paragraph("Código y Concepto de<br/>Retención ISLR", st["th"]),
        Paragraph("Monto Pagado o Abonado<br/>en Cuenta (Base Imponible)", st["th"]),
        Paragraph("% de Retención<br/>Aplicado", st["th"]),
        Paragraph("Sustraendo<br/>Aplicado", st["th"]),
        Paragraph("Impuesto<br/>Retenido Neto", st["th"]),
    ]

    inv_ctrl_cell = f"<b>Fact:</b> {_esc(purchase.invoice_number)}<br/><font size=7 color='#4B5563'><b>Ctrl:</b> {_esc(purchase.control_number)}</font>"

    row_1 = [
        Paragraph(_fmt_date(purchase.invoice_date), st["td_c"]),
        Paragraph(inv_ctrl_cell, st["td_c"]),
        Paragraph(_esc(concept_text), st["td_l"]),
        Paragraph(_fmt_money(islr_base, cur), st["td_r"]),
        Paragraph(_fmt_pct_ve(ret_pct, 2), st["td_c"]),
        Paragraph(_fmt_money(sustraendo_val, cur), st["td_r"]),
        Paragraph(f"<b>{_fmt_money(islr_ret_net, cur)}</b>", st["td_r_bold"]),
    ]

    totals_row = [
        Paragraph("<b>TOTAL RETENCIÓN ISLR</b>", st["td_l_bold"]),
        "", "",
        Paragraph(f"<b>{_fmt_money(islr_base, cur)}</b>", st["td_r_bold"]),
        "",
        Paragraph(f"<b>{_fmt_money(sustraendo_val, cur)}</b>", st["td_r_bold"]),
        Paragraph(f"<b>{_fmt_money(islr_ret_net, cur)}</b>", st["td_r_bold"]),
    ]

    col_widths = [
        0.90 * inch,  # 1. Fecha Factura
        1.35 * inch,  # 2. N° Factura y Control
        2.95 * inch,  # 3. Código y Concepto
        1.55 * inch,  # 4. Base Imponible
        0.85 * inch,  # 5. % Retención
        1.20 * inch,  # 6. Sustraendo
        1.40 * inch,  # 7. Impuesto Retenido Neto
    ]

    detail_tbl = Table([headers, row_1, totals_row], colWidths=col_widths)
    detail_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F2937")),
        ("BACKGROUND", (0, 1), (-1, 1), colors.white),
        ("BACKGROUND", (6, 1), (6, 1), colors.HexColor("#EEF2FF")),
        ("BACKGROUND", (0, 2), (-1, 2), colors.HexColor("#F3F4F6")),
        ("BACKGROUND", (6, 2), (6, 2), colors.HexColor("#E0E7FF")),
        ("SPAN", (0, 2), (2, 2)),
        ("GRID", (0, 0), (-1, -1), 0.45, colors.HexColor("#9CA3AF")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, 0), 6),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 6),
        ("TOPPADDING", (0, 1), (-1, 2), 6),
        ("BOTTOMPADDING", (0, 1), (-1, 2), 6),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
    ]))
    story.append(detail_tbl)
    story.append(Spacer(1, 28 if include_signatures else 16))

    # Footer Signatures + Legal Note
    story.extend(
        _build_retention_signatures_block(
            comp=comp,
            purchase=purchase,
            styles=st,
            usable_w=usable_w,
            legal_note="Comprobante emitido de conformidad con el artículo 24 del Reglamento Parcial de la Ley de Impuesto Sobre la Renta en Materia de Retenciones (Decreto N° 1.808).",
            include_signatures=include_signatures,
        )
    )

    doc.build(story)
    return buf.getvalue()


def build_retention_certificate_pdf(
    purchase: InventoryPurchase,
    linked_notes: Optional[List[InventoryPurchase]] = None,
    company_fiscal: Optional[Dict[str, Any]] = None,
    fallback_bcv_rate: Optional[float] = None,
    include_signatures: bool = True,
) -> bytes:
    """
    Genera el PDF oficial del Comprobante de Retención (1 o 2 páginas según aplique):
      - Página 1: Comprobante de Retención de IVA (SNAT/2015/0049) si iva_retention > 0
      - Página 2: Comprobante de Retención de ISLR (Decreto 1.808) si islr_retention > 0
    """
    comp = _resolve_company_fiscal(company_fiscal)
    fiscal = _compute_purchase_fiscal_breakdown(purchase, linked_notes or [], fallback_bcv_rate=fallback_bcv_rate)
    writer = PdfWriter()

    if float(purchase.iva_retention or 0.0) > 0.0:
        iva_pdf = _build_iva_retention_page_pdf(purchase, fiscal, comp, include_signatures=include_signatures)
        for page in PdfReader(io.BytesIO(iva_pdf)).pages:
            writer.add_page(page)

    if float(purchase.islr_retention or 0.0) > 0.0:
        islr_pdf = _build_islr_retention_page_pdf(purchase, fiscal, comp, include_signatures=include_signatures)
        for page in PdfReader(io.BytesIO(islr_pdf)).pages:
            writer.add_page(page)

    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def build_accounting_packet_pdf(
    purchase: InventoryPurchase,
    linked_notes: List[InventoryPurchase],
    include_cover: bool = True,
    include_notes: bool = True,
    include_retention: bool = True,
    company_fiscal: Optional[Dict[str, Any]] = None,
    fallback_bcv_rate: Optional[float] = None,
    missing_out: Optional[List[str]] = None,
) -> bytes:
    """
    Generates a unified PDF ready for printing/archiving in the accounting folder:
      1. Cover / Summary Sheet (optional, default True)
      2. Original Invoice image(s) or full multi-page PDF
      3. Every Payment Proof image/PDF with reference header
      4. Linked Delivery Notes support files (if consolidated & include_notes)
      5. Official Generated Retention Certificates (IVA SNAT/2015/0049 and/or ISLR Decreto 1.808) at the end
    """
    writer = PdfWriter()
    prov_name = purchase.provider.name if purchase.provider else "Proveedor"
    cur = (purchase.currency or "USD").upper()

    # Pre-load attachments once so the cover sheet reflects real availability accurately
    missing_labels: List[str] = []
    inv_loaded_tuple: Optional[Tuple[bytes, str]] = None
    invoice_loaded: Optional[bool] = None
    if purchase.invoice_image_url:
        inv_loaded_tuple = _load_asset_bytes(purchase.invoice_image_url)
        invoice_loaded = inv_loaded_tuple is not None
        if not invoice_loaded:
            missing_labels.append(f"Factura Original #{purchase.invoice_number}")

    payment_loaded_tuples: Dict[int, Optional[Tuple[bytes, str]]] = {}
    payment_loaded_map: Dict[int, bool] = {}
    for idx, pay in enumerate(purchase.payments or [], start=1):
        if pay.proof_image_url:
            loaded_p = _load_asset_bytes(pay.proof_image_url)
            payment_loaded_tuples[pay.id] = loaded_p
            ok_p = loaded_p is not None
            payment_loaded_map[pay.id] = ok_p
            if not ok_p:
                ref_part = f" (Ref. {pay.reference_number})" if pay.reference_number else ""
                missing_labels.append(f"Comprobante de Pago #{idx}{ref_part}")

    note_loaded_tuples: Dict[int, Optional[Tuple[bytes, str]]] = {}
    if include_notes and linked_notes:
        for note in linked_notes:
            if note.invoice_image_url:
                loaded_n = _load_asset_bytes(note.invoice_image_url)
                note_loaded_tuples[note.id] = loaded_n
                if loaded_n is None:
                    missing_labels.append(f"Nota de Entrega #{note.invoice_number}")

    if missing_out is not None:
        missing_out.extend(missing_labels)

    if include_cover:
        cover_bytes = _build_cover_sheet_pdf(
            purchase,
            linked_notes,
            company_fiscal=company_fiscal,
            invoice_loaded=invoice_loaded,
            payment_loaded_map=payment_loaded_map,
            missing_labels=missing_labels,
        )
        cover_reader = PdfReader(io.BytesIO(cover_bytes))
        for page in cover_reader.pages:
            writer.add_page(page)

    # 2. Original Invoice Attachment
    if purchase.invoice_image_url and inv_loaded_tuple is not None:
        _append_loaded_asset_to_writer(
            writer,
            inv_loaded_tuple,
            purchase.invoice_image_url,
            header_label=f"FACTURA ORIGINAL #{purchase.invoice_number} · {prov_name}",
            sub_label=f"Fecha: {_fmt_date(purchase.invoice_date)} · Total: {_fmt_money(purchase.total_amount, cur)}",
        )

    # 3. Payment Proofs
    for idx, pay in enumerate(purchase.payments or [], start=1):
        loaded_p = payment_loaded_tuples.get(pay.id)
        if pay.proof_image_url and loaded_p is not None:
            _append_loaded_asset_to_writer(
                writer,
                loaded_p,
                pay.proof_image_url,
                header_label=f"COMPROBANTE DE PAGO #{idx} · Factura #{purchase.invoice_number}",
                sub_label=(
                    f"Fecha: {_fmt_date(pay.payment_date)} · {pay.payment_method or ''} "
                    f"{('· ' + pay.bank_name) if pay.bank_name else ''} "
                    f"{('· Ref: ' + pay.reference_number) if pay.reference_number else ''} "
                    f"· Monto: {_fmt_money(pay.amount, pay.currency or cur)}"
                ),
            )

    # 4. Linked Delivery Notes
    if include_notes and linked_notes:
        for note in linked_notes:
            loaded_n = note_loaded_tuples.get(note.id)
            if note.invoice_image_url and loaded_n is not None:
                _append_loaded_asset_to_writer(
                    writer,
                    loaded_n,
                    note.invoice_image_url,
                    header_label=f"NOTA DE ENTREGA SOPORTE #{note.invoice_number} · Factura #{purchase.invoice_number}",
                    sub_label=f"Fecha entrega: {_fmt_date(note.invoice_date)} · Proveedor: {prov_name}",
                )

    # 5. Official Generated Retention Certificate(s) (IVA / ISLR) appended automatically at the end (without signature blocks in Carpeta Contable)
    if include_retention and can_generate_retention_certificate(purchase):
        ret_bytes = build_retention_certificate_pdf(
            purchase,
            linked_notes,
            company_fiscal=company_fiscal,
            fallback_bcv_rate=fallback_bcv_rate,
            include_signatures=False,
        )
        ret_reader = PdfReader(io.BytesIO(ret_bytes))
        for page in ret_reader.pages:
            writer.add_page(page)

    # Fallback: if user disabled cover AND there were no attachments at all, include cover so PDF is never 0 pages
    if len(writer.pages) == 0:
        cover_bytes = _build_cover_sheet_pdf(
            purchase,
            linked_notes,
            company_fiscal=company_fiscal,
            invoice_loaded=invoice_loaded,
            payment_loaded_map=payment_loaded_map,
            missing_labels=missing_labels,
        )
        cover_reader = PdfReader(io.BytesIO(cover_bytes))
        for page in cover_reader.pages:
            writer.add_page(page)

    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def build_accounting_batch_zip(
    purchases_with_notes: List[Tuple[InventoryPurchase, List[InventoryPurchase]]],
    include_cover: bool = True,
    company_fiscal: Optional[Dict[str, Any]] = None,
    fallback_bcv_rate: Optional[float] = None,
) -> bytes:
    """
    Creates a monthly/filtered accounting folder ZIP containing:
      - 00_libro_de_compras.csv (with full fiscal breakdown)
      - expedientes/<date>_<provider>_<invoice>.pdf (each invoice + proofs combined)
    """
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
        csv_io = io.StringIO()
        csv_io.write("\ufeff")
        csv_writer = csv.writer(csv_io)
        csv_writer.writerow([
            "Fecha Emisión",
            "Tipo Documento",
            "Origen",
            "Categoría Gasto",
            "N° Factura",
            "N° Control",
            "Proveedor",
            "RIF",
            "Moneda",
            "Tasa BCV",
            "Exento",
            "Base Imponible",
            "IVA",
            "Retención ISLR",
            "% Retención IVA",
            "Retención IVA",
            "N° Comprobante Ret. IVA (SENIAT)",
            "Total Factura",
            "Neto a Pagar",
            "Pagado",
            "Por Pagar",
            "Estado Pago",
            "Exento Bs. (SENIAT)",
            "Base Imponible Bs. (SENIAT)",
            "IVA Bs. (SENIAT)",
            "Ret. ISLR Bs. (SENIAT)",
            "Ret. IVA Bs. (SENIAT)",
            "Total Factura Bs. (SENIAT)",
            "Factura Adjunta",
            "Comprobantes Pago",
            "Retención Adjunta",
        ])

        used_names = set()
        for purchase, linked_notes in purchases_with_notes:
            cur = (purchase.currency or "USD").upper()
            stored_ex = float(purchase.subtotal_exempt or 0.0)
            stored_tx = float(purchase.subtotal_taxable or 0.0)
            stored_iva = float(purchase.tax_amount or 0.0)
            if stored_ex > 0 or stored_tx > 0 or stored_iva > 0:
                exempt_val = stored_ex
                taxable_val = stored_tx
                tax_val = stored_iva
            else:
                all_movs = list(purchase.items or [])
                for ln in linked_notes:
                    all_movs.extend(ln.items or [])
                exempt_val = round(sum(float(m.quantity or 0) * float(m.cost_at_time or 0) for m in all_movs if float(m.tax_percentage or 0) <= 0), 2)
                taxable_val = round(sum(float(m.quantity or 0) * float(m.cost_at_time or 0) for m in all_movs if float(m.tax_percentage or 0) > 0), 2)
                tax_val = round(sum(float(m.quantity or 0) * float(m.cost_at_time or 0) * (float(m.tax_percentage or 0) / 100.0) for m in all_movs if float(m.tax_percentage or 0) > 0), 2)

            islr_val = float(purchase.islr_retention or 0.0)
            iva_ret_val = float(purchase.iva_retention or 0.0)
            gross_amt = round(exempt_val + taxable_val + tax_val, 2) if (exempt_val > 0 or taxable_val > 0 or tax_val > 0) else float(purchase.total_amount or 0.0)
            total_amt = float(purchase.total_amount or 0.0)
            paid_amt = float(purchase.amount_paid or 0.0)
            due_amt = max(0.0, total_amt - paid_amt)
            bcv_rate = float(purchase.exchange_rate or 0.0)

            # Bolívares SENIAT columns (exact Bs. if VES; converted using printed BCV rate if USD)
            if cur == "VES":
                ex_bs = f"{exempt_val:.2f}"
                tx_bs = f"{taxable_val:.2f}"
                iva_bs = f"{tax_val:.2f}"
                islr_bs = f"{islr_val:.2f}"
                ivaret_bs = f"{iva_ret_val:.2f}"
                gross_bs = f"{gross_amt:.2f}"
            elif bcv_rate > 0:
                ex_bs = f"{exempt_val * bcv_rate:.2f}"
                tx_bs = f"{taxable_val * bcv_rate:.2f}"
                iva_bs = f"{tax_val * bcv_rate:.2f}"
                islr_bs = f"{islr_val * bcv_rate:.2f}"
                ivaret_bs = f"{iva_ret_val * bcv_rate:.2f}"
                gross_bs = f"{gross_amt * bcv_rate:.2f}"
            else:
                ex_bs = tx_bs = iva_bs = islr_bs = ivaret_bs = gross_bs = ""

            prov_name = purchase.provider.name if purchase.provider else "N/A"
            prov_ruc = (purchase.provider.ruc if purchase.provider else None) or ""
            proofs_count = sum(1 for pay in (purchase.payments or []) if pay.proof_image_url)

            csv_writer.writerow([
                _fmt_date(purchase.invoice_date),
                purchase.document_type or "Factura",
                purchase.purchase_type or "Inventario",
                purchase.expense_category or "---",
                purchase.invoice_number or "",
                purchase.control_number or "",
                prov_name,
                prov_ruc,
                cur,
                f"{bcv_rate:.4f}" if bcv_rate > 0 else "",
                f"{exempt_val:.2f}",
                f"{taxable_val:.2f}",
                f"{tax_val:.2f}",
                f"{islr_val:.2f}",
                f"{float(purchase.iva_retention_percentage or 0.0):g}%" if float(purchase.iva_retention_percentage or 0.0) > 0 else "",
                f"{iva_ret_val:.2f}",
                purchase.iva_retention_number or "",
                f"{gross_amt:.2f}",
                f"{total_amt:.2f}",
                f"{paid_amt:.2f}",
                f"{due_amt:.2f}",
                purchase.payment_status or "Pendiente",
                ex_bs,
                tx_bs,
                iva_bs,
                islr_bs,
                ivaret_bs,
                gross_bs,
                "SI" if purchase.invoice_image_url else "NO",
                f"{proofs_count}/{len(purchase.payments or [])}",
                "SI" if can_generate_retention_certificate(purchase) else "NO",
            ])

            pdf_bytes = build_accounting_packet_pdf(
                purchase,
                linked_notes,
                include_cover=include_cover,
                include_notes=True,
                include_retention=True,
                company_fiscal=company_fiscal,
                fallback_bcv_rate=fallback_bcv_rate,
            )
            date_prefix = purchase.invoice_date.strftime("%Y-%m-%d") if purchase.invoice_date else "SIN_FECHA"
            base_name = f"{date_prefix}_{_safe_filename(prov_name, 26)}_{_safe_filename(purchase.invoice_number, 18)}"
            fname = f"expedientes/{base_name}.pdf"
            counter = 2
            while fname in used_names:
                fname = f"expedientes/{base_name}_{counter}.pdf"
                counter += 1
            used_names.add(fname)
            zf.writestr(fname, pdf_bytes)

        zf.writestr("00_libro_de_compras.csv", csv_io.getvalue().encode("utf-8"))

    return zip_buf.getvalue()


def _build_payment_voucher_cover_pdf(
    purchase: InventoryPurchase,
    payment: InventoryPayment,
    linked_notes: List[InventoryPurchase],
    company_fiscal: Optional[Dict[str, Any]] = None,
    proof_loaded: Optional[bool] = None,
) -> bytes:
    """
    Builds Page 1 of the formal Comprobante de Pago / Egreso PDF.
    Clearly details the gross invoice, IVA/ISLR retentions (with SENIAT correlative),
    net payable amount, bank transfer evidence metadata, and signature lines.
    """
    comp = _resolve_company_fiscal(company_fiscal)
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=letter,
        leftMargin=0.55 * inch,
        rightMargin=0.55 * inch,
        topMargin=0.5 * inch,
        bottomMargin=0.5 * inch,
    )
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "VoucherTitle",
        parent=styles["Heading1"],
        fontSize=13.5,
        leading=16.5,
        textColor=colors.HexColor("#111827"),
        spaceAfter=2,
    )
    sub_style = ParagraphStyle(
        "VoucherSub",
        parent=styles["Normal"],
        fontSize=8.5,
        leading=11,
        textColor=colors.HexColor("#4B5563"),
    )
    section_style = ParagraphStyle(
        "VoucherSection",
        parent=styles["Heading2"],
        fontSize=9.5,
        leading=12,
        textColor=colors.HexColor("#1F2937"),
        spaceBefore=12,
        spaceAfter=5,
    )
    cell_style = ParagraphStyle(
        "VCell",
        parent=styles["Normal"],
        fontSize=8.5,
        leading=11,
        textColor=colors.HexColor("#111827"),
    )
    cell_bold = ParagraphStyle(
        "VCellBold",
        parent=cell_style,
        fontName="Helvetica-Bold",
    )
    cell_right = ParagraphStyle(
        "VCellRight",
        parent=cell_style,
        alignment=2,
    )
    cell_right_bold = ParagraphStyle(
        "VCellRightBold",
        parent=cell_bold,
        alignment=2,
    )

    cur = (purchase.currency or "USD").upper()
    pay_cur = (payment.currency or cur).upper()
    is_expense = (purchase.purchase_type or "Inventario") == "Gasto / Servicio"
    prov = purchase.provider
    prov_name = prov.name if prov else "N/A"
    prov_ruc = (prov.ruc if prov else None) or "No registrado"
    prov_bank = (prov.bank_name if prov else None) or "---"
    prov_acc = (prov.account_number if prov else None) or "---"
    prov_acc_type = (prov.account_type if prov else None) or ""
    prov_bank_line = f"{prov_bank} {('(' + prov_acc_type + ')') if prov_acc_type else ''} · {prov_acc}".strip()

    # Fiscal breakdown
    stored_ex = float(purchase.subtotal_exempt or 0.0)
    stored_tx = float(purchase.subtotal_taxable or 0.0)
    stored_iva = float(purchase.tax_amount or 0.0)
    if stored_ex > 0 or stored_tx > 0 or stored_iva > 0:
        exempt_val = stored_ex
        taxable_val = stored_tx
        tax_val = stored_iva
    else:
        all_movs = list(purchase.items or [])
        for ln in linked_notes:
            all_movs.extend(ln.items or [])
        exempt_val = round(sum(float(m.quantity or 0) * float(m.cost_at_time or 0) for m in all_movs if float(m.tax_percentage or 0) <= 0), 2)
        taxable_val = round(sum(float(m.quantity or 0) * float(m.cost_at_time or 0) for m in all_movs if float(m.tax_percentage or 0) > 0), 2)
        tax_val = round(sum(float(m.quantity or 0) * float(m.cost_at_time or 0) * (float(m.tax_percentage or 0) / 100.0) for m in all_movs if float(m.tax_percentage or 0) > 0), 2)

    iva_ret_val = float(purchase.iva_retention or 0.0)
    iva_ret_pct = float(purchase.iva_retention_percentage or 0.0)
    islr_ret_val = float(purchase.islr_retention or 0.0)
    net_invoice_total = float(purchase.total_amount or 0.0)
    gross_invoice_total = (
        round(exempt_val + taxable_val + tax_val, 2)
        if (exempt_val > 0 or taxable_val > 0 or tax_val > 0)
        else round(net_invoice_total + iva_ret_val + islr_ret_val, 2)
    )
    paid_total = float(purchase.amount_paid or 0.0)
    due_total = max(0.0, round(net_invoice_total - paid_total, 2))
    this_pay_amount = float(payment.amount or 0.0)
    bcv_rate = float(purchase.exchange_rate or payment.exchange_rate or 0.0)

    pay_dt = payment.payment_date or _now_vet()
    voucher_code = f"CP-{pay_dt.strftime('%Y%m')}-{int(payment.id or 0):05d}"

    story = []

    # Top Header Banner
    banner_data = [[
        Paragraph(
            f"<b>{_esc(comp['legal_name'])}</b><br/>"
            f"<font size=8 color='#4B5563'>RIF: {_esc(comp['rif'])} · Administración y Finanzas</font>",
            title_style,
        ),
        Paragraph(
            f"<b>COMPROBANTE DE PAGO</b><br/>"
            f"<font size=9.5 color='#065F46'><b>{voucher_code}</b></font><br/>"
            f"<font size=8 color='#4B5563'>Fecha Pago: {_fmt_date(payment.payment_date)}</font>",
            ParagraphStyle("VoucherRightH", parent=sub_style, alignment=2, fontSize=11),
        ),
    ]]
    banner_tbl = Table(banner_data, colWidths=[4.3 * inch, 3.1 * inch])
    banner_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#ECFDF5")),
        ("BOX", (0, 0), (-1, -1), 0.9, colors.HexColor("#10B981")),
        ("LEFTPADDING", (0, 0), (-1, -1), 11),
        ("RIGHTPADDING", (0, 0), (-1, -1), 11),
        ("TOPPADDING", (0, 0), (-1, -1), 9),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 9),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    story.append(banner_tbl)
    story.append(Spacer(1, 10))

    # Beneficiario & Factura
    story.append(Paragraph("DATOS DEL BENEFICIARIO Y DOCUMENTO", section_style))
    origen_label = f"Gasto / Servicio ({purchase.expense_category or 'General'})" if is_expense else "Compra de Inventario"
    info_rows = [
        [
            Paragraph("<b>Beneficiario:</b>", cell_bold),
            Paragraph(prov_name, cell_style),
            Paragraph("<b>RIF / C.I.:</b>", cell_bold),
            Paragraph(prov_ruc, cell_style),
        ],
        [
            Paragraph("<b>Cuenta Destino:</b>", cell_bold),
            Paragraph(prov_bank_line if prov_bank != "---" or prov_acc != "---" else "No registrada", cell_style),
            Paragraph("<b>Clasificación:</b>", cell_bold),
            Paragraph(origen_label, cell_style),
        ],
        [
            Paragraph("<b>Factura N°:</b>", cell_bold),
            Paragraph(f"{purchase.document_type or 'Factura'} #{purchase.invoice_number}", cell_bold),
            Paragraph("<b>N° Control:</b>", cell_bold),
            Paragraph(purchase.control_number or "---", cell_style),
        ],
        [
            Paragraph("<b>Fecha Factura:</b>", cell_bold),
            Paragraph(_fmt_date(purchase.invoice_date), cell_style),
            Paragraph("<b>Moneda / Tasa BCV:</b>", cell_bold),
            Paragraph(
                f"{'Bolívares (VES)' if cur == 'VES' else 'Dólares (USD)'}"
                + (f" · Bs. {bcv_rate:,.4f}" if bcv_rate > 0 else ""),
                cell_style,
            ),
        ],
    ]
    if iva_ret_val > 0 or purchase.iva_retention_number:
        info_rows.append([
            Paragraph("<b>N° Retención IVA (SENIAT):</b>", cell_bold),
            Paragraph(
                f"<b>{purchase.iva_retention_number or 'Pendiente'}</b>"
                + (f" ({iva_ret_pct:g}%)" if iva_ret_pct > 0 else ""),
                cell_style,
            ),
            Paragraph("<b>Fecha Ret. IVA:</b>", cell_bold),
            Paragraph(_fmt_date(purchase.iva_retention_date or payment.payment_date), cell_style),
        ])

    info_tbl = Table(info_rows, colWidths=[1.45 * inch, 2.45 * inch, 1.3 * inch, 2.2 * inch])
    info_tbl.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#D1D5DB")),
        ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#F9FAFB")),
        ("BACKGROUND", (2, 0), (2, -1), colors.HexColor("#F9FAFB")),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 4.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4.5),
    ]))
    story.append(info_tbl)

    # Liquidación de Factura y Deducción de Retención
    story.append(Paragraph("LIQUIDACIÓN DE FACTURA Y RETENCIONES", section_style))
    has_bs_col = (cur == "USD" and bcv_rate > 0)
    if has_bs_col:
        liq_rows = [[
            Paragraph("<b>Concepto</b>", cell_bold),
            Paragraph(f"<b>Monto ({cur})</b>", cell_right_bold),
            Paragraph("<b>Equiv. Bs. (BCV)</b>", cell_right_bold),
        ]]
        def _liq_row(label: str, val: float, bold: bool = False, negative: bool = False):
            st_l = cell_bold if bold else cell_style
            st_r = cell_right_bold if bold else cell_right
            sign = "-" if negative and val > 0 else ""
            return [
                Paragraph(label, st_l),
                Paragraph(f"{sign}{_fmt_money(val, cur)}", st_r),
                Paragraph(f"{sign}{_fmt_money(round(val * bcv_rate, 2), 'VES')}", st_r),
            ]
    else:
        liq_rows = [[
            Paragraph("<b>Concepto</b>", cell_bold),
            Paragraph(f"<b>Monto ({cur})</b>", cell_right_bold),
        ]]
        def _liq_row(label: str, val: float, bold: bool = False, negative: bool = False):
            st_l = cell_bold if bold else cell_style
            st_r = cell_right_bold if bold else cell_right
            sign = "-" if negative and val > 0 else ""
            return [
                Paragraph(label, st_l),
                Paragraph(f"{sign}{_fmt_money(val, cur)}", st_r),
            ]

    if exempt_val > 0:
        liq_rows.append(_liq_row("Monto Exento (0%)", exempt_val))
    if taxable_val > 0:
        liq_rows.append(_liq_row("Base Imponible (Gravado)", taxable_val))
    if tax_val > 0:
        liq_rows.append(_liq_row("IVA Facturado", tax_val))
    liq_rows.append(_liq_row("Total Factura", gross_invoice_total, bold=True))

    if iva_ret_val > 0:
        ret_label = f"Menos: Retención IVA{f' ({iva_ret_pct:g}%)' if iva_ret_pct > 0 else ''}"
        if purchase.iva_retention_number:
            ret_label += f" · Comprobante SENIAT N° {purchase.iva_retention_number}"
        liq_rows.append(_liq_row(ret_label, iva_ret_val, negative=True))
    if islr_ret_val > 0:
        islr_concept = prov.islr_concept if prov else None
        islr_label = "Menos: Retención ISLR"
        if islr_concept:
            islr_label += f" ([{islr_concept.code}] {float(islr_concept.retention_percentage or 0):g}%)"
        liq_rows.append(_liq_row(islr_label, islr_ret_val, negative=True))

    net_row_idx = len(liq_rows)
    liq_rows.append(_liq_row("TOTAL NETO A DEPOSITAR (FACTURA)", net_invoice_total, bold=True))
    pay_row_idx = len(liq_rows)
    liq_rows.append(_liq_row("MONTO PAGADO EN ESTE COMPROBANTE", this_pay_amount, bold=True))
    liq_rows.append(_liq_row("Total Pagado Acumulado", paid_total))
    liq_rows.append(_liq_row("Saldo Pendiente de la Factura", due_total, bold=(due_total > 0)))

    liq_col_widths = [4.4 * inch, 1.5 * inch, 1.5 * inch] if has_bs_col else [5.4 * inch, 2.0 * inch]
    liq_tbl = Table(liq_rows, colWidths=liq_col_widths)
    liq_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F2937")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#D1D5DB")),
        ("BACKGROUND", (0, net_row_idx), (-1, net_row_idx), colors.HexColor("#F3F4F6")),
        ("BACKGROUND", (0, pay_row_idx), (-1, pay_row_idx), colors.HexColor("#ECFDF5")),
        ("TOPPADDING", (0, 0), (-1, -1), 4.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4.5),
        ("LEFTPADDING", (0, 0), (-1, -1), 7),
        ("RIGHTPADDING", (0, 0), (-1, -1), 7),
    ]))
    story.append(liq_tbl)

    # Datos de la Transferencia Bancaria
    story.append(Paragraph("DATOS DE LA TRANSFERENCIA / PAGO", section_style))
    tr_rows = [
        [
            Paragraph("<b>Fecha de Pago:</b>", cell_bold),
            Paragraph(_fmt_date(payment.payment_date), cell_style),
            Paragraph("<b>Método de Pago:</b>", cell_bold),
            Paragraph(payment.payment_method or "---", cell_style),
        ],
        [
            Paragraph("<b>Banco Emisor / Operación:</b>", cell_bold),
            Paragraph(payment.bank_name or "---", cell_style),
            Paragraph("<b>N° Referencia:</b>", cell_bold),
            Paragraph(f"<b>{payment.reference_number or '---'}</b>", cell_style),
        ],
        [
            Paragraph("<b>Monto Transferido:</b>", cell_bold),
            Paragraph(f"<b>{_fmt_money(this_pay_amount, pay_cur)}</b>", cell_style),
            Paragraph("<b>Evidencia Adjunta:</b>", cell_bold),
            Paragraph(
                (
                    "<font color='#B45309'><b>No disponible (requiere re-carga)</b></font>"
                    if proof_loaded is False
                    else "Sí (anexa en página siguiente)"
                )
                if payment.proof_image_url
                else "No adjuntada",
                cell_style,
            ),
        ],
    ]
    if payment.observations:
        tr_rows.append([
            Paragraph("<b>Observaciones:</b>", cell_bold),
            Paragraph(payment.observations, cell_style),
            Paragraph("", cell_style),
            Paragraph("", cell_style),
        ])

    tr_tbl = Table(tr_rows, colWidths=[1.55 * inch, 2.35 * inch, 1.35 * inch, 2.15 * inch])
    tr_style = [
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#D1D5DB")),
        ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#F9FAFB")),
        ("BACKGROUND", (2, 0), (2, -1), colors.HexColor("#F9FAFB")),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 4.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4.5),
    ]
    if payment.observations:
        tr_style.append(("SPAN", (1, len(tr_rows) - 1), (3, len(tr_rows) - 1)))
    tr_tbl.setStyle(TableStyle(tr_style))
    story.append(tr_tbl)

    story.append(Spacer(1, 18))
    story.append(Paragraph(
        f"Generado automáticamente por ArreguiHub el {_now_vet().strftime('%d/%m/%Y %H:%M')}.",
        ParagraphStyle("FooterNote", parent=sub_style, fontSize=7.5, alignment=1),
    ))

    doc.build(story)
    return buf.getvalue()


def build_payment_voucher_pdf(
    purchase: InventoryPurchase,
    payment: InventoryPayment,
    linked_notes: Optional[List[InventoryPurchase]] = None,
    company_fiscal: Optional[Dict[str, Any]] = None,
    missing_out: Optional[List[str]] = None,
) -> bytes:
    """
    Generates the complete Comprobante de Pago PDF:
      1. Structured Payment Voucher Sheet (liquidation, IVA retention SENIAT number, bank transfer details, signatures)
      2. Attached Bank Transfer Evidence (image/PDF) if uploaded on the payment
    """
    writer = PdfWriter()
    loaded_proof: Optional[Tuple[bytes, str]] = None
    proof_loaded: Optional[bool] = None
    if payment.proof_image_url:
        loaded_proof = _load_asset_bytes(payment.proof_image_url)
        proof_loaded = loaded_proof is not None
        if not proof_loaded and missing_out is not None:
            missing_out.append("Evidencia de Transferencia Bancaria")

    cover_bytes = _build_payment_voucher_cover_pdf(
        purchase,
        payment,
        linked_notes or [],
        company_fiscal=company_fiscal,
        proof_loaded=proof_loaded,
    )
    cover_reader = PdfReader(io.BytesIO(cover_bytes))
    for page in cover_reader.pages:
        writer.add_page(page)

    if payment.proof_image_url and loaded_proof is not None:
        prov_name = purchase.provider.name if purchase.provider else "Proveedor"
        pay_cur = (payment.currency or purchase.currency or "USD").upper()
        _append_loaded_asset_to_writer(
            writer,
            loaded_proof,
            payment.proof_image_url,
            header_label=f"EVIDENCIA DE TRANSFERENCIA BANCARIA · Factura #{purchase.invoice_number} · {prov_name}",
            sub_label=(
                f"Fecha: {_fmt_date(payment.payment_date)} · {payment.payment_method or ''} "
                f"{('· ' + payment.bank_name) if payment.bank_name else ''} "
                f"{('· Ref: ' + payment.reference_number) if payment.reference_number else ''} "
                f"· Monto: {_fmt_money(payment.amount, pay_cur)}"
            ),
        )

    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()
