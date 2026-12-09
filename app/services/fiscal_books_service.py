import io
import re
import zipfile
from calendar import monthrange
from datetime import date, datetime, time
from typing import Any, Dict, List, Optional, Tuple
from xml.sax.saxutils import escape as xml_escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import landscape, legal
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.pdfgen import canvas as rl_canvas
from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from sqlalchemy.orm import joinedload, selectinload
from sqlmodel import Session, desc, select

from ..models.currency_models import ExchangeRate
from ..models.inventory_models import InventoryPurchase, Provider
from ..models.receivables_models import Customer, SalesInvoice, SalesReceipt
from ..models.system_models import SystemSetting
from .accounting_pdf_service import _compute_purchase_fiscal_breakdown, _resolve_company_fiscal


# ---------------------------------------------------------------------------
# Helpers: Company Fiscal Metadata, BCV Rate, Formatting
# ---------------------------------------------------------------------------

def load_company_fiscal(session: Session) -> Dict[str, Any]:
    keys = [
        "COMPANY_LEGAL_NAME",
        "COMPANY_RIF",
        "COMPANY_FISCAL_ADDRESS",
        "COMPANY_FISCAL_PHONE",
        "COMPANY_SIGNATURE_STAMP_URL",
    ]
    rows = session.exec(select(SystemSetting).where(SystemSetting.key.in_(keys))).all()
    kv = {r.key: (r.value or "").strip() for r in rows}
    return _resolve_company_fiscal({
        "legal_name": kv.get("COMPANY_LEGAL_NAME"),
        "rif": kv.get("COMPANY_RIF"),
        "fiscal_address": kv.get("COMPANY_FISCAL_ADDRESS"),
        "fiscal_phone": kv.get("COMPANY_FISCAL_PHONE"),
        "signature_stamp_url": kv.get("COMPANY_SIGNATURE_STAMP_URL"),
    })


def get_latest_bcv_rate(session: Session) -> float:
    rate = session.exec(select(ExchangeRate).order_by(desc(ExchangeRate.rate_date))).first()
    if rate and float(rate.rate_value or 0) > 0:
        return float(rate.rate_value)
    return 0.0


def _esc(val: Optional[str], fallback: str = "") -> str:
    txt = (val or "").strip()
    return xml_escape(txt if txt else fallback)


def _fmt_bs(amount: float) -> str:
    val = float(amount or 0.0)
    sign = "-" if val < 0 else ""
    s = f"{abs(val):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"{sign}Bs. {s}"


def _format_rif_ve(raw_rif: Optional[str]) -> str:
    """
    Standardizes Venezuelan RIF strings to strict X-XXXXXXXX-X format
    (e.g. J-00006372-9, J-50856011-6), stripping trailing hyphens and extra leading zeros.
    """
    txt = (raw_rif or "").strip().upper().strip("- ")
    if not txt or txt == "---":
        return "---"
    m = re.match(r"^([JVEGPC])\s*-?\s*([0-9\-]+)$", txt)
    if not m:
        return txt.rstrip("- ") or "---"
    prefix = m.group(1)
    digits = re.sub(r"[^0-9]", "", m.group(2))
    if not digits:
        return "---"
    if len(digits) > 9:
        digits = digits.lstrip("0").zfill(9)
        if len(digits) > 9:
            digits = digits[-9:]
    if len(digits) >= 2:
        body = digits[:-1].zfill(8)
        check = digits[-1]
        return f"{prefix}-{body}-{check}"
    return f"{prefix}-{digits}"


def _fmt_num_ve(amount: float) -> str:
    val = float(amount or 0.0)
    sign = "-" if val < 0 else ""
    s = f"{abs(val):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"{sign}{s}"


def _fmt_date_ve(d: Any) -> str:
    if not d:
        return "---"
    if isinstance(d, datetime):
        return d.strftime("%d/%m/%Y")
    if isinstance(d, date):
        return d.strftime("%d/%m/%Y")
    s = str(d)[:10]
    if len(s) == 10 and s[4] == "-":
        return f"{s[8:10]}/{s[5:7]}/{s[0:4]}"
    return s


def _period_label(start_date: date, end_date: date) -> str:
    last_day = monthrange(start_date.year, start_date.month)[1]
    if start_date.year == end_date.year and start_date.month == end_date.month:
        if start_date.day == 1 and end_date.day == 15:
            tag = "1ra Quincena"
        elif start_date.day == 16 and end_date.day == last_day:
            tag = "2da Quincena"
        elif start_date.day == 1 and end_date.day == last_day:
            tag = "Mes Completo"
        else:
            tag = "Período Personalizado"
        return f"{_fmt_date_ve(start_date)} al {_fmt_date_ve(end_date)} ({tag})"
    return f"{_fmt_date_ve(start_date)} al {_fmt_date_ve(end_date)}"


def _doc_type_code(raw_type: Optional[str]) -> str:
    t = (raw_type or "Factura").strip().lower()
    if "débito" in t or "debito" in t or t == "02-nd":
        return "02-ND"
    if "crédito" in t or "credito" in t or t == "03-nc":
        return "03-NC"
    return "01-Fact"


def _aliquot_label(taxable_16: float, taxable_8: float, tax_val: float, taxable_total: float) -> Tuple[str, float]:
    if taxable_16 > 0.005 and taxable_8 > 0.005:
        return "16% / 8%", 16.0
    if taxable_8 > 0.005:
        return "8%", 8.0
    if taxable_16 > 0.005:
        return "16%", 16.0
    if taxable_total > 0.005 and tax_val > 0.005:
        pct = round((tax_val / taxable_total) * 100.0, 2)
        if abs(pct - 8.0) < 0.35:
            return "8%", 8.0
        if abs(pct - 16.0) < 0.35:
            return "16%", 16.0
        return f"{pct:g}%", pct
    return "0%", 0.0


# ---------------------------------------------------------------------------
# 1. LIBRO DE VENTAS (Providencia SNAT/2011/0071)
# ---------------------------------------------------------------------------

def compute_sales_book(
    session: Session,
    start_date: date,
    end_date: date,
) -> Dict[str, Any]:
    company = load_company_fiscal(session)
    fallback_bcv = get_latest_bcv_rate(session)

    invoices = session.exec(
        select(SalesInvoice)
        .where(SalesInvoice.issue_date >= start_date, SalesInvoice.issue_date <= end_date)
        .options(
            joinedload(SalesInvoice.customer),
            selectinload(SalesInvoice.receipts),
        )
        .order_by(SalesInvoice.issue_date.asc(), SalesInvoice.id.asc())
    ).all()

    rows: List[Dict[str, Any]] = []
    tot_total_con_iva = 0.0
    tot_exentas = 0.0
    tot_base_16 = 0.0
    tot_base_8 = 0.0
    tot_base_imponible = 0.0
    tot_iva_16 = 0.0
    tot_iva_8 = 0.0
    tot_iva = 0.0
    tot_iva_retenido = 0.0

    missing_control_count = 0
    missing_retention_correlative_count = 0
    voided_count = 0
    alerts: List[Dict[str, Any]] = []

    for idx, inv in enumerate(invoices, start=1):
        cust: Optional[Customer] = inv.customer
        is_voided = (inv.status or "").strip().lower() == "anulada"
        if is_voided:
            voided_count += 1

        cur = (inv.currency or "USD").upper()
        ex_rate = float(inv.exchange_rate or 0.0)
        used_rate = 1.0 if cur == "VES" else (ex_rate if ex_rate > 0 else fallback_bcv)
        factor = 1.0 if cur == "VES" else (used_rate if used_rate > 0 else 1.0)

        row_warnings: List[str] = []

        if is_voided:
            exempt_ves = 0.0
            taxable_16_ves = 0.0
            taxable_8_ves = 0.0
            taxable_ves = 0.0
            tax_16_ves = 0.0
            tax_8_ves = 0.0
            tax_ves = 0.0
            total_con_iva_ves = 0.0
            iva_retained_ves = 0.0
            retention_number = ""
            aliquot_str, aliquot_num = "0%", 0.0
        else:
            exempt_orig = float(inv.subtotal_exempt or 0.0)
            tx16_orig = float(inv.subtotal_taxable_16 or 0.0)
            tx8_orig = float(inv.subtotal_taxable_8 or 0.0)
            tx_total_orig = float(inv.subtotal_taxable or 0.0)
            if tx16_orig <= 0 and tx8_orig <= 0 and tx_total_orig > 0:
                tx16_orig = tx_total_orig
            tax_orig = float(inv.tax_amount or 0.0)

            exempt_ves = round(exempt_orig * factor, 2)
            taxable_16_ves = round(tx16_orig * factor, 2)
            taxable_8_ves = round(tx8_orig * factor, 2)
            taxable_ves = round(taxable_16_ves + taxable_8_ves, 2)

            # Enforce exact SENIAT arithmetic in Bs.: Impuesto IVA = Base Imponible × % Alícuota
            if taxable_16_ves > 0 or taxable_8_ves > 0:
                tax_16_ves = round(taxable_16_ves * 0.16, 2)
                tax_8_ves = round(taxable_8_ves * 0.08, 2)
                tax_ves = round(tax_16_ves + tax_8_ves, 2)
            else:
                tax_16_ves = 0.0
                tax_8_ves = 0.0
                tax_ves = round(tax_orig * factor, 2)

            total_con_iva_ves = round(exempt_ves + taxable_ves + tax_ves, 2)
            aliquot_str, aliquot_num = _aliquot_label(taxable_16_ves, taxable_8_ves, tax_ves, taxable_ves)

            # Gather client IVA retention certificates from receipts
            receipts_sorted = sorted(
                list(inv.receipts or []),
                key=lambda r: (r.payment_date or date.min, r.id or 0),
            )
            ret_nums = []
            ret_pcts = []
            for r in receipts_sorted:
                rn = (r.iva_retention_number or "").strip()
                if rn and rn not in ret_nums:
                    ret_nums.append(rn)
                if float(r.iva_retention_pct or 0.0) > 0:
                    ret_pcts.append(float(r.iva_retention_pct))
            retention_number = ", ".join(ret_nums)
            raw_iva_ret_ves = round(float(inv.iva_retained or 0.0) * factor, 2)
            if raw_iva_ret_ves > 0 and tax_ves > 0 and len(set(ret_pcts)) == 1 and cur == "USD":
                # Keep retained IVA aligned to exact Bs. tax amount without USD cent rounding drift
                calc_ret = round(tax_ves * (ret_pcts[0] / 100.0), 2)
                iva_retained_ves = calc_ret if abs(calc_ret - raw_iva_ret_ves) <= max(5.0, tax_ves * 0.005) else raw_iva_ret_ves
            else:
                iva_retained_ves = raw_iva_ret_ves

            # Fiscal integrity validations
            if not (inv.control_number or "").strip():
                missing_control_count += 1
                row_warnings.append("Falta N° de Control")
            if iva_retained_ves > 0.0 and not retention_number:
                missing_retention_correlative_count += 1
                row_warnings.append("Retención IVA sin N° de Comprobante SENIAT")
            elif retention_number:
                # Check if any individual voucher number is not 14 digits
                for rn in ret_nums:
                    digits = "".join(ch for ch in rn if ch.isdigit())
                    if len(digits) != 14:
                        missing_retention_correlative_count += 1
                        row_warnings.append(f"Comprobante retención ({rn}) no tiene 14 dígitos SENIAT")
                        break
            if cur == "USD" and ex_rate <= 0:
                row_warnings.append("Factura USD sin tasa BCV de emisión (usando tasa de referencia)")

        if row_warnings:
            alerts.append({
                "document_id": inv.id,
                "invoice_number": inv.invoice_number,
                "entity_name": cust.legal_name if cust else "Cliente N/A",
                "warnings": row_warnings,
            })

        tot_total_con_iva = round(tot_total_con_iva + total_con_iva_ves, 2)
        tot_exentas = round(tot_exentas + exempt_ves, 2)
        tot_base_16 = round(tot_base_16 + taxable_16_ves, 2)
        tot_base_8 = round(tot_base_8 + taxable_8_ves, 2)
        tot_base_imponible = round(tot_base_imponible + taxable_ves, 2)
        tot_iva_16 = round(tot_iva_16 + tax_16_ves, 2)
        tot_iva_8 = round(tot_iva_8 + tax_8_ves, 2)
        tot_iva = round(tot_iva + tax_ves, 2)
        tot_iva_retenido = round(tot_iva_retenido + iva_retained_ves, 2)

        client_name = cust.legal_name if cust else "N/A"
        if is_voided:
            client_name = f"{client_name} (ANULADA)"

        rows.append({
            "oper_num": idx,
            "document_id": inv.id,
            "document_source": "sales",
            "date": inv.issue_date.isoformat() if inv.issue_date else "",
            "date_display": _fmt_date_ve(inv.issue_date),
            "rif": _format_rif_ve(cust.rif if cust else None),
            "entity_name": client_name,
            "retention_number": retention_number,
            "doc_type": "01-Fact",
            "invoice_number": inv.invoice_number,
            "control_number": (inv.control_number or "").strip(),
            "affected_invoice_number": "",
            "total_with_iva": total_con_iva_ves,
            "exempt_amount": exempt_ves,
            "taxable_base": taxable_ves,
            "taxable_16": taxable_16_ves,
            "taxable_8": taxable_8_ves,
            "aliquot_label": aliquot_str,
            "aliquot_pct": aliquot_num,
            "tax_amount": tax_ves,
            "tax_16": tax_16_ves,
            "tax_8": tax_8_ves,
            "iva_retained": iva_retained_ves,
            "currency": cur,
            "exchange_rate": round(used_rate, 4) if cur == "USD" else 1.0,
            "status": inv.status,
            "is_voided": is_voided,
            "warnings": row_warnings,
        })

    # Recompute all totals strictly from the finalized row values displayed in the table
    tot_total_con_iva = round(sum(r["total_with_iva"] for r in rows), 2)
    tot_exentas = round(sum(r["exempt_amount"] for r in rows), 2)
    tot_base_16 = round(sum(r["taxable_16"] for r in rows), 2)
    tot_base_8 = round(sum(r["taxable_8"] for r in rows), 2)
    tot_base_imponible = round(sum(r["taxable_base"] for r in rows), 2)
    tot_iva_16 = round(sum(r["tax_16"] for r in rows), 2)
    tot_iva_8 = round(sum(r["tax_8"] for r in rows), 2)
    tot_iva = round(sum(r["tax_amount"] for r in rows), 2)
    tot_iva_retenido = round(sum(r["iva_retained"] for r in rows), 2)

    net_iva_payable = round(tot_iva - tot_iva_retenido, 2)
    total_base_all = round(tot_exentas + tot_base_imponible, 2)
    company["rif"] = _format_rif_ve(company.get("rif"))

    summary = [
        {
            "key": "exempt",
            "label": "Ventas Internas No Gravadas (Exentas)",
            "base": tot_exentas,
            "tax": 0.0,
            "retained": 0.0,
        },
        {
            "key": "taxable_16",
            "label": "Ventas Gravadas Alícuota General (16%)",
            "base": tot_base_16,
            "tax": tot_iva_16,
            "retained": None,
        },
        {
            "key": "taxable_8",
            "label": "Ventas Gravadas Alícuota Reducida (8%)",
            "base": tot_base_8,
            "tax": tot_iva_8,
            "retained": None,
        },
        {
            "key": "total_debit",
            "label": "TOTAL DÉBITO FISCAL",
            "base": total_base_all,
            "tax": tot_iva,
            "retained": tot_iva_retenido,
            "is_total": True,
        },
        {
            "key": "total_retained",
            "label": "TOTAL IVA RETENIDO POR TERCEROS",
            "base": None,
            "tax": None,
            "retained": tot_iva_retenido,
            "is_highlight": True,
        },
    ]

    return {
        "book_type": "sales",
        "title": "LIBRO DE VENTAS",
        "regulation": "Providencia Administrativa N° SNAT/2011/0071",
        "company": company,
        "period": {
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "label": _period_label(start_date, end_date),
        },
        "kpis": {
            "total_base_imponible": total_base_all,
            "total_exempt": tot_exentas,
            "total_taxable": tot_base_imponible,
            "total_taxable_16": tot_base_16,
            "total_taxable_8": tot_base_8,
            "total_iva": tot_iva,
            "total_iva_16": tot_iva_16,
            "total_iva_8": tot_iva_8,
            "total_iva_retenido": tot_iva_retenido,
            "total_with_iva": tot_total_con_iva,
            "net_period_iva": net_iva_payable,
            "documents_count": len(rows),
            "voided_count": voided_count,
            "missing_control_count": missing_control_count,
            "missing_retention_correlative_count": missing_retention_correlative_count,
            "alerts_count": len(alerts),
        },
        "rows": rows,
        "summary": summary,
        "alerts": alerts,
    }


# ---------------------------------------------------------------------------
# 2. LIBRO DE COMPRAS (SENIAT)
# ---------------------------------------------------------------------------

def _split_purchase_taxable_by_aliquot(
    purchase: InventoryPurchase,
    linked_notes: List[InventoryPurchase],
    taxable_val: float,
    tax_val: float,
    aliquot_pct: float,
    factor: float,
) -> Tuple[float, float, float, float]:
    """
    Splits taxable_val and tax_val into (taxable_16, taxable_8, tax_16, tax_8) in Bs.
    Uses line items when available and reconciles cleanly with stored fiscal totals.
    """
    if taxable_val <= 0.005:
        return 0.0, 0.0, 0.0, 0.0

    raw_16 = 0.0
    raw_8 = 0.0
    if (purchase.purchase_type or "") == "Gasto / Servicio" and purchase.expense_items:
        for it in purchase.expense_items:
            pct = float(it.get("tax_percentage", 0) or 0)
            if pct <= 0:
                continue
            base = max(0.0, float(it.get("quantity", 1) or 0) * float(it.get("unit_price", 0) or 0) - float(it.get("discount", 0) or 0))
            if abs(pct - 8.0) < 0.35:
                raw_8 += base * factor
            else:
                raw_16 += base * factor
    else:
        all_movs = list(purchase.items or [])
        for ln in linked_notes:
            all_movs.extend(ln.items or [])
        for m in all_movs:
            pct = float(m.tax_percentage or 0)
            if pct <= 0:
                continue
            base = float(m.quantity or 0) * float(m.cost_at_time or 0)
            if abs(pct - 8.0) < 0.35:
                raw_8 += base * factor
            else:
                raw_16 += base * factor

    if raw_8 > 0.005 and raw_16 > 0.005:
        # Both aliquots present: scale proportionally to match taxable_val
        ratio_8 = raw_8 / (raw_8 + raw_16)
        tx8 = round(taxable_val * ratio_8, 2)
        tx16 = round(max(0.0, taxable_val - tx8), 2)
        iva8 = round(tx8 * 0.08, 2)
        iva16 = round(max(0.0, tax_val - iva8), 2)
        return tx16, tx8, iva16, iva8

    if raw_8 > 0.005 or abs(aliquot_pct - 8.0) < 0.35:
        return 0.0, taxable_val, 0.0, tax_val

    return taxable_val, 0.0, tax_val, 0.0


def compute_purchases_book(
    session: Session,
    start_date: date,
    end_date: date,
) -> Dict[str, Any]:
    company = load_company_fiscal(session)
    fallback_bcv = get_latest_bcv_rate(session)

    start_dt = datetime.combine(start_date, time.min)
    end_dt = datetime.combine(end_date, time.max)

    purchases = session.exec(
        select(InventoryPurchase)
        .where(
            InventoryPurchase.document_type != "Nota de Entrega",
            InventoryPurchase.invoice_date >= start_dt,
            InventoryPurchase.invoice_date <= end_dt,
        )
        .options(
            joinedload(InventoryPurchase.provider),
            selectinload(InventoryPurchase.items),
            selectinload(InventoryPurchase.payments),
        )
        .order_by(InventoryPurchase.invoice_date.asc(), InventoryPurchase.id.asc())
    ).all()

    invoice_ids = [p.id for p in purchases if p.id is not None]
    linked_map: Dict[int, List[InventoryPurchase]] = {}
    if invoice_ids:
        linked_notes = session.exec(
            select(InventoryPurchase)
            .where(InventoryPurchase.parent_invoice_id.in_(invoice_ids))
            .options(selectinload(InventoryPurchase.items))
        ).all()
        for ln in linked_notes:
            if ln.parent_invoice_id:
                linked_map.setdefault(ln.parent_invoice_id, []).append(ln)

    rows: List[Dict[str, Any]] = []
    tot_total_con_iva = 0.0
    tot_exentas = 0.0
    tot_base_16 = 0.0
    tot_base_8 = 0.0
    tot_base_imponible = 0.0
    tot_iva_16 = 0.0
    tot_iva_8 = 0.0
    tot_iva = 0.0
    tot_iva_retenido = 0.0

    missing_control_count = 0
    missing_retention_correlative_count = 0
    alerts: List[Dict[str, Any]] = []

    for idx, pur in enumerate(purchases, start=1):
        prov: Optional[Provider] = pur.provider
        ln_list = linked_map.get(pur.id or 0, [])
        fiscal = _compute_purchase_fiscal_breakdown(pur, ln_list, fallback_bcv_rate=fallback_bcv)

        cur = fiscal["orig_cur"]
        used_rate = float(fiscal["used_rate"] or 0.0)
        factor = 1.0 if cur == "VES" else (used_rate if used_rate > 0 else 1.0)

        exempt_ves = float(fiscal["exempt"])
        taxable_ves = float(fiscal["taxable"])
        tax_ves = float(fiscal["tax"])
        total_con_iva_ves = float(fiscal["gross"])
        iva_ret_ves = float(fiscal["iva_ret"])
        aliquot_pct = float(fiscal["aliquot_pct"])

        taxable_16_ves, taxable_8_ves, tax_16_ves, tax_8_ves = _split_purchase_taxable_by_aliquot(
            pur, ln_list, taxable_ves, tax_ves, aliquot_pct, factor
        )
        # Reconcile exact Bs. horizontal math for standard 16%/8% aliquots
        if (taxable_16_ves > 0 or taxable_8_ves > 0) and (abs(aliquot_pct - 16.0) < 0.35 or abs(aliquot_pct - 8.0) < 0.35 or (taxable_16_ves > 0 and taxable_8_ves > 0)):
            tax_16_ves = round(taxable_16_ves * 0.16, 2)
            tax_8_ves = round(taxable_8_ves * 0.08, 2)
            tax_ves = round(tax_16_ves + tax_8_ves, 2)
            taxable_ves = round(taxable_16_ves + taxable_8_ves, 2)
            total_con_iva_ves = round(exempt_ves + taxable_ves + tax_ves, 2)
        aliquot_str, aliquot_num = _aliquot_label(taxable_16_ves, taxable_8_ves, tax_ves, taxable_ves)

        doc_code = _doc_type_code(pur.document_type)
        # Credit notes subtract in fiscal books
        sign = -1.0 if doc_code == "03-NC" else 1.0
        exempt_ves = round(sign * exempt_ves, 2)
        taxable_16_ves = round(sign * taxable_16_ves, 2)
        taxable_8_ves = round(sign * taxable_8_ves, 2)
        taxable_ves = round(sign * taxable_ves, 2)
        tax_16_ves = round(sign * tax_16_ves, 2)
        tax_8_ves = round(sign * tax_8_ves, 2)
        tax_ves = round(sign * tax_ves, 2)
        total_con_iva_ves = round(sign * total_con_iva_ves, 2)
        iva_ret_ves = round(sign * iva_ret_ves, 2)

        retention_number = (pur.iva_retention_number or "").strip()

        row_warnings: List[str] = []
        if not (pur.control_number or "").strip():
            missing_control_count += 1
            row_warnings.append("Falta N° de Control")
        if abs(iva_ret_ves) > 0.0 and not retention_number:
            missing_retention_correlative_count += 1
            row_warnings.append("Retención IVA sin correlativo SENIAT (pendiente de pago/asignación)")
        if not (prov.ruc if prov else None):
            row_warnings.append("Proveedor sin RIF registrado")
        if cur == "USD" and used_rate <= 0:
            row_warnings.append("Factura USD sin tasa BCV disponible")

        if row_warnings:
            alerts.append({
                "document_id": pur.id,
                "invoice_number": pur.invoice_number,
                "entity_name": prov.name if prov else "Proveedor N/A",
                "warnings": row_warnings,
            })

        tot_total_con_iva = round(tot_total_con_iva + total_con_iva_ves, 2)
        tot_exentas = round(tot_exentas + exempt_ves, 2)
        tot_base_16 = round(tot_base_16 + taxable_16_ves, 2)
        tot_base_8 = round(tot_base_8 + taxable_8_ves, 2)
        tot_base_imponible = round(tot_base_imponible + taxable_ves, 2)
        tot_iva_16 = round(tot_iva_16 + tax_16_ves, 2)
        tot_iva_8 = round(tot_iva_8 + tax_8_ves, 2)
        tot_iva = round(tot_iva + tax_ves, 2)
        tot_iva_retenido = round(tot_iva_retenido + iva_ret_ves, 2)

        rows.append({
            "oper_num": idx,
            "document_id": pur.id,
            "document_source": "purchases",
            "date": pur.invoice_date.date().isoformat() if pur.invoice_date else "",
            "date_display": _fmt_date_ve(pur.invoice_date),
            "rif": _format_rif_ve(prov.ruc if prov else None),
            "entity_name": prov.name if prov else "N/A",
            "retention_number": retention_number,
            "doc_type": doc_code,
            "invoice_number": pur.invoice_number,
            "control_number": (pur.control_number or "").strip(),
            "total_with_iva": total_con_iva_ves,
            "exempt_amount": exempt_ves,
            "taxable_base": taxable_ves,
            "taxable_16": taxable_16_ves,
            "taxable_8": taxable_8_ves,
            "aliquot_label": aliquot_str,
            "aliquot_pct": aliquot_num,
            "tax_amount": tax_ves,
            "tax_16": tax_16_ves,
            "tax_8": tax_8_ves,
            "iva_retained": iva_ret_ves,
            "iva_retention_percentage": float(fiscal["iva_ret_pct"] or 0.0),
            "currency": cur,
            "exchange_rate": round(used_rate, 4) if cur == "USD" else 1.0,
            "purchase_type": pur.purchase_type or "Inventario",
            "payment_status": pur.payment_status or "Pendiente",
            "warnings": row_warnings,
        })

    # Recompute all totals strictly from the finalized row values displayed in the table
    tot_total_con_iva = round(sum(r["total_with_iva"] for r in rows), 2)
    tot_exentas = round(sum(r["exempt_amount"] for r in rows), 2)
    tot_base_16 = round(sum(r["taxable_16"] for r in rows), 2)
    tot_base_8 = round(sum(r["taxable_8"] for r in rows), 2)
    tot_base_imponible = round(sum(r["taxable_base"] for r in rows), 2)
    tot_iva_16 = round(sum(r["tax_16"] for r in rows), 2)
    tot_iva_8 = round(sum(r["tax_8"] for r in rows), 2)
    tot_iva = round(sum(r["tax_amount"] for r in rows), 2)
    tot_iva_retenido = round(sum(r["iva_retained"] for r in rows), 2)

    total_base_all = round(tot_exentas + tot_base_imponible, 2)
    net_credit_after_ret = round(tot_iva - tot_iva_retenido, 2)
    company["rif"] = _format_rif_ve(company.get("rif"))

    summary = [
        {
            "key": "exempt",
            "label": "Compras Exentas / Sin Derecho a Crédito",
            "base": tot_exentas,
            "tax": 0.0,
            "retained": 0.0,
        },
        {
            "key": "taxable_16",
            "label": "Compras Gravadas Alícuota General (16%)",
            "base": tot_base_16,
            "tax": tot_iva_16,
            "retained": None,
        },
        {
            "key": "taxable_8",
            "label": "Compras Gravadas Alícuota Reducida (8%)",
            "base": tot_base_8,
            "tax": tot_iva_8,
            "retained": None,
        },
        {
            "key": "total_credit",
            "label": "TOTAL CRÉDITO FISCAL",
            "base": total_base_all,
            "tax": tot_iva,
            "retained": tot_iva_retenido,
            "is_total": True,
        },
        {
            "key": "total_retained",
            "label": "TOTAL IVA RETENIDO A PROVEEDORES",
            "base": None,
            "tax": None,
            "retained": tot_iva_retenido,
            "is_highlight": True,
        },
    ]

    return {
        "book_type": "purchases",
        "title": "LIBRO DE COMPRAS",
        "regulation": "Reglamento General de la Ley del IVA · SENIAT",
        "company": company,
        "period": {
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "label": _period_label(start_date, end_date),
        },
        "kpis": {
            "total_base_imponible": total_base_all,
            "total_exempt": tot_exentas,
            "total_taxable": tot_base_imponible,
            "total_taxable_16": tot_base_16,
            "total_taxable_8": tot_base_8,
            "total_iva": tot_iva,
            "total_iva_16": tot_iva_16,
            "total_iva_8": tot_iva_8,
            "total_iva_retenido": tot_iva_retenido,
            "total_with_iva": tot_total_con_iva,
            "net_period_iva": net_credit_after_ret,
            "documents_count": len(rows),
            "voided_count": 0,
            "missing_control_count": missing_control_count,
            "missing_retention_correlative_count": missing_retention_correlative_count,
            "alerts_count": len(alerts),
        },
        "rows": rows,
        "summary": summary,
        "alerts": alerts,
    }


# ---------------------------------------------------------------------------
# 3. OFFICIAL LANDSCAPE PDF GENERATOR (ReportLab + Repeatable Header + Page X of Y)
# ---------------------------------------------------------------------------

def _make_fiscal_canvas_class(book_data: Dict[str, Any]):
    comp = book_data["company"]
    title = book_data["title"]
    regulation = book_data["regulation"]
    period_label = book_data["period"]["label"]
    generated_at = datetime.now().strftime("%d/%m/%Y %H:%M")
    is_sales = book_data["book_type"] == "sales"
    accent_hex = "#0F766E" if is_sales else "#3730A3"

    class FiscalBookCanvas(rl_canvas.Canvas):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._saved_page_states: List[Dict[str, Any]] = []

        def showPage(self):
            self._saved_page_states.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            total_pages = len(self._saved_page_states)
            for idx, state in enumerate(self._saved_page_states, start=1):
                self.__dict__.update(state)
                self._draw_header_footer(idx, total_pages)
                super().showPage()
            super().save()

        def _draw_header_footer(self, page_num: int, total_pages: int):
            page_w, page_h = self._pagesize
            margin_x = 0.35 * inch
            usable_w = page_w - 2 * margin_x

            self.saveState()

            # Corporate Header Box (top 1.05 in)
            box_h = 0.88 * inch
            box_y = page_h - 0.25 * inch - box_h
            self.setFillColor(colors.HexColor("#F8FAFC"))
            self.setStrokeColor(colors.HexColor("#CBD5E1"))
            self.setLineWidth(0.75)
            self.roundRect(margin_x, box_y, usable_w, box_h, 5, fill=1, stroke=1)

            # Left accent strip inside header
            self.setFillColor(colors.HexColor(accent_hex))
            self.rect(margin_x, box_y, 4.5, box_h, fill=1, stroke=0)

            # Left: Company Legal Name, RIF, Address
            left_x = margin_x + 12
            self.setFillColor(colors.HexColor("#0F172A"))
            self.setFont("Helvetica-Bold", 11.5)
            self.drawString(left_x, box_y + box_h - 16, comp["legal_name"][:78])

            self.setFillColor(colors.HexColor("#334155"))
            self.setFont("Helvetica-Bold", 8.2)
            self.drawString(left_x, box_y + box_h - 29, f"RIF: {comp['rif']}   ·   Teléfono: {comp.get('fiscal_phone') or '---'}")

            # Wrap fiscal address cleanly up to 2 lines
            addr = (comp.get("fiscal_address") or "").strip()
            self.setFont("Helvetica", 7.2)
            self.setFillColor(colors.HexColor("#475569"))
            if len(addr) <= 118:
                self.drawString(left_x, box_y + box_h - 42, f"Dirección Fiscal: {addr}")
            else:
                cut = addr.rfind(" ", 0, 118)
                if cut < 60:
                    cut = 118
                self.drawString(left_x, box_y + box_h - 41, f"Dirección Fiscal: {addr[:cut]}")
                self.drawString(left_x, box_y + box_h - 51, addr[cut:].strip()[:125])

            # Right: Book Title, Regulation, Period, Page X of Y
            right_x = page_w - margin_x - 10
            self.setFillColor(colors.HexColor(accent_hex))
            self.setFont("Helvetica-Bold", 13)
            self.drawRightString(right_x, box_y + box_h - 17, title)

            self.setFillColor(colors.HexColor("#475569"))
            self.setFont("Helvetica", 7.6)
            self.drawRightString(right_x, box_y + box_h - 29, f"{regulation} · Expresado en Bolívares (Bs.)")

            self.setFillColor(colors.HexColor("#0F172A"))
            self.setFont("Helvetica-Bold", 8.4)
            self.drawRightString(right_x, box_y + box_h - 42, f"Período: {period_label}")

            self.setFillColor(colors.HexColor("#334155"))
            self.setFont("Helvetica-Bold", 8)
            self.drawRightString(right_x, box_y + box_h - 55, f"Página {page_num} de {total_pages}")

            # Footer line
            footer_y = 0.28 * inch
            self.setStrokeColor(colors.HexColor("#E2E8F0"))
            self.setLineWidth(0.5)
            self.line(margin_x, footer_y + 10, page_w - margin_x, footer_y + 10)
            self.setFont("Helvetica", 7)
            self.setFillColor(colors.HexColor("#64748B"))
            self.drawString(margin_x, footer_y, f"Generado por ArreguiHub · {comp['legal_name']} ({comp['rif']}) · Emitido el {generated_at}")
            self.drawRightString(page_w - margin_x, footer_y, f"{title} · Página {page_num} de {total_pages}")

            self.restoreState()

    return FiscalBookCanvas


def build_fiscal_book_pdf(book_data: Dict[str, Any]) -> bytes:
    """
    Generates an official Landscape Legal (14 x 8.5 in) SENIAT Fiscal Book PDF
    with repeatable corporate header, zero truncated text (full word-wrap),
    zebra-striped chronological rows, tabular right-aligned amounts, and
    a separated Fiscal Summary table at the end.
    """
    is_sales = book_data["book_type"] == "sales"
    page_size = landscape(legal)  # 1008 x 612 pt (14 x 8.5 in)
    margin_x = 0.35 * inch
    usable_w = page_size[0] - 2 * margin_x  # 13.30 in

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=page_size,
        leftMargin=margin_x,
        rightMargin=margin_x,
        topMargin=1.28 * inch,
        bottomMargin=0.52 * inch,
    )

    base = getSampleStyleSheet()
    th_style = ParagraphStyle(
        "FBTH",
        parent=base["Normal"],
        fontName="Helvetica-Bold",
        fontSize=6.4,
        leading=7.8,
        alignment=1,
        textColor=colors.white,
    )
    td_l = ParagraphStyle(
        "FBTDL",
        parent=base["Normal"],
        fontName="Helvetica",
        fontSize=6.4,
        leading=7.9,
        alignment=0,
        textColor=colors.HexColor("#0F172A"),
        wordWrap="LTR",
    )
    td_c = ParagraphStyle(
        "FBTDC",
        parent=td_l,
        alignment=1,
        splitLongWords=0,
    )
    td_r = ParagraphStyle(
        "FBTDR",
        parent=td_l,
        alignment=2,
        splitLongWords=0,
    )
    td_r_bold = ParagraphStyle(
        "FBTDRB",
        parent=td_r,
        fontName="Helvetica-Bold",
        splitLongWords=0,
    )
    td_l_bold = ParagraphStyle(
        "FBTDLB",
        parent=td_l,
        fontName="Helvetica-Bold",
    )
    td_c_bold = ParagraphStyle(
        "FBTDCB",
        parent=td_c,
        fontName="Helvetica-Bold",
        splitLongWords=0,
    )
    sec_title = ParagraphStyle(
        "FBSecTitle",
        parent=base["Heading2"],
        fontName="Helvetica-Bold",
        fontSize=9.2,
        leading=11,
        textColor=colors.HexColor("#0F172A"),
        spaceBefore=6,
        spaceAfter=5,
    )

    rows = book_data["rows"]
    kpis = book_data["kpis"]
    summary = book_data["summary"]

    if is_sales:
        headers = [
            Paragraph("N°<br/>Oper.", th_style),
            Paragraph("Fecha<br/>Doc.", th_style),
            Paragraph("RIF<br/>Cliente", th_style),
            Paragraph("Nombre o Razón Social", th_style),
            Paragraph("N° Comprobante<br/>Retención", th_style),
            Paragraph("Tipo<br/>Doc.", th_style),
            Paragraph("N°<br/>Factura", th_style),
            Paragraph("N°<br/>Control", th_style),
            Paragraph("N° Fact.<br/>Afectada", th_style),
            Paragraph("Total Ventas<br/>con IVA", th_style),
            Paragraph("Ventas<br/>Exentas", th_style),
            Paragraph("Base<br/>Imponible", th_style),
            Paragraph("%<br/>Alíc.", th_style),
            Paragraph("Impuesto<br/>IVA", th_style),
            Paragraph("IVA Retenido<br/>por Comprador", th_style),
        ]
        # Total = 13.30 in (generous no-wrap widths for N° Factura, N° Control, RIF, and Bs. amounts)
        col_widths = [
            0.36 * inch,  # 1. N° Oper
            0.66 * inch,  # 2. Fecha
            0.86 * inch,  # 3. RIF (J-XXXXXXXX-X)
            1.66 * inch,  # 4. Razón Social (word-wrap)
            1.00 * inch,  # 5. Comp Ret (14 digits)
            0.48 * inch,  # 6. Tipo Doc
            0.98 * inch,  # 7. N° Factura (no wrap on FAC-DEMO-0018)
            0.84 * inch,  # 8. N° Control (no wrap on 00-08138101)
            0.54 * inch,  # 9. Fact Afectada
            0.98 * inch,  # 10. Total con IVA
            0.88 * inch,  # 11. Exentas
            0.94 * inch,  # 12. Base Imponible
            0.44 * inch,  # 13. % Alic
            0.84 * inch,  # 14. Impuesto IVA
            0.84 * inch,  # 15. IVA Retenido
        ]
        table_data: List[List[Any]] = [headers]
        for r in rows:
            row_cells = [
                Paragraph(str(r["oper_num"]), td_c),
                Paragraph(_esc(r["date_display"]), td_c),
                Paragraph(_esc(_format_rif_ve(r["rif"])), td_c),
                Paragraph(_esc(r["entity_name"]), td_l),
                Paragraph(_esc(r["retention_number"], "---"), td_c),
                Paragraph(_esc(r["doc_type"]), td_c),
                Paragraph(_esc(r["invoice_number"]), td_c),
                Paragraph(_esc(r["control_number"], "---"), td_c),
                Paragraph(_esc(r["affected_invoice_number"], "---"), td_c),
                Paragraph(_fmt_bs(r["total_with_iva"]), td_r),
                Paragraph(_fmt_bs(r["exempt_amount"]), td_r),
                Paragraph(_fmt_bs(r["taxable_base"]), td_r),
                Paragraph(_esc(r["aliquot_label"]), td_c),
                Paragraph(_fmt_bs(r["tax_amount"]), td_r),
                Paragraph(_fmt_bs(r["iva_retained"]), td_r),
            ]
            assert len(row_cells) == 15
            table_data.append(row_cells)
        if not rows:
            table_data.append([Paragraph("No se registraron operaciones fiscales de venta en este período.", td_c)] + [""] * 14)

        tot_gross_sum = round(sum(r["total_with_iva"] for r in rows), 2)
        tot_ex_sum = round(sum(r["exempt_amount"] for r in rows), 2)
        tot_base_sum = round(sum(r["taxable_base"] for r in rows), 2)
        tot_iva_sum = round(sum(r["tax_amount"] for r in rows), 2)
        tot_ret_sum = round(sum(r["iva_retained"] for r in rows), 2)

        totals_row = [
            Paragraph("<b>TOTALES DEL PERÍODO</b>", td_l_bold),
            "", "", "", "", "", "", "", "",
            Paragraph(f"<b>{_fmt_bs(tot_gross_sum)}</b>", td_r_bold),
            Paragraph(f"<b>{_fmt_bs(tot_ex_sum)}</b>", td_r_bold),
            Paragraph(f"<b>{_fmt_bs(tot_base_sum)}</b>", td_r_bold),
            Paragraph("<b>—</b>", td_c_bold),
            Paragraph(f"<b>{_fmt_bs(tot_iva_sum)}</b>", td_r_bold),
            Paragraph(f"<b>{_fmt_bs(tot_ret_sum)}</b>", td_r_bold),
        ]
        assert len(totals_row) == 15
        table_data.append(totals_row)
        span_end_col = 8
        header_bg = "#0F766E"
    else:
        headers = [
            Paragraph("N°<br/>Oper.", th_style),
            Paragraph("Fecha<br/>Factura", th_style),
            Paragraph("RIF<br/>Proveedor", th_style),
            Paragraph("Nombre o Razón Social", th_style),
            Paragraph("N° Comprobante<br/>Retención", th_style),
            Paragraph("Tipo<br/>Doc.", th_style),
            Paragraph("N°<br/>Factura", th_style),
            Paragraph("N°<br/>Control", th_style),
            Paragraph("Total Compras<br/>con IVA", th_style),
            Paragraph("Compras Exentas /<br/>Sin Der. Crédito", th_style),
            Paragraph("Base<br/>Imponible", th_style),
            Paragraph("%<br/>Alíc.", th_style),
            Paragraph("Impuesto IVA<br/>(Crédito Fiscal)", th_style),
            Paragraph("IVA Retenido<br/>a Proveedor", th_style),
        ]
        # Total = 13.30 in (generous no-wrap widths for N° Factura, N° Control, RIF, and Bs. amounts)
        col_widths = [
            0.38 * inch,  # 1. N° Oper
            0.66 * inch,  # 2. Fecha
            0.86 * inch,  # 3. RIF (J-XXXXXXXX-X)
            1.94 * inch,  # 4. Razón Social (word-wrap)
            1.02 * inch,  # 5. Comp Ret
            0.50 * inch,  # 6. Tipo Doc
            1.02 * inch,  # 7. N° Factura (no wrap on COMP-DEMO-0016)
            0.86 * inch,  # 8. N° Control
            0.98 * inch,  # 9. Total con IVA
            0.92 * inch,  # 10. Exentas
            0.94 * inch,  # 11. Base Imponible
            0.44 * inch,  # 12. % Alic
            0.89 * inch,  # 13. Impuesto IVA
            0.89 * inch,  # 14. IVA Retenido
        ]
        table_data = [headers]
        for r in rows:
            row_cells = [
                Paragraph(str(r["oper_num"]), td_c),
                Paragraph(_esc(r["date_display"]), td_c),
                Paragraph(_esc(_format_rif_ve(r["rif"])), td_c),
                Paragraph(_esc(r["entity_name"]), td_l),
                Paragraph(_esc(r["retention_number"], "---"), td_c),
                Paragraph(_esc(r["doc_type"]), td_c),
                Paragraph(_esc(r["invoice_number"]), td_c),
                Paragraph(_esc(r["control_number"], "---"), td_c),
                Paragraph(_fmt_bs(r["total_with_iva"]), td_r),
                Paragraph(_fmt_bs(r["exempt_amount"]), td_r),
                Paragraph(_fmt_bs(r["taxable_base"]), td_r),
                Paragraph(_esc(r["aliquot_label"]), td_c),
                Paragraph(_fmt_bs(r["tax_amount"]), td_r),
                Paragraph(_fmt_bs(r["iva_retained"]), td_r),
            ]
            assert len(row_cells) == 14
            table_data.append(row_cells)
        if not rows:
            table_data.append([Paragraph("No se registraron operaciones fiscales de compra en este período.", td_c)] + [""] * 13)

        tot_gross_sum = round(sum(r["total_with_iva"] for r in rows), 2)
        tot_ex_sum = round(sum(r["exempt_amount"] for r in rows), 2)
        tot_base_sum = round(sum(r["taxable_base"] for r in rows), 2)
        tot_iva_sum = round(sum(r["tax_amount"] for r in rows), 2)
        tot_ret_sum = round(sum(r["iva_retained"] for r in rows), 2)

        totals_row = [
            Paragraph("<b>TOTALES DEL PERÍODO</b>", td_l_bold),
            "", "", "", "", "", "", "",
            Paragraph(f"<b>{_fmt_bs(tot_gross_sum)}</b>", td_r_bold),
            Paragraph(f"<b>{_fmt_bs(tot_ex_sum)}</b>", td_r_bold),
            Paragraph(f"<b>{_fmt_bs(tot_base_sum)}</b>", td_r_bold),
            Paragraph("<b>—</b>", td_c_bold),
            Paragraph(f"<b>{_fmt_bs(tot_iva_sum)}</b>", td_r_bold),
            Paragraph(f"<b>{_fmt_bs(tot_ret_sum)}</b>", td_r_bold),
        ]
        assert len(totals_row) == 14
        table_data.append(totals_row)
        span_end_col = 7
        header_bg = "#1E293B"

    last_row_idx = len(table_data) - 1
    tbl_styles: List[Any] = [
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(header_bg)),
        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#CBD5E1")),
        ("LINEBELOW", (0, 0), (-1, 0), 1.0, colors.HexColor("#0F172A")),
        ("LINEABOVE", (0, last_row_idx), (-1, last_row_idx), 1.0, colors.HexColor("#334155")),
        ("BACKGROUND", (0, last_row_idx), (-1, last_row_idx), colors.HexColor("#E2E8F0")),
        ("SPAN", (0, last_row_idx), (span_end_col, last_row_idx)),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, 0), 5),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 5),
        ("TOPPADDING", (0, 1), (-1, -1), 3.5),
        ("BOTTOMPADDING", (0, 1), (-1, -1), 3.5),
        ("LEFTPADDING", (0, 0), (-1, -1), 3),
        ("RIGHTPADDING", (0, 0), (-1, -1), 3),
    ]
    if not rows:
        tbl_styles.append(("SPAN", (0, 1), (-1, 1)))
    else:
        for r_idx in range(1, last_row_idx):
            if r_idx % 2 == 0:
                tbl_styles.append(("BACKGROUND", (0, r_idx), (-1, r_idx), colors.HexColor("#F8FAFC")))

    main_tbl = Table(table_data, colWidths=col_widths, repeatRows=1)
    main_tbl.setStyle(TableStyle(tbl_styles))

    # Separated Fiscal Summary Table
    sum_header_tax = "Débito Fiscal (IVA)" if is_sales else "Crédito Fiscal (IVA)"
    sum_header_ret = "IVA Retenido por Terceros" if is_sales else "IVA Retenido a Proveedores"
    sum_rows: List[List[Any]] = [[
        Paragraph("CONCEPTO FISCAL", th_style),
        Paragraph("BASE IMPONIBLE (Bs.)", th_style),
        Paragraph(f"{sum_header_tax.upper()} (Bs.)", th_style),
        Paragraph(f"{sum_header_ret.upper()} (Bs.)", th_style),
    ]]
    for s in summary:
        is_tot = bool(s.get("is_total"))
        is_hi = bool(s.get("is_highlight"))
        lbl_st = td_l_bold if (is_tot or is_hi) else td_l
        val_st = td_r_bold if (is_tot or is_hi) else td_r
        sum_rows.append([
            Paragraph(_esc(s["label"]), lbl_st),
            Paragraph(_fmt_bs(s["base"]) if s["base"] is not None else "---", val_st),
            Paragraph(_fmt_bs(s["tax"]) if s["tax"] is not None else "---", val_st),
            Paragraph(_fmt_bs(s["retained"]) if s["retained"] is not None else "---", val_st),
        ])

    sum_col_w = [usable_w * 0.43, usable_w * 0.19, usable_w * 0.19, usable_w * 0.19]
    sum_tbl = Table(sum_rows, colWidths=sum_col_w)
    sum_style: List[Any] = [
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(header_bg)),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#CBD5E1")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 4.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4.5),
        ("LEFTPADDING", (0, 0), (-1, -1), 7),
        ("RIGHTPADDING", (0, 0), (-1, -1), 7),
    ]
    for s_idx, s in enumerate(summary, start=1):
        if s.get("is_total"):
            sum_style.append(("BACKGROUND", (0, s_idx), (-1, s_idx), colors.HexColor("#E2E8F0")))
        elif s.get("is_highlight"):
            sum_style.append(("BACKGROUND", (0, s_idx), (-1, s_idx), colors.HexColor("#ECFDF5" if is_sales else "#EEF2FF")))
        elif s_idx % 2 == 0:
            sum_style.append(("BACKGROUND", (0, s_idx), (-1, s_idx), colors.HexColor("#F8FAFC")))
    sum_tbl.setStyle(TableStyle(sum_style))

    summary_block = KeepTogether([
        Spacer(1, 14),
        Paragraph(f"CUADRO RESUMEN FISCAL — {book_data['title']}", sec_title),
        sum_tbl,
    ])

    story = [main_tbl, summary_block]
    doc.build(story, canvasmaker=_make_fiscal_canvas_class(book_data))
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 4. EXCEL (.XLSX) GENERATOR WITH DYNAMIC SUM FORMULAS & ACCOUNTING FORMAT
# ---------------------------------------------------------------------------

def _col_letter(n: int) -> str:
    res = ""
    while n > 0:
        n, rem = divmod(n - 1, 26)
        res = chr(65 + rem) + res
    return res


def _cell_str(ref: str, val: str, style: int) -> str:
    return f'<c r="{ref}" t="inlineStr" s="{style}"><is><t>{xml_escape(val)}</t></is></c>'


def _cell_num(ref: str, val: float, style: int) -> str:
    return f'<c r="{ref}" s="{style}"><v>{val}</v></c>'


def _cell_formula(ref: str, formula: str, cached_val: float, style: int) -> str:
    return f'<c r="{ref}" s="{style}"><f>{xml_escape(formula)}</f><v>{cached_val}</v></c>'


def build_fiscal_book_xlsx(book_data: Dict[str, Any]) -> bytes:
    """
    Generates a clean accounting .xlsx workbook with:
      - Corporate title block (Razón Social, RIF, Dirección Fiscal, Período)
      - Full SENIAT regulatory columns with proper widths & wrapped headers
      - Accounting number format (#,##0.00) on all monetary cells
      - Dynamic SUM formulas on all totals columns and the Cuadro Resumen Final
      - Landscape print setup
    """
    is_sales = book_data["book_type"] == "sales"
    comp = book_data["company"]
    rows = book_data["rows"]
    kpis = book_data["kpis"]
    period_label = book_data["period"]["label"]

    # Style indices (matching styles_xml below):
    # 0 = default text (left, wrap)
    # 1 = title banner bold 13pt
    # 2 = subtitle bold 10pt
    # 3 = table header (white bold on dark slate, center, wrap, borders)
    # 4 = data text center (bordered)
    # 5 = data text left wrap (bordered)
    # 6 = data accounting number #,##0.00 (bordered, right)
    # 7 = data zebra text center
    # 8 = data zebra text left wrap
    # 9 = data zebra accounting number #,##0.00
    # 10 = totals label bold (gray fill, bordered)
    # 11 = totals accounting number bold (gray fill, bordered)
    # 12 = highlight label bold (soft tint, bordered)
    # 13 = highlight accounting number bold (soft tint, bordered)
    # 14 = section heading bold 11pt

    xml_rows: List[str] = []
    merges: List[str] = []

    if is_sales:
        num_cols = 15
        col_widths = [9, 13, 16, 36, 22, 11, 16, 16, 15, 18, 17, 17, 10, 17, 19]
        headers = [
            "N° Oper.",
            "Fecha Doc.",
            "RIF Cliente",
            "Nombre o Razón Social",
            "N° Comprobante Retención",
            "Tipo Doc.",
            "N° Factura",
            "N° Control",
            "N° Fact. Afectada",
            "Total Ventas con IVA (Bs.)",
            "Ventas Exentas (Bs.)",
            "Base Imponible (Bs.)",
            "% Alíc.",
            "Impuesto IVA (Bs.)",
            "IVA Retenido por Comprador (Bs.)",
        ]
    else:
        num_cols = 14
        col_widths = [9, 13, 16, 38, 22, 11, 16, 16, 18, 19, 17, 10, 19, 19]
        headers = [
            "N° Oper.",
            "Fecha Factura",
            "RIF Proveedor",
            "Nombre o Razón Social",
            "N° Comprobante Retención",
            "Tipo Doc.",
            "N° Factura",
            "N° Control",
            "Total Compras con IVA (Bs.)",
            "Compras Exentas / Sin Der. Crédito (Bs.)",
            "Base Imponible (Bs.)",
            "% Alíc.",
            "Impuesto IVA Crédito Fiscal (Bs.)",
            "IVA Retenido a Proveedor (Bs.)",
        ]

    last_col_let = _col_letter(num_cols)

    # Rows 1-4: Corporate Header
    title_text = f"{comp['legal_name']}  —  {book_data['title']}"
    subtitle_text = f"RIF: {comp['rif']}   |   {book_data['regulation']}   |   Período: {period_label}"
    addr_text = f"Dirección Fiscal: {comp.get('fiscal_address') or '---'}"
    xml_rows.append(f'<row r="1" ht="22" customHeight="1">{_cell_str("A1", title_text, 1)}</row>')
    merges.append(f"A1:{last_col_let}1")
    xml_rows.append(f'<row r="2" ht="18" customHeight="1">{_cell_str("A2", subtitle_text, 2)}</row>')
    merges.append(f"A2:{last_col_let}2")
    xml_rows.append(f'<row r="3" ht="16" customHeight="1">{_cell_str("A3", addr_text, 0)}</row>')
    merges.append(f"A3:{last_col_let}3")
    xml_rows.append('<row r="4" ht="8" customHeight="1"/>')

    # Row 5: Table Headers
    hdr_cells = "".join(_cell_str(f"{_col_letter(c)}5", h, 3) for c, h in enumerate(headers, start=1))
    xml_rows.append(f'<row r="5" ht="30" customHeight="1">{hdr_cells}</row>')

    data_start_row = 6
    cur_r = data_start_row

    for idx, r in enumerate(rows):
        zebra = idx % 2 == 1
        s_c = 7 if zebra else 4
        s_l = 8 if zebra else 5
        s_n = 9 if zebra else 6

        if is_sales:
            cells = [
                _cell_num(f"A{cur_r}", r["oper_num"], s_c),
                _cell_str(f"B{cur_r}", r["date_display"], s_c),
                _cell_str(f"C{cur_r}", r["rif"], s_c),
                _cell_str(f"D{cur_r}", r["entity_name"], s_l),
                _cell_str(f"E{cur_r}", r["retention_number"] or "", s_c),
                _cell_str(f"F{cur_r}", r["doc_type"], s_c),
                _cell_str(f"G{cur_r}", r["invoice_number"], s_c),
                _cell_str(f"H{cur_r}", r["control_number"] or "", s_c),
                _cell_str(f"I{cur_r}", r["affected_invoice_number"] or "", s_c),
                _cell_num(f"J{cur_r}", r["total_with_iva"], s_n),
                _cell_num(f"K{cur_r}", r["exempt_amount"], s_n),
                _cell_num(f"L{cur_r}", r["taxable_base"], s_n),
                _cell_num(f"M{cur_r}", r["aliquot_pct"], s_c),
                _cell_num(f"N{cur_r}", r["tax_amount"], s_n),
                _cell_num(f"O{cur_r}", r["iva_retained"], s_n),
            ]
        else:
            cells = [
                _cell_num(f"A{cur_r}", r["oper_num"], s_c),
                _cell_str(f"B{cur_r}", r["date_display"], s_c),
                _cell_str(f"C{cur_r}", r["rif"], s_c),
                _cell_str(f"D{cur_r}", r["entity_name"], s_l),
                _cell_str(f"E{cur_r}", r["retention_number"] or "", s_c),
                _cell_str(f"F{cur_r}", r["doc_type"], s_c),
                _cell_str(f"G{cur_r}", r["invoice_number"], s_c),
                _cell_str(f"H{cur_r}", r["control_number"] or "", s_c),
                _cell_num(f"I{cur_r}", r["total_with_iva"], s_n),
                _cell_num(f"J{cur_r}", r["exempt_amount"], s_n),
                _cell_num(f"K{cur_r}", r["taxable_base"], s_n),
                _cell_num(f"L{cur_r}", r["aliquot_pct"], s_c),
                _cell_num(f"M{cur_r}", r["tax_amount"], s_n),
                _cell_num(f"N{cur_r}", r["iva_retained"], s_n),
            ]
        xml_rows.append(f'<row r="{cur_r}">{"".join(cells)}</row>')
        cur_r += 1

    if not rows:
        xml_rows.append(f'<row r="{cur_r}">{_cell_str(f"A{cur_r}", "Sin operaciones registradas en este período", 4)}</row>')
        merges.append(f"A{cur_r}:{last_col_let}{cur_r}")
        cur_r += 1

    data_end_row = cur_r - 1
    totals_row_num = cur_r

    # Totals row with dynamic SUM formulas
    if is_sales:
        tot_cells = [_cell_str(f"A{totals_row_num}", "TOTALES DEL PERÍODO", 10)]
        for c_i in range(2, 10):
            tot_cells.append(_cell_str(f"{_col_letter(c_i)}{totals_row_num}", "", 10))
        merges.append(f"A{totals_row_num}:I{totals_row_num}")
        if rows:
            tot_cells.extend([
                _cell_formula(f"J{totals_row_num}", f"SUM(J{data_start_row}:J{data_end_row})", kpis["total_with_iva"], 11),
                _cell_formula(f"K{totals_row_num}", f"SUM(K{data_start_row}:K{data_end_row})", kpis["total_exempt"], 11),
                _cell_formula(f"L{totals_row_num}", f"SUM(L{data_start_row}:L{data_end_row})", kpis["total_taxable"], 11),
                _cell_str(f"M{totals_row_num}", "", 10),
                _cell_formula(f"N{totals_row_num}", f"SUM(N{data_start_row}:N{data_end_row})", kpis["total_iva"], 11),
                _cell_formula(f"O{totals_row_num}", f"SUM(O{data_start_row}:O{data_end_row})", kpis["total_iva_retenido"], 11),
            ])
        else:
            tot_cells.extend([
                _cell_num(f"J{totals_row_num}", 0.0, 11),
                _cell_num(f"K{totals_row_num}", 0.0, 11),
                _cell_num(f"L{totals_row_num}", 0.0, 11),
                _cell_str(f"M{totals_row_num}", "", 10),
                _cell_num(f"N{totals_row_num}", 0.0, 11),
                _cell_num(f"O{totals_row_num}", 0.0, 11),
            ])
    else:
        tot_cells = [_cell_str(f"A{totals_row_num}", "TOTALES DEL PERÍODO", 10)]
        for c_i in range(2, 9):
            tot_cells.append(_cell_str(f"{_col_letter(c_i)}{totals_row_num}", "", 10))
        merges.append(f"A{totals_row_num}:H{totals_row_num}")
        if rows:
            tot_cells.extend([
                _cell_formula(f"I{totals_row_num}", f"SUM(I{data_start_row}:I{data_end_row})", kpis["total_with_iva"], 11),
                _cell_formula(f"J{totals_row_num}", f"SUM(J{data_start_row}:J{data_end_row})", kpis["total_exempt"], 11),
                _cell_formula(f"K{totals_row_num}", f"SUM(K{data_start_row}:K{data_end_row})", kpis["total_taxable"], 11),
                _cell_str(f"L{totals_row_num}", "", 10),
                _cell_formula(f"M{totals_row_num}", f"SUM(M{data_start_row}:M{data_end_row})", kpis["total_iva"], 11),
                _cell_formula(f"N{totals_row_num}", f"SUM(N{data_start_row}:N{data_end_row})", kpis["total_iva_retenido"], 11),
            ])
        else:
            tot_cells.extend([
                _cell_num(f"I{totals_row_num}", 0.0, 11),
                _cell_num(f"J{totals_row_num}", 0.0, 11),
                _cell_num(f"K{totals_row_num}", 0.0, 11),
                _cell_str(f"L{totals_row_num}", "", 10),
                _cell_num(f"M{totals_row_num}", 0.0, 11),
                _cell_num(f"N{totals_row_num}", 0.0, 11),
            ])

    xml_rows.append(f'<row r="{totals_row_num}" ht="22" customHeight="1">{"".join(tot_cells)}</row>')

    # Cuadro Resumen Fiscal (separated by 1 blank row, using dynamic formulas!)
    sum_title_r = totals_row_num + 2
    sum_title_text = f"CUADRO RESUMEN FISCAL — {book_data['title']}"
    xml_rows.append(f'<row r="{sum_title_r}" ht="20" customHeight="1">{_cell_str(f"A{sum_title_r}", sum_title_text, 14)}</row>')
    merges.append(f"A{sum_title_r}:G{sum_title_r}")

    sum_hdr_r = sum_title_r + 1
    tax_col_hdr = "Débito Fiscal IVA (Bs.)" if is_sales else "Crédito Fiscal IVA (Bs.)"
    ret_col_hdr = "IVA Retenido Terceros (Bs.)" if is_sales else "IVA Retenido Proveedores (Bs.)"
    sum_hdr_cells = [
        _cell_str(f"A{sum_hdr_r}", "CONCEPTO FISCAL", 3),
        _cell_str(f"B{sum_hdr_r}", "", 3),
        _cell_str(f"C{sum_hdr_r}", "", 3),
        _cell_str(f"D{sum_hdr_r}", "", 3),
        _cell_str(f"E{sum_hdr_r}", "BASE IMPONIBLE (Bs.)", 3),
        _cell_str(f"F{sum_hdr_r}", tax_col_hdr, 3),
        _cell_str(f"G{sum_hdr_r}", ret_col_hdr, 3),
    ]
    merges.append(f"A{sum_hdr_r}:D{sum_hdr_r}")
    xml_rows.append(f'<row r="{sum_hdr_r}" ht="24" customHeight="1">{"".join(sum_hdr_cells)}</row>')

    r_ex = sum_hdr_r + 1
    r_16 = r_ex + 1
    r_8 = r_16 + 1
    r_tot = r_8 + 1
    r_ret = r_tot + 1

    # Column references from main table
    ex_col = "K" if is_sales else "J"
    base_col = "L" if is_sales else "K"
    alic_col = "M" if is_sales else "L"
    iva_col = "N" if is_sales else "M"
    ret_col = "O" if is_sales else "N"

    def _sum_label_cells(row_num: int, label: str, style_id: int) -> List[str]:
        merges.append(f"A{row_num}:D{row_num}")
        return [
            _cell_str(f"A{row_num}", label, style_id),
            _cell_str(f"B{row_num}", "", style_id),
            _cell_str(f"C{row_num}", "", style_id),
            _cell_str(f"D{row_num}", "", style_id),
        ]

    # Row 1: Exentas
    lbl_ex = "Ventas Internas No Gravadas (Exentas)" if is_sales else "Compras Exentas / Sin Derecho a Crédito"
    c_ex = _sum_label_cells(r_ex, lbl_ex, 5) + [
        _cell_formula(f"E{r_ex}", f"{ex_col}{totals_row_num}", kpis["total_exempt"], 6),
        _cell_num(f"F{r_ex}", 0.0, 6),
        _cell_num(f"G{r_ex}", 0.0, 6),
    ]
    xml_rows.append(f'<row r="{r_ex}">{"".join(c_ex)}</row>')

    # Row 2: Gravadas 16%
    lbl_16 = "Ventas Gravadas Alícuota General (16%)" if is_sales else "Compras Gravadas Alícuota General (16%)"
    has_mixed_aliquot_row = any(r["taxable_16"] > 0 and r["taxable_8"] > 0 for r in rows)
    if rows and not has_mixed_aliquot_row:
        f_base_16 = f"SUMIF({alic_col}{data_start_row}:{alic_col}{data_end_row},16,{base_col}{data_start_row}:{base_col}{data_end_row})"
        f_iva_16 = f"SUMIF({alic_col}{data_start_row}:{alic_col}{data_end_row},16,{iva_col}{data_start_row}:{iva_col}{data_end_row})"
        c_16 = _sum_label_cells(r_16, lbl_16, 8) + [
            _cell_formula(f"E{r_16}", f_base_16, kpis["total_taxable_16"], 9),
            _cell_formula(f"F{r_16}", f_iva_16, kpis["total_iva_16"], 9),
            _cell_str(f"G{r_16}", "", 7),
        ]
    else:
        c_16 = _sum_label_cells(r_16, lbl_16, 8) + [
            _cell_num(f"E{r_16}", kpis["total_taxable_16"], 9),
            _cell_num(f"F{r_16}", kpis["total_iva_16"], 9),
            _cell_str(f"G{r_16}", "", 7),
        ]
    xml_rows.append(f'<row r="{r_16}">{"".join(c_16)}</row>')

    # Row 3: Gravadas 8%
    lbl_8 = "Ventas Gravadas Alícuota Reducida (8%)" if is_sales else "Compras Gravadas Alícuota Reducida (8%)"
    if rows and not has_mixed_aliquot_row:
        f_base_8 = f"SUMIF({alic_col}{data_start_row}:{alic_col}{data_end_row},8,{base_col}{data_start_row}:{base_col}{data_end_row})"
        f_iva_8 = f"SUMIF({alic_col}{data_start_row}:{alic_col}{data_end_row},8,{iva_col}{data_start_row}:{iva_col}{data_end_row})"
        c_8 = _sum_label_cells(r_8, lbl_8, 5) + [
            _cell_formula(f"E{r_8}", f_base_8, kpis["total_taxable_8"], 6),
            _cell_formula(f"F{r_8}", f_iva_8, kpis["total_iva_8"], 6),
            _cell_str(f"G{r_8}", "", 4),
        ]
    else:
        c_8 = _sum_label_cells(r_8, lbl_8, 5) + [
            _cell_num(f"E{r_8}", kpis["total_taxable_8"], 6),
            _cell_num(f"F{r_8}", kpis["total_iva_8"], 6),
            _cell_str(f"G{r_8}", "", 4),
        ]
    xml_rows.append(f'<row r="{r_8}">{"".join(c_8)}</row>')

    # Row 4: TOTAL DÉBITO / CRÉDITO FISCAL (SUM formulas)
    lbl_tot = "TOTAL DÉBITO FISCAL" if is_sales else "TOTAL CRÉDITO FISCAL"
    c_tot = _sum_label_cells(r_tot, lbl_tot, 10) + [
        _cell_formula(f"E{r_tot}", f"SUM(E{r_ex}:E{r_8})", kpis["total_base_imponible"], 11),
        _cell_formula(f"F{r_tot}", f"SUM(F{r_ex}:F{r_8})", kpis["total_iva"], 11),
        _cell_formula(f"G{r_tot}", f"{ret_col}{totals_row_num}", kpis["total_iva_retenido"], 11),
    ]
    xml_rows.append(f'<row r="{r_tot}" ht="21" customHeight="1">{"".join(c_tot)}</row>')

    # Row 5: TOTAL IVA RETENIDO
    lbl_ret = "TOTAL IVA RETENIDO POR TERCEROS" if is_sales else "TOTAL IVA RETENIDO A PROVEEDORES"
    c_ret = _sum_label_cells(r_ret, lbl_ret, 12) + [
        _cell_str(f"E{r_ret}", "", 12),
        _cell_str(f"F{r_ret}", "", 12),
        _cell_formula(f"G{r_ret}", f"{ret_col}{totals_row_num}", kpis["total_iva_retenido"], 13),
    ]
    xml_rows.append(f'<row r="{r_ret}" ht="21" customHeight="1">{"".join(c_ret)}</row>')

    cols_xml = "".join(
        f'<col min="{i}" max="{i}" width="{w}" customWidth="1"/>'
        for i, w in enumerate(col_widths, start=1)
    )
    merges_xml = (
        f'<mergeCells count="{len(merges)}">'
        + "".join(f'<mergeCell ref="{m}"/>' for m in merges)
        + "</mergeCells>"
    )

    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetViews><sheetView workbookViewId="0"><pane ySplit="5" topLeftCell="A6" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>'
        f"<cols>{cols_xml}</cols>"
        f'<sheetData>{"".join(xml_rows)}</sheetData>'
        f"{merges_xml}"
        '<pageMargins left="0.3" right="0.3" top="0.4" bottom="0.4" header="0.2" footer="0.2"/>'
        '<pageSetup paperSize="5" orientation="landscape" fitToWidth="1" fitToHeight="0"/>'
        "</worksheet>"
    )

    hdr_fill_rgb = "FF0F766E" if is_sales else "FF1E293B"
    hi_fill_rgb = "FFECFDF5" if is_sales else "FFEEF2FF"

    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<fonts count="5">'
        '<font><sz val="9.5"/><name val="Calibri"/></font>'
        '<font><b/><sz val="13"/><color rgb="FF0F172A"/><name val="Calibri"/></font>'
        '<font><b/><sz val="10"/><color rgb="FF334155"/><name val="Calibri"/></font>'
        '<font><b/><sz val="9.5"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>'
        '<font><b/><sz val="9.5"/><color rgb="FF0F172A"/><name val="Calibri"/></font>'
        '</fonts>'
        '<fills count="6">'
        '<fill><patternFill patternType="none"/></fill>'
        '<fill><patternFill patternType="gray125"/></fill>'
        f'<fill><patternFill patternType="solid"><fgColor rgb="{hdr_fill_rgb}"/></patternFill></fill>'
        '<fill><patternFill patternType="solid"><fgColor rgb="FFF8FAFC"/></patternFill></fill>'
        '<fill><patternFill patternType="solid"><fgColor rgb="FFE2E8F0"/></patternFill></fill>'
        f'<fill><patternFill patternType="solid"><fgColor rgb="{hi_fill_rgb}"/></patternFill></fill>'
        '</fills>'
        '<borders count="2">'
        '<border><left/><right/><top/><bottom/><diagonal/></border>'
        '<border>'
        '<left style="thin"><color rgb="FFCBD5E1"/></left>'
        '<right style="thin"><color rgb="FFCBD5E1"/></right>'
        '<top style="thin"><color rgb="FFCBD5E1"/></top>'
        '<bottom style="thin"><color rgb="FFCBD5E1"/></bottom>'
        '<diagonal/>'
        '</border>'
        '</borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="15">'
        # 0: default text
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"><alignment vertical="center" wrapText="1"/></xf>'
        # 1: title 13pt bold
        '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"><alignment vertical="center"/></xf>'
        # 2: subtitle 10pt bold
        '<xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0" applyFont="1"><alignment vertical="center"/></xf>'
        # 3: table header
        '<xf numFmtId="0" fontId="3" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center" wrapText="1"/></xf>'
        # 4: data center
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center"/></xf>'
        # 5: data left wrap
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1" applyAlignment="1"><alignment horizontal="left" vertical="center" wrapText="1"/></xf>'
        # 6: data accounting num (#,##0.00 -> built-in numFmtId=4)
        '<xf numFmtId="4" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1" applyAlignment="1"><alignment horizontal="right" vertical="center"/></xf>'
        # 7: zebra center
        '<xf numFmtId="0" fontId="0" fillId="3" borderId="1" xfId="0" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center"/></xf>'
        # 8: zebra left wrap
        '<xf numFmtId="0" fontId="0" fillId="3" borderId="1" xfId="0" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="left" vertical="center" wrapText="1"/></xf>'
        # 9: zebra accounting num
        '<xf numFmtId="4" fontId="0" fillId="3" borderId="1" xfId="0" applyNumberFormat="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="right" vertical="center"/></xf>'
        # 10: totals label bold
        '<xf numFmtId="0" fontId="4" fillId="4" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="left" vertical="center"/></xf>'
        # 11: totals accounting num bold
        '<xf numFmtId="4" fontId="4" fillId="4" borderId="1" xfId="0" applyFont="1" applyNumberFormat="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="right" vertical="center"/></xf>'
        # 12: highlight label bold
        '<xf numFmtId="0" fontId="4" fillId="5" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="left" vertical="center"/></xf>'
        # 13: highlight accounting num bold
        '<xf numFmtId="4" fontId="4" fillId="5" borderId="1" xfId="0" applyFont="1" applyNumberFormat="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="right" vertical="center"/></xf>'
        # 14: section heading bold
        '<xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0" applyFont="1"><alignment vertical="center"/></xf>'
        '</cellXfs>'
        '</styleSheet>'
    )

    sheet_name = "Libro de Ventas" if is_sales else "Libro de Compras"
    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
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
        f'<sheet name="{sheet_name}" sheetId="1" r:id="rId1"/>'
        '</sheets>'
        '</workbook>'
    )
    workbook_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        '</Relationships>'
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types_xml)
        zf.writestr("_rels/.rels", root_rels_xml)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels_xml)
        zf.writestr("xl/styles.xml", styles_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)

    return buf.getvalue()
