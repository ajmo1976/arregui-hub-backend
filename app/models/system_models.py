from typing import Optional
from sqlmodel import SQLModel, Field
from .base_models import BaseAuditModel

class SystemSetting(SQLModel, table=True):
    __tablename__: str = "system_setting"
    id: Optional[int] = Field(default=None, primary_key=True)
    key: str = Field(unique=True, index=True)
    value: str
    description: Optional[str] = None
    category: str = Field(default="general", index=True)

class SystemParameter(BaseAuditModel, table=True):
    __tablename__: str = "system_parameter"
    id: Optional[int] = Field(default=None, primary_key=True)
    category: str = Field(index=True) # group: account_type, payment_method, event_status
    name: str
    value: str
    description: Optional[str] = None
    is_active: bool = Field(default=True)
