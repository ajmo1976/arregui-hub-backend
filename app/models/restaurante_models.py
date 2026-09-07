from typing import Optional, List, Dict, Any
from datetime import datetime, date
from sqlmodel import SQLModel, Field, Relationship, Column, JSON
from sqlalchemy import Column as SAColumn
from sqlalchemy.dialects.postgresql import JSONB
from enum import Enum
from .base_models import BaseAuditModel

class RequestStatus(str, Enum):
    ABIERTA = "Abierta"
    EN_PROCESO = "En Proceso"
    CONFIRMADA = "Confirmada"
    COMPLETADA = "Completada"
    CANCELADA = "Cancelada"

class MealPrice(BaseAuditModel, table=True):
    __tablename__: str = "meal_price"
    id: Optional[int] = Field(default=None, primary_key=True)
    type: str = Field(default="ESTANDAR")
    price: float = Field(default=0.0)
    effective_date: date = Field(default_factory=date.today)

class Event(BaseAuditModel, table=True):
    __tablename__: str = "event"
    id: Optional[int] = Field(default=None, primary_key=True)
    title: str = Field(index=True)
    start_time: datetime
    end_time: datetime
    location: str
    status: RequestStatus = Field(default=RequestStatus.ABIERTA)
    responsible_id: int = Field(foreign_key="user.id")
    customer_id: Optional[int] = Field(default=None, foreign_key="client.id")
    customer: Optional["Client"] = Relationship(back_populates="events")
    catering_requests: List["CateringRequest"] = Relationship(back_populates="event")
    observations: Optional[str] = None

class CateringRequest(BaseAuditModel, table=True):
    __tablename__: str = "catering_request"
    id: Optional[int] = Field(default=None, primary_key=True)
    event_id: int = Field(foreign_key="event.id")
    event: Event = Relationship(back_populates="catering_requests")
    pax: int = Field(default=0)
    service_time: datetime
    menu_items: List[Dict[str, Any]] = Field(default=[], sa_column=Column(JSON))
    additional_requirements: Optional[str] = None
    estimated_amount: float = Field(default=0.0)
    is_cloned: bool = Field(default=False)

class DailyLog(BaseAuditModel, table=True):
    __tablename__: str = "daily_log"
    id: Optional[int] = Field(default=None, primary_key=True)
    service_category_id: Optional[int] = Field(default=None, foreign_key="catering_category.id", index=True)
    log_date: date = Field(index=True)
    lunch_sold: int = Field(default=0)
    breakfast_revenue: float = Field(default=0.0)
    delivery_revenue: float = Field(default=0.0)
    delivery_lunch: int = Field(default=0)
    delivery_dinner: int = Field(default=0)
    delivery_night: int = Field(default=0)
    observations: Optional[str] = None
    structured_data: Optional[Dict[str, Any]] = Field(default=None, sa_column=Column(JSON))

class Client(BaseAuditModel, table=True):
    __tablename__: str = "client"
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(index=True)
    type: str = Field(default="Corporativo") # Corporativo / Individual
    ruc_dni: Optional[str] = Field(index=True)
    email: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None
    contact_person: Optional[str] = None
    events: List[Event] = Relationship(back_populates="customer")
    is_active: bool = Field(default=True)
