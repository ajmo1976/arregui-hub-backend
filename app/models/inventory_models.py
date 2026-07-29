from typing import Optional, List
from datetime import datetime
from sqlmodel import SQLModel, Field, Relationship, Column, JSON
from enum import Enum
from .base_models import BaseAuditModel

class ProductType(BaseAuditModel, table=True):
    __tablename__: str = "product_type"
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(unique=True)
    description: Optional[str] = None
    is_active: bool = Field(default=True)
    products: List["Product"] = Relationship(back_populates="type_rel")

class Product(BaseAuditModel, table=True):
    __tablename__: str = "product"
    id: Optional[int] = Field(default=None, primary_key=True)
    sku: str = Field(unique=True, index=True)
    name: str = Field(index=True)
    description: Optional[str] = None
    barcode: Optional[str] = None
    category_id: Optional[int] = Field(default=None, foreign_key="category.id")
    category: Optional["Category"] = Relationship(back_populates="products")
    unit_id: Optional[int] = Field(default=None, foreign_key="unit_of_measure.id")
    unit: Optional["UnitOfMeasure"] = Relationship(back_populates="products")
    main_warehouse_id: Optional[int] = Field(default=None, foreign_key="warehouse.id")
    main_warehouse: Optional["Warehouse"] = Relationship()
    
    product_type_id: Optional[int] = Field(default=None, foreign_key="product_type.id")
    type_rel: Optional[ProductType] = Relationship(back_populates="products")
    
    cost_price: float = Field(default=0.0)
    selling_price: float = Field(default=0.0)
    min_stock: float = Field(default=0.0)
    critical_stock: float = Field(default=0.0)
    control_lots: bool = Field(default=False)
    
    image_url: Optional[str] = None
    movements: List["InventoryMovement"] = Relationship(back_populates="product")

class Category(BaseAuditModel, table=True):
    __tablename__: str = "category"
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(unique=True)
    parent_id: Optional[int] = Field(default=None, foreign_key="category.id")
    parent: Optional["Category"] = Relationship(back_populates="subcategories", sa_relationship_kwargs={"remote_side": "Category.id"})
    subcategories: List["Category"] = Relationship(back_populates="parent")
    is_active: bool = Field(default=True)
    products: List[Product] = Relationship(back_populates="category")

class UnitOfMeasure(BaseAuditModel, table=True):
    __tablename__: str = "unit_of_measure"
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(unique=True)
    is_active: bool = Field(default=True)
    products: List[Product] = Relationship(back_populates="unit")

class MovementType(str, Enum):
    ENTRADA = "Entrada"
    SALIDA = "Salida"

class MovementSource(str, Enum):
    COMPRA = "Compra"
    VENTA = "Venta"
    DEVOLUCION = "Devolución"
    AJUSTE_POS = "Ajuste Positivo"
    AJUSTE_NEG = "Ajuste Negativo"
    CONSUMO = "Consumo"
    TRANSFERENCIA_ENTRADA = "Transferencia Entrada"
    TRANSFERENCIA_SALIDA = "Transferencia Salida"

class MovementReason(BaseAuditModel, table=True):
    __tablename__: str = "movement_reason"
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(unique=True)
    type: MovementType
    description: Optional[str] = None
    is_active: bool = Field(default=True)
    movements: List["InventoryMovement"] = Relationship(back_populates="reason")

class InventoryMovement(BaseAuditModel, table=True):
    __tablename__: str = "inventory_movement"
    id: Optional[int] = Field(default=None, primary_key=True)
    product_id: int = Field(foreign_key="product.id")
    product: Product = Relationship(back_populates="movements")
    type: MovementType
    source: str
    reason_id: Optional[int] = Field(default=None, foreign_key="movement_reason.id")
    reason: Optional[MovementReason] = Relationship(back_populates="movements")
    quantity: float
    multiplier: int # 1 for Entrada, -1 for Salida
    cost_at_time: float # Important for audit/history
    tax_percentage: float = Field(default=16.0) # IVA
    warehouse_id: Optional[int] = Field(default=None, foreign_key="warehouse.id")
    warehouse: Optional["Warehouse"] = Relationship(back_populates="movements")
    provider_id: Optional[int] = Field(default=None, foreign_key="provider.id")
    purchase_id: Optional[int] = Field(default=None, foreign_key="inventory_purchase.id")
    purchase: Optional["InventoryPurchase"] = Relationship(back_populates="items")
    
    # Optional fields for traceability
    lot_number: Optional[str] = None
    expiration_date: Optional[datetime] = None
    
    observations: Optional[str] = None
    timestamp: datetime = Field(default_factory=datetime.utcnow)

class Provider(BaseAuditModel, table=True):
    __tablename__: str = "provider"
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(index=True)
    ruc: Optional[str] = Field(index=True)
    email: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None
    contact_person: Optional[str] = None
    category: Optional[str] = None 
    
    # Financial/Bank Data
    bank_name: Optional[str] = None
    account_number: Optional[str] = None
    account_type: Optional[str] = None # Corriente, Ahorros
    
    # Credit Terms
    credit_days: int = Field(default=0)
    credit_limit: float = Field(default=0.0)
    
    # Compliance Docs (Links/Flags)
    ruc_doc_url: Optional[str] = None
    sanitary_cert_url: Optional[str] = None
    
    is_active: bool = Field(default=True)
    documents: List["ProviderDocument"] = Relationship(back_populates="provider")

class ProviderDocument(BaseAuditModel, table=True):
    __tablename__: str = "provider_document"
    id: Optional[int] = Field(default=None, primary_key=True)
    provider_id: int = Field(foreign_key="provider.id")
    provider: Provider = Relationship(back_populates="documents")
    name: str # e.g. "RUC", "Certificado Sanitario"
    file_path: str # Path to the stored file
    file_type: Optional[str] = None # mime-type
    timestamp: datetime = Field(default_factory=datetime.utcnow)

class InventoryPurchase(BaseAuditModel, table=True):
    __tablename__: str = "inventory_purchase"
    id: Optional[int] = Field(default=None, primary_key=True)
    invoice_date: datetime
    invoice_number: str = Field(index=True)
    control_number: Optional[str] = None
    provider_id: int = Field(foreign_key="provider.id")
    provider: Provider = Relationship()
    total_amount: float = Field(default=0.0)
    amount_paid: float = Field(default=0.0)
    currency: str = Field(default="USD") # USD, VES
    exchange_rate: Optional[float] = None
    document_type: str = Field(default="Factura") # Factura, Nota de Entrega
    status: str = Field(default="Completada") # Completada, Anulada
    payment_status: str = Field(default="Pendiente") # Pendiente, Parcial, Pagado
    items: List["InventoryMovement"] = Relationship(back_populates="purchase")
    payments: List["InventoryPayment"] = Relationship(back_populates="purchase")
    timestamp: datetime = Field(default_factory=datetime.utcnow)

class InventoryPayment(BaseAuditModel, table=True):
    __tablename__: str = "inventory_payment"
    id: Optional[int] = Field(default=None, primary_key=True)
    purchase_id: int = Field(foreign_key="inventory_purchase.id")
    purchase: InventoryPurchase = Relationship(back_populates="payments")
    amount: float
    currency: str = Field(default="USD") # USD, VES
    exchange_rate: Optional[float] = None
    payment_date: datetime = Field(default_factory=datetime.utcnow)
    payment_method: str # Transferencia, Efectivo, Cheque, etc.
    bank_name: Optional[str] = None
    reference_number: Optional[str] = None # Transaction ID or Check Number
    observations: Optional[str] = None
    proof_image_url: Optional[str] = None

class Warehouse(BaseAuditModel, table=True):
    __tablename__: str = "warehouse"
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(unique=True)
    location: Optional[str] = None
    is_active: bool = Field(default=True)
    movements: List[InventoryMovement] = Relationship(back_populates="warehouse")
