from pydantic import BaseModel, Field, field_serializer, field_validator
from typing import Optional, List
from datetime import datetime
from ..models.inventory_models import MovementType, MovementSource
from ..utils.s3 import normalize_asset_url, sign_asset_url

# --- Base Schemas ---
class CategoryBase(BaseModel):
    name: str
    parent_id: Optional[int] = None
    is_active: bool = True

class UnitBase(BaseModel):
    name: str
    is_active: bool = True

class WarehouseBase(BaseModel):
    name: str
    location: Optional[str] = None
    is_active: bool = True

class ProductTypeBase(BaseModel):
    name: str
    description: Optional[str] = None
    is_active: bool = True

class MovementReasonBase(BaseModel):
    name: str
    type: MovementType
    description: Optional[str] = None
    is_active: bool = True

class IslrRetentionConceptBase(BaseModel):
    code: str
    description: str
    retention_percentage: float = 0.0
    sustraendo: float = 0.0
    is_active: bool = True

class IslrRetentionConceptCreate(IslrRetentionConceptBase):
    pass

class IslrRetentionConceptUpdate(BaseModel):
    code: Optional[str] = None
    description: Optional[str] = None
    retention_percentage: Optional[float] = None
    sustraendo: Optional[float] = None
    is_active: Optional[bool] = None

class IslrRetentionConceptRead(IslrRetentionConceptBase):
    id: int
    class Config:
        from_attributes = True

class ProviderBase(BaseModel):
    name: str
    ruc: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None
    contact_person: Optional[str] = None
    category: Optional[str] = None
    
    # Financial/Bank Data
    bank_name: Optional[str] = None
    account_number: Optional[str] = None
    account_type: Optional[str] = None
    
    # Credit Terms
    credit_days: int = 0
    credit_limit: float = 0.0

    # Tax / Retention Classification (SENIAT)
    islr_concept_id: Optional[int] = None
    iva_retention_percentage: float = 0.0
    
    # Compliance Docs
    ruc_doc_url: Optional[str] = None
    sanitary_cert_url: Optional[str] = None
    
    is_active: bool = True

    @field_validator("ruc_doc_url", "sanitary_cert_url", mode="before")
    @classmethod
    def _clean_provider_urls(cls, v):
        return normalize_asset_url(v) if isinstance(v, str) else v

class ProductBase(BaseModel):
    sku: str
    name: str
    description: Optional[str] = None
    barcode: Optional[str] = None
    category_id: Optional[int] = None
    unit_id: Optional[int] = None
    main_warehouse_id: Optional[int] = None
    product_type_id: Optional[int] = None
    cost_price: float = 0.0
    selling_price: float = 0.0
    min_stock: float = 0.0
    critical_stock: float = 0.0
    control_lots: bool = False
    is_tax_exempt: bool = False
    image_url: Optional[str] = None
    is_active: bool = True

class MovementBase(BaseModel):
    product_id: int
    type: MovementType
    source: str
    reason_id: Optional[int] = None
    quantity: float
    warehouse_id: Optional[int] = None
    provider_id: Optional[int] = None
    tax_percentage: float = 16.0
    observations: Optional[str] = None
    lot_number: Optional[str] = None
    expiration_date: Optional[datetime] = None

# --- Create Schemas ---
class CategoryCreate(CategoryBase):
    pass

class UnitCreate(UnitBase):
    pass

class WarehouseCreate(WarehouseBase):
    pass

class ProviderCreate(ProviderBase):
    pass

class ProductTypeCreate(ProductTypeBase):
    pass

class MovementReasonCreate(MovementReasonBase):
    pass

class ProductCreate(ProductBase):
    pass

class MovementCreate(MovementBase):
    pass

# --- Read Schemas (Response) ---
class CategoryRead(CategoryBase):
    id: int
    parent: Optional["CategoryReadShort"] = None
    class Config:
        from_attributes = True

class CategoryReadShort(BaseModel):
    id: int
    name: str
    class Config:
        from_attributes = True

class UnitRead(UnitBase):
    id: int
    class Config:
        from_attributes = True

class WarehouseRead(WarehouseBase):
    id: int
    class Config:
        from_attributes = True

class ProviderDocumentRead(BaseModel):
    id: int
    name: str
    file_path: str
    file_type: Optional[str] = None
    timestamp: datetime
    class Config:
        from_attributes = True

    @field_serializer("file_path")
    def _sign_file_path(self, v: str) -> str:
        return sign_asset_url(v) or v

class ProviderRead(ProviderBase):
    id: int
    islr_concept: Optional[IslrRetentionConceptRead] = None
    documents: List[ProviderDocumentRead] = []
    class Config:
        from_attributes = True

    @field_serializer("ruc_doc_url", "sanitary_cert_url")
    def _sign_provider_urls(self, v: Optional[str]) -> Optional[str]:
        return sign_asset_url(v)

class ProductTypeRead(ProductTypeBase):
    id: int
    class Config:
        from_attributes = True

class MovementReasonRead(MovementReasonBase):
    id: int
    class Config:
        from_attributes = True

class ProductRead(ProductBase):
    id: int
    category: Optional[CategoryRead] = None
    unit: Optional[UnitRead] = None
    type_rel: Optional[ProductTypeRead] = None
    current_stock: float = 0.0 # Calculated
    class Config:
        from_attributes = True

class BulkProductCreateItem(BaseModel):
    client_key: str
    sku: str
    name: str
    cost_price: float = 0.0
    selling_price: float = 0.0
    category_id: Optional[int] = None
    unit_id: Optional[int] = None
    main_warehouse_id: Optional[int] = None
    min_stock: float = 5.0
    critical_stock: float = 2.0
    is_tax_exempt: bool = False

class BulkProductCreateRequest(BaseModel):
    items: List[BulkProductCreateItem]

class BulkProductResultItem(BaseModel):
    client_key: str
    created: bool
    product: ProductRead

class BulkProductCreateResponse(BaseModel):
    created_count: int
    reused_count: int
    results: List[BulkProductResultItem]

class MovementRead(MovementBase):
    id: int
    timestamp: datetime
    multiplier: int
    cost_at_time: float
    total_cost: float = 0.0
    product_name: Optional[str] = None
    product_sku: Optional[str] = None
    product_barcode: Optional[str] = None
    product_category_id: Optional[int] = None
    product_category_name: Optional[str] = None
    product_is_tax_exempt: Optional[bool] = None
    warehouse_name: Optional[str] = None
    user_name: Optional[str] = None
    reason: Optional[MovementReasonRead] = None
    class Config:
        from_attributes = True

# --- Purchase Schemas ---
class PurchaseItemCreate(BaseModel):
    product_id: int
    warehouse_id: int
    quantity: float
    cost_price: float
    tax_percentage: float = 16.0
    lot_number: Optional[str] = None
    expiration_date: Optional[datetime] = None
    # Optional metadata from AI invoice scan for alias learning
    provider_code: Optional[str] = None
    provider_description: Optional[str] = None
    pack_factor: Optional[float] = 1.0

class PurchaseCreate(BaseModel):
    invoice_date: datetime
    invoice_number: str
    control_number: Optional[str] = None
    document_type: str = "Factura"
    provider_id: int
    currency: str = "USD"
    exchange_rate: Optional[float] = None
    islr_retention: float = 0.0
    iva_retention: float = 0.0
    iva_retention_percentage: Optional[float] = None
    invoice_image_url: Optional[str] = None
    retention_proof_url: Optional[str] = None
    notes: Optional[str] = None
    items: List[PurchaseItemCreate]

    @field_validator("invoice_image_url", "retention_proof_url", mode="before")
    @classmethod
    def _clean_purchase_create_urls(cls, v):
        return normalize_asset_url(v) if isinstance(v, str) else v

class ExpenseItemSchema(BaseModel):
    description: str
    quantity: float = 1.0
    unit_price: float = 0.0
    discount: float = 0.0
    tax_percentage: float = 16.0
    applies_islr: Optional[bool] = False
    total: float = 0.0

class ExpensePurchaseCreate(BaseModel):
    invoice_date: datetime
    invoice_number: str
    control_number: Optional[str] = None
    document_type: str = "Factura"
    provider_id: int
    expense_category: str = "Otros Gastos"
    currency: str = "USD" # USD | VES (original invoice currency)
    exchange_rate: Optional[float] = None
    subtotal_exempt: float = 0.0
    subtotal_taxable: float = 0.0
    tax_amount: float = 0.0
    islr_retention: float = 0.0
    iva_retention: float = 0.0
    iva_retention_percentage: Optional[float] = None
    total_amount: float = 0.0 # Net payable amount in USD (used for accounts payable & KPIs)
    original_amount: Optional[float] = None # Net payable amount in original currency (e.g., VES)
    invoice_image_url: Optional[str] = None
    retention_proof_url: Optional[str] = None
    expense_items: List[ExpenseItemSchema] = []
    notes: Optional[str] = None
    mark_as_paid: bool = False
    payment_method: Optional[str] = "Transferencia"
    payment_reference: Optional[str] = None

    @field_validator("invoice_image_url", "retention_proof_url", mode="before")
    @classmethod
    def _clean_expense_create_urls(cls, v):
        return normalize_asset_url(v) if isinstance(v, str) else v

# --- AI Invoice Parsing Schemas ---
class ParsedInvoiceItem(BaseModel):
    provider_code: Optional[str] = None
    raw_description: str
    section_category: Optional[str] = None
    delivery_date: Optional[str] = None
    raw_uom: Optional[str] = None
    units_per_pack: int = 1
    quantity: float = 0.0
    unit_cost: float = 0.0
    discount_percentage: float = 0.0
    discount_amount: float = 0.0
    tax_percentage: float = 16.0
    is_exempt: bool = False
    line_net_total: float = 0.0
    matched_product_id: Optional[int] = None
    matched_product_name: Optional[str] = None
    matched_product_sku: Optional[str] = None
    matched_product_is_tax_exempt: Optional[bool] = None
    match_confidence: str = "unmatched" # exact | high | medium | unmatched
    match_reason: Optional[str] = None
    suggested_pack_factor: float = 1.0
    warning: Optional[str] = None

class ParsedInvoiceResponse(BaseModel):
    document_type: str = "Factura"
    suggested_purchase_type: str = "Inventario" # Inventario | Gasto / Servicio
    suggested_expense_category: Optional[str] = None
    invoice_date: Optional[str] = None # YYYY-MM-DD
    invoice_number: Optional[str] = None
    control_number: Optional[str] = None
    currency: str = "USD" # USD | VES
    detected_exchange_rate: Optional[float] = None
    bcv_exchange_rate: Optional[float] = None
    extracted_usd_equivalent: Optional[float] = None
    provider_name: Optional[str] = None
    provider_ruc: Optional[str] = None
    provider_address: Optional[str] = None
    matched_provider_id: Optional[int] = None
    matched_provider_name: Optional[str] = None
    provider_match_confidence: str = "unmatched" # exact | high | medium | unmatched
    extracted_subtotal: Optional[float] = None
    extracted_exempt: Optional[float] = None
    extracted_taxable: Optional[float] = None
    extracted_discount: Optional[float] = None
    extracted_tax: Optional[float] = None
    extracted_islr_retention: Optional[float] = None
    extracted_iva_retention: Optional[float] = None
    extracted_total: Optional[float] = None
    extracted_net_to_pay: Optional[float] = None
    is_cash_payment: bool = False
    suggested_payment_method: Optional[str] = None
    invoice_image_url: Optional[str] = None
    total_pdf_pages: Optional[int] = None
    parsed_page_range: Optional[str] = None
    items: List[ParsedInvoiceItem] = []
    warnings: List[str] = []

    @field_serializer("invoice_image_url")
    def _sign_parsed_invoice_url(self, v: Optional[str]) -> Optional[str]:
        return sign_asset_url(v)

class PurchaseUpdate(BaseModel):
    invoice_number: Optional[str] = None
    control_number: Optional[str] = None
    document_type: Optional[str] = "Factura"
    invoice_date: Optional[datetime] = None

class PurchaseFullUpdate(BaseModel):
    invoice_date: datetime
    invoice_number: str
    control_number: Optional[str] = None
    document_type: str = "Factura"
    provider_id: int
    currency: str = "USD"
    exchange_rate: Optional[float] = None
    invoice_image_url: Optional[str] = None
    retention_proof_url: Optional[str] = None
    notes: Optional[str] = None
    # Inventory items (when purchase_type == 'Inventario')
    items: Optional[List[PurchaseItemCreate]] = None
    # Expense fields (when purchase_type == 'Gasto / Servicio')
    expense_category: Optional[str] = None
    subtotal_exempt: Optional[float] = None
    subtotal_taxable: Optional[float] = None
    tax_amount: Optional[float] = None
    islr_retention: Optional[float] = None
    iva_retention: Optional[float] = None
    iva_retention_percentage: Optional[float] = None
    total_amount: Optional[float] = None
    expense_items: Optional[List[ExpenseItemSchema]] = None

    @field_validator("invoice_image_url", "retention_proof_url", mode="before")
    @classmethod
    def _clean_purchase_update_urls(cls, v):
        return normalize_asset_url(v) if isinstance(v, str) else v

class PurchaseDeletePreview(BaseModel):
    can_delete: bool = True
    block_reason: Optional[str] = None
    document_type: str = "Factura"
    purchase_type: str = "Inventario"
    invoice_number: str = ""
    movements_count: int = 0
    payments_count: int = 0
    linked_notes_count: int = 0
    negative_stock_warnings: List[str] = []

class ParsedPaymentResponse(BaseModel):
    amount: Optional[float] = None
    currency: str = "VES"
    payment_date: Optional[str] = None # YYYY-MM-DD
    payment_method: Optional[str] = None
    bank_name: Optional[str] = None
    matched_bank_name: Optional[str] = None
    reference_number: Optional[str] = None
    observations: Optional[str] = None
    proof_image_url: Optional[str] = None
    warnings: List[str] = []

    @field_serializer("proof_image_url")
    def _sign_parsed_pay_url(self, v: Optional[str]) -> Optional[str]:
        return sign_asset_url(v)

class PaymentBase(BaseModel):
    amount: float
    payment_method: str
    bank_name: Optional[str] = None
    reference_number: Optional[str] = None
    payment_date: Optional[datetime] = None
    observations: Optional[str] = None
    proof_image_url: Optional[str] = None
    currency: Optional[str] = "USD"
    exchange_rate: Optional[float] = None

    @field_validator("proof_image_url", mode="before")
    @classmethod
    def _clean_payment_proof_url(cls, v):
        return normalize_asset_url(v) if isinstance(v, str) else v

class PaymentCreate(PaymentBase):
    pass

class PaymentRead(PaymentBase):
    id: int
    purchase_id: int
    payment_date: datetime
    class Config:
        from_attributes = True

    @field_serializer("proof_image_url")
    def _sign_payment_proof_url(self, v: Optional[str]) -> Optional[str]:
        return sign_asset_url(v)

class LinkedDeliveryNoteRead(BaseModel):
    id: int
    invoice_number: str
    invoice_date: datetime
    total_amount: float
    status: str
    invoice_image_url: Optional[str] = None
    items_count: int = 0
    class Config:
        from_attributes = True

    @field_serializer("invoice_image_url")
    def _sign_note_url(self, v: Optional[str]) -> Optional[str]:
        return sign_asset_url(v)

class PurchaseRead(BaseModel):
    id: int
    invoice_date: datetime
    invoice_number: str
    control_number: Optional[str] = None
    provider_id: int
    provider: Optional[ProviderRead] = None
    total_amount: float
    amount_paid: float
    status: str
    document_type: str
    purchase_type: str = "Inventario"
    expense_category: Optional[str] = None
    subtotal_exempt: float = 0.0
    subtotal_taxable: float = 0.0
    tax_amount: float = 0.0
    islr_retention: float = 0.0
    iva_retention: float = 0.0
    iva_retention_percentage: float = 0.0
    iva_retention_number: Optional[str] = None
    iva_retention_date: Optional[datetime] = None
    original_amount: Optional[float] = None
    expense_items: Optional[List[dict]] = None
    notes: Optional[str] = None
    payment_status: str
    currency: Optional[str] = "USD"
    exchange_rate: Optional[float] = None
    invoice_image_url: Optional[str] = None
    retention_proof_url: Optional[str] = None
    parent_invoice_id: Optional[int] = None
    linked_delivery_notes: List[LinkedDeliveryNoteRead] = []
    items: List[MovementRead] = []
    payments: List[PaymentRead] = []
    timestamp: datetime
    class Config:
        from_attributes = True

    @field_serializer("invoice_image_url", "retention_proof_url")
    def _sign_purchase_urls(self, v: Optional[str]) -> Optional[str]:
        return sign_asset_url(v)

class ProviderStats(BaseModel):
    total_purchased: float
    total_due: float
    purchases: List[PurchaseRead]
    class Config:
        from_attributes = True
