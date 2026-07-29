from pydantic import BaseModel, Field
from typing import Optional, List
from datetime import datetime
from ..models.inventory_models import MovementType, MovementSource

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
    
    # Compliance Docs
    ruc_doc_url: Optional[str] = None
    sanitary_cert_url: Optional[str] = None
    
    is_active: bool = True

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

class ProviderRead(ProviderBase):
    id: int
    documents: List[ProviderDocumentRead] = []
    class Config:
        from_attributes = True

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

class MovementRead(MovementBase):
    id: int
    timestamp: datetime
    multiplier: int
    cost_at_time: float
    product_name: Optional[str] = None
    product_sku: Optional[str] = None
    product_barcode: Optional[str] = None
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

class PurchaseCreate(BaseModel):
    invoice_date: datetime
    invoice_number: str
    control_number: Optional[str] = None
    document_type: str = "Factura"
    provider_id: int
    items: List[PurchaseItemCreate]

class PurchaseUpdate(BaseModel):
    invoice_number: Optional[str] = None
    control_number: Optional[str] = None
    document_type: Optional[str] = "Factura"
    invoice_date: Optional[datetime] = None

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

class PaymentCreate(PaymentBase):
    pass

class PaymentRead(PaymentBase):
    id: int
    purchase_id: int
    payment_date: datetime
    class Config:
        from_attributes = True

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
    payment_status: str
    items: List[MovementRead] = []
    payments: List[PaymentRead] = []
    timestamp: datetime
    class Config:
        from_attributes = True

class ProviderStats(BaseModel):
    total_purchased: float
    total_due: float
    purchases: List[PurchaseRead]
    class Config:
        from_attributes = True
