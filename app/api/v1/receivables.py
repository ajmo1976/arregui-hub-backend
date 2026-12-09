from datetime import date, datetime, timedelta, timezone
import re
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import Response
from sqlalchemy import desc, func
from sqlalchemy.orm import selectinload
from sqlmodel import Session, select

from ...db import get_session
from ...models.currency_models import ExchangeRate
from ...models.inventory_models import (
    InventoryMovement,
    MovementSource,
    MovementType,
    Product,
    Warehouse,
)
from ...models.receivables_models import (
    Customer,
    CustomerBankAccount,
    CustomerCreditLedger,
    SalesInvoice,
    SalesInvoiceItem,
    SalesReceipt,
    SalesReceiptBatch,
)
from ...models.service_models import CateringMenuItem, ServiceDetail, ServiceEvent
from ...models.system_models import SystemSetting
from ...models.user_models import User
from ...schemas.receivables_schemas import (
    ConvertServicesToInvoiceRequest,
    CustomerBankAccountRead,
    CustomerCreate,
    CustomerCreditCheckResponse,
    CustomerKPIs,
    CustomerRead,
    CustomerUpdate,
    ReceivablesCorrelativeConfig,
    ReceivablesCorrelativeUpdate,
    SalesInvoiceCreate,
    SalesInvoiceItemRead,
    SalesInvoiceRead,
    SalesInvoiceUpdate,
    SalesInvoiceVoidRequest,
    SalesReceiptBatchApplicationRead,
    SalesReceiptBatchCreate,
    SalesReceiptBatchRead,
    SalesReceiptCreate,
    SalesReceiptLink,
    SalesReceiptRead,
)
from ...services.accounting_pdf_service import _safe_filename, merge_uploads_to_pdf
from ...services.receivables_pdf_service import (
    build_customer_statement_pdf,
    build_customer_statement_xlsx,
    build_sales_accounting_packet_pdf,
    build_sales_invoice_pdf,
    build_sales_receipt_batch_pdf,
    build_sales_receipt_pdf,
    build_service_annex_pdf,
)
from ...utils.s3 import upload_bytes_to_s3, normalize_asset_url, sign_asset_url
from .auth import get_current_user
from .system import get_company_fiscal_data

router = APIRouter()

VET_TZ = timezone(timedelta(hours=-4))


def _vet_today() -> date:
    return datetime.now(VET_TZ).date()


def _get_latest_bcv_rate(session: Session) -> float:
    rate = session.exec(select(ExchangeRate).order_by(desc(ExchangeRate.rate_date))).first()
    if rate and float(rate.rate_value or 0) > 0:
        return float(rate.rate_value)
    return 0.0


def _normalize_rif(prefix: str, number: str) -> tuple[str, str, str]:
    p = (prefix or "J").strip().upper().replace("-", "")
    if p not in ("J", "V", "E", "G", "P"):
        raise HTTPException(status_code=400, detail="Prefijo RIF/C.I. inválido. Use J, V, E, G o P.")
    raw_num = (number or "").strip().upper()
    # Strip duplicated prefix if user pasted e.g. J-12345678-9 into number field
    if raw_num.startswith(f"{p}-"):
        raw_num = raw_num[2:]
    elif raw_num.startswith(p) and len(raw_num) > 1 and raw_num[1].isdigit():
        raw_num = raw_num[1:]
    raw_num = re.sub(r"[^0-9-]", "", raw_num).strip("-")
    if not raw_num or len(raw_num.replace("-", "")) < 5:
        raise HTTPException(status_code=400, detail="Ingresa un número de RIF / C.I. válido (mínimo 5 dígitos).")
    canonical = f"{p}-{raw_num}"
    return p, raw_num, canonical


def _get_setting(session: Session, key: str, default: str = "") -> str:
    st = session.exec(select(SystemSetting).where(SystemSetting.key == key)).first()
    return (st.value if st and st.value is not None else default)


def _upsert_setting(session: Session, key: str, value: str, description: str, category: str = "receivables"):
    st = session.exec(select(SystemSetting).where(SystemSetting.key == key)).first()
    if st:
        st.value = value
    else:
        st = SystemSetting(key=key, value=value, description=description, category=category)
    session.add(st)


def _consume_correlative(session: Session, prefix_key: str, last_key: str, pad_key: str, default_prefix: str) -> str:
    prefix = _get_setting(session, prefix_key, default_prefix)
    try:
        last_seq = max(0, int(_get_setting(session, last_key, "0") or 0))
    except (ValueError, TypeError):
        last_seq = 0
    try:
        padding = max(3, min(10, int(_get_setting(session, pad_key, "6") or 6)))
    except (ValueError, TypeError):
        padding = 6
    next_seq = last_seq + 1
    _upsert_setting(session, last_key, str(next_seq), f"Último correlativo {last_key}")
    return f"{prefix}{next_seq:0{padding}d}"


def _consume_receipt_correlative(session: Session, payment_date: date) -> str:
    try:
        last_seq = max(0, int(_get_setting(session, "SALES_RECEIPT_LAST_CORRELATIVE", "0") or 0))
    except (ValueError, TypeError):
        last_seq = 0
    next_seq = last_seq + 1
    _upsert_setting(
        session,
        "SALES_RECEIPT_LAST_CORRELATIVE",
        str(next_seq),
        "Último correlativo de Recibos de Cobro (RC-AAAAMM-XXXXX)",
    )
    ym = payment_date.strftime("%Y%m")
    return f"RC-{ym}-{next_seq:05d}"


def _sync_overdue_statuses(session: Session, customer_id: Optional[int] = None) -> None:
    """
    Cambia automáticamente a 'Vencida' toda factura con saldo > 0 cuya fecha de vencimiento
    ya pasó respecto a la fecha actual (VET UTC-4).
    """
    today = _vet_today()
    stmt = select(SalesInvoice).where(SalesInvoice.status.in_(["Pendiente", "Cobrada Parcialmente", "Vencida"]))
    if customer_id is not None:
        stmt = stmt.where(SalesInvoice.customer_id == customer_id)
    open_invs = session.exec(stmt).all()
    changed = False
    for inv in open_invs:
        bal = float(inv.balance_due or 0.0)
        if bal <= 0.009:
            if inv.status != "Cobrada":
                inv.status = "Cobrada"
                inv.balance_due = 0.0
                session.add(inv)
                changed = True
            continue

        if today > inv.due_date:
            if inv.status != "Vencida":
                inv.status = "Vencida"
                session.add(inv)
                changed = True
        else:
            settled = float(inv.amount_collected or 0.0) + float(inv.iva_retained or 0.0) + float(inv.islr_retained or 0.0)
            target_st = "Cobrada Parcialmente" if settled > 0.009 else "Pendiente"
            if inv.status != target_st:
                inv.status = target_st
                session.add(inv)
                changed = True
    if changed:
        session.commit()


def _sync_customer_credit_balance(session: Session, customer: Customer) -> tuple[float, float]:
    entries = session.exec(
        select(CustomerCreditLedger).where(CustomerCreditLedger.customer_id == customer.id)
    ).all()
    usd = 0.0
    ves = 0.0
    for e in entries:
        sign = 1.0 if e.entry_type == "CREDIT" else -1.0
        usd += sign * float(e.amount_usd or 0.0)
        ves += sign * float(e.amount_ves or 0.0)
    usd = round(max(0.0, usd), 2)
    ves = round(max(0.0, ves), 2)
    if abs(float(customer.credit_balance_usd or 0.0) - usd) > 0.005 or abs(float(customer.credit_balance_ves or 0.0) - ves) > 0.005:
        customer.credit_balance_usd = usd
        customer.credit_balance_ves = ves
        session.add(customer)
        session.commit()
    return usd, ves


def _inv_amount_to_usd_ves(amount: float, currency: str, inv_rate: float, fallback_rate: float) -> tuple[float, float]:
    cur = (currency or "USD").upper()
    rate = float(inv_rate or 0.0) or float(fallback_rate or 0.0) or 1.0
    if cur == "USD":
        return round(amount, 2), round(amount * rate, 2)
    return round(amount / rate, 2), round(amount, 2)


def _build_customer_kpis_from_records(
    customer: Customer,
    invs: List[SalesInvoice],
    credit_usd: float,
    credit_ves: float,
    latest_bcv_rate: float,
    today: Optional[date] = None,
) -> CustomerKPIs:
    today = today or _vet_today()
    total_rec_usd = 0.0
    total_rec_ves = 0.0
    overdue_usd = 0.0
    overdue_ves = 0.0
    overdue_cnt = 0
    open_cnt = 0
    pending_ret_usd = 0.0
    pending_ret_ves = 0.0

    aging_current = 0.0
    aging_0_15 = 0.0
    aging_16_30 = 0.0
    aging_over_30 = 0.0

    for inv in invs:
        bal = float(inv.balance_due or 0.0)
        rate = float(inv.exchange_rate or 0.0) or latest_bcv_rate or 1.0

        # Pending retentions (expected minus received)
        rem_iva_ret = max(0.0, float(inv.expected_iva_retention or 0.0) - float(inv.iva_retained or 0.0))
        rem_islr_ret = max(0.0, float(inv.expected_islr_retention or 0.0) - float(inv.islr_retained or 0.0))
        if bal > 0.009 and (rem_iva_ret > 0.009 or rem_islr_ret > 0.009):
            ret_u, ret_v = _inv_amount_to_usd_ves(rem_iva_ret + rem_islr_ret, inv.currency, rate, latest_bcv_rate)
            pending_ret_usd += ret_u
            pending_ret_ves += ret_v

        if bal > 0.009:
            open_cnt += 1
            b_usd, b_ves = _inv_amount_to_usd_ves(bal, inv.currency, rate, latest_bcv_rate)
            total_rec_usd += b_usd
            total_rec_ves += b_ves

            days_over = (today - inv.due_date).days
            if days_over > 0:
                overdue_cnt += 1
                overdue_usd += b_usd
                overdue_ves += b_ves
                if days_over <= 15:
                    aging_0_15 += b_usd
                elif days_over <= 30:
                    aging_16_30 += b_usd
                else:
                    aging_over_30 += b_usd
            else:
                aging_current += b_usd

    limit_usd = float(customer.credit_limit_usd or 0.0)
    avail_usd = round(max(0.0, limit_usd - total_rec_usd), 2) if limit_usd > 0 else 0.0

    return CustomerKPIs(
        credit_limit_usd=round(limit_usd, 2),
        available_credit_usd=avail_usd,
        total_receivable_usd=round(total_rec_usd, 2),
        total_receivable_ves=round(total_rec_ves, 2),
        overdue_balance_usd=round(overdue_usd, 2),
        overdue_balance_ves=round(overdue_ves, 2),
        overdue_invoices_count=overdue_cnt,
        credit_balance_usd=round(credit_usd, 2),
        credit_balance_ves=round(credit_ves, 2),
        pending_retentions_usd=round(pending_ret_usd, 2),
        pending_retentions_ves=round(pending_ret_ves, 2),
        open_invoices_count=open_cnt,
        aging_current_usd=round(aging_current, 2),
        aging_0_15_usd=round(aging_0_15, 2),
        aging_16_30_usd=round(aging_16_30, 2),
        aging_over_30_usd=round(aging_over_30, 2),
    )


def _compute_customer_kpis(session: Session, customer: Customer, latest_bcv_rate: float) -> CustomerKPIs:
    _sync_overdue_statuses(session, customer_id=customer.id)
    credit_usd, credit_ves = _sync_customer_credit_balance(session, customer)

    invs = session.exec(
        select(SalesInvoice).where(
            SalesInvoice.customer_id == customer.id,
            SalesInvoice.status != "Anulada",
        )
    ).all()
    return _build_customer_kpis_from_records(customer, invs, credit_usd, credit_ves, latest_bcv_rate)


def _serialize_invoice(inv: SalesInvoice, session: Session, include_children: bool = True) -> SalesInvoiceRead:
    today = _vet_today()
    days_over = max(0, (today - inv.due_date).days) if float(inv.balance_due or 0.0) > 0.009 and inv.status != "Anulada" else 0
    cust = inv.customer or session.get(Customer, inv.customer_id)

    items_read: List[SalesInvoiceItemRead] = []
    receipts_read: List[SalesReceiptRead] = []

    if include_children:
        for it in (inv.items or []):
            sku = None
            if it.product_id:
                prod = session.get(Product, it.product_id)
                if prod:
                    sku = prod.sku
            items_read.append(
                SalesInvoiceItemRead(
                    id=it.id,
                    invoice_id=it.invoice_id,
                    item_type=it.item_type,
                    product_id=it.product_id,
                    product_sku=sku,
                    description=it.description,
                    quantity=it.quantity,
                    unit_price=it.unit_price,
                    tax_percentage=it.tax_percentage,
                    subtotal=it.subtotal,
                    tax_amount=it.tax_amount,
                    total=it.total,
                    inventory_movement_id=it.inventory_movement_id,
                )
            )
        sorted_receipts = sorted(inv.receipts or [], key=lambda r: (r.payment_date, r.id or 0), reverse=True)
        for r in sorted_receipts:
            r_data = SalesReceiptRead.model_validate(r)
            if r.batch_id:
                b = session.get(SalesReceiptBatch, r.batch_id)
                if b:
                    r_data.batch_receipt_number = b.receipt_number
                    b_cnt = session.exec(
                        select(func.count(SalesReceipt.id)).where(SalesReceipt.batch_id == b.id)
                    ).first() or 1
                    r_data.batch_invoice_count = int(b_cnt)
            else:
                r_data.batch_receipt_number = r.receipt_number
                r_data.batch_invoice_count = 1
            receipts_read.append(r_data)

    # Always include lightweight receipt links for table & detail traceability
    receipt_links: List[SalesReceiptLink] = []
    raw_receipts = (
        sorted(inv.receipts or [], key=lambda r: (r.payment_date, r.id or 0), reverse=True)
        if include_children
        else session.exec(
            select(SalesReceipt)
            .where(SalesReceipt.invoice_id == inv.id)
            .order_by(desc(SalesReceipt.payment_date), desc(SalesReceipt.id))
        ).all()
    )
    for r in raw_receipts:
        disp_num = r.receipt_number
        inv_cnt = 1
        if r.batch_id:
            b = session.get(SalesReceiptBatch, r.batch_id)
            if b:
                disp_num = b.receipt_number
                inv_cnt = int(
                    session.exec(
                        select(func.count(SalesReceipt.id)).where(SalesReceipt.batch_id == b.id)
                    ).first()
                    or 1
                )
        receipt_links.append(
            SalesReceiptLink(
                receipt_id=r.id,
                batch_id=r.batch_id,
                receipt_number=disp_num,
                invoice_count=inv_cnt,
                payment_date=r.payment_date,
            )
        )

    return SalesInvoiceRead(
        id=inv.id,
        invoice_number=inv.invoice_number,
        control_number=inv.control_number,
        customer_id=inv.customer_id,
        customer_name=cust.legal_name if cust else None,
        customer_rif=cust.rif if cust else None,
        customer_iva_condition=cust.iva_condition if cust else None,
        customer_iva_retention_pct=cust.iva_retention_percentage if cust else 0.0,
        customer_applies_islr=cust.applies_islr_retention if cust else False,
        customer_islr_pct=cust.islr_retention_percentage if cust else 0.0,
        customer_credit_balance_usd=cust.credit_balance_usd if cust else 0.0,
        customer_credit_balance_ves=cust.credit_balance_ves if cust else 0.0,
        issue_date=inv.issue_date,
        due_date=inv.due_date,
        dispatch_date=inv.dispatch_date,
        deduct_inventory=inv.deduct_inventory,
        warehouse_id=inv.warehouse_id,
        currency=inv.currency,
        exchange_rate=inv.exchange_rate,
        subtotal_exempt=inv.subtotal_exempt,
        subtotal_taxable_16=inv.subtotal_taxable_16,
        subtotal_taxable_8=inv.subtotal_taxable_8,
        subtotal_taxable=inv.subtotal_taxable,
        tax_amount=inv.tax_amount,
        apply_igtf=inv.apply_igtf,
        igtf_base_amount=inv.igtf_base_amount,
        igtf_amount=inv.igtf_amount,
        total_amount=inv.total_amount,
        total_amount_ves=inv.total_amount_ves,
        total_amount_usd=inv.total_amount_usd,
        amount_collected=inv.amount_collected,
        iva_retained=inv.iva_retained,
        islr_retained=inv.islr_retained,
        credit_applied=inv.credit_applied,
        exchange_diff_ves=inv.exchange_diff_ves,
        balance_due=inv.balance_due,
        expected_iva_retention=inv.expected_iva_retention,
        expected_islr_retention=inv.expected_islr_retention,
        days_overdue=days_over,
        status=inv.status,
        void_reason=inv.void_reason,
        concept=inv.concept,
        notes=inv.notes,
        source_type=inv.source_type or "manual",
        service_event_ids=inv.service_event_ids,
        service_reference_data=inv.service_reference_data,
        items=items_read,
        receipts=receipts_read,
        receipt_links=receipt_links,
    )


def _serialize_receipt_batch(batch: SalesReceiptBatch, session: Session) -> SalesReceiptBatchRead:
    cust = session.get(Customer, batch.customer_id)
    child_receipts = session.exec(
        select(SalesReceipt)
        .where(SalesReceipt.batch_id == batch.id)
        .order_by(SalesReceipt.id)
    ).all()
    apps: List[SalesReceiptBatchApplicationRead] = []
    for r in child_receipts:
        inv = session.get(SalesInvoice, r.invoice_id)
        apps.append(
            SalesReceiptBatchApplicationRead(
                receipt_id=r.id,
                invoice_id=r.invoice_id,
                invoice_number=inv.invoice_number if inv else f"#{r.invoice_id}",
                issue_date=inv.issue_date if inv else None,
                invoice_currency=(inv.currency if inv else "USD") or "USD",
                invoice_total=float(inv.total_amount or 0.0) if inv else 0.0,
                invoice_exchange_rate=float(inv.exchange_rate or 1.0) if inv else 1.0,
                invoice_balance_before=float(r.invoice_balance_before or 0.0),
                iva_retention_amount=float(r.iva_retention_amount or 0.0),
                iva_retention_pct=float(r.iva_retention_pct or 0.0),
                iva_retention_number=r.iva_retention_number,
                iva_retention_proof_url=r.iva_retention_proof_url,
                islr_retention_amount=float(r.islr_retention_amount or 0.0),
                islr_retention_pct=float(r.islr_retention_pct or 0.0),
                islr_retention_number=r.islr_retention_number,
                islr_retention_proof_url=r.islr_retention_proof_url,
                credit_balance_used=float(r.credit_balance_used or 0.0),
                amount_applied_to_invoice=float(r.amount_applied_to_invoice or 0.0),
                exchange_diff_ves=float(r.exchange_diff_ves or 0.0),
                invoice_balance_after=float(r.invoice_balance_after or 0.0),
            )
        )
    return SalesReceiptBatchRead(
        id=batch.id,
        receipt_number=batch.receipt_number,
        customer_id=batch.customer_id,
        customer_name=cust.legal_name if cust else None,
        customer_rif=cust.rif if cust else None,
        payment_date=batch.payment_date,
        destination_account=batch.destination_account,
        payment_method=batch.payment_method,
        reference_number=batch.reference_number,
        payment_currency=batch.payment_currency,
        exchange_rate=batch.exchange_rate,
        total_amount_received=batch.total_amount_received,
        total_amount_received_ves=batch.total_amount_received_ves,
        total_amount_received_usd=batch.total_amount_received_usd,
        total_applied_usd=batch.total_applied_usd,
        total_applied_ves=batch.total_applied_ves,
        credit_balance_used_usd=batch.credit_balance_used_usd,
        credit_balance_used_ves=batch.credit_balance_used_ves,
        total_iva_retention_usd=batch.total_iva_retention_usd,
        total_islr_retention_usd=batch.total_islr_retention_usd,
        total_exchange_diff_ves=batch.total_exchange_diff_ves,
        overpayment_amount=batch.overpayment_amount,
        overpayment_usd=batch.overpayment_usd,
        overpayment_ves=batch.overpayment_ves,
        proof_image_url=batch.proof_image_url,
        observations=batch.observations,
        timestamp=batch.timestamp,
        applications=apps,
    )


def _build_batch_lookup_for_invoice(inv: SalesInvoice, session: Session) -> Dict[int, Dict[str, Any]]:
    lookup: Dict[int, Dict[str, Any]] = {}
    for r in (inv.receipts or []):
        if r.batch_id and r.batch_id not in lookup:
            batch = session.get(SalesReceiptBatch, r.batch_id)
            if batch:
                ser = _serialize_receipt_batch(batch, session)
                lookup[r.batch_id] = {
                    "batch": batch,
                    "applications": [a.model_dump() for a in ser.applications],
                }
    return lookup


def _recompute_invoice_from_receipts(inv: SalesInvoice, session: Session) -> None:
    if inv.status == "Anulada":
        inv.balance_due = 0.0
        session.add(inv)
        return

    receipts = session.exec(
        select(SalesReceipt).where(SalesReceipt.invoice_id == inv.id).order_by(SalesReceipt.id)
    ).all()

    tot_applied = round(sum(float(r.amount_applied_to_invoice or 0.0) for r in receipts), 2)
    tot_credit = round(sum(float(r.credit_balance_used or 0.0) for r in receipts), 2)
    tot_iva = round(sum(float(r.iva_retention_amount or 0.0) for r in receipts), 2)
    tot_islr = round(sum(float(r.islr_retention_amount or 0.0) for r in receipts), 2)
    tot_diff = round(sum(float(r.exchange_diff_ves or 0.0) for r in receipts), 2)

    inv.amount_collected = round(tot_applied + tot_credit, 2)
    inv.credit_applied = tot_credit
    inv.iva_retained = tot_iva
    inv.islr_retained = tot_islr
    inv.exchange_diff_ves = tot_diff

    rem = round(float(inv.total_amount or 0.0) - inv.amount_collected - inv.iva_retained - inv.islr_retained, 2)
    if rem <= 0.01:
        rem = 0.0
    inv.balance_due = rem

    today = _vet_today()
    if inv.balance_due <= 0.009:
        inv.status = "Cobrada"
    elif today > inv.due_date:
        inv.status = "Vencida"
    elif (inv.amount_collected + inv.iva_retained + inv.islr_retained) > 0.009:
        inv.status = "Cobrada Parcialmente"
    else:
        inv.status = "Pendiente"
    session.add(inv)


# ==============================================================================
# 1. CLIENTES (MAESTRO COMERCIAL, FISCAL Y BANCARIO)
# ==============================================================================
@router.get("/customers", response_model=List[CustomerRead])
def list_customers(
    query: Optional[str] = None,
    only_active: bool = False,
    include_kpis: bool = True,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> Any:
    stmt = (
        select(Customer)
        .options(selectinload(Customer.bank_accounts))
        .order_by(Customer.legal_name)
    )
    if only_active:
        stmt = stmt.where(Customer.is_active == True)
    customers = session.exec(stmt).all()

    if query:
        q = query.strip().lower()
        customers = [
            c for c in customers
            if q in (c.legal_name or "").lower()
            or q in (c.trade_name or "").lower()
            or q in (c.rif or "").lower()
            or q in (c.billing_email or "").lower()
            or q in (c.phone or "").lower()
        ]

    latest_rate = _get_latest_bcv_rate(session)
    invs_by_cust: Dict[int, List[SalesInvoice]] = {}
    credit_by_cust: Dict[int, tuple[float, float]] = {}

    if include_kpis and customers:
        _sync_overdue_statuses(session)
        cust_ids = [c.id for c in customers if c.id is not None]

        all_invs = session.exec(
            select(SalesInvoice).where(
                SalesInvoice.customer_id.in_(cust_ids),
                SalesInvoice.status != "Anulada",
            )
        ).all()
        for inv in all_invs:
            invs_by_cust.setdefault(inv.customer_id, []).append(inv)

        all_credits = session.exec(
            select(CustomerCreditLedger).where(CustomerCreditLedger.customer_id.in_(cust_ids))
        ).all()
        raw_credit: Dict[int, List[float]] = {}
        for e in all_credits:
            sign = 1.0 if e.entry_type == "CREDIT" else -1.0
            pair = raw_credit.setdefault(e.customer_id, [0.0, 0.0])
            pair[0] += sign * float(e.amount_usd or 0.0)
            pair[1] += sign * float(e.amount_ves or 0.0)
        for cid, (u_val, v_val) in raw_credit.items():
            credit_by_cust[cid] = (round(max(0.0, u_val), 2), round(max(0.0, v_val), 2))

    today = _vet_today()
    results: List[CustomerRead] = []
    for c in customers:
        if include_kpis:
            c_usd, c_ves = credit_by_cust.get(c.id or 0, (0.0, 0.0))
            kpis = _build_customer_kpis_from_records(
                c, invs_by_cust.get(c.id or 0, []), c_usd, c_ves, latest_rate, today=today
            )
        else:
            kpis = None
        results.append(
            CustomerRead(
                **c.model_dump(),
                bank_accounts=[CustomerBankAccountRead.model_validate(b) for b in (c.bank_accounts or [])],
                kpis=kpis,
            )
        )
    return results


@router.post("/customers", response_model=CustomerRead)
def create_customer(
    payload: CustomerCreate,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> Any:
    if not (payload.legal_name or "").strip():
        raise HTTPException(status_code=400, detail="La Razón Social / Nombre Fiscal es obligatoria.")
    if not (payload.fiscal_address or "").strip():
        raise HTTPException(status_code=400, detail="La Dirección Fiscal completa es obligatoria (Providencia SNAT/2011/0071).")

    p, num, canonical_rif = _normalize_rif(payload.rif_prefix, payload.rif_number)
    existing = session.exec(select(Customer).where(func.upper(Customer.rif) == canonical_rif.upper())).first()
    if existing:
        raise HTTPException(status_code=409, detail=f"Ya existe un cliente registrado con el RIF/C.I. {canonical_rif}.")

    iva_ret = float(payload.iva_retention_percentage or 0.0)
    if payload.iva_condition == "Contribuyente Ordinario":
        iva_ret = 0.0
    islr_ret = float(payload.islr_retention_percentage or 0.0) if payload.applies_islr_retention else 0.0

    db_customer = Customer(
        rif_prefix=p,
        rif_number=num,
        rif=canonical_rif,
        legal_name=payload.legal_name.strip(),
        trade_name=(payload.trade_name or "").strip() or None,
        fiscal_address=payload.fiscal_address.strip(),
        phone=(payload.phone or "").strip() or None,
        billing_email=(payload.billing_email or "").strip() or None,
        collections_email=(payload.collections_email or "").strip() or None,
        contact_person=(payload.contact_person or "").strip() or None,
        iva_condition=payload.iva_condition,
        iva_retention_percentage=iva_ret,
        applies_islr_retention=bool(payload.applies_islr_retention),
        islr_retention_percentage=islr_ret,
        payment_condition=payload.payment_condition,
        credit_days=max(0, int(payload.credit_days or 0)),
        credit_limit_usd=max(0.0, float(payload.credit_limit_usd or 0.0)),
        credit_control_policy=payload.credit_control_policy if payload.credit_control_policy in ("warn", "block") else "warn",
        preferred_currency="VES" if payload.preferred_currency == "VES" else "USD",
        notes=(payload.notes or "").strip() or None,
        is_active=payload.is_active,
        created_by=current_user.id,
        updated_by=current_user.id,
    )
    session.add(db_customer)
    session.flush()

    for acc in payload.bank_accounts:
        if not (acc.bank_platform or "").strip() or not (acc.account_identifier or "").strip():
            continue
        session.add(
            CustomerBankAccount(
                customer_id=db_customer.id,
                bank_platform=acc.bank_platform.strip(),
                account_identifier=acc.account_identifier.strip(),
                account_holder=(acc.account_holder or db_customer.legal_name).strip(),
                currency="USD" if acc.currency == "USD" else "VES",
                notes=(acc.notes or "").strip() or None,
                created_by=current_user.id,
            )
        )

    session.commit()
    db_customer = session.exec(
        select(Customer).options(selectinload(Customer.bank_accounts)).where(Customer.id == db_customer.id)
    ).first()
    kpis = _compute_customer_kpis(session, db_customer, _get_latest_bcv_rate(session))
    return CustomerRead(
        **db_customer.model_dump(),
        bank_accounts=[CustomerBankAccountRead.model_validate(b) for b in (db_customer.bank_accounts or [])],
        kpis=kpis,
    )


@router.get("/customers/{customer_id}", response_model=CustomerRead)
def get_customer(
    customer_id: int,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> Any:
    cust = session.exec(
        select(Customer).options(selectinload(Customer.bank_accounts)).where(Customer.id == customer_id)
    ).first()
    if not cust:
        raise HTTPException(status_code=404, detail="Cliente no encontrado.")
    kpis = _compute_customer_kpis(session, cust, _get_latest_bcv_rate(session))
    return CustomerRead(
        **cust.model_dump(),
        bank_accounts=[CustomerBankAccountRead.model_validate(b) for b in (cust.bank_accounts or [])],
        kpis=kpis,
    )


@router.put("/customers/{customer_id}", response_model=CustomerRead)
@router.patch("/customers/{customer_id}", response_model=CustomerRead)
def update_customer(
    customer_id: int,
    payload: CustomerUpdate,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> Any:
    cust = session.exec(
        select(Customer).options(selectinload(Customer.bank_accounts)).where(Customer.id == customer_id)
    ).first()
    if not cust:
        raise HTTPException(status_code=404, detail="Cliente no encontrado.")

    data = payload.model_dump(exclude_unset=True)
    bank_accounts_in = data.pop("bank_accounts", None)

    if "rif_prefix" in data or "rif_number" in data:
        p, num, canonical_rif = _normalize_rif(
            data.get("rif_prefix", cust.rif_prefix),
            data.get("rif_number", cust.rif_number),
        )
        dup = session.exec(
            select(Customer).where(func.upper(Customer.rif) == canonical_rif.upper(), Customer.id != customer_id)
        ).first()
        if dup:
            raise HTTPException(status_code=409, detail=f"Ya existe otro cliente con el RIF/C.I. {canonical_rif}.")
        cust.rif_prefix = p
        cust.rif_number = num
        cust.rif = canonical_rif
        data.pop("rif_prefix", None)
        data.pop("rif_number", None)

    if "legal_name" in data:
        if not (data["legal_name"] or "").strip():
            raise HTTPException(status_code=400, detail="La Razón Social es obligatoria.")
        data["legal_name"] = data["legal_name"].strip()
    if "fiscal_address" in data:
        if not (data["fiscal_address"] or "").strip():
            raise HTTPException(status_code=400, detail="La Dirección Fiscal completa es obligatoria.")
        data["fiscal_address"] = data["fiscal_address"].strip()

    for k, v in data.items():
        setattr(cust, k, v)

    if cust.iva_condition == "Contribuyente Ordinario":
        cust.iva_retention_percentage = 0.0
    if not cust.applies_islr_retention:
        cust.islr_retention_percentage = 0.0

    cust.updated_by = current_user.id
    session.add(cust)

    if bank_accounts_in is not None:
        existing_accs = session.exec(
            select(CustomerBankAccount).where(CustomerBankAccount.customer_id == customer_id)
        ).all()
        for ea in existing_accs:
            session.delete(ea)
        session.flush()
        for acc in bank_accounts_in:
            bp = (acc.get("bank_platform") or "").strip()
            aid = (acc.get("account_identifier") or "").strip()
            if not bp or not aid:
                continue
            session.add(
                CustomerBankAccount(
                    customer_id=customer_id,
                    bank_platform=bp,
                    account_identifier=aid,
                    account_holder=(acc.get("account_holder") or cust.legal_name).strip(),
                    currency="USD" if acc.get("currency") == "USD" else "VES",
                    notes=(acc.get("notes") or "").strip() or None,
                    created_by=current_user.id,
                )
            )

    session.commit()
    cust = session.exec(
        select(Customer).options(selectinload(Customer.bank_accounts)).where(Customer.id == customer_id)
    ).first()
    kpis = _compute_customer_kpis(session, cust, _get_latest_bcv_rate(session))
    return CustomerRead(
        **cust.model_dump(),
        bank_accounts=[CustomerBankAccountRead.model_validate(b) for b in (cust.bank_accounts or [])],
        kpis=kpis,
    )


@router.patch("/customers/{customer_id}/toggle", response_model=CustomerRead)
def toggle_customer_status(
    customer_id: int,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> Any:
    cust = session.exec(
        select(Customer).options(selectinload(Customer.bank_accounts)).where(Customer.id == customer_id)
    ).first()
    if not cust:
        raise HTTPException(status_code=404, detail="Cliente no encontrado.")
    cust.is_active = not cust.is_active
    cust.updated_by = current_user.id
    session.add(cust)
    session.commit()
    kpis = _compute_customer_kpis(session, cust, _get_latest_bcv_rate(session))
    return CustomerRead(
        **cust.model_dump(),
        bank_accounts=[CustomerBankAccountRead.model_validate(b) for b in (cust.bank_accounts or [])],
        kpis=kpis,
    )


@router.delete("/customers/{customer_id}")
def delete_customer(
    customer_id: int,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> Any:
    cust = session.get(Customer, customer_id)
    if not cust:
        raise HTTPException(status_code=404, detail="Cliente no encontrado.")
    inv_cnt = session.exec(
        select(func.count(SalesInvoice.id)).where(SalesInvoice.customer_id == customer_id)
    ).first() or 0
    if inv_cnt > 0:
        raise HTTPException(
            status_code=400,
            detail=f"No se puede eliminar el cliente porque tiene {inv_cnt} factura(s) de venta registrada(s). Puedes desactivarlo en su lugar.",
        )
    session.delete(cust)
    session.commit()
    return {"ok": True}


@router.get("/customers/{customer_id}/profile")
def get_customer_profile(
    customer_id: int,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> Any:
    cust = session.exec(
        select(Customer).options(selectinload(Customer.bank_accounts)).where(Customer.id == customer_id)
    ).first()
    if not cust:
        raise HTTPException(status_code=404, detail="Cliente no encontrado.")

    latest_rate = _get_latest_bcv_rate(session)
    kpis = _compute_customer_kpis(session, cust, latest_rate)

    invs = session.exec(
        select(SalesInvoice)
        .options(selectinload(SalesInvoice.items), selectinload(SalesInvoice.receipts))
        .where(SalesInvoice.customer_id == customer_id)
        .order_by(desc(SalesInvoice.issue_date), desc(SalesInvoice.id))
    ).all()

    credit_entries = session.exec(
        select(CustomerCreditLedger)
        .where(CustomerCreditLedger.customer_id == customer_id)
        .order_by(desc(CustomerCreditLedger.entry_date), desc(CustomerCreditLedger.id))
    ).all()

    return {
        "customer": CustomerRead(
            **cust.model_dump(),
            bank_accounts=[CustomerBankAccountRead.model_validate(b) for b in (cust.bank_accounts or [])],
            kpis=kpis,
        ),
        "kpis": kpis,
        "latest_bcv_rate": latest_rate,
        "invoices": [_serialize_invoice(i, session) for i in invs],
        "credit_ledger": [e.model_dump() for e in credit_entries],
    }


@router.get("/customers/{customer_id}/credit-check", response_model=CustomerCreditCheckResponse)
def check_customer_credit(
    customer_id: int,
    amount_usd: float = Query(0.0, ge=0.0),
    is_credit: bool = Query(True),
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> Any:
    cust = session.get(Customer, customer_id)
    if not cust:
        raise HTTPException(status_code=404, detail="Cliente no encontrado.")
    kpis = _compute_customer_kpis(session, cust, _get_latest_bcv_rate(session))

    exceeds_limit = (
        float(cust.credit_limit_usd or 0.0) > 0
        and (kpis.total_receivable_usd + float(amount_usd or 0.0)) > float(cust.credit_limit_usd) + 0.01
    )
    has_overdue = kpis.overdue_invoices_count > 0

    warnings: List[str] = []
    if has_overdue:
        warnings.append(
            f"El cliente posee {kpis.overdue_invoices_count} factura(s) vencida(s) en mora por ${kpis.overdue_balance_usd:,.2f}."
        )
    if exceeds_limit:
        warnings.append(
            f"Esta operación supera el límite de crédito asignado (${cust.credit_limit_usd:,.2f}). "
            f"Disponible actual: ${kpis.available_credit_usd:,.2f}."
        )

    blocked = bool(is_credit and cust.credit_control_policy == "block" and (exceeds_limit or has_overdue))
    return CustomerCreditCheckResponse(
        customer_id=cust.id,
        customer_name=cust.legal_name,
        credit_limit_usd=round(float(cust.credit_limit_usd or 0.0), 2),
        current_balance_usd=kpis.total_receivable_usd,
        available_credit_usd=kpis.available_credit_usd,
        overdue_balance_usd=kpis.overdue_balance_usd,
        overdue_invoices_count=kpis.overdue_invoices_count,
        credit_control_policy=cust.credit_control_policy,
        credit_days=cust.credit_days,
        payment_condition=cust.payment_condition,
        exceeds_limit=exceeds_limit,
        has_overdue=has_overdue,
        blocked=blocked,
        warnings=warnings,
    )


# ==============================================================================
# 2. CORRELATIVOS CONFIGURABLES
# ==============================================================================
@router.get("/correlatives", response_model=ReceivablesCorrelativeConfig)
def get_correlatives_config(
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> Any:
    inv_prefix = _get_setting(session, "SALES_INVOICE_PREFIX", "FAC-")
    inv_last = int(_get_setting(session, "SALES_INVOICE_LAST_CORRELATIVE", "0") or 0)
    inv_pad = int(_get_setting(session, "SALES_INVOICE_PADDING", "6") or 6)
    ctrl_prefix = _get_setting(session, "SALES_CONTROL_PREFIX", "00-")
    ctrl_last = int(_get_setting(session, "SALES_CONTROL_LAST_CORRELATIVE", "0") or 0)
    ctrl_pad = int(_get_setting(session, "SALES_CONTROL_PADDING", "6") or 6)
    rec_last = int(_get_setting(session, "SALES_RECEIPT_LAST_CORRELATIVE", "0") or 0)
    ym = _vet_today().strftime("%Y%m")

    return ReceivablesCorrelativeConfig(
        invoice_prefix=inv_prefix,
        invoice_last_correlative=inv_last,
        invoice_padding=inv_pad,
        control_prefix=ctrl_prefix,
        control_last_correlative=ctrl_last,
        control_padding=ctrl_pad,
        receipt_last_correlative=rec_last,
        next_invoice_preview=f"{inv_prefix}{(inv_last + 1):0{inv_pad}d}",
        next_control_preview=f"{ctrl_prefix}{(ctrl_last + 1):0{ctrl_pad}d}",
        next_receipt_preview=f"RC-{ym}-{(rec_last + 1):05d}",
    )


@router.post("/correlatives", response_model=ReceivablesCorrelativeConfig)
def update_correlatives_config(
    payload: ReceivablesCorrelativeUpdate,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> Any:
    if payload.invoice_prefix is not None:
        _upsert_setting(session, "SALES_INVOICE_PREFIX", payload.invoice_prefix.strip(), "Prefijo Factura Venta")
    if payload.invoice_last_correlative is not None:
        if payload.invoice_last_correlative < 0:
            raise HTTPException(status_code=400, detail="El correlativo no puede ser negativo.")
        _upsert_setting(session, "SALES_INVOICE_LAST_CORRELATIVE", str(payload.invoice_last_correlative), "Último correlativo Factura Venta")
    if payload.invoice_padding is not None:
        _upsert_setting(session, "SALES_INVOICE_PADDING", str(max(3, min(10, payload.invoice_padding))), "Dígitos Factura Venta")
    if payload.control_prefix is not None:
        _upsert_setting(session, "SALES_CONTROL_PREFIX", payload.control_prefix.strip(), "Prefijo N° Control Ventas")
    if payload.control_last_correlative is not None:
        if payload.control_last_correlative < 0:
            raise HTTPException(status_code=400, detail="El correlativo de control no puede ser negativo.")
        _upsert_setting(session, "SALES_CONTROL_LAST_CORRELATIVE", str(payload.control_last_correlative), "Último correlativo Control Ventas")
    if payload.control_padding is not None:
        _upsert_setting(session, "SALES_CONTROL_PADDING", str(max(3, min(10, payload.control_padding))), "Dígitos N° Control Ventas")
    if payload.receipt_last_correlative is not None:
        if payload.receipt_last_correlative < 0:
            raise HTTPException(status_code=400, detail="El correlativo de recibos no puede ser negativo.")
        _upsert_setting(session, "SALES_RECEIPT_LAST_CORRELATIVE", str(payload.receipt_last_correlative), "Último correlativo Recibos Cobro")

    session.commit()
    return get_correlatives_config(session=session, current_user=current_user)


# ==============================================================================
# 3. TABLERO CXC Y FACTURAS DE VENTA
# ==============================================================================
@router.get("/dashboard")
def get_receivables_dashboard(
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> Any:
    _sync_overdue_statuses(session)
    latest_rate = _get_latest_bcv_rate(session)
    today = _vet_today()
    next_7d = today + timedelta(days=7)
    month_start = today.replace(day=1)

    invs = session.exec(select(SalesInvoice).where(SalesInvoice.status != "Anulada")).all()

    total_por_cobrar_usd = 0.0
    total_por_cobrar_ves = 0.0
    vencido_usd = 0.0
    vencido_ves = 0.0
    vencido_count = 0
    por_vencer_usd = 0.0
    por_vencer_ves = 0.0
    por_vencer_count = 0
    open_count = 0

    for inv in invs:
        bal = float(inv.balance_due or 0.0)
        if bal <= 0.009:
            continue
        open_count += 1
        rate = float(inv.exchange_rate or 0.0) or latest_rate or 1.0
        b_usd, b_ves = _inv_amount_to_usd_ves(bal, inv.currency, rate, latest_rate)
        total_por_cobrar_usd += b_usd
        total_por_cobrar_ves += b_ves

        if today > inv.due_date:
            vencido_count += 1
            vencido_usd += b_usd
            vencido_ves += b_ves
        elif today <= inv.due_date <= next_7d:
            por_vencer_count += 1
            por_vencer_usd += b_usd
            por_vencer_ves += b_ves

    # Cobrado en el mes (desde Recibos del mes en curso)
    month_receipts = session.exec(
        select(SalesReceipt).where(SalesReceipt.payment_date >= month_start)
    ).all()
    cobrado_mes_usd = 0.0
    cobrado_mes_ves = 0.0
    for r in month_receipts:
        cobrado_mes_usd += float(r.amount_received_usd or 0.0)
        cobrado_mes_ves += float(r.amount_received_ves or 0.0)

    return {
        "latest_bcv_rate": latest_rate,
        "open_count": open_count,
        "total_por_cobrar_usd": round(total_por_cobrar_usd, 2),
        "total_por_cobrar_ves": round(total_por_cobrar_ves, 2),
        "vencido_usd": round(vencido_usd, 2),
        "vencido_ves": round(vencido_ves, 2),
        "vencido_count": vencido_count,
        "por_vencer_7d_usd": round(por_vencer_usd, 2),
        "por_vencer_7d_ves": round(por_vencer_ves, 2),
        "por_vencer_7d_count": por_vencer_count,
        "cobrado_mes_usd": round(cobrado_mes_usd, 2),
        "cobrado_mes_ves": round(cobrado_mes_ves, 2),
        "cobrado_mes_count": len(month_receipts),
    }


@router.get("/invoices", response_model=List[SalesInvoiceRead])
def list_sales_invoices(
    status: Optional[str] = None,
    customer_id: Optional[int] = None,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    due_filter: Optional[str] = None,  # overdue | due_soon_7d
    search: Optional[str] = None,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> Any:
    _sync_overdue_statuses(session, customer_id=customer_id)

    stmt = (
        select(SalesInvoice)
        .options(
            selectinload(SalesInvoice.customer),
            selectinload(SalesInvoice.items),
            selectinload(SalesInvoice.receipts),
        )
        .order_by(desc(SalesInvoice.issue_date), desc(SalesInvoice.id))
    )
    if status:
        stmt = stmt.where(SalesInvoice.status == status)
    if customer_id:
        stmt = stmt.where(SalesInvoice.customer_id == customer_id)
    if start_date:
        stmt = stmt.where(SalesInvoice.issue_date >= start_date)
    if end_date:
        stmt = stmt.where(SalesInvoice.issue_date <= end_date)

    today = _vet_today()
    if due_filter == "overdue":
        stmt = stmt.where(SalesInvoice.status == "Vencida")
    elif due_filter == "due_soon_7d":
        stmt = stmt.where(
            SalesInvoice.status.in_(["Pendiente", "Cobrada Parcialmente"]),
            SalesInvoice.due_date >= today,
            SalesInvoice.due_date <= today + timedelta(days=7),
        )

    invs = session.exec(stmt).all()
    serialized = [_serialize_invoice(inv, session) for inv in invs]

    if search:
        q = search.strip().lower()
        serialized = [
            inv for inv in serialized
            if q in (inv.invoice_number or "").lower()
            or q in (inv.control_number or "").lower()
            or q in (inv.customer_name or "").lower()
            or q in (inv.customer_rif or "").lower()
        ]
    return serialized


@router.get("/invoices/{invoice_id}", response_model=SalesInvoiceRead)
def get_sales_invoice(
    invoice_id: int,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> Any:
    _sync_overdue_statuses(session)
    inv = session.exec(
        select(SalesInvoice)
        .options(
            selectinload(SalesInvoice.customer),
            selectinload(SalesInvoice.items),
            selectinload(SalesInvoice.receipts),
        )
        .where(SalesInvoice.id == invoice_id)
    ).first()
    if not inv:
        raise HTTPException(status_code=404, detail="Factura de venta no encontrada.")
    return _serialize_invoice(inv, session)


@router.post("/invoices", response_model=SalesInvoiceRead)
def create_sales_invoice(
    payload: SalesInvoiceCreate,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> Any:
    customer = session.get(Customer, payload.customer_id)
    if not customer:
        raise HTTPException(status_code=404, detail="Cliente no encontrado.")
    if not customer.is_active:
        raise HTTPException(status_code=400, detail="El cliente se encuentra inactivo.")
    if not payload.items:
        raise HTTPException(status_code=400, detail="Agrega al menos un producto o servicio a la factura.")

    cur = "VES" if (payload.currency or "USD").upper() == "VES" else "USD"
    rate = float(payload.exchange_rate or 0.0)
    if rate <= 0:
        rate = _get_latest_bcv_rate(session)
    if rate <= 0:
        raise HTTPException(status_code=400, detail="Debes indicar una Tasa BCV válida mayor a 0.")

    due_date = payload.due_date or (payload.issue_date + timedelta(days=max(0, int(customer.credit_days or 0))))
    if due_date < payload.issue_date:
        raise HTTPException(status_code=400, detail="La fecha de vencimiento no puede ser anterior a la fecha de emisión.")

    # Compute line items and fiscal totals
    sub_exempt = 0.0
    sub_tax16 = 0.0
    sub_tax8 = 0.0
    tax_total = 0.0
    computed_items: List[Dict[str, Any]] = []

    for it in payload.items:
        qty = float(it.quantity or 0.0)
        price = float(it.unit_price or 0.0)
        if qty <= 0:
            raise HTTPException(status_code=400, detail="La cantidad de cada ítem debe ser mayor a 0.")
        if price < 0:
            raise HTTPException(status_code=400, detail="El precio unitario no puede ser negativo.")
        tax_pct = float(it.tax_percentage or 0.0)
        if tax_pct not in (0.0, 8.0, 16.0):
            raise HTTPException(status_code=400, detail="Condición de IVA inválida. Use 16%, 8% o Exento (0%).")
        line_sub = round(qty * price, 2)
        line_tax = round(line_sub * (tax_pct / 100.0), 2)
        line_tot = round(line_sub + line_tax, 2)

        if tax_pct == 0.0:
            sub_exempt += line_sub
        elif tax_pct == 8.0:
            sub_tax8 += line_sub
        else:
            sub_tax16 += line_sub
        tax_total += line_tax

        computed_items.append({
            "item_type": "product" if it.item_type == "product" and it.product_id else "service",
            "product_id": it.product_id if it.item_type == "product" else None,
            "description": (it.description or "").strip() or "Concepto facturado",
            "quantity": qty,
            "unit_price": price,
            "tax_percentage": tax_pct,
            "subtotal": line_sub,
            "tax_amount": line_tax,
            "total": line_tot,
        })

    sub_exempt = round(sub_exempt, 2)
    sub_tax16 = round(sub_tax16, 2)
    sub_tax8 = round(sub_tax8, 2)
    sub_taxable = round(sub_tax16 + sub_tax8, 2)
    tax_total = round(tax_total, 2)
    subtotal_plus_tax = round(sub_exempt + sub_taxable + tax_total, 2)

    igtf_base = 0.0
    igtf_amount = 0.0
    if payload.apply_igtf:
        igtf_base = round(
            float(payload.igtf_base_amount) if payload.igtf_base_amount is not None and payload.igtf_base_amount > 0 else subtotal_plus_tax,
            2,
        )
        igtf_amount = round(igtf_base * 0.03, 2)

    total_amount = round(subtotal_plus_tax + igtf_amount, 2)
    if cur == "USD":
        total_usd = total_amount
        total_ves = round(total_amount * rate, 2)
    else:
        total_ves = total_amount
        total_usd = round(total_amount / rate, 2)

    # Credit Control Policy enforcement (when credit sale: due_date > issue_date)
    is_credit_sale = due_date > payload.issue_date
    if is_credit_sale:
        credit_check = check_customer_credit(
            customer_id=customer.id,
            amount_usd=total_usd,
            is_credit=True,
            session=session,
            current_user=current_user,
        )
        if credit_check.blocked:
            raise HTTPException(
                status_code=400,
                detail="Venta a crédito bloqueada por política del cliente: " + " ".join(credit_check.warnings),
            )

    # Correlatives (auto-generate if omitted)
    inv_num = (payload.invoice_number or "").strip()
    if not inv_num:
        inv_num = _consume_correlative(
            session, "SALES_INVOICE_PREFIX", "SALES_INVOICE_LAST_CORRELATIVE", "SALES_INVOICE_PADDING", "FAC-"
        )
    else:
        dup_inv = session.exec(select(SalesInvoice).where(SalesInvoice.invoice_number == inv_num)).first()
        if dup_inv:
            raise HTTPException(status_code=409, detail=f"Ya existe una factura de venta con el número {inv_num}.")

    ctrl_num = (payload.control_number or "").strip() or None

    # Expected retentions based on customer tax profile
    exp_iva_ret = 0.0
    if customer.iva_condition != "Contribuyente Ordinario" and float(customer.iva_retention_percentage or 0) > 0 and tax_total > 0:
        exp_iva_ret = round(tax_total * (float(customer.iva_retention_percentage) / 100.0), 2)

    exp_islr_ret = 0.0
    if customer.applies_islr_retention and float(customer.islr_retention_percentage or 0) > 0:
        base_for_islr = sub_exempt + sub_taxable
        exp_islr_ret = round(base_for_islr * (float(customer.islr_retention_percentage) / 100.0), 2)

    today = _vet_today()
    initial_status = "Vencida" if today > due_date else "Pendiente"
    dispatch_dt = payload.dispatch_date or payload.issue_date

    db_inv = SalesInvoice(
        invoice_number=inv_num,
        control_number=ctrl_num,
        customer_id=customer.id,
        issue_date=payload.issue_date,
        due_date=due_date,
        dispatch_date=dispatch_dt,
        deduct_inventory=bool(payload.deduct_inventory),
        warehouse_id=payload.warehouse_id,
        currency=cur,
        exchange_rate=rate,
        subtotal_exempt=sub_exempt,
        subtotal_taxable_16=sub_tax16,
        subtotal_taxable_8=sub_tax8,
        subtotal_taxable=sub_taxable,
        tax_amount=tax_total,
        apply_igtf=bool(payload.apply_igtf),
        igtf_base_amount=igtf_base,
        igtf_amount=igtf_amount,
        total_amount=total_amount,
        total_amount_ves=total_ves,
        total_amount_usd=total_usd,
        balance_due=total_amount,
        expected_iva_retention=exp_iva_ret,
        expected_islr_retention=exp_islr_ret,
        status=initial_status,
        concept=(payload.concept or "").strip() or None,
        notes=(payload.notes or "").strip() or None,
        created_by=current_user.id,
        updated_by=current_user.id,
    )
    session.add(db_inv)
    session.flush()

    # Create line items + optional Kardex deduction on dispatch_date
    dispatch_timestamp = datetime(
        dispatch_dt.year, dispatch_dt.month, dispatch_dt.day, 12, 0, 0, tzinfo=VET_TZ
    )
    for it_data in computed_items:
        mov_id = None
        if payload.deduct_inventory and it_data["item_type"] == "product" and it_data["product_id"]:
            db_prod = session.exec(
                select(Product).where(Product.id == it_data["product_id"]).with_for_update()
            ).first()
            if not db_prod:
                raise HTTPException(status_code=404, detail=f"Producto #{it_data['product_id']} no encontrado.")

            current_stock = session.exec(
                select(func.sum(InventoryMovement.quantity * InventoryMovement.multiplier))
                .where(InventoryMovement.product_id == db_prod.id)
            ).first() or 0.0
            if current_stock < it_data["quantity"]:
                raise HTTPException(
                    status_code=400,
                    detail=f"Stock insuficiente para '{db_prod.name}'. Disponible: {current_stock:g}, Solicitado: {it_data['quantity']:g}.",
                )

            wh_id = payload.warehouse_id or db_prod.main_warehouse_id
            db_mov = InventoryMovement(
                product_id=db_prod.id,
                type=MovementType.SALIDA,
                source=MovementSource.VENTA.value,
                quantity=it_data["quantity"],
                multiplier=-1,
                cost_at_time=float(db_prod.cost_price or 0.0),
                tax_percentage=it_data["tax_percentage"],
                warehouse_id=wh_id,
                observations=f"Despacho Factura Venta #{inv_num} · {customer.legal_name}",
                timestamp=dispatch_timestamp,
                created_by=current_user.id,
            )
            session.add(db_mov)
            session.flush()
            mov_id = db_mov.id

        session.add(
            SalesInvoiceItem(
                invoice_id=db_inv.id,
                item_type=it_data["item_type"],
                product_id=it_data["product_id"],
                description=it_data["description"],
                quantity=it_data["quantity"],
                unit_price=it_data["unit_price"],
                tax_percentage=it_data["tax_percentage"],
                subtotal=it_data["subtotal"],
                tax_amount=it_data["tax_amount"],
                total=it_data["total"],
                inventory_movement_id=mov_id,
                created_by=current_user.id,
            )
        )

    session.commit()
    return get_sales_invoice(db_inv.id, session=session, current_user=current_user)


@router.put("/invoices/{invoice_id}", response_model=SalesInvoiceRead)
@router.patch("/invoices/{invoice_id}", response_model=SalesInvoiceRead)
def update_sales_invoice(
    invoice_id: int,
    payload: SalesInvoiceUpdate,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> Any:
    inv = session.exec(
        select(SalesInvoice)
        .options(selectinload(SalesInvoice.items), selectinload(SalesInvoice.receipts))
        .where(SalesInvoice.id == invoice_id)
    ).first()
    if not inv:
        raise HTTPException(status_code=404, detail="Factura de venta no encontrada.")
    if inv.status == "Anulada":
        raise HTTPException(status_code=400, detail="No se puede editar una factura anulada.")

    customer = session.get(Customer, payload.customer_id)
    if not customer:
        raise HTTPException(status_code=404, detail="Cliente no encontrado.")
    if not customer.is_active and customer.id != inv.customer_id:
        raise HTTPException(status_code=400, detail="El cliente seleccionado se encuentra inactivo.")
    if not payload.items:
        raise HTTPException(status_code=400, detail="Agrega al menos un producto o servicio a la factura.")

    cur = "VES" if (payload.currency or "USD").upper() == "VES" else "USD"
    rate = float(payload.exchange_rate or 0.0)
    if rate <= 0:
        rate = _get_latest_bcv_rate(session)
    if rate <= 0:
        raise HTTPException(status_code=400, detail="Debes indicar una Tasa BCV válida mayor a 0.")

    due_date = payload.due_date or (payload.issue_date + timedelta(days=max(0, int(customer.credit_days or 0))))
    if due_date < payload.issue_date:
        raise HTTPException(status_code=400, detail="La fecha de vencimiento no puede ser anterior a la fecha de emisión.")

    # Número de factura (si queda vacío, conservar el actual)
    new_inv_num = (payload.invoice_number or "").strip() or inv.invoice_number
    if new_inv_num != inv.invoice_number:
        dup_inv = session.exec(
            select(SalesInvoice).where(
                SalesInvoice.invoice_number == new_inv_num,
                SalesInvoice.id != inv.id,
            )
        ).first()
        if dup_inv:
            raise HTTPException(status_code=409, detail=f"Ya existe una factura de venta con el número {new_inv_num}.")

    # Recalcular líneas y totales fiscales
    sub_exempt = 0.0
    sub_tax16 = 0.0
    sub_tax8 = 0.0
    tax_total = 0.0
    computed_items: List[Dict[str, Any]] = []

    for it in payload.items:
        qty = float(it.quantity or 0.0)
        price = float(it.unit_price or 0.0)
        if qty <= 0:
            raise HTTPException(status_code=400, detail="La cantidad de cada ítem debe ser mayor a 0.")
        if price < 0:
            raise HTTPException(status_code=400, detail="El precio unitario no puede ser negativo.")
        tax_pct = float(it.tax_percentage or 0.0)
        if tax_pct not in (0.0, 8.0, 16.0):
            raise HTTPException(status_code=400, detail="Condición de IVA inválida. Use 16%, 8% o Exento (0%).")
        line_sub = round(qty * price, 2)
        line_tax = round(line_sub * (tax_pct / 100.0), 2)
        line_tot = round(line_sub + line_tax, 2)

        if tax_pct == 0.0:
            sub_exempt += line_sub
        elif tax_pct == 8.0:
            sub_tax8 += line_sub
        else:
            sub_tax16 += line_sub
        tax_total += line_tax

        computed_items.append({
            "item_type": "product" if it.item_type == "product" and it.product_id else "service",
            "product_id": it.product_id if it.item_type == "product" else None,
            "description": (it.description or "").strip() or "Concepto facturado",
            "quantity": qty,
            "unit_price": price,
            "tax_percentage": tax_pct,
            "subtotal": line_sub,
            "tax_amount": line_tax,
            "total": line_tot,
        })

    sub_exempt = round(sub_exempt, 2)
    sub_tax16 = round(sub_tax16, 2)
    sub_tax8 = round(sub_tax8, 2)
    sub_taxable = round(sub_tax16 + sub_tax8, 2)
    tax_total = round(tax_total, 2)
    subtotal_plus_tax = round(sub_exempt + sub_taxable + tax_total, 2)

    igtf_base = 0.0
    igtf_amount = 0.0
    if payload.apply_igtf:
        igtf_base = round(
            float(payload.igtf_base_amount) if payload.igtf_base_amount is not None and payload.igtf_base_amount > 0 else subtotal_plus_tax,
            2,
        )
        igtf_amount = round(igtf_base * 0.03, 2)

    total_amount = round(subtotal_plus_tax + igtf_amount, 2)
    if cur == "USD":
        total_usd = total_amount
        total_ves = round(total_amount * rate, 2)
    else:
        total_ves = total_amount
        total_usd = round(total_amount / rate, 2)

    old_inv_num = inv.invoice_number
    has_receipts = bool(inv.receipts and len(inv.receipts) > 0)
    today = _vet_today()

    if has_receipts:
        # Si ya tiene cobros registrados, permitir ajustar solo metadatos no financieros
        old_items_sig = [
            (
                it.item_type,
                it.product_id,
                (it.description or "").strip(),
                round(float(it.quantity or 0.0), 4),
                round(float(it.unit_price or 0.0), 4),
                round(float(it.tax_percentage or 0.0), 2),
            )
            for it in (inv.items or [])
        ]
        new_items_sig = [
            (
                it["item_type"],
                it["product_id"],
                it["description"],
                round(float(it["quantity"]), 4),
                round(float(it["unit_price"]), 4),
                round(float(it["tax_percentage"]), 2),
            )
            for it in computed_items
        ]
        financial_changed = (
            payload.customer_id != inv.customer_id
            or cur != (inv.currency or "USD").upper()
            or abs(rate - float(inv.exchange_rate or 0.0)) > 0.0001
            or bool(payload.apply_igtf) != bool(inv.apply_igtf)
            or abs(total_amount - float(inv.total_amount or 0.0)) > 0.009
            or old_items_sig != new_items_sig
        )
        if financial_changed:
            raise HTTPException(
                status_code=400,
                detail="Esta factura ya tiene cobros registrados. Elimina primero los recibos de cobro asociados si necesitas modificar cliente, ítems, moneda o montos.",
            )

        inv.invoice_number = new_inv_num
        inv.issue_date = payload.issue_date
        inv.due_date = due_date
        inv.concept = (payload.concept or "").strip() or None
        inv.notes = (payload.notes or "").strip() or None
        if float(inv.balance_due or 0.0) <= 0.009:
            inv.status = "Cobrada"
        elif today > due_date:
            inv.status = "Vencida"
        else:
            inv.status = "Cobrada Parcialmente"
        inv.updated_by = current_user.id
        session.add(inv)
    else:
        # Edición completa (sin cobros registrados)
        is_credit_sale = due_date > payload.issue_date
        if is_credit_sale:
            delta_usd = (
                max(0.0, round(total_usd - float(inv.total_amount_usd or 0.0), 2))
                if customer.id == inv.customer_id
                else total_usd
            )
            if delta_usd > 0.009:
                credit_check = check_customer_credit(
                    customer_id=customer.id,
                    amount_usd=delta_usd,
                    is_credit=True,
                    session=session,
                    current_user=current_user,
                )
                if credit_check.blocked:
                    raise HTTPException(
                        status_code=400,
                        detail="Venta a crédito bloqueada por política del cliente: " + " ".join(credit_check.warnings),
                    )

        exp_iva_ret = 0.0
        if customer.iva_condition != "Contribuyente Ordinario" and float(customer.iva_retention_percentage or 0) > 0 and tax_total > 0:
            exp_iva_ret = round(tax_total * (float(customer.iva_retention_percentage) / 100.0), 2)

        exp_islr_ret = 0.0
        if customer.applies_islr_retention and float(customer.islr_retention_percentage or 0) > 0:
            base_for_islr = sub_exempt + sub_taxable
            exp_islr_ret = round(base_for_islr * (float(customer.islr_retention_percentage) / 100.0), 2)

        dispatch_dt = payload.dispatch_date or payload.issue_date
        next_status = "Vencida" if today > due_date else "Pendiente"

        # Eliminar movimientos de Kardex previos e ítems previos antes de validar stock nuevo
        old_mov_ids = [
            old_it.inventory_movement_id
            for old_it in (inv.items or [])
            if old_it.inventory_movement_id
        ]
        inv.items.clear()
        session.flush()
        for old_mov_id in old_mov_ids:
            old_mov = session.get(InventoryMovement, old_mov_id)
            if old_mov:
                session.delete(old_mov)
        session.flush()

        inv.invoice_number = new_inv_num
        if payload.control_number is not None:
            inv.control_number = (payload.control_number or "").strip() or None
        inv.customer_id = customer.id
        inv.issue_date = payload.issue_date
        inv.due_date = due_date
        inv.dispatch_date = dispatch_dt
        inv.deduct_inventory = bool(payload.deduct_inventory)
        inv.warehouse_id = payload.warehouse_id
        inv.currency = cur
        inv.exchange_rate = rate
        inv.subtotal_exempt = sub_exempt
        inv.subtotal_taxable_16 = sub_tax16
        inv.subtotal_taxable_8 = sub_tax8
        inv.subtotal_taxable = sub_taxable
        inv.tax_amount = tax_total
        inv.apply_igtf = bool(payload.apply_igtf)
        inv.igtf_base_amount = igtf_base
        inv.igtf_amount = igtf_amount
        inv.total_amount = total_amount
        inv.total_amount_ves = total_ves
        inv.total_amount_usd = total_usd
        inv.balance_due = total_amount
        inv.expected_iva_retention = exp_iva_ret
        inv.expected_islr_retention = exp_islr_ret
        inv.status = next_status
        inv.concept = (payload.concept or "").strip() or None
        inv.notes = (payload.notes or "").strip() or None
        inv.updated_by = current_user.id
        session.add(inv)
        session.flush()

        dispatch_timestamp = datetime(
            dispatch_dt.year, dispatch_dt.month, dispatch_dt.day, 12, 0, 0, tzinfo=VET_TZ
        )
        for it_data in computed_items:
            mov_id = None
            if payload.deduct_inventory and it_data["item_type"] == "product" and it_data["product_id"]:
                db_prod = session.exec(
                    select(Product).where(Product.id == it_data["product_id"]).with_for_update()
                ).first()
                if not db_prod:
                    raise HTTPException(status_code=404, detail=f"Producto #{it_data['product_id']} no encontrado.")

                current_stock = session.exec(
                    select(func.sum(InventoryMovement.quantity * InventoryMovement.multiplier))
                    .where(InventoryMovement.product_id == db_prod.id)
                ).first() or 0.0
                if current_stock < it_data["quantity"]:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Stock insuficiente para '{db_prod.name}'. Disponible: {current_stock:g}, Solicitado: {it_data['quantity']:g}.",
                    )

                wh_id = payload.warehouse_id or db_prod.main_warehouse_id
                db_mov = InventoryMovement(
                    product_id=db_prod.id,
                    type=MovementType.SALIDA,
                    source=MovementSource.VENTA.value,
                    quantity=it_data["quantity"],
                    multiplier=-1,
                    cost_at_time=float(db_prod.cost_price or 0.0),
                    tax_percentage=it_data["tax_percentage"],
                    warehouse_id=wh_id,
                    observations=f"Despacho Factura Venta #{new_inv_num} · {customer.legal_name}",
                    timestamp=dispatch_timestamp,
                    created_by=current_user.id,
                )
                session.add(db_mov)
                session.flush()
                mov_id = db_mov.id

            session.add(
                SalesInvoiceItem(
                    invoice_id=inv.id,
                    item_type=it_data["item_type"],
                    product_id=it_data["product_id"],
                    description=it_data["description"],
                    quantity=it_data["quantity"],
                    unit_price=it_data["unit_price"],
                    tax_percentage=it_data["tax_percentage"],
                    subtotal=it_data["subtotal"],
                    tax_amount=it_data["tax_amount"],
                    total=it_data["total"],
                    inventory_movement_id=mov_id,
                    created_by=current_user.id,
                )
            )

    # Sincronizar número de factura en Servicios vinculados si cambió
    if new_inv_num != old_inv_num and (inv.source_type or "manual") == "service":
        linked_details = session.exec(
            select(ServiceDetail).where(ServiceDetail.sales_invoice_id == inv.id)
        ).all()
        for d in linked_details:
            d.invoice_number = new_inv_num
            session.add(d)
        linked_events = session.exec(
            select(ServiceEvent).where(ServiceEvent.sales_invoice_id == inv.id)
        ).all()
        for ev in linked_events:
            ev.invoice_number = new_inv_num
            session.add(ev)

    session.commit()
    return get_sales_invoice(inv.id, session=session, current_user=current_user)


@router.post("/invoices/{invoice_id}/void", response_model=SalesInvoiceRead)
def void_sales_invoice(
    invoice_id: int,
    payload: SalesInvoiceVoidRequest,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> Any:
    inv = session.exec(
        select(SalesInvoice)
        .options(selectinload(SalesInvoice.items), selectinload(SalesInvoice.receipts))
        .where(SalesInvoice.id == invoice_id)
    ).first()
    if not inv:
        raise HTTPException(status_code=404, detail="Factura de venta no encontrada.")
    if inv.status == "Anulada":
        raise HTTPException(status_code=400, detail="La factura ya se encuentra anulada.")
    if inv.receipts and len(inv.receipts) > 0:
        raise HTTPException(
            status_code=400,
            detail="No puedes anular una factura con cobros registrados. Elimina primero los recibos de cobro asociados.",
        )

    # Reverse Kardex stock deductions cleanly via compensating ENTRADA (Devolución)
    for it in (inv.items or []):
        if it.inventory_movement_id and it.product_id:
            orig_mov = session.get(InventoryMovement, it.inventory_movement_id)
            if orig_mov:
                session.add(
                    InventoryMovement(
                        product_id=it.product_id,
                        type=MovementType.ENTRADA,
                        source=MovementSource.DEVOLUCION.value,
                        quantity=orig_mov.quantity,
                        multiplier=1,
                        cost_at_time=orig_mov.cost_at_time,
                        tax_percentage=orig_mov.tax_percentage,
                        warehouse_id=orig_mov.warehouse_id,
                        observations=f"Reverso por Anulación Factura Venta #{inv.invoice_number}",
                        timestamp=datetime.now(timezone.utc),
                        created_by=current_user.id,
                    )
                )

    inv.status = "Anulada"
    inv.balance_due = 0.0
    inv.void_reason = (payload.reason or "Anulación administrativa").strip()
    inv.voided_at = datetime.now(timezone.utc)
    inv.updated_by = current_user.id
    session.add(inv)

    # If this invoice originated from Services, unlink details and revert ServiceEvent status back to Ejecutado
    if (inv.source_type or "manual") == "service":
        linked_details = session.exec(
            select(ServiceDetail).where(ServiceDetail.sales_invoice_id == inv.id)
        ).all()
        affected_event_ids = set(inv.service_event_ids or [])
        for d in linked_details:
            affected_event_ids.add(d.event_id)
            d.sales_invoice_id = None
            d.invoice_number = None
            session.add(d)
        session.flush()

        for eid in affected_event_ids:
            ev = session.get(ServiceEvent, eid)
            if not ev:
                continue
            remaining_invs = [
                d.sales_invoice_id
                for d in (ev.details or [])
                if d.sales_invoice_id is not None and d.sales_invoice_id != inv.id
            ]
            if remaining_invs:
                last_inv = session.get(SalesInvoice, remaining_invs[-1])
                ev.sales_invoice_id = last_inv.id if last_inv else None
                ev.invoice_number = last_inv.invoice_number if last_inv else None
                ev.status = "Ejecutado"
            else:
                ev.sales_invoice_id = None
                ev.invoice_number = None
                if ev.status == "Facturado":
                    ev.status = "Ejecutado"
            ev.status_date = datetime.utcnow()
            ev.updated_by = current_user.id
            session.add(ev)

    session.commit()
    return get_sales_invoice(invoice_id, session=session, current_user=current_user)


# ==============================================================================
# 3B. CONVERSIÓN DIRECTA DE SERVICIOS (SINGLE / MULTISERVICIO / LOTES) -> FACTURA
# ==============================================================================
@router.post("/convert-from-services", response_model=SalesInvoiceRead)
def convert_services_to_invoice(
    payload: ConvertServicesToInvoiceRequest,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> Any:
    """
    Convierte uno o múltiples Servicios (Catering y Eventos) en una Factura de Venta fiscal
    en Cuentas por Cobrar, con soporte para:
    - Servicio individual (Ejecutado o confirmando ejecución desde Abierto en 1 paso)
    - Multiservicio consolidado o facturación parcial por sub-servicios (detail_ids)
    - Facturación consolidada por lotes (2+ servicios Ejecutados del mismo cliente)
    - Descuento opcional de Kardex con la fecha efectiva de ejecución del evento
    """
    event_ids = sorted({int(eid) for eid in (payload.service_event_ids or []) if eid})
    if not event_ids:
        raise HTTPException(status_code=400, detail="Selecciona al menos un servicio para convertir a factura.")

    is_batch = len(event_ids) > 1
    events: List[ServiceEvent] = []
    for eid in event_ids:
        ev = session.exec(
            select(ServiceEvent).where(ServiceEvent.id == eid).with_for_update()
        ).first()
        if not ev:
            raise HTTPException(status_code=404, detail=f"Servicio #{eid} no encontrado.")
        if ev.status == "Cancelado":
            raise HTTPException(status_code=400, detail=f"El Servicio #{eid} está Cancelado y no puede facturarse.")
        if ev.status == "Facturado":
            raise HTTPException(status_code=400, detail=f"El Servicio #{eid} ya fue Facturado completamente.")
        if ev.status == "Abierto":
            if not payload.confirm_execution:
                raise HTTPException(
                    status_code=400,
                    detail=f"El Servicio #{eid} está en estado Abierto. Confirma la ejecución de los servicios abiertos para poder facturarlos.",
                )
        events.append(ev)

    # Resolve & validate common customer across selected services
    existing_cust_ids = {ev.customer_id for ev in events if ev.customer_id is not None}
    if len(existing_cust_ids) > 1:
        raise HTTPException(
            status_code=400,
            detail="Solo puedes consolidar servicios pertenecientes al mismo Cliente.",
        )

    target_customer_id = payload.customer_id or (next(iter(existing_cust_ids)) if existing_cust_ids else None)
    if not target_customer_id:
        raise HTTPException(
            status_code=400,
            detail="Debes seleccionar un Cliente del maestro para emitir la factura fiscal.",
        )
    if existing_cust_ids and target_customer_id not in existing_cust_ids:
        raise HTTPException(
            status_code=400,
            detail="El cliente seleccionado no coincide con el cliente vinculado al servicio.",
        )

    customer = session.get(Customer, target_customer_id)
    if not customer:
        raise HTTPException(status_code=404, detail="Cliente no encontrado.")
    if not customer.is_active:
        raise HTTPException(status_code=400, detail="El cliente se encuentra inactivo.")

    cur = "VES" if (payload.currency or "USD").upper() == "VES" else "USD"
    rate = float(payload.exchange_rate or 0.0) or _get_latest_bcv_rate(session)
    if rate <= 0:
        raise HTTPException(status_code=400, detail="Indica una Tasa BCV válida mayor a 0.")

    due_date = payload.due_date or (payload.issue_date + timedelta(days=max(0, int(customer.credit_days or 0))))
    if due_date < payload.issue_date:
        raise HTTPException(status_code=400, detail="La fecha de vencimiento no puede ser anterior a la emisión.")

    # Select target ServiceDetails (partial multiservicio vs consolidated)
    requested_detail_ids = {int(did) for did in (payload.detail_ids or [])} if payload.detail_ids else None
    selected_details: List[tuple] = []  # (event, detail)
    for ev in events:
        unbilled = [d for d in (ev.details or []) if d.sales_invoice_id is None]
        if requested_detail_ids is not None and not is_batch:
            picked = [d for d in unbilled if d.id in requested_detail_ids]
        else:
            picked = unbilled
        for d in picked:
            selected_details.append((ev, d))

    if not selected_details:
        raise HTTPException(
            status_code=400,
            detail="No hay jornadas/sub-servicios pendientes por facturar en la selección.",
        )

    # Determine effective IVA percentage
    default_iva = float(events[0].iva_percentage or 0.0) if events else 16.0
    if default_iva <= 0:
        default_iva = 16.0
    eff_iva_pct = float(payload.iva_percentage) if payload.iva_percentage is not None else default_iva
    if eff_iva_pct not in (0.0, 8.0, 16.0):
        raise HTTPException(status_code=400, detail="Condición de IVA inválida. Use 16%, 8% o Exento (0%).")

    # Preload menu items for inventory product matching
    menu_items_by_id = {m.id: m for m in session.exec(select(CateringMenuItem)).all()}
    products_by_sku = {
        (p.sku or "").strip().upper(): p
        for p in session.exec(select(Product)).all()
        if p.sku
    }

    # Build detailed items (always computed for exact totals, Kardex & Annex)
    # and summarized lines (1 line per service) when billing_detail_mode == "summary"
    detail_mode = "detailed" if (payload.billing_detail_mode or "summary").strip().lower() == "detailed" else "summary"
    cc_override = (payload.cost_center_reference or "").strip()

    cur_factor = rate if cur == "VES" else 1.0
    sub_exempt = 0.0
    sub_tax16 = 0.0
    sub_tax8 = 0.0
    tax_total = 0.0
    detailed_items: List[Dict[str, Any]] = []
    per_service_buckets: Dict[int, Dict[str, Any]] = {}
    services_summary_map: Dict[int, Dict[str, Any]] = {}
    all_event_dates: List[str] = []
    all_locations: List[str] = []
    all_cost_centers: List[str] = []
    all_responsibles: List[str] = []

    for ev, det in selected_details:
        det_date_str = det.service_date.strftime("%d/%m/%Y") if det.service_date else ""
        det_date_iso = det.service_date.strftime("%Y-%m-%d") if det.service_date else payload.issue_date.isoformat()
        if det_date_str and det_date_str not in all_event_dates:
            all_event_dates.append(det_date_str)
        if det.location and det.location not in all_locations:
            all_locations.append(det.location)
        if ev.cost_center and ev.cost_center not in all_cost_centers:
            all_cost_centers.append(ev.cost_center)
        if ev.responsible and ev.responsible not in all_responsibles:
            all_responsibles.append(ev.responsible)

        if ev.id not in services_summary_map:
            services_summary_map[ev.id] = {
                "event_id": ev.id,
                "title": ev.title,
                "responsible": ev.responsible,
                "cost_center": ev.cost_center or cc_override or "N/A",
                "company": ev.company or customer.legal_name,
                "details": [],
            }
        services_summary_map[ev.id]["details"].append({
            "detail_id": det.id,
            "service_date": det_date_iso,
            "service_date_fmt": det_date_str,
            "service_time": det.service_time or "",
            "location": det.location or "N/A",
            "attendees": int(det.attendees or 0),
            "additional_requirements": det.additional_requirements or "",
            "observations": det.observations or "",
            "estimated_amount": float(det.estimated_amount or 0.0),
            "selected_items": det.selected_items or [],
        })

        if ev.id not in per_service_buckets:
            per_service_buckets[ev.id] = {
                "event": ev,
                "dates": [],
                "locations": [],
                "pax": 0,
                "exec_date": det.service_date.date() if det.service_date else payload.issue_date,
                "tax_groups": {},  # tax_pct -> {"subtotal": float, "tax": float, "total": float}
            }
        bkt = per_service_buckets[ev.id]
        if det_date_str and det_date_str not in bkt["dates"]:
            bkt["dates"].append(det_date_str)
        if det.location and det.location not in bkt["locations"]:
            bkt["locations"].append(det.location)
        bkt["pax"] += int(det.attendees or 0)

        prefix_tag = ""
        if is_batch or len(ev.details or []) > 1:
            cc_part = f" · CC:{ev.cost_center}" if ev.cost_center else ""
            loc_part = f" · {det.location}" if det.location else ""
            prefix_tag = f"[Serv. #{ev.id} · {det_date_str}{loc_part}{cc_part}] "

        raw_items = det.selected_items or []
        if raw_items:
            for s_item in raw_items:
                qty = float(s_item.get("quantity") or 1.0)
                unit = s_item.get("unit") or "Unidad"
                by_case = bool(s_item.get("is_sold_by_case"))
                units_per_case = int(s_item.get("units_per_case") or 1)
                mult = units_per_case if (unit == "Caja" and by_case) else 1
                unit_price_usd = float(s_item.get("price") or 0.0) * mult
                unit_price_doc = round(unit_price_usd * cur_factor, 2)

                # Resolve optional linked inventory Product
                linked_prod_id = None
                menu_obj = menu_items_by_id.get(s_item.get("id"))
                if menu_obj and menu_obj.product_id:
                    linked_prod_id = menu_obj.product_id
                elif s_item.get("sku") and str(s_item.get("sku")).strip().upper() in products_by_sku:
                    linked_prod_id = products_by_sku[str(s_item.get("sku")).strip().upper()].id

                # Determine item tax (check product tax exemption if linked)
                item_tax_pct = eff_iva_pct
                if linked_prod_id:
                    p_obj = session.get(Product, linked_prod_id)
                    if p_obj and p_obj.is_tax_exempt:
                        item_tax_pct = 0.0

                line_sub = round(qty * unit_price_doc, 2)
                line_tax = round(line_sub * (item_tax_pct / 100.0), 2)
                line_tot = round(line_sub + line_tax, 2)

                if item_tax_pct == 0.0:
                    sub_exempt += line_sub
                elif item_tax_pct == 8.0:
                    sub_tax8 += line_sub
                else:
                    sub_tax16 += line_sub
                tax_total += line_tax

                tg = bkt["tax_groups"].setdefault(item_tax_pct, {"subtotal": 0.0, "tax": 0.0, "total": 0.0})
                tg["subtotal"] = round(tg["subtotal"] + line_sub, 2)
                tg["tax"] = round(tg["tax"] + line_tax, 2)
                tg["total"] = round(tg["total"] + line_tot, 2)

                unit_suffix = f" ({unit})" if unit and unit != "Unidad" else ""
                detailed_items.append({
                    "item_type": "product" if (payload.deduct_inventory and linked_prod_id) else "service",
                    "product_id": linked_prod_id if payload.deduct_inventory else None,
                    "description": f"{prefix_tag}{s_item.get('name') or 'Ítem de Servicio'}{unit_suffix}",
                    "quantity": qty,
                    "unit_price": unit_price_doc,
                    "tax_percentage": item_tax_pct,
                    "subtotal": line_sub,
                    "tax_amount": line_tax,
                    "total": line_tot,
                    "exec_date": det.service_date.date() if det.service_date else payload.issue_date,
                })
        else:
            # Fallback when service detail only has estimated_amount without itemized selected_items
            unit_price_doc = round(float(det.estimated_amount or 0.0) * cur_factor, 2)
            line_sub = unit_price_doc
            line_tax = round(line_sub * (eff_iva_pct / 100.0), 2)
            line_tot = round(line_sub + line_tax, 2)
            if eff_iva_pct == 0.0:
                sub_exempt += line_sub
            elif eff_iva_pct == 8.0:
                sub_tax8 += line_sub
            else:
                sub_tax16 += line_sub
            tax_total += line_tax

            tg = bkt["tax_groups"].setdefault(eff_iva_pct, {"subtotal": 0.0, "tax": 0.0, "total": 0.0})
            tg["subtotal"] = round(tg["subtotal"] + line_sub, 2)
            tg["tax"] = round(tg["tax"] + line_tax, 2)
            tg["total"] = round(tg["total"] + line_tot, 2)

            detailed_items.append({
                "item_type": "service",
                "product_id": None,
                "description": f"{prefix_tag}{ev.title} ({det.attendees or 0} PAX)",
                "quantity": 1.0,
                "unit_price": unit_price_doc,
                "tax_percentage": eff_iva_pct,
                "subtotal": line_sub,
                "tax_amount": line_tax,
                "total": line_tot,
                "exec_date": det.service_date.date() if det.service_date else payload.issue_date,
            })

    # Construir líneas fiscales finales según Modo Resumido (1 línea por servicio) o Modo Detallado
    if detail_mode == "summary":
        computed_items: List[Dict[str, Any]] = []
        for eid in event_ids:
            bkt = per_service_buckets.get(eid)
            if not bkt:
                continue
            ev = bkt["event"]
            dates_str = ", ".join(bkt["dates"]) or payload.issue_date.strftime("%d/%m/%Y")
            loc_str = ", ".join(bkt["locations"]) or "N/A"
            cc_str = (ev.cost_center or cc_override or "N/A").strip()
            pax_total = int(bkt["pax"] or 0)
            tax_groups = bkt["tax_groups"]
            multi_tax = len(tax_groups) > 1
            for t_pct, vals in tax_groups.items():
                tax_tag = " (Exento)" if (multi_tax and t_pct == 0.0) else ""
                desc_line = (
                    f"Servicio #{ev.id} ({dates_str}) - Catering / Alimentación{tax_tag} "
                    f"• {loc_str} • {pax_total} PAX • CC: {cc_str}"
                )
                computed_items.append({
                    "item_type": "service",
                    "product_id": None,
                    "description": desc_line[:300],
                    "quantity": 1.0,
                    "unit_price": round(vals["subtotal"], 2),
                    "tax_percentage": float(t_pct),
                    "subtotal": round(vals["subtotal"], 2),
                    "tax_amount": round(vals["tax"], 2),
                    "total": round(vals["total"], 2),
                    "exec_date": bkt["exec_date"],
                })
    else:
        computed_items = detailed_items

    sub_exempt = round(sub_exempt, 2)
    sub_tax16 = round(sub_tax16, 2)
    sub_tax8 = round(sub_tax8, 2)
    sub_taxable = round(sub_tax16 + sub_tax8, 2)
    tax_total = round(tax_total, 2)
    sub_plus_tax = round(sub_exempt + sub_taxable + tax_total, 2)

    igtf_base = sub_plus_tax if payload.apply_igtf else 0.0
    igtf_amount = round(igtf_base * 0.03, 2) if payload.apply_igtf else 0.0
    total_amount = round(sub_plus_tax + igtf_amount, 2)

    if cur == "USD":
        total_usd = total_amount
        total_ves = round(total_amount * rate, 2)
    else:
        total_ves = total_amount
        total_usd = round(total_amount / rate, 2)

    # Credit Control Policy enforcement
    is_credit_sale = due_date > payload.issue_date
    if is_credit_sale:
        credit_check = check_customer_credit(
            customer_id=customer.id,
            amount_usd=total_usd,
            is_credit=True,
            session=session,
            current_user=current_user,
        )
        if credit_check.blocked:
            raise HTTPException(
                status_code=400,
                detail="Venta a crédito bloqueada por política del cliente: " + " ".join(credit_check.warnings),
            )

    # Correlatives
    inv_num = (payload.invoice_number or "").strip()
    if not inv_num:
        inv_num = _consume_correlative(
            session, "SALES_INVOICE_PREFIX", "SALES_INVOICE_LAST_CORRELATIVE", "SALES_INVOICE_PADDING", "FAC-"
        )
    else:
        if session.exec(select(SalesInvoice).where(SalesInvoice.invoice_number == inv_num)).first():
            raise HTTPException(status_code=409, detail=f"Ya existe una factura con el número {inv_num}.")

    ctrl_num = (payload.control_number or "").strip() or None

    # Expected retentions
    exp_iva_ret = 0.0
    if customer.iva_condition != "Contribuyente Ordinario" and float(customer.iva_retention_percentage or 0) > 0 and tax_total > 0:
        exp_iva_ret = round(tax_total * (float(customer.iva_retention_percentage) / 100.0), 2)
    exp_islr_ret = 0.0
    if customer.applies_islr_retention and float(customer.islr_retention_percentage or 0) > 0:
        exp_islr_ret = round((sub_exempt + sub_taxable) * (float(customer.islr_retention_percentage) / 100.0), 2)

    # Default administrative note if not provided
    effective_cc_str = cc_override or ", ".join(all_cost_centers) or "N/A"
    annex_ref = f"REL-{inv_num}"
    default_note = (
        f"Servicio{'s' if len(event_ids) > 1 else ''} {', '.join(f'#{i}' for i in event_ids)} • "
        f"Fecha Evento: {', '.join(all_event_dates) or payload.issue_date.strftime('%d/%m/%Y')} • "
        f"Centro de Costo: {effective_cc_str} • "
        f"Solicita: {', '.join(all_responsibles) or 'N/A'} • "
        f"Ubicación: {', '.join(all_locations) or 'N/A'}"
    )
    final_note = (payload.administrative_note or "").strip() or default_note

    service_ref_data = {
        "service_ids": event_ids,
        "billing_detail_mode": detail_mode,
        "annex_reference": annex_ref,
        "event_dates": all_event_dates,
        "cost_centers": all_cost_centers,
        "responsibles": all_responsibles,
        "locations": all_locations,
        "responsible": ", ".join(all_responsibles) or "N/A",
        "cost_center": effective_cc_str,
        "location": ", ".join(all_locations) or "N/A",
        "event_date": ", ".join(all_event_dates) or payload.issue_date.strftime("%d/%m/%Y"),
        "services_summary": list(services_summary_map.values()),
    }

    today = _vet_today()
    initial_status = "Vencida" if today > due_date else "Pendiente"
    first_exec_date = computed_items[0]["exec_date"] if computed_items else payload.issue_date

    db_inv = SalesInvoice(
        invoice_number=inv_num,
        control_number=ctrl_num,
        customer_id=customer.id,
        issue_date=payload.issue_date,
        due_date=due_date,
        dispatch_date=first_exec_date,
        deduct_inventory=bool(payload.deduct_inventory),
        warehouse_id=payload.warehouse_id,
        currency=cur,
        exchange_rate=rate,
        subtotal_exempt=sub_exempt,
        subtotal_taxable_16=sub_tax16,
        subtotal_taxable_8=sub_tax8,
        subtotal_taxable=sub_taxable,
        tax_amount=tax_total,
        apply_igtf=bool(payload.apply_igtf),
        igtf_base_amount=igtf_base,
        igtf_amount=igtf_amount,
        total_amount=total_amount,
        total_amount_ves=total_ves,
        total_amount_usd=total_usd,
        balance_due=total_amount,
        expected_iva_retention=exp_iva_ret,
        expected_islr_retention=exp_islr_ret,
        status=initial_status,
        concept=(payload.concept or "").strip() or (service_ref_data.get("responsible") or "").strip() or None,
        notes=final_note,
        source_type="service",
        service_event_ids=event_ids,
        service_reference_data=service_ref_data,
        created_by=current_user.id,
        updated_by=current_user.id,
    )
    session.add(db_inv)
    session.flush()

    # If summary mode AND deduct_inventory is enabled, deduct Kardex from underlying detailed_items
    if detail_mode == "summary" and payload.deduct_inventory:
        for det_it in detailed_items:
            if det_it.get("product_id"):
                db_prod = session.exec(
                    select(Product).where(Product.id == det_it["product_id"]).with_for_update()
                ).first()
                if db_prod:
                    current_stock = session.exec(
                        select(func.sum(InventoryMovement.quantity * InventoryMovement.multiplier))
                        .where(InventoryMovement.product_id == db_prod.id)
                    ).first() or 0.0
                    if current_stock < det_it["quantity"]:
                        raise HTTPException(
                            status_code=400,
                            detail=f"Stock insuficiente en Kardex para '{db_prod.name}'. Disponible: {current_stock:g}, Solicitado: {det_it['quantity']:g}.",
                        )
                    ex_dt = det_it["exec_date"]
                    ex_ts = datetime(ex_dt.year, ex_dt.month, ex_dt.day, 12, 0, 0, tzinfo=VET_TZ)
                    session.add(
                        InventoryMovement(
                            product_id=db_prod.id,
                            type=MovementType.SALIDA,
                            source=MovementSource.VENTA.value,
                            quantity=det_it["quantity"],
                            multiplier=-1,
                            cost_at_time=float(db_prod.cost_price or 0.0),
                            tax_percentage=det_it["tax_percentage"],
                            warehouse_id=payload.warehouse_id or db_prod.main_warehouse_id,
                            observations=f"Consumo/Despacho Servicio (Resumen) -> Factura #{inv_num} ({customer.legal_name})",
                            timestamp=ex_ts,
                            created_by=current_user.id,
                        )
                    )

    # Create SalesInvoiceItem rows + optional Kardex deduction using event execution date
    for it_data in computed_items:
        mov_id = None
        if payload.deduct_inventory and it_data["product_id"]:
            db_prod = session.exec(
                select(Product).where(Product.id == it_data["product_id"]).with_for_update()
            ).first()
            if db_prod:
                current_stock = session.exec(
                    select(func.sum(InventoryMovement.quantity * InventoryMovement.multiplier))
                    .where(InventoryMovement.product_id == db_prod.id)
                ).first() or 0.0
                if current_stock < it_data["quantity"]:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Stock insuficiente en Kardex para '{db_prod.name}'. Disponible: {current_stock:g}, Solicitado: {it_data['quantity']:g}.",
                    )
                ex_dt = it_data["exec_date"]
                ex_ts = datetime(ex_dt.year, ex_dt.month, ex_dt.day, 12, 0, 0, tzinfo=VET_TZ)
                db_mov = InventoryMovement(
                    product_id=db_prod.id,
                    type=MovementType.SALIDA,
                    source=MovementSource.VENTA.value,
                    quantity=it_data["quantity"],
                    multiplier=-1,
                    cost_at_time=float(db_prod.cost_price or 0.0),
                    tax_percentage=it_data["tax_percentage"],
                    warehouse_id=payload.warehouse_id or db_prod.main_warehouse_id,
                    observations=f"Consumo/Despacho Servicio -> Factura #{inv_num} ({customer.legal_name})",
                    timestamp=ex_ts,
                    created_by=current_user.id,
                )
                session.add(db_mov)
                session.flush()
                mov_id = db_mov.id

        session.add(
            SalesInvoiceItem(
                invoice_id=db_inv.id,
                item_type=it_data["item_type"],
                product_id=it_data["product_id"],
                description=it_data["description"][:300],
                quantity=it_data["quantity"],
                unit_price=it_data["unit_price"],
                tax_percentage=it_data["tax_percentage"],
                subtotal=it_data["subtotal"],
                tax_amount=it_data["tax_amount"],
                total=it_data["total"],
                inventory_movement_id=mov_id,
                created_by=current_user.id,
            )
        )

    # Mark billed ServiceDetails and update ServiceEvent statuses bidirectionally
    billed_detail_ids = {det.id for _, det in selected_details}
    for _, det in selected_details:
        det.sales_invoice_id = db_inv.id
        det.invoice_number = inv_num
        session.add(det)

    for ev in events:
        if not ev.customer_id:
            ev.customer_id = customer.id
            ev.company = customer.legal_name
        ev.sales_invoice_id = db_inv.id
        ev.invoice_number = inv_num
        all_details_billed = all(
            (d.sales_invoice_id is not None or d.id in billed_detail_ids)
            for d in (ev.details or [])
        )
        ev.status = "Facturado" if all_details_billed else "Ejecutado"
        ev.status_date = datetime.utcnow()
        ev.updated_by = current_user.id
        session.add(ev)

    session.commit()
    return get_sales_invoice(db_inv.id, session=session, current_user=current_user)


# ==============================================================================
# 4. REGISTRAR COBRO (RETENCIONES + DIFERENCIAL CAMBIARIO + EXCEDENTES)
# ==============================================================================
@router.post("/upload-attachment")
async def upload_receivables_attachment(
    files: List[UploadFile] = File(...),
    prefix: str = Form("uploads/receivables"),
    current_user: User = Depends(get_current_user),
) -> Any:
    if not files:
        raise HTTPException(status_code=400, detail="Selecciona al menos un archivo.")
    allowed_prefixes = ("uploads/receivables", "uploads/receivables/payments", "uploads/receivables/retentions")
    safe_prefix = prefix if prefix in allowed_prefixes else "uploads/receivables"

    file_tuples = []
    for f in files[:5]:
        raw = await f.read()
        if not raw:
            continue
        ct = (f.content_type or "").lower()
        fname = (f.filename or "file").lower()
        if ct == "application/pdf" or fname.endswith(".pdf"):
            file_tuples.append((raw, "application/pdf"))
        elif ct.startswith("image/") or fname.endswith((".png", ".jpg", ".jpeg", ".webp")):
            file_tuples.append((raw, ct or "image/jpeg"))
        else:
            raise HTTPException(status_code=400, detail="Solo se admiten imágenes (JPG, PNG, WEBP) o archivos PDF.")

    if not file_tuples:
        raise HTTPException(status_code=400, detail="Los archivos seleccionados están vacíos.")

    if len(file_tuples) == 1:
        raw, ct = file_tuples[0]
        url = await upload_bytes_to_s3(raw, files[0].filename or "comprobante.bin", ct, prefix=safe_prefix)
    else:
        merged = merge_uploads_to_pdf(file_tuples)
        url = await upload_bytes_to_s3(merged, "comprobante_unificado.pdf", "application/pdf", prefix=safe_prefix)

    return {"url": sign_asset_url(url), "canonical_url": url}


@router.post("/invoices/{invoice_id}/receipts", response_model=SalesReceiptRead)
def record_sales_receipt(
    invoice_id: int,
    payload: SalesReceiptCreate,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> Any:
    inv = session.exec(
        select(SalesInvoice)
        .options(selectinload(SalesInvoice.customer), selectinload(SalesInvoice.receipts))
        .where(SalesInvoice.id == invoice_id)
    ).first()
    if not inv:
        raise HTTPException(status_code=404, detail="Factura de venta no encontrada.")
    if inv.status == "Anulada":
        raise HTTPException(status_code=400, detail="No puedes registrar cobros en una factura anulada.")
    if float(inv.balance_due or 0.0) <= 0.009:
        raise HTTPException(status_code=400, detail="Esta factura ya se encuentra cobrada totalmente.")

    customer = inv.customer or session.get(Customer, inv.customer_id)
    inv_cur = (inv.currency or "USD").upper()
    pay_cur = "USD" if (payload.payment_currency or "VES").upper() == "USD" else "VES"
    issue_rate = float(inv.exchange_rate or 0.0) or _get_latest_bcv_rate(session) or 1.0
    pay_rate = float(payload.exchange_rate or 0.0) or _get_latest_bcv_rate(session) or issue_rate
    if pay_rate <= 0:
        raise HTTPException(status_code=400, detail="Indica una Tasa BCV válida del día del cobro.")

    amt_bank = max(0.0, float(payload.amount_received or 0.0))
    credit_used = max(0.0, float(payload.credit_balance_used or 0.0))
    iva_ret = max(0.0, float(payload.iva_retention_amount or 0.0))
    islr_ret = max(0.0, float(payload.islr_retention_amount or 0.0))

    if amt_bank <= 0 and credit_used <= 0 and iva_ret <= 0 and islr_ret <= 0:
        raise HTTPException(status_code=400, detail="Debes registrar un monto de cobro, saldo a favor o retención mayor a 0.")

    # Validate mandatory 14-digit SENIAT IVA retention certificate number when IVA retention > 0
    iva_ret_num = (payload.iva_retention_number or "").strip() or None
    if iva_ret > 0:
        digits_only = re.sub(r"\D", "", iva_ret_num or "")
        if len(digits_only) != 14:
            raise HTTPException(
                status_code=400,
                detail="El N° de Comprobante de Retención IVA (SENIAT) es obligatorio y debe contener exactamente 14 dígitos (AAAAMMXXXXXXXX).",
            )
        iva_ret_num = digits_only

    # Validate available customer credit balance if applying credit_balance_used
    if credit_used > 0:
        avail_usd, avail_ves = _sync_customer_credit_balance(session, customer)
        avail_in_inv_cur = avail_usd if inv_cur == "USD" else (avail_ves if avail_ves > 0 else round(avail_usd * pay_rate, 2))
        if credit_used > avail_in_inv_cur + 0.02:
            raise HTTPException(
                status_code=400,
                detail=f"El anticipo a aplicar ({credit_used:,.2f} {inv_cur}) supera el Saldo a Favor disponible del cliente ({avail_in_inv_cur:,.2f} {inv_cur}).",
            )

    # Convert bank receipt to USD & VES at collection BCV rate
    if pay_cur == "USD":
        amt_bank_usd = round(amt_bank, 2)
        amt_bank_ves = round(amt_bank * pay_rate, 2)
    else:
        amt_bank_ves = round(amt_bank, 2)
        amt_bank_usd = round(amt_bank / pay_rate, 2)

    balance_before = round(float(inv.balance_due or 0.0), 2)

    # 1. Retentions + Credit Balance applied directly in invoice currency
    if (iva_ret + islr_ret) > balance_before + 0.01:
        raise HTTPException(
            status_code=400,
            detail="El total de retenciones aplicadas no puede superar el saldo pendiente de la factura.",
        )

    net_due_after_ret = round(max(0.0, balance_before - iva_ret - islr_ret), 2)
    effective_credit_used = round(min(credit_used, net_due_after_ret), 2)
    net_due_for_bank = round(max(0.0, net_due_after_ret - effective_credit_used), 2)

    # 2. Motor de Diferencial Cambiario y Excedentes
    amount_applied_from_bank = 0.0
    exchange_diff_ves = 0.0
    overpayment_pay_cur = 0.0
    overpayment_usd = 0.0
    overpayment_ves = 0.0

    if amt_bank > 0:
        if inv_cur == "USD":
            # Invoice is denominated in USD (historical Bs = net_due_for_bank * issue_rate)
            net_due_ves_at_issue = round(net_due_for_bank * issue_rate, 2)
            net_due_ves_at_pay = round(net_due_for_bank * pay_rate, 2)

            if pay_cur == "VES":
                paid_usd_equiv = amt_bank_ves / pay_rate
                # Tolerance: ±0.02 USD or ±0.50 Bs for clean closure
                if net_due_for_bank > 0 and abs(amt_bank_ves - net_due_ves_at_pay) <= max(0.50, 0.02 * pay_rate):
                    # Exact settlement at collection rate -> close at 0.00!
                    amount_applied_from_bank = net_due_for_bank
                    exchange_diff_ves = round(amt_bank_ves - net_due_ves_at_issue, 2)
                elif paid_usd_equiv > net_due_for_bank + 0.01:
                    # Real overpayment in VES
                    amount_applied_from_bank = net_due_for_bank
                    exchange_diff_ves = round(net_due_ves_at_pay - net_due_ves_at_issue, 2)
                    overpayment_ves = round(amt_bank_ves - net_due_ves_at_pay, 2)
                    overpayment_usd = round(overpayment_ves / pay_rate, 2)
                    overpayment_pay_cur = overpayment_ves
                else:
                    # Partial payment
                    amount_applied_from_bank = round(paid_usd_equiv, 2)
                    exchange_diff_ves = round(amt_bank_ves - (amount_applied_from_bank * issue_rate), 2)
            else:
                # USD invoice paid in USD
                if net_due_for_bank > 0 and abs(amt_bank_usd - net_due_for_bank) <= 0.02:
                    amount_applied_from_bank = net_due_for_bank
                    exchange_diff_ves = round((amt_bank_usd * pay_rate) - net_due_ves_at_issue, 2)
                elif amt_bank_usd > net_due_for_bank + 0.02:
                    amount_applied_from_bank = net_due_for_bank
                    exchange_diff_ves = round((net_due_for_bank * pay_rate) - net_due_ves_at_issue, 2)
                    overpayment_usd = round(amt_bank_usd - net_due_for_bank, 2)
                    overpayment_ves = round(overpayment_usd * pay_rate, 2)
                    overpayment_pay_cur = overpayment_usd
                else:
                    amount_applied_from_bank = round(amt_bank_usd, 2)
                    exchange_diff_ves = round((amount_applied_from_bank * pay_rate) - (amount_applied_from_bank * issue_rate), 2)
        else:
            # Invoice is denominated in VES (historical USD = net_due_for_bank / issue_rate)
            net_due_usd_at_issue = net_due_for_bank / issue_rate
            indexed_ves_at_pay = round(net_due_usd_at_issue * pay_rate, 2)

            if pay_cur == "VES":
                # Check if client paid the BCV-indexed Bs. amount (rate differential)
                is_rate_diff_settlement = (
                    payload.treat_rate_diff_as_exchange_diff
                    and abs(pay_rate - issue_rate) > 0.0001
                    and net_due_for_bank > 0
                    and abs(amt_bank_ves - indexed_ves_at_pay) <= max(1.00, 0.02 * pay_rate)
                )
                if is_rate_diff_settlement:
                    amount_applied_from_bank = net_due_for_bank
                    exchange_diff_ves = round(amt_bank_ves - net_due_for_bank, 2)
                elif net_due_for_bank > 0 and abs(amt_bank_ves - net_due_for_bank) <= 0.10:
                    amount_applied_from_bank = net_due_for_bank
                    exchange_diff_ves = round(amt_bank_ves - net_due_for_bank, 2)
                elif amt_bank_ves > net_due_for_bank + 0.10:
                    if payload.treat_rate_diff_as_exchange_diff and pay_rate > issue_rate and amt_bank_ves > indexed_ves_at_pay + 0.10:
                        # Settled indexed amount + extra real overpayment
                        amount_applied_from_bank = net_due_for_bank
                        exchange_diff_ves = round(indexed_ves_at_pay - net_due_for_bank, 2)
                        overpayment_ves = round(amt_bank_ves - indexed_ves_at_pay, 2)
                        overpayment_usd = round(overpayment_ves / pay_rate, 2)
                        overpayment_pay_cur = overpayment_ves
                    else:
                        amount_applied_from_bank = net_due_for_bank
                        overpayment_ves = round(amt_bank_ves - net_due_for_bank, 2)
                        overpayment_usd = round(overpayment_ves / pay_rate, 2)
                        overpayment_pay_cur = overpayment_ves
                else:
                    amount_applied_from_bank = round(amt_bank_ves, 2)
            else:
                # VES invoice paid in USD
                if net_due_for_bank > 0 and (
                    abs(amt_bank_ves - net_due_for_bank) <= max(1.0, 0.02 * pay_rate)
                    or (payload.treat_rate_diff_as_exchange_diff and abs(amt_bank_usd - net_due_usd_at_issue) <= 0.02)
                ):
                    amount_applied_from_bank = net_due_for_bank
                    exchange_diff_ves = round(amt_bank_ves - net_due_for_bank, 2)
                elif amt_bank_ves > net_due_for_bank + 0.50:
                    amount_applied_from_bank = net_due_for_bank
                    overpayment_ves = round(amt_bank_ves - net_due_for_bank, 2)
                    overpayment_usd = round(overpayment_ves / pay_rate, 2)
                    overpayment_pay_cur = overpayment_usd
                else:
                    amount_applied_from_bank = round(amt_bank_ves, 2)

    balance_after = round(max(0.0, net_due_for_bank - amount_applied_from_bank), 2)
    if balance_after <= 0.01:
        balance_after = 0.0

    receipt_number = _consume_receipt_correlative(session, payload.payment_date)

    igtf_val = round(float(payload.igtf_collected or 0.0), 2)
    if payload.apply_igtf and igtf_val <= 0 and pay_cur == "USD" and amt_bank > 0:
        igtf_val = round(amt_bank * 0.03, 2)

    db_receipt = SalesReceipt(
        receipt_number=receipt_number,
        invoice_id=inv.id,
        customer_id=customer.id,
        payment_date=payload.payment_date,
        destination_account=payload.destination_account.strip(),
        payment_method=payload.payment_method.strip(),
        reference_number=(payload.reference_number or "").strip() or None,
        payment_currency=pay_cur,
        exchange_rate=pay_rate,
        amount_received=round(amt_bank, 2),
        amount_received_ves=amt_bank_ves,
        amount_received_usd=amt_bank_usd,
        amount_applied_to_invoice=round(amount_applied_from_bank, 2),
        credit_balance_used=effective_credit_used,
        igtf_collected=igtf_val,
        iva_retention_amount=round(iva_ret, 2),
        iva_retention_pct=float(payload.iva_retention_pct or 0.0),
        iva_retention_number=iva_ret_num,
        iva_retention_proof_url=(payload.iva_retention_proof_url or "").strip() or None,
        islr_retention_amount=round(islr_ret, 2),
        islr_retention_pct=float(payload.islr_retention_pct or 0.0),
        islr_retention_number=(payload.islr_retention_number or "").strip() or None,
        islr_retention_proof_url=(payload.islr_retention_proof_url or "").strip() or None,
        exchange_diff_ves=round(exchange_diff_ves, 2),
        overpayment_amount=round(overpayment_pay_cur, 2),
        overpayment_usd=round(overpayment_usd, 2),
        overpayment_ves=round(overpayment_ves, 2),
        invoice_balance_before=balance_before,
        invoice_balance_after=balance_after,
        proof_image_url=(payload.proof_image_url or "").strip() or None,
        observations=(payload.observations or "").strip() or None,
        created_by=current_user.id,
    )
    session.add(db_receipt)
    session.flush()

    # Ledger DEBIT if customer credit balance was applied
    if effective_credit_used > 0:
        deb_usd, deb_ves = _inv_amount_to_usd_ves(effective_credit_used, inv_cur, pay_rate, pay_rate)
        session.add(
            CustomerCreditLedger(
                customer_id=customer.id,
                entry_type="DEBIT",
                currency=inv_cur,
                amount=effective_credit_used,
                amount_usd=deb_usd,
                amount_ves=deb_ves,
                exchange_rate=pay_rate,
                receipt_id=db_receipt.id,
                invoice_id=inv.id,
                description=f"Anticipo aplicado a Factura #{inv.invoice_number} ({receipt_number})",
                entry_date=payload.payment_date,
                created_by=current_user.id,
            )
        )

    # Ledger CREDIT if overpayment occurred
    if overpayment_usd > 0.009 or overpayment_ves > 0.009:
        session.add(
            CustomerCreditLedger(
                customer_id=customer.id,
                entry_type="CREDIT",
                currency=pay_cur,
                amount=round(overpayment_pay_cur, 2),
                amount_usd=round(overpayment_usd, 2),
                amount_ves=round(overpayment_ves, 2),
                exchange_rate=pay_rate,
                receipt_id=db_receipt.id,
                invoice_id=inv.id,
                description=f"Excedente de pago en Factura #{inv.invoice_number} ({receipt_number})",
                entry_date=payload.payment_date,
                created_by=current_user.id,
            )
        )

    _recompute_invoice_from_receipts(inv, session)
    session.commit()
    _sync_customer_credit_balance(session, customer)
    session.refresh(db_receipt)
    return SalesReceiptRead.model_validate(db_receipt)


@router.delete("/invoices/{invoice_id}/receipts/{receipt_id}", response_model=SalesInvoiceRead)
def delete_sales_receipt(
    invoice_id: int,
    receipt_id: int,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> Any:
    inv = session.get(SalesInvoice, invoice_id)
    if not inv:
        raise HTTPException(status_code=404, detail="Factura no encontrada.")
    rec = session.get(SalesReceipt, receipt_id)
    if not rec or rec.invoice_id != invoice_id:
        raise HTTPException(status_code=404, detail="Recibo de cobro no encontrado.")

    if rec.batch_id:
        # Si pertenece a un Recibo Consolidado Maestro, revertir el lote completo limpiamente
        delete_sales_receipt_batch(rec.batch_id, session=session, current_user=current_user)
        return get_sales_invoice(invoice_id, session=session, current_user=current_user)

    # Remove ledger entries tied to this standalone receipt
    ledgers = session.exec(
        select(CustomerCreditLedger).where(CustomerCreditLedger.receipt_id == receipt_id)
    ).all()
    for le in ledgers:
        session.delete(le)

    session.delete(rec)
    session.flush()
    _recompute_invoice_from_receipts(inv, session)
    session.commit()

    cust = session.get(Customer, inv.customer_id)
    if cust:
        _sync_customer_credit_balance(session, cust)

    return get_sales_invoice(invoice_id, session=session, current_user=current_user)


# ==============================================================================
# 4B. COBRO MÚLTIPLE — RECIBO DE COBRO MAESTRO CONSOLIDADO (1-a-Muchos)
# ==============================================================================
@router.post("/receipt-batches", response_model=SalesReceiptBatchRead)
def create_sales_receipt_batch(
    payload: SalesReceiptBatchCreate,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> Any:
    customer = session.get(Customer, payload.customer_id)
    if not customer:
        raise HTTPException(status_code=404, detail="Cliente no encontrado.")
    if not payload.applications or len(payload.applications) == 0:
        raise HTTPException(status_code=400, detail="Selecciona al menos una factura para aplicar el cobro.")

    pay_cur = "USD" if (payload.payment_currency or "VES").upper() == "USD" else "VES"
    pay_rate = float(payload.exchange_rate or 0.0) or _get_latest_bcv_rate(session)
    if pay_rate <= 0:
        raise HTTPException(status_code=400, detail="Indica una Tasa BCV válida mayor a 0.")

    amt_bank = round(max(0.0, float(payload.amount_received or 0.0)), 2)
    credit_used_req = round(max(0.0, float(payload.credit_balance_used or 0.0)), 2)

    if pay_cur == "USD":
        total_bank_usd = amt_bank
        total_bank_ves = round(amt_bank * pay_rate, 2)
    else:
        total_bank_ves = amt_bank
        total_bank_usd = round(amt_bank / pay_rate, 2)

    # Validar saldo a favor si se aplica anticipo
    credit_used_usd = 0.0
    credit_used_ves = 0.0
    if credit_used_req > 0:
        avail_usd, avail_ves = _sync_customer_credit_balance(session, customer)
        if pay_cur == "USD":
            if credit_used_req > avail_usd + 0.02:
                raise HTTPException(
                    status_code=400,
                    detail=f"El anticipo ({credit_used_req:,.2f} USD) supera el Saldo a Favor disponible (${avail_usd:,.2f}).",
                )
            credit_used_usd = credit_used_req
            credit_used_ves = round(credit_used_req * pay_rate, 2)
        else:
            avail_bs = avail_ves if avail_ves > 0 else round(avail_usd * pay_rate, 2)
            if credit_used_req > avail_bs + 0.50:
                raise HTTPException(
                    status_code=400,
                    detail=f"El anticipo ({credit_used_req:,.2f} Bs.) supera el Saldo a Favor disponible (Bs. {avail_bs:,.2f}).",
                )
            credit_used_ves = credit_used_req
            credit_used_usd = round(credit_used_req / pay_rate, 2)

    # Validar facturas del lote (todas del mismo cliente, abiertas y sin duplicados)
    seen_ids = set()
    prepared_rows: List[Dict[str, Any]] = []
    any_activity = amt_bank > 0 or credit_used_req > 0

    for app_in in payload.applications:
        if app_in.invoice_id in seen_ids:
            raise HTTPException(status_code=400, detail=f"La factura #{app_in.invoice_id} está repetida en el lote.")
        seen_ids.add(app_in.invoice_id)

        inv = session.exec(
            select(SalesInvoice)
            .options(selectinload(SalesInvoice.receipts))
            .where(SalesInvoice.id == app_in.invoice_id)
        ).first()
        if not inv:
            raise HTTPException(status_code=404, detail=f"Factura #{app_in.invoice_id} no encontrada.")
        if inv.customer_id != customer.id:
            raise HTTPException(
                status_code=400,
                detail=f"La factura #{inv.invoice_number} pertenece a otro cliente. Selecciona facturas de un mismo cliente.",
            )
        if inv.status == "Anulada":
            raise HTTPException(status_code=400, detail=f"La factura #{inv.invoice_number} está anulada.")
        bal_before = round(float(inv.balance_due or 0.0), 2)
        if bal_before <= 0.009:
            raise HTTPException(status_code=400, detail=f"La factura #{inv.invoice_number} ya está cobrada totalmente.")

        inv_cur = (inv.currency or "USD").upper()
        issue_rate = float(inv.exchange_rate or 0.0) or pay_rate

        iva_ret = round(max(0.0, float(app_in.iva_retention_amount or 0.0)), 2)
        islr_ret = round(max(0.0, float(app_in.islr_retention_amount or 0.0)), 2)
        amt_applied = round(max(0.0, float(app_in.amount_applied or 0.0)), 2)

        iva_ret_num = (app_in.iva_retention_number or "").strip() or None
        if iva_ret > 0:
            digits_only = re.sub(r"\D", "", iva_ret_num or "")
            if len(digits_only) != 14:
                raise HTTPException(
                    status_code=400,
                    detail=f"Factura #{inv.invoice_number}: el N° de Comprobante de Retención IVA (SENIAT) es obligatorio y debe tener exactamente 14 dígitos.",
                )
            iva_ret_num = digits_only

        if (iva_ret + islr_ret) > bal_before + 0.01:
            raise HTTPException(
                status_code=400,
                detail=f"Factura #{inv.invoice_number}: las retenciones ({iva_ret + islr_ret:,.2f}) superan el saldo pendiente ({bal_before:,.2f}).",
            )

        net_due_after_ret = round(max(0.0, bal_before - iva_ret - islr_ret), 2)
        if amt_applied > net_due_after_ret + 0.02:
            raise HTTPException(
                status_code=400,
                detail=f"Factura #{inv.invoice_number}: el monto abonado ({amt_applied:,.2f} {inv_cur}) supera el saldo neto pendiente ({net_due_after_ret:,.2f} {inv_cur}).",
            )
        # Snap clean full settlement if within 0.02
        if net_due_after_ret > 0 and abs(amt_applied - net_due_after_ret) <= 0.02:
            amt_applied = net_due_after_ret

        if iva_ret > 0 or islr_ret > 0 or amt_applied > 0:
            any_activity = True

        # Conversión de monto aplicado a USD/Bs. a tasa de cobro y diferencial cambiario
        if inv_cur == "USD":
            applied_usd = amt_applied
            applied_ves_at_pay = round(amt_applied * pay_rate, 2)
            applied_ves_at_issue = round(amt_applied * issue_rate, 2)
            diff_ves = round(applied_ves_at_pay - applied_ves_at_issue, 2)
            iva_ret_usd = iva_ret
            islr_ret_usd = islr_ret
        else:
            if payload.treat_rate_diff_as_exchange_diff and abs(pay_rate - issue_rate) > 0.0001 and issue_rate > 0:
                applied_usd = round(amt_applied / issue_rate, 2)
                applied_ves_at_pay = round((amt_applied / issue_rate) * pay_rate, 2)
                diff_ves = round(applied_ves_at_pay - amt_applied, 2)
            else:
                applied_ves_at_pay = amt_applied
                applied_usd = round(amt_applied / pay_rate, 2)
                diff_ves = 0.0
            iva_ret_usd = round(iva_ret / pay_rate, 2)
            islr_ret_usd = round(islr_ret / pay_rate, 2)

        bal_after = round(max(0.0, net_due_after_ret - amt_applied), 2)
        if bal_after <= 0.01:
            bal_after = 0.0

        prepared_rows.append({
            "inv": inv,
            "inv_cur": inv_cur,
            "bal_before": bal_before,
            "bal_after": bal_after,
            "iva_ret": iva_ret,
            "iva_ret_pct": float(app_in.iva_retention_pct or 0.0),
            "iva_ret_num": iva_ret_num,
            "iva_ret_proof": (app_in.iva_retention_proof_url or "").strip() or None,
            "islr_ret": islr_ret,
            "islr_ret_pct": float(app_in.islr_retention_pct or 0.0),
            "islr_ret_num": (app_in.islr_retention_number or "").strip() or None,
            "islr_ret_proof": (app_in.islr_retention_proof_url or "").strip() or None,
            "amt_applied": amt_applied,
            "applied_usd": applied_usd,
            "applied_ves_at_pay": applied_ves_at_pay,
            "diff_ves": diff_ves,
            "iva_ret_usd": iva_ret_usd,
            "islr_ret_usd": islr_ret_usd,
        })

    if not any_activity:
        raise HTTPException(status_code=400, detail="Debes registrar un monto de cobro o retención mayor a 0.")

    # Cuadre del lote: Total Disponible (Banco + Saldo a Favor) vs Suma de Abonos Netos Aplicados
    total_applied_usd = round(sum(r["applied_usd"] for r in prepared_rows), 2)
    total_applied_ves = round(sum(r["applied_ves_at_pay"] for r in prepared_rows), 2)
    total_avail_ves = round(total_bank_ves + credit_used_ves, 2)
    total_avail_usd = round(total_bank_usd + credit_used_usd, 2)

    # Tolerancia por redondeo / diferencial de centavos en tasa BCV
    tol_ves = max(1.50, 0.05 * pay_rate)
    if total_applied_ves > 0 and total_avail_ves + tol_ves < total_applied_ves:
        if pay_cur == "VES":
            raise HTTPException(
                status_code=400,
                detail=(
                    f"El monto recibido en banco (Bs. {total_avail_ves:,.2f}) es menor al total aplicado a las facturas "
                    f"(Bs. {total_applied_ves:,.2f} a tasa {pay_rate:,.4f}). Ajusta los abonos parciales o el monto recibido."
                ),
            )
        else:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"El monto recibido en banco (${total_avail_usd:,.2f}) es menor al total aplicado a las facturas "
                    f"(${total_applied_usd:,.2f}). Ajusta los abonos parciales o el monto recibido."
                ),
            )

    overpayment_ves = 0.0
    overpayment_usd = 0.0
    overpayment_amount = 0.0
    residual_ves = round(total_avail_ves - total_applied_ves, 2)

    if total_applied_ves > 0 and abs(residual_ves) <= tol_ves:
        # Diferencia mínima por redondeo/tasa: absorberla en el diferencial cambiario de la última factura con abono
        for r in reversed(prepared_rows):
            if r["amt_applied"] > 0:
                r["diff_ves"] = round(r["diff_ves"] + residual_ves, 2)
                r["applied_ves_at_pay"] = round(r["applied_ves_at_pay"] + residual_ves, 2)
                break
    elif residual_ves > tol_ves:
        # Excedente real acreditable a Saldo a Favor del Cliente
        overpayment_ves = residual_ves
        overpayment_usd = round(overpayment_ves / pay_rate, 2)
        overpayment_amount = overpayment_ves if pay_cur == "VES" else overpayment_usd

    # Distribuir el Saldo a Favor (si se usó) proporcionalmente entre facturas con abono
    remaining_credit_usd = credit_used_usd
    for r in prepared_rows:
        if remaining_credit_usd > 0.009 and r["amt_applied"] > 0:
            if r["inv_cur"] == "USD":
                used_here = round(min(r["amt_applied"], remaining_credit_usd), 2)
                remaining_credit_usd = round(max(0.0, remaining_credit_usd - used_here), 2)
            else:
                avail_bs_here = round(remaining_credit_usd * pay_rate, 2)
                used_here = round(min(r["amt_applied"], avail_bs_here), 2)
                remaining_credit_usd = round(max(0.0, remaining_credit_usd - (used_here / pay_rate)), 2)
            r["credit_used_in_inv"] = used_here
            r["bank_applied_in_inv"] = round(max(0.0, r["amt_applied"] - used_here), 2)
        else:
            r["credit_used_in_inv"] = 0.0
            r["bank_applied_in_inv"] = r["amt_applied"]

    total_diff_ves = round(sum(r["diff_ves"] for r in prepared_rows), 2)
    total_iva_ret_usd = round(sum(r["iva_ret_usd"] for r in prepared_rows), 2)
    total_islr_ret_usd = round(sum(r["islr_ret_usd"] for r in prepared_rows), 2)

    master_receipt_number = _consume_receipt_correlative(session, payload.payment_date)

    db_batch = SalesReceiptBatch(
        receipt_number=master_receipt_number,
        customer_id=customer.id,
        payment_date=payload.payment_date,
        destination_account=payload.destination_account.strip(),
        payment_method=payload.payment_method.strip(),
        reference_number=(payload.reference_number or "").strip() or None,
        payment_currency=pay_cur,
        exchange_rate=pay_rate,
        total_amount_received=amt_bank,
        total_amount_received_ves=total_bank_ves,
        total_amount_received_usd=total_bank_usd,
        total_applied_usd=total_applied_usd,
        total_applied_ves=total_applied_ves,
        credit_balance_used_usd=credit_used_usd,
        credit_balance_used_ves=credit_used_ves,
        total_iva_retention_usd=total_iva_ret_usd,
        total_islr_retention_usd=total_islr_ret_usd,
        total_exchange_diff_ves=total_diff_ves,
        overpayment_amount=round(overpayment_amount, 2),
        overpayment_usd=round(overpayment_usd, 2),
        overpayment_ves=round(overpayment_ves, 2),
        proof_image_url=(payload.proof_image_url or "").strip() or None,
        observations=(payload.observations or "").strip() or None,
        created_by=current_user.id,
    )
    session.add(db_batch)
    session.flush()

    igtf_total = round(float(payload.igtf_collected or 0.0), 2)
    if payload.apply_igtf and igtf_total <= 0 and pay_cur == "USD" and amt_bank > 0:
        igtf_total = round(amt_bank * 0.03, 2)

    n_rows = len(prepared_rows)
    for idx, r in enumerate(prepared_rows, start=1):
        inv = r["inv"]
        child_rec_num = master_receipt_number if n_rows == 1 else f"{master_receipt_number}-{idx}"
        # Porción bancaria atribuible a esta factura
        bank_share_ves = round(max(0.0, r["applied_ves_at_pay"] - (r["credit_used_in_inv"] * (pay_rate if r["inv_cur"] == "USD" else 1.0))), 2)
        bank_share_usd = round(bank_share_ves / pay_rate, 2) if pay_rate > 0 else 0.0
        bank_share_pay = bank_share_ves if pay_cur == "VES" else bank_share_usd

        db_rec = SalesReceipt(
            receipt_number=child_rec_num,
            batch_id=db_batch.id,
            invoice_id=inv.id,
            customer_id=customer.id,
            payment_date=payload.payment_date,
            destination_account=payload.destination_account.strip(),
            payment_method=payload.payment_method.strip(),
            reference_number=(payload.reference_number or "").strip() or None,
            payment_currency=pay_cur,
            exchange_rate=pay_rate,
            amount_received=bank_share_pay,
            amount_received_ves=bank_share_ves,
            amount_received_usd=bank_share_usd,
            amount_applied_to_invoice=r["bank_applied_in_inv"],
            credit_balance_used=r["credit_used_in_inv"],
            igtf_collected=igtf_total if idx == 1 else 0.0,
            iva_retention_amount=r["iva_ret"],
            iva_retention_pct=r["iva_ret_pct"],
            iva_retention_number=r["iva_ret_num"],
            iva_retention_proof_url=r["iva_ret_proof"],
            islr_retention_amount=r["islr_ret"],
            islr_retention_pct=r["islr_ret_pct"],
            islr_retention_number=r["islr_ret_num"],
            islr_retention_proof_url=r["islr_ret_proof"],
            exchange_diff_ves=r["diff_ves"],
            overpayment_amount=round(overpayment_amount, 2) if idx == n_rows else 0.0,
            overpayment_usd=round(overpayment_usd, 2) if idx == n_rows else 0.0,
            overpayment_ves=round(overpayment_ves, 2) if idx == n_rows else 0.0,
            invoice_balance_before=r["bal_before"],
            invoice_balance_after=r["bal_after"],
            proof_image_url=(payload.proof_image_url or "").strip() or None,
            observations=(payload.observations or "").strip() or None,
            created_by=current_user.id,
        )
        session.add(db_rec)
        session.flush()
        _recompute_invoice_from_receipts(inv, session)

    inv_nums_str = ", ".join(f"#{r['inv'].invoice_number}" for r in prepared_rows)
    if credit_used_usd > 0.009:
        session.add(
            CustomerCreditLedger(
                customer_id=customer.id,
                entry_type="DEBIT",
                currency=pay_cur,
                amount=credit_used_req,
                amount_usd=credit_used_usd,
                amount_ves=credit_used_ves,
                exchange_rate=pay_rate,
                batch_id=db_batch.id,
                description=f"Anticipo aplicado en {master_receipt_number} (Facturas: {inv_nums_str})",
                entry_date=payload.payment_date,
                created_by=current_user.id,
            )
        )

    if overpayment_usd > 0.009 or overpayment_ves > 0.009:
        session.add(
            CustomerCreditLedger(
                customer_id=customer.id,
                entry_type="CREDIT",
                currency=pay_cur,
                amount=round(overpayment_amount, 2),
                amount_usd=round(overpayment_usd, 2),
                amount_ves=round(overpayment_ves, 2),
                exchange_rate=pay_rate,
                batch_id=db_batch.id,
                description=f"Excedente de pago en Recibo {master_receipt_number} (Facturas: {inv_nums_str})",
                entry_date=payload.payment_date,
                created_by=current_user.id,
            )
        )

    session.commit()
    _sync_customer_credit_balance(session, customer)
    session.refresh(db_batch)
    return _serialize_receipt_batch(db_batch, session)


@router.get("/receipt-batches/{batch_id}", response_model=SalesReceiptBatchRead)
def get_sales_receipt_batch(
    batch_id: int,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> Any:
    batch = session.get(SalesReceiptBatch, batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Recibo de cobro consolidado no encontrado.")
    return _serialize_receipt_batch(batch, session)


@router.delete("/receipt-batches/{batch_id}")
def delete_sales_receipt_batch(
    batch_id: int,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> Any:
    batch = session.get(SalesReceiptBatch, batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Recibo de cobro consolidado no encontrado.")

    customer_id = batch.customer_id
    child_receipts = session.exec(
        select(SalesReceipt).where(SalesReceipt.batch_id == batch_id)
    ).all()
    affected_invoice_ids = {r.invoice_id for r in child_receipts}
    child_ids = [r.id for r in child_receipts if r.id is not None]

    # Eliminar movimientos de Saldo a Favor asociados al lote o a sus aplicaciones
    batch_ledgers = session.exec(
        select(CustomerCreditLedger).where(CustomerCreditLedger.batch_id == batch_id)
    ).all()
    for le in batch_ledgers:
        session.delete(le)
    if child_ids:
        child_ledgers = session.exec(
            select(CustomerCreditLedger).where(CustomerCreditLedger.receipt_id.in_(child_ids))
        ).all()
        for le in child_ledgers:
            session.delete(le)

    for r in child_receipts:
        session.delete(r)
    session.flush()
    session.delete(batch)
    session.flush()

    for inv_id in affected_invoice_ids:
        inv = session.get(SalesInvoice, inv_id)
        if inv:
            _recompute_invoice_from_receipts(inv, session)

    session.commit()
    cust = session.get(Customer, customer_id)
    if cust:
        _sync_customer_credit_balance(session, cust)

    return {"ok": True, "deleted_batch_id": batch_id, "affected_invoice_ids": sorted(affected_invoice_ids)}


# ==============================================================================
# 5. REPORTES PDF Y EXCEL DEL MÓDULO
# ==============================================================================
@router.get("/invoices/{invoice_id}/invoice.pdf")
def download_sales_invoice_pdf(
    invoice_id: int,
    download: bool = False,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    inv = session.exec(
        select(SalesInvoice)
        .options(selectinload(SalesInvoice.customer), selectinload(SalesInvoice.items))
        .where(SalesInvoice.id == invoice_id)
    ).first()
    if not inv:
        raise HTTPException(status_code=404, detail="Factura de venta no encontrada.")
    cust = inv.customer or session.get(Customer, inv.customer_id)
    comp = get_company_fiscal_data(session)
    pdf_bytes = build_sales_invoice_pdf(inv, cust, comp)
    fname = f"Factura_Venta_{_safe_filename(inv.invoice_number)}_{_safe_filename(cust.legal_name, 22)}.pdf"
    disp = "attachment" if download else "inline"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'{disp}; filename="{fname}"'},
    )


@router.get("/invoices/{invoice_id}/service-annex.pdf")
def download_sales_service_annex_pdf(
    invoice_id: int,
    download: bool = False,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    inv = session.exec(
        select(SalesInvoice)
        .options(selectinload(SalesInvoice.customer), selectinload(SalesInvoice.items))
        .where(SalesInvoice.id == invoice_id)
    ).first()
    if not inv:
        raise HTTPException(status_code=404, detail="Factura de venta no encontrada.")
    if (inv.source_type or "manual") != "service" or not inv.service_reference_data:
        raise HTTPException(
            status_code=400,
            detail="Esta factura no proviene del módulo de Servicios o no posee anexo de relación de servicios.",
        )
    cust = inv.customer or session.get(Customer, inv.customer_id)
    comp = get_company_fiscal_data(session)
    pdf_bytes = build_service_annex_pdf(inv, cust, comp)
    sref = inv.service_reference_data or {}
    annex_ref = (sref.get("annex_reference") or f"REL-{inv.invoice_number}").strip()
    fname = f"Anexo_Servicios_{_safe_filename(annex_ref)}_{_safe_filename(cust.legal_name, 20)}.pdf"
    disp = "attachment" if download else "inline"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'{disp}; filename="{fname}"'},
    )


@router.get("/receipts/{receipt_id}/receipt.pdf")
def download_sales_receipt_pdf(
    receipt_id: int,
    download: bool = False,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    rec = session.get(SalesReceipt, receipt_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Recibo de cobro no encontrado.")
    if rec.batch_id:
        return download_sales_receipt_batch_pdf(
            rec.batch_id, download=download, session=session, current_user=current_user
        )
    inv = session.get(SalesInvoice, rec.invoice_id)
    cust = session.get(Customer, rec.customer_id)
    comp = get_company_fiscal_data(session)
    pdf_bytes = build_sales_receipt_pdf(rec, inv, cust, comp)
    fname = f"{_safe_filename(rec.receipt_number)}_{_safe_filename(cust.legal_name, 22)}.pdf"
    disp = "attachment" if download else "inline"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'{disp}; filename="{fname}"'},
    )


@router.get("/receipt-batches/{batch_id}/receipt.pdf")
def download_sales_receipt_batch_pdf(
    batch_id: int,
    download: bool = False,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    batch = session.get(SalesReceiptBatch, batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Recibo de cobro consolidado no encontrado.")
    cust = session.get(Customer, batch.customer_id)
    comp = get_company_fiscal_data(session)
    ser = _serialize_receipt_batch(batch, session)
    pdf_bytes = build_sales_receipt_batch_pdf(
        batch,
        [a.model_dump() for a in ser.applications],
        cust,
        comp,
        include_proof_attachment=True,
    )
    fname = f"{_safe_filename(batch.receipt_number)}_{_safe_filename(cust.legal_name if cust else 'Cliente', 22)}.pdf"
    disp = "attachment" if download else "inline"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'{disp}; filename="{fname}"'},
    )


@router.get("/invoices/{invoice_id}/accounting-packet.pdf")
def download_sales_accounting_packet_pdf(
    invoice_id: int,
    include_cover: bool = True,
    include_invoice: bool = True,
    include_receipts: bool = True,
    include_attachments: bool = True,
    download: bool = False,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    inv = session.exec(
        select(SalesInvoice)
        .options(
            selectinload(SalesInvoice.customer),
            selectinload(SalesInvoice.items),
            selectinload(SalesInvoice.receipts),
        )
        .where(SalesInvoice.id == invoice_id)
    ).first()
    if not inv:
        raise HTTPException(status_code=404, detail="Factura de venta no encontrada.")
    cust = inv.customer or session.get(Customer, inv.customer_id)
    comp = get_company_fiscal_data(session)
    batch_lookup = _build_batch_lookup_for_invoice(inv, session)
    pdf_bytes = build_sales_accounting_packet_pdf(
        inv,
        cust,
        comp,
        include_cover=include_cover,
        include_invoice=include_invoice,
        include_receipts=include_receipts,
        include_attachments=include_attachments,
        batch_lookup=batch_lookup,
    )
    fname = f"Expediente_Venta_{_safe_filename(inv.invoice_number)}_{_safe_filename(cust.legal_name, 22)}.pdf"
    disp = "attachment" if download else "inline"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'{disp}; filename="{fname}"'},
    )


@router.get("/customers/{customer_id}/statement.pdf")
def download_customer_statement_pdf(
    customer_id: int,
    download: bool = False,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    cust = session.get(Customer, customer_id)
    if not cust:
        raise HTTPException(status_code=404, detail="Cliente no encontrado.")
    latest_rate = _get_latest_bcv_rate(session)
    kpis = _compute_customer_kpis(session, cust, latest_rate)
    open_invs = session.exec(
        select(SalesInvoice)
        .where(
            SalesInvoice.customer_id == customer_id,
            SalesInvoice.status != "Anulada",
            SalesInvoice.balance_due > 0.009,
        )
        .order_by(SalesInvoice.due_date)
    ).all()
    open_invs_dicts = [_serialize_invoice(i, session, include_children=False).model_dump() for i in open_invs]
    credit_entries = session.exec(
        select(CustomerCreditLedger)
        .where(CustomerCreditLedger.customer_id == customer_id)
        .order_by(desc(CustomerCreditLedger.entry_date), desc(CustomerCreditLedger.id))
    ).all()
    comp = get_company_fiscal_data(session)

    pdf_bytes = build_customer_statement_pdf(
        cust, kpis.model_dump(), open_invs_dicts, credit_entries, comp, latest_rate
    )
    fname = f"Estado_Cuenta_{_safe_filename(cust.legal_name, 26)}_{date.today().isoformat()}.pdf"
    disp = "attachment" if download else "inline"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'{disp}; filename="{fname}"'},
    )


@router.get("/customers/{customer_id}/statement.xlsx")
def download_customer_statement_xlsx(
    customer_id: int,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    cust = session.get(Customer, customer_id)
    if not cust:
        raise HTTPException(status_code=404, detail="Cliente no encontrado.")
    latest_rate = _get_latest_bcv_rate(session)
    kpis = _compute_customer_kpis(session, cust, latest_rate)
    open_invs = session.exec(
        select(SalesInvoice)
        .where(
            SalesInvoice.customer_id == customer_id,
            SalesInvoice.status != "Anulada",
            SalesInvoice.balance_due > 0.009,
        )
        .order_by(SalesInvoice.due_date)
    ).all()
    open_invs_dicts = [_serialize_invoice(i, session, include_children=False).model_dump() for i in open_invs]
    credit_entries = session.exec(
        select(CustomerCreditLedger)
        .where(CustomerCreditLedger.customer_id == customer_id)
        .order_by(desc(CustomerCreditLedger.entry_date), desc(CustomerCreditLedger.id))
    ).all()
    comp = get_company_fiscal_data(session)

    xlsx_bytes = build_customer_statement_xlsx(
        cust, kpis.model_dump(), open_invs_dicts, credit_entries, comp, latest_rate
    )
    fname = f"Estado_Cuenta_{_safe_filename(cust.legal_name, 26)}_{date.today().isoformat()}.xlsx"
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )
