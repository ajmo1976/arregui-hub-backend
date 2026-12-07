from typing import Optional, List
from datetime import datetime
from sqlmodel import SQLModel, Field, Relationship, Column, JSON
from .base_models import BaseAuditModel

class CateringCategory(BaseAuditModel, table=True):
    __tablename__: str = "catering_category"
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(unique=True)
    description: Optional[str] = None
    is_active: bool = Field(default=True)
    items: List["CateringMenuItem"] = Relationship(back_populates="category")

class CateringMenuItem(BaseAuditModel, table=True):
    __tablename__: str = "catering_menu_item"
    id: Optional[int] = Field(default=None, primary_key=True)
    sku: str = Field(unique=True, index=True)
    name: str = Field(index=True)
    description: Optional[str] = None
    price: float = Field(default=0.0)
    category_id: Optional[int] = Field(default=None, foreign_key="catering_category.id")
    category: Optional[CateringCategory] = Relationship(back_populates="items")
    image_url: Optional[str] = None
    is_active: bool = Field(default=True)
    
    # New fields for box/case management
    is_sold_by_case: bool = Field(default=False)
    units_per_case: int = Field(default=1)
    # Optional inventory link for automatic Kardex deduction on service billing
    product_id: Optional[int] = Field(default=None, foreign_key="product.id")

class ServiceEvent(BaseAuditModel, table=True):
    __tablename__: str = "service_event"
    id: Optional[int] = Field(default=None, primary_key=True)
    title: str = Field(index=True)
    responsible: str = Field(index=True)
    cost_center: Optional[str] = Field(default=None, index=True)
    company: Optional[str] = Field(default=None, index=True)
    customer_id: Optional[int] = Field(default=None, foreign_key="customer.id", index=True)
    category_id: Optional[int] = Field(default=None, foreign_key="catering_category.id", index=True)
    request_date: datetime = Field(default_factory=datetime.utcnow)
    status: str = Field(default="Abierto", index=True)
    status_date: Optional[datetime] = Field(default_factory=datetime.utcnow)
    whatsapp_message_id: Optional[str] = Field(default=None, index=True, unique=True)
    invoice_number: Optional[str] = Field(default=None, nullable=True)
    sales_invoice_id: Optional[int] = Field(default=None, foreign_key="sales_invoice.id", index=True)
    iva_percentage: float = Field(default=0.0)
    total_amount: float = Field(default=0.0)
    
    details: List["ServiceDetail"] = Relationship(
        back_populates="event", 
        sa_relationship_kwargs={
            "cascade": "all, delete-orphan",
            "order_by": "ServiceDetail.service_date"
        }
    )

class ServiceDetail(BaseAuditModel, table=True):
    __tablename__: str = "service_detail"
    id: Optional[int] = Field(default=None, primary_key=True)
    event_id: int = Field(foreign_key="service_event.id")
    event: ServiceEvent = Relationship(back_populates="details")
    service_category_id: Optional[int] = Field(default=None, foreign_key="catering_category.id", index=True)
    
    service_date: datetime = Field(index=True)
    service_time: Optional[str] = Field(default="Pendiente")
    location: Optional[str] = Field(default="Pendiente")
    attendees: int = Field(default=0)
    
    additional_requirements: Optional[str] = None
    observations: Optional[str] = None
    estimated_amount: float = Field(default=0.0)
    
    selected_items: Optional[List[dict]] = Field(default=None, sa_column=Column(JSON))
    structured_data: Optional[dict] = Field(default=None, sa_column=Column(JSON))
    sales_invoice_id: Optional[int] = Field(default=None, foreign_key="sales_invoice.id", index=True)
    invoice_number: Optional[str] = Field(default=None, nullable=True)
