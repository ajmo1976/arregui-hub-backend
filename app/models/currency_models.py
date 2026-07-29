from typing import Optional
from sqlmodel import SQLModel, Field
from datetime import date, datetime
from .base_models import BaseAuditModel

class ExchangeRate(SQLModel, table=True):
    __tablename__: str = "exchange_rate"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    rate_date: date = Field(index=True, unique=True)
    rate_value: float = Field(default=0.0)
    currency_code: str = Field(default="USD", index=True)
    source: str = Field(default="BCV")
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)

    class Config:
        arbitrary_types_allowed = True
