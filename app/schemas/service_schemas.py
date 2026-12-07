from typing import Optional, List, Dict, Any
from datetime import datetime
from pydantic import BaseModel

# Catering Menu Schemas
class CateringCategoryBase(BaseModel):
    name: str
    description: Optional[str] = None
    is_active: bool = True

class CateringCategoryCreate(CateringCategoryBase):
    pass

class CateringCategoryRead(CateringCategoryBase):
    id: int

    class Config:
        from_attributes = True

class CateringMenuItemBase(BaseModel):
    sku: str
    name: str
    description: Optional[str] = None
    price: float = 0.0
    category_id: Optional[int] = None
    image_url: Optional[str] = None
    is_active: bool = True
    is_sold_by_case: bool = False
    units_per_case: int = 1
    product_id: Optional[int] = None

class CateringMenuItemCreate(CateringMenuItemBase):
    pass

class CateringMenuItemUpdate(BaseModel):
    sku: Optional[str] = None
    name: Optional[str] = None
    description: Optional[str] = None
    price: Optional[float] = None
    category_id: Optional[int] = None
    image_url: Optional[str] = None
    is_active: Optional[bool] = None
    is_sold_by_case: Optional[bool] = None
    units_per_case: Optional[int] = None
    product_id: Optional[int] = None

class CateringMenuItemRead(CateringMenuItemBase):
    id: int
    category: Optional[CateringCategoryRead] = None

    class Config:
        from_attributes = True

class ServiceDetailBase(BaseModel):
    service_date: datetime
    service_time: Optional[str] = "Pendiente"
    location: Optional[str] = "Pendiente"
    attendees: int
    service_category_id: Optional[int] = None
    additional_requirements: Optional[str] = None
    observations: Optional[str] = None
    estimated_amount: float
    selected_items: Optional[List[dict]] = None
    structured_data: Optional[Dict[str, Any]] = None

class ServiceDetailCreate(ServiceDetailBase):
    pass

class ServiceDetailRead(ServiceDetailBase):
    id: int
    event_id: int
    sales_invoice_id: Optional[int] = None
    invoice_number: Optional[str] = None

    class Config:
        from_attributes = True

class LinkedInvoiceSummary(BaseModel):
    id: int
    invoice_number: str
    status: str
    total_amount: float
    currency: str = "USD"

class ServiceEventBase(BaseModel):
    title: str
    responsible: str
    cost_center: Optional[str] = None
    company: Optional[str] = None
    customer_id: Optional[int] = None
    category_id: Optional[int] = None
    status: str = "Abierto"
    status_date: Optional[datetime] = None
    invoice_number: Optional[str] = None
    sales_invoice_id: Optional[int] = None
    request_date: Optional[datetime] = None
    iva_percentage: float = 0.0
    total_amount: float = 0.0

class ServiceEventCreate(ServiceEventBase):
    details: List[ServiceDetailCreate]

class ServiceEventUpdate(BaseModel):
    title: Optional[str] = None
    responsible: Optional[str] = None
    cost_center: Optional[str] = None
    company: Optional[str] = None
    customer_id: Optional[int] = None
    category_id: Optional[int] = None
    status: Optional[str] = None
    status_date: Optional[datetime] = None
    invoice_number: Optional[str] = None
    request_date: Optional[datetime] = None
    details: Optional[List[ServiceDetailBase]] = None

class ServiceStatusUpdate(BaseModel):
    status: str  # Abierto | Ejecutado | Cancelado

class ServiceEventRead(ServiceEventBase):
    id: int
    request_date: datetime
    created_at: datetime
    gestor: Optional[str] = None
    customer_rif: Optional[str] = None
    customer_legal_name: Optional[str] = None
    customer_credit_days: Optional[int] = None
    customer_iva_condition: Optional[str] = None
    linked_invoices: List[LinkedInvoiceSummary] = []
    details: List[ServiceDetailRead]

    class Config:
        from_attributes = True
