from typing import Optional, List, Dict, Any
from datetime import date, datetime
from pydantic import BaseModel, Field, field_serializer, field_validator
from ..utils.s3 import normalize_asset_url, sign_asset_url


# --- Customer Bank Accounts ---
class CustomerBankAccountIn(BaseModel):
    id: Optional[int] = None
    bank_platform: str
    account_identifier: str
    account_holder: str
    currency: str = "VES"
    notes: Optional[str] = None


class CustomerBankAccountRead(BaseModel):
    id: int
    customer_id: int
    bank_platform: str
    account_identifier: str
    account_holder: str
    currency: str
    notes: Optional[str] = None

    class Config:
        from_attributes = True


# --- Customer ---
class CustomerCreate(BaseModel):
    rif_prefix: str = "J"
    rif_number: str
    legal_name: str
    trade_name: Optional[str] = None
    fiscal_address: str
    phone: Optional[str] = None
    billing_email: Optional[str] = None
    collections_email: Optional[str] = None
    contact_person: Optional[str] = None

    iva_condition: str = "Contribuyente Ordinario"
    iva_retention_percentage: float = 0.0
    applies_islr_retention: bool = False
    islr_retention_percentage: float = 0.0

    payment_condition: str = "Contado"
    credit_days: int = 0
    credit_limit_usd: float = 0.0
    credit_control_policy: str = "warn"
    preferred_currency: str = "USD"

    notes: Optional[str] = None
    is_active: bool = True
    bank_accounts: List[CustomerBankAccountIn] = Field(default_factory=list)


class CustomerUpdate(BaseModel):
    rif_prefix: Optional[str] = None
    rif_number: Optional[str] = None
    legal_name: Optional[str] = None
    trade_name: Optional[str] = None
    fiscal_address: Optional[str] = None
    phone: Optional[str] = None
    billing_email: Optional[str] = None
    collections_email: Optional[str] = None
    contact_person: Optional[str] = None

    iva_condition: Optional[str] = None
    iva_retention_percentage: Optional[float] = None
    applies_islr_retention: Optional[bool] = None
    islr_retention_percentage: Optional[float] = None

    payment_condition: Optional[str] = None
    credit_days: Optional[int] = None
    credit_limit_usd: Optional[float] = None
    credit_control_policy: Optional[str] = None
    preferred_currency: Optional[str] = None

    notes: Optional[str] = None
    is_active: Optional[bool] = None
    bank_accounts: Optional[List[CustomerBankAccountIn]] = None


class CustomerKPIs(BaseModel):
    credit_limit_usd: float = 0.0
    available_credit_usd: float = 0.0
    total_receivable_usd: float = 0.0
    total_receivable_ves: float = 0.0
    overdue_balance_usd: float = 0.0
    overdue_balance_ves: float = 0.0
    overdue_invoices_count: int = 0
    credit_balance_usd: float = 0.0
    credit_balance_ves: float = 0.0
    pending_retentions_usd: float = 0.0
    pending_retentions_ves: float = 0.0
    open_invoices_count: int = 0
    aging_current_usd: float = 0.0
    aging_0_15_usd: float = 0.0
    aging_16_30_usd: float = 0.0
    aging_over_30_usd: float = 0.0


class CustomerRead(BaseModel):
    id: int
    rif_prefix: str
    rif_number: str
    rif: str
    legal_name: str
    trade_name: Optional[str] = None
    fiscal_address: str
    phone: Optional[str] = None
    billing_email: Optional[str] = None
    collections_email: Optional[str] = None
    contact_person: Optional[str] = None

    iva_condition: str
    iva_retention_percentage: float
    applies_islr_retention: bool
    islr_retention_percentage: float

    payment_condition: str
    credit_days: int
    credit_limit_usd: float
    credit_control_policy: str
    preferred_currency: str

    credit_balance_usd: float = 0.0
    credit_balance_ves: float = 0.0

    notes: Optional[str] = None
    is_active: bool
    bank_accounts: List[CustomerBankAccountRead] = Field(default_factory=list)
    kpis: Optional[CustomerKPIs] = None

    class Config:
        from_attributes = True


# --- Sales Invoice ---
class SalesInvoiceItemIn(BaseModel):
    item_type: str = "service"  # product | service
    product_id: Optional[int] = None
    description: str
    quantity: float = 1.0
    unit_price: float = 0.0
    tax_percentage: float = 16.0  # 16 | 8 | 0


class SalesInvoiceItemRead(BaseModel):
    id: int
    invoice_id: int
    item_type: str
    product_id: Optional[int] = None
    product_sku: Optional[str] = None
    description: str
    quantity: float
    unit_price: float
    tax_percentage: float
    subtotal: float
    tax_amount: float
    total: float
    inventory_movement_id: Optional[int] = None

    class Config:
        from_attributes = True


class SalesInvoiceCreate(BaseModel):
    customer_id: int
    invoice_number: Optional[str] = None
    control_number: Optional[str] = None
    issue_date: date
    due_date: Optional[date] = None
    dispatch_date: Optional[date] = None
    deduct_inventory: bool = True
    warehouse_id: Optional[int] = None
    currency: str = "USD"
    exchange_rate: float
    apply_igtf: bool = False
    igtf_base_amount: Optional[float] = None
    concept: Optional[str] = None
    notes: Optional[str] = None
    items: List[SalesInvoiceItemIn] = Field(default_factory=list)


class SalesInvoiceUpdate(BaseModel):
    customer_id: int
    invoice_number: Optional[str] = None
    control_number: Optional[str] = None
    issue_date: date
    due_date: Optional[date] = None
    dispatch_date: Optional[date] = None
    deduct_inventory: bool = True
    warehouse_id: Optional[int] = None
    currency: str = "USD"
    exchange_rate: float
    apply_igtf: bool = False
    igtf_base_amount: Optional[float] = None
    concept: Optional[str] = None
    notes: Optional[str] = None
    items: List[SalesInvoiceItemIn] = Field(default_factory=list)


class SalesInvoiceVoidRequest(BaseModel):
    reason: str = "Anulación solicitada por usuario"


class SalesReceiptLink(BaseModel):
    receipt_id: int
    batch_id: Optional[int] = None
    receipt_number: str
    invoice_count: int = 1
    payment_date: Optional[date] = None


class SalesReceiptRead(BaseModel):
    id: int
    receipt_number: str
    batch_id: Optional[int] = None
    batch_receipt_number: Optional[str] = None
    batch_invoice_count: int = 1
    invoice_id: int
    customer_id: int
    payment_date: date
    destination_account: str
    payment_method: str
    reference_number: Optional[str] = None
    payment_currency: str
    exchange_rate: float
    amount_received: float
    amount_received_ves: float
    amount_received_usd: float
    amount_applied_to_invoice: float
    credit_balance_used: float
    igtf_collected: float
    iva_retention_amount: float
    iva_retention_pct: float
    iva_retention_number: Optional[str] = None
    iva_retention_proof_url: Optional[str] = None
    islr_retention_amount: float
    islr_retention_pct: float
    islr_retention_number: Optional[str] = None
    islr_retention_proof_url: Optional[str] = None
    exchange_diff_ves: float
    overpayment_amount: float
    overpayment_usd: float
    overpayment_ves: float
    invoice_balance_before: float
    invoice_balance_after: float
    proof_image_url: Optional[str] = None
    observations: Optional[str] = None
    timestamp: datetime

    class Config:
        from_attributes = True

    @field_serializer("proof_image_url", "iva_retention_proof_url", "islr_retention_proof_url")
    def _sign_receipt_urls(self, v: Optional[str]) -> Optional[str]:
        return sign_asset_url(v)


class SalesInvoiceRead(BaseModel):
    id: int
    invoice_number: str
    control_number: Optional[str] = None
    customer_id: int
    customer_name: Optional[str] = None
    customer_rif: Optional[str] = None
    customer_iva_condition: Optional[str] = None
    customer_iva_retention_pct: Optional[float] = None
    customer_applies_islr: Optional[bool] = None
    customer_islr_pct: Optional[float] = None
    customer_credit_balance_usd: Optional[float] = None
    customer_credit_balance_ves: Optional[float] = None
    issue_date: date
    due_date: date
    dispatch_date: Optional[date] = None
    deduct_inventory: bool
    warehouse_id: Optional[int] = None
    currency: str
    exchange_rate: float
    subtotal_exempt: float
    subtotal_taxable_16: float
    subtotal_taxable_8: float
    subtotal_taxable: float
    tax_amount: float
    apply_igtf: bool
    igtf_base_amount: float
    igtf_amount: float
    total_amount: float
    total_amount_ves: float
    total_amount_usd: float
    amount_collected: float
    iva_retained: float
    islr_retained: float
    credit_applied: float
    exchange_diff_ves: float
    balance_due: float
    expected_iva_retention: float
    expected_islr_retention: float
    days_overdue: int = 0
    status: str
    void_reason: Optional[str] = None
    concept: Optional[str] = None
    notes: Optional[str] = None
    source_type: str = "manual"
    service_event_ids: Optional[List[int]] = None
    service_reference_data: Optional[Dict[str, Any]] = None
    items: List[SalesInvoiceItemRead] = Field(default_factory=list)
    receipts: List[SalesReceiptRead] = Field(default_factory=list)
    receipt_links: List[SalesReceiptLink] = Field(default_factory=list)

    class Config:
        from_attributes = True


# --- Sales Receipt Create ---
class SalesReceiptCreate(BaseModel):
    payment_date: date
    destination_account: str
    payment_method: str
    reference_number: Optional[str] = None
    payment_currency: str = "VES"  # VES | USD
    exchange_rate: float
    amount_received: float = 0.0
    credit_balance_used: float = 0.0  # in invoice currency
    apply_igtf: bool = False
    igtf_collected: float = 0.0

    iva_retention_amount: float = 0.0
    iva_retention_pct: float = 0.0
    iva_retention_number: Optional[str] = None
    iva_retention_proof_url: Optional[str] = None

    islr_retention_amount: float = 0.0
    islr_retention_pct: float = 0.0
    islr_retention_number: Optional[str] = None
    islr_retention_proof_url: Optional[str] = None

    # Allow explicit override if needed, otherwise auto-engine decides cleanly
    treat_rate_diff_as_exchange_diff: bool = True
    proof_image_url: Optional[str] = None
    observations: Optional[str] = None

    @field_validator("proof_image_url", "iva_retention_proof_url", "islr_retention_proof_url", mode="before")
    @classmethod
    def _clean_receipt_create_urls(cls, v):
        return normalize_asset_url(v) if isinstance(v, str) else v


# --- Master Consolidated Receipt Batch (1-to-Many Cobro Múltiple) ---
class SalesReceiptBatchInvoiceIn(BaseModel):
    invoice_id: int
    amount_applied: float = 0.0  # Monto abonado a la factura (en moneda de la factura, neto de retenciones)
    iva_retention_amount: float = 0.0
    iva_retention_pct: float = 0.0
    iva_retention_number: Optional[str] = None
    iva_retention_proof_url: Optional[str] = None
    islr_retention_amount: float = 0.0
    islr_retention_pct: float = 0.0
    islr_retention_number: Optional[str] = None
    islr_retention_proof_url: Optional[str] = None

    @field_validator("iva_retention_proof_url", "islr_retention_proof_url", mode="before")
    @classmethod
    def _clean_batch_inv_urls(cls, v):
        return normalize_asset_url(v) if isinstance(v, str) else v


class SalesReceiptBatchCreate(BaseModel):
    customer_id: int
    payment_date: date
    destination_account: str
    payment_method: str
    reference_number: Optional[str] = None
    payment_currency: str = "VES"  # VES | USD
    exchange_rate: float
    amount_received: float = 0.0
    credit_balance_used: float = 0.0  # En USD (o moneda de pago)
    apply_igtf: bool = False
    igtf_collected: float = 0.0
    treat_rate_diff_as_exchange_diff: bool = True
    proof_image_url: Optional[str] = None
    observations: Optional[str] = None
    applications: List[SalesReceiptBatchInvoiceIn] = Field(default_factory=list)

    @field_validator("proof_image_url", mode="before")
    @classmethod
    def _clean_batch_proof_url(cls, v):
        return normalize_asset_url(v) if isinstance(v, str) else v


class SalesReceiptBatchApplicationRead(BaseModel):
    receipt_id: int
    invoice_id: int
    invoice_number: str
    issue_date: Optional[date] = None
    invoice_currency: str = "USD"
    invoice_total: float = 0.0
    invoice_exchange_rate: float = 1.0
    invoice_balance_before: float = 0.0
    iva_retention_amount: float = 0.0
    iva_retention_pct: float = 0.0
    iva_retention_number: Optional[str] = None
    iva_retention_proof_url: Optional[str] = None
    islr_retention_amount: float = 0.0
    islr_retention_pct: float = 0.0
    islr_retention_number: Optional[str] = None
    islr_retention_proof_url: Optional[str] = None
    credit_balance_used: float = 0.0
    amount_applied_to_invoice: float = 0.0
    exchange_diff_ves: float = 0.0
    invoice_balance_after: float = 0.0

    @field_serializer("iva_retention_proof_url", "islr_retention_proof_url")
    def _sign_batch_app_urls(self, v: Optional[str]) -> Optional[str]:
        return sign_asset_url(v)


class SalesReceiptBatchRead(BaseModel):
    id: int
    receipt_number: str
    customer_id: int
    customer_name: Optional[str] = None
    customer_rif: Optional[str] = None
    payment_date: date
    destination_account: str
    payment_method: str
    reference_number: Optional[str] = None
    payment_currency: str
    exchange_rate: float
    total_amount_received: float
    total_amount_received_ves: float
    total_amount_received_usd: float
    total_applied_usd: float
    total_applied_ves: float
    credit_balance_used_usd: float
    credit_balance_used_ves: float
    total_iva_retention_usd: float
    total_islr_retention_usd: float
    total_exchange_diff_ves: float
    overpayment_amount: float
    overpayment_usd: float
    overpayment_ves: float
    proof_image_url: Optional[str] = None
    observations: Optional[str] = None
    timestamp: datetime
    applications: List[SalesReceiptBatchApplicationRead] = Field(default_factory=list)

    @field_serializer("proof_image_url")
    def _sign_batch_proof_url(self, v: Optional[str]) -> Optional[str]:
        return sign_asset_url(v)


# --- Correlatives Config ---
class ReceivablesCorrelativeConfig(BaseModel):
    invoice_prefix: str = "FAC-"
    invoice_last_correlative: int = 0
    invoice_padding: int = 6
    control_prefix: str = "00-"
    control_last_correlative: int = 0
    control_padding: int = 6
    receipt_last_correlative: int = 0
    next_invoice_preview: Optional[str] = None
    next_control_preview: Optional[str] = None
    next_receipt_preview: Optional[str] = None


class ReceivablesCorrelativeUpdate(BaseModel):
    invoice_prefix: Optional[str] = None
    invoice_last_correlative: Optional[int] = None
    invoice_padding: Optional[int] = None
    control_prefix: Optional[str] = None
    control_last_correlative: Optional[int] = None
    control_padding: Optional[int] = None
    receipt_last_correlative: Optional[int] = None


class CustomerCreditCheckResponse(BaseModel):
    customer_id: int
    customer_name: str
    credit_limit_usd: float
    current_balance_usd: float
    available_credit_usd: float
    overdue_balance_usd: float
    overdue_invoices_count: int
    credit_control_policy: str
    credit_days: int
    payment_condition: str
    exceeds_limit: bool
    has_overdue: bool
    blocked: bool
    warnings: List[str] = Field(default_factory=list)


# --- Service -> Sales Invoice Conversion ---
class ConvertServicesToInvoiceRequest(BaseModel):
    service_event_ids: List[int]
    detail_ids: Optional[List[int]] = None  # For partial multiservicio billing
    customer_id: Optional[int] = None  # Links customer if service didn't have customer_id yet
    confirm_execution: bool = False  # Allows 1-step confirm execution + invoice when Abierto
    billing_detail_mode: str = "summary"  # "summary" (1 línea por servicio para Forma Libre) | "detailed" (ítem por ítem)
    cost_center_reference: Optional[str] = None  # Centro de Costo / Referencia General editable
    invoice_number: Optional[str] = None
    control_number: Optional[str] = None
    issue_date: date
    due_date: Optional[date] = None
    currency: str = "USD"  # USD | VES
    exchange_rate: float
    iva_percentage: Optional[float] = None  # 16 | 8 | 0 (defaults to service's iva_percentage or 16)
    apply_igtf: bool = False
    deduct_inventory: bool = False
    warehouse_id: Optional[int] = None
    concept: Optional[str] = None
    administrative_note: Optional[str] = None

