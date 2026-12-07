from typing import Optional, List, Dict, Any
from datetime import datetime, date, timezone
from sqlmodel import SQLModel, Field, Relationship, Column, JSON
from sqlalchemy import String, DateTime, Text
from .base_models import BaseAuditModel


class Customer(BaseAuditModel, table=True):
    """
    Maestro de Clientes (Comercial, Fiscal y Bancario) — Providencia SNAT/2011/0071.
    """
    __tablename__: str = "customer"

    id: Optional[int] = Field(default=None, primary_key=True)

    # 1. Identificación y Datos Fiscales
    rif_prefix: str = Field(default="J", sa_column=Column(String(5), nullable=False))  # J, V, E, G, P
    rif_number: str = Field(sa_column=Column(String(30), nullable=False))
    rif: str = Field(sa_column=Column(String(40), unique=True, index=True, nullable=False))  # e.g. J-12345678-9
    legal_name: str = Field(sa_column=Column(String(250), index=True, nullable=False))
    trade_name: Optional[str] = Field(default=None, sa_column=Column(String(200)))
    fiscal_address: str = Field(sa_column=Column(Text, nullable=False))
    phone: Optional[str] = Field(default=None, sa_column=Column(String(60)))
    billing_email: Optional[str] = Field(default=None, sa_column=Column(String(150)))
    collections_email: Optional[str] = Field(default=None, sa_column=Column(String(150)))
    contact_person: Optional[str] = Field(default=None, sa_column=Column(String(150)))

    # 2. Perfil Tributario (Agente de Retención)
    iva_condition: str = Field(
        default="Contribuyente Ordinario",
        sa_column=Column(String(80), nullable=False),
    )  # "Contribuyente Ordinario" | "Contribuyente Especial / Ente Público"
    iva_retention_percentage: float = Field(default=0.0)  # 0, 75, 100
    applies_islr_retention: bool = Field(default=False)
    islr_retention_percentage: float = Field(default=0.0)  # 0, 1, 2, 3, 5

    # 3. Condiciones Comerciales y Control de Crédito
    payment_condition: str = Field(
        default="Contado",
        sa_column=Column(String(50), nullable=False),
    )  # "Contado" | "Crédito 7 días" | "Crédito 15 días" | "Crédito 30 días" | "Personalizado"
    credit_days: int = Field(default=0)
    credit_limit_usd: float = Field(default=0.0)
    credit_control_policy: str = Field(
        default="warn",
        sa_column=Column(String(20), nullable=False),
    )  # "warn" | "block"
    preferred_currency: str = Field(
        default="USD",
        sa_column=Column(String(10), nullable=False),
    )  # "USD" | "VES"

    # Saldo a Favor / Anticipos disponibles (mantenido en USD y VES según origen)
    credit_balance_usd: float = Field(default=0.0)
    credit_balance_ves: float = Field(default=0.0)

    notes: Optional[str] = Field(default=None, sa_column=Column(Text))
    is_active: bool = Field(default=True)

    bank_accounts: List["CustomerBankAccount"] = Relationship(
        back_populates="customer",
        sa_relationship_kwargs={"cascade": "all, delete-orphan"},
    )
    invoices: List["SalesInvoice"] = Relationship(back_populates="customer")
    credit_entries: List["CustomerCreditLedger"] = Relationship(
        back_populates="customer",
        sa_relationship_kwargs={"cascade": "all, delete-orphan"},
    )


class CustomerBankAccount(BaseAuditModel, table=True):
    """
    Cuentas bancarias / plataformas desde donde paga el cliente (relación 1 a muchos).
    """
    __tablename__: str = "customer_bank_account"

    id: Optional[int] = Field(default=None, primary_key=True)
    customer_id: int = Field(foreign_key="customer.id", index=True)
    customer: Optional[Customer] = Relationship(back_populates="bank_accounts")

    bank_platform: str = Field(sa_column=Column(String(100), nullable=False))
    account_identifier: str = Field(sa_column=Column(String(150), nullable=False))
    account_holder: str = Field(sa_column=Column(String(200), nullable=False))
    currency: str = Field(default="VES", sa_column=Column(String(10), nullable=False))
    notes: Optional[str] = Field(default=None, sa_column=Column(String(250)))


class SalesInvoice(BaseAuditModel, table=True):
    """
    Factura de Venta (Cuentas por Cobrar) con soporte multimoneda USD/VES,
    tasa BCV histórica de emisión, IVA (16%, 8%, Exento), IGTF 3% y control Kardex.
    """
    __tablename__: str = "sales_invoice"

    id: Optional[int] = Field(default=None, primary_key=True)
    invoice_number: str = Field(sa_column=Column(String(60), unique=True, index=True, nullable=False))
    control_number: Optional[str] = Field(default=None, sa_column=Column(String(60), index=True))

    customer_id: int = Field(foreign_key="customer.id", index=True)
    customer: Optional[Customer] = Relationship(back_populates="invoices")

    issue_date: date = Field(index=True)
    due_date: date = Field(index=True)
    dispatch_date: Optional[date] = Field(default=None)
    deduct_inventory: bool = Field(default=True)
    warehouse_id: Optional[int] = Field(default=None, foreign_key="warehouse.id")

    currency: str = Field(default="USD", sa_column=Column(String(10), nullable=False))  # USD | VES
    exchange_rate: float = Field(default=1.0)  # Tasa BCV del día de emisión

    # Desglose fiscal en moneda de emisión
    subtotal_exempt: float = Field(default=0.0)
    subtotal_taxable_16: float = Field(default=0.0)
    subtotal_taxable_8: float = Field(default=0.0)
    subtotal_taxable: float = Field(default=0.0)
    tax_amount: float = Field(default=0.0)

    apply_igtf: bool = Field(default=False)
    igtf_base_amount: float = Field(default=0.0)
    igtf_amount: float = Field(default=0.0)

    total_amount: float = Field(default=0.0)  # Total factura en moneda de emisión
    total_amount_ves: float = Field(default=0.0)  # Total en Bs. a tasa BCV de emisión
    total_amount_usd: float = Field(default=0.0)  # Total en USD a tasa BCV de emisión

    # Totales de liquidación acumulados (en moneda de emisión)
    amount_collected: float = Field(default=0.0)  # Ingresos en banco/caja + anticipos aplicados
    iva_retained: float = Field(default=0.0)
    islr_retained: float = Field(default=0.0)
    credit_applied: float = Field(default=0.0)
    exchange_diff_ves: float = Field(default=0.0)  # + Ganancia cambiaria Bs., - Pérdida cambiaria Bs.
    balance_due: float = Field(default=0.0)

    # Retenciones esperadas según perfil del cliente al emitir
    expected_iva_retention: float = Field(default=0.0)
    expected_islr_retention: float = Field(default=0.0)

    # Estado: Pendiente | Cobrada Parcialmente | Vencida | Cobrada | Anulada
    status: str = Field(default="Pendiente", sa_column=Column(String(40), index=True, nullable=False))
    void_reason: Optional[str] = Field(default=None, sa_column=Column(Text))
    voided_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime(timezone=True)))
    concept: Optional[str] = Field(default=None, sa_column=Column(String(250)))
    notes: Optional[str] = Field(default=None, sa_column=Column(Text))

    # Trazabilidad bidireccional con Servicios (Catering y Eventos)
    source_type: str = Field(default="manual", sa_column=Column(String(30), index=True, nullable=False))  # manual | service
    service_event_ids: Optional[List[int]] = Field(default=None, sa_column=Column(JSON))
    service_reference_data: Optional[Dict[str, Any]] = Field(default=None, sa_column=Column(JSON))

    items: List["SalesInvoiceItem"] = Relationship(
        back_populates="invoice",
        sa_relationship_kwargs={"cascade": "all, delete-orphan"},
    )
    receipts: List["SalesReceipt"] = Relationship(
        back_populates="invoice",
        sa_relationship_kwargs={"cascade": "all, delete-orphan"},
    )


class SalesInvoiceItem(BaseAuditModel, table=True):
    """
    Líneas de la Factura de Venta (producto del inventario o servicio).
    """
    __tablename__: str = "sales_invoice_item"

    id: Optional[int] = Field(default=None, primary_key=True)
    invoice_id: int = Field(foreign_key="sales_invoice.id", index=True)
    invoice: Optional[SalesInvoice] = Relationship(back_populates="items")

    item_type: str = Field(default="service", sa_column=Column(String(20), nullable=False))  # product | service
    product_id: Optional[int] = Field(default=None, foreign_key="product.id")
    description: str = Field(sa_column=Column(String(300), nullable=False))
    quantity: float = Field(default=1.0)
    unit_price: float = Field(default=0.0)
    tax_percentage: float = Field(default=16.0)  # 16, 8, 0
    subtotal: float = Field(default=0.0)
    tax_amount: float = Field(default=0.0)
    total: float = Field(default=0.0)
    inventory_movement_id: Optional[int] = Field(default=None, foreign_key="inventory_movement.id")


class SalesReceiptBatch(BaseAuditModel, table=True):
    """
    Recibo de Cobro Maestro Consolidado (RC-AAAAMM-XXXXX) — relación 1-a-Muchos.
    Un único ingreso bancario/caja aplicado a 1 o N facturas del mismo cliente,
    con retenciones individuales por factura, diferencial cambiario y saldo a favor.
    """
    __tablename__: str = "sales_receipt_batch"

    id: Optional[int] = Field(default=None, primary_key=True)
    receipt_number: str = Field(sa_column=Column(String(40), unique=True, index=True, nullable=False))
    customer_id: int = Field(foreign_key="customer.id", index=True)

    payment_date: date = Field(index=True)
    destination_account: str = Field(sa_column=Column(String(150), nullable=False))
    payment_method: str = Field(sa_column=Column(String(80), nullable=False))
    reference_number: Optional[str] = Field(default=None, sa_column=Column(String(120)))

    # Monto total único recibido en banco/caja
    payment_currency: str = Field(default="VES", sa_column=Column(String(10), nullable=False))  # VES | USD
    exchange_rate: float = Field(default=1.0)
    total_amount_received: float = Field(default=0.0)
    total_amount_received_ves: float = Field(default=0.0)
    total_amount_received_usd: float = Field(default=0.0)

    # Totales consolidados de aplicación del lote
    total_applied_usd: float = Field(default=0.0)
    total_applied_ves: float = Field(default=0.0)
    credit_balance_used_usd: float = Field(default=0.0)
    credit_balance_used_ves: float = Field(default=0.0)
    total_iva_retention_usd: float = Field(default=0.0)
    total_islr_retention_usd: float = Field(default=0.0)
    total_exchange_diff_ves: float = Field(default=0.0)

    overpayment_amount: float = Field(default=0.0)
    overpayment_usd: float = Field(default=0.0)
    overpayment_ves: float = Field(default=0.0)

    proof_image_url: Optional[str] = Field(default=None)
    observations: Optional[str] = Field(default=None, sa_column=Column(Text))
    timestamp: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        sa_column=Column(DateTime(timezone=True)),
    )

    applications: List["SalesReceipt"] = Relationship(back_populates="batch")


class SalesReceipt(BaseAuditModel, table=True):
    """
    Recibo de Cobro / Aplicación por Factura (RC-AAAAMM-XXXXX) con ingreso bancario/caja,
    retenciones recibidas (IVA SENIAT 14 dígitos + ISLR),
    diferencial cambiario automático y excedente a Saldo a Favor.
    Puede pertenecer a un Recibo Maestro Consolidado (batch_id).
    """
    __tablename__: str = "sales_receipt"

    id: Optional[int] = Field(default=None, primary_key=True)
    receipt_number: str = Field(sa_column=Column(String(40), unique=True, index=True, nullable=False))
    batch_id: Optional[int] = Field(default=None, foreign_key="sales_receipt_batch.id", index=True)
    batch: Optional[SalesReceiptBatch] = Relationship(back_populates="applications")

    invoice_id: int = Field(foreign_key="sales_invoice.id", index=True)
    invoice: Optional[SalesInvoice] = Relationship(back_populates="receipts")
    customer_id: int = Field(foreign_key="customer.id", index=True)

    payment_date: date = Field(index=True)
    destination_account: str = Field(sa_column=Column(String(150), nullable=False))
    payment_method: str = Field(sa_column=Column(String(80), nullable=False))
    reference_number: Optional[str] = Field(default=None, sa_column=Column(String(120)))

    # Montos del ingreso en banco / caja
    payment_currency: str = Field(default="VES", sa_column=Column(String(10), nullable=False))  # VES | USD
    exchange_rate: float = Field(default=1.0)  # Tasa BCV del día del cobro
    amount_received: float = Field(default=0.0)  # Monto efectivo en payment_currency
    amount_received_ves: float = Field(default=0.0)
    amount_received_usd: float = Field(default=0.0)

    # Aplicación a factura (en moneda de la factura)
    amount_applied_to_invoice: float = Field(default=0.0)
    credit_balance_used: float = Field(default=0.0)  # Anticipo/Saldo a favor del cliente descontado (en moneda de la factura)
    igtf_collected: float = Field(default=0.0)

    # Retenciones aplicadas por el cliente (en moneda de la factura)
    iva_retention_amount: float = Field(default=0.0)
    iva_retention_pct: float = Field(default=0.0)
    iva_retention_number: Optional[str] = Field(default=None, sa_column=Column(String(30), index=True))
    iva_retention_proof_url: Optional[str] = Field(default=None)

    islr_retention_amount: float = Field(default=0.0)
    islr_retention_pct: float = Field(default=0.0)
    islr_retention_number: Optional[str] = Field(default=None, sa_column=Column(String(40)))
    islr_retention_proof_url: Optional[str] = Field(default=None)

    # Motor de Diferencial Cambiario y Excedentes
    exchange_diff_ves: float = Field(default=0.0)  # + Ganancia cambiaria, - Pérdida cambiaria (en Bs.)
    overpayment_amount: float = Field(default=0.0)  # Excedente en moneda de pago acreditado a Saldo a Favor
    overpayment_usd: float = Field(default=0.0)
    overpayment_ves: float = Field(default=0.0)
    invoice_balance_before: float = Field(default=0.0)
    invoice_balance_after: float = Field(default=0.0)

    proof_image_url: Optional[str] = Field(default=None)
    observations: Optional[str] = Field(default=None, sa_column=Column(Text))
    timestamp: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        sa_column=Column(DateTime(timezone=True)),
    )


class CustomerCreditLedger(BaseAuditModel, table=True):
    """
    Libro de Saldo a Favor / Anticipos del Cliente.
    Registra acreditaciones por excedentes de pago y consumos aplicados a facturas.
    """
    __tablename__: str = "customer_credit_ledger"

    id: Optional[int] = Field(default=None, primary_key=True)
    customer_id: int = Field(foreign_key="customer.id", index=True)
    customer: Optional[Customer] = Relationship(back_populates="credit_entries")

    entry_type: str = Field(sa_column=Column(String(20), nullable=False))  # CREDIT | DEBIT
    currency: str = Field(default="USD", sa_column=Column(String(10), nullable=False))
    amount: float = Field(default=0.0)  # Signed positive value in currency
    amount_usd: float = Field(default=0.0)
    amount_ves: float = Field(default=0.0)
    exchange_rate: float = Field(default=1.0)
    receipt_id: Optional[int] = Field(default=None, foreign_key="sales_receipt.id")
    batch_id: Optional[int] = Field(default=None, foreign_key="sales_receipt_batch.id")
    invoice_id: Optional[int] = Field(default=None, foreign_key="sales_invoice.id")
    description: str = Field(sa_column=Column(String(300), nullable=False))
    entry_date: date = Field(default_factory=date.today)
