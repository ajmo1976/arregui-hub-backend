from pydantic import BaseModel, Field, field_serializer, field_validator
from typing import Optional, Dict, Any, List
from datetime import datetime
from ..models.base_models import ActionType
from ..utils.s3 import normalize_asset_url, sign_asset_url

# --- System Settings Schemas ---
class SystemSettingBase(BaseModel):
    key: str
    value: str
    description: Optional[str] = None
    category: str = "general"

class SystemSettingRead(SystemSettingBase):
    id: int
    class Config:
        from_attributes = True

class SystemSettingUpdate(BaseModel):
    value: Optional[str] = None
    description: Optional[str] = None

class EmailConfigUpdate(BaseModel):
    smtp_server: str
    smtp_port: int
    smtp_user: str
    smtp_password: str
    smtp_from_email: str
    admin_emails: Optional[str] = None

class RetentionConfigRead(BaseModel):
    is_special_taxpayer: bool = True
    iva_last_correlative: int = 0
    tax_unit_value: float = 43.0
    next_preview: str = ""

class RetentionConfigUpdate(BaseModel):
    is_special_taxpayer: Optional[bool] = None
    iva_last_correlative: Optional[int] = None
    tax_unit_value: Optional[float] = None

class CompanyFiscalConfigRead(BaseModel):
    legal_name: str
    rif: str
    fiscal_address: str
    fiscal_phone: str
    signature_stamp_url: Optional[str] = None

    @field_serializer("signature_stamp_url")
    def _sign_stamp_url(self, v: Optional[str]) -> Optional[str]:
        return sign_asset_url(v)

class CompanyFiscalConfigUpdate(BaseModel):
    legal_name: Optional[str] = None
    rif: Optional[str] = None
    fiscal_address: Optional[str] = None
    fiscal_phone: Optional[str] = None
    signature_stamp_url: Optional[str] = None

    @field_validator("signature_stamp_url", mode="before")
    @classmethod
    def _clean_stamp_url(cls, v):
        return normalize_asset_url(v) if isinstance(v, str) else v

# --- Audit Logs Schemas ---
class AuditLogBase(BaseModel):
    action: ActionType
    table_name: Optional[str] = None
    record_id: Optional[str] = None
    user_id: Optional[int] = None
    ip_address: Optional[str] = None
    path: Optional[str] = None
    method: Optional[str] = None
    status_code: Optional[int] = None
    timestamp: datetime

class AuditLogRead(AuditLogBase):
    id: int
    old_values: Optional[Dict[str, Any]] = None
    new_values: Optional[Dict[str, Any]] = None
    error_message: Optional[str] = None
    stack_trace: Optional[str] = None
    user_email: Optional[str] = None
    
    class Config:
        from_attributes = True

class AuditLogFilter(BaseModel):
    user_id: Optional[int] = None
    action: Optional[ActionType] = None
    table_name: Optional[str] = None
    only_errors: bool = False
    start_date: Optional[datetime] = None
    end_date: Optional[datetime] = None

# --- System Parameters Schemas ---
class SystemParameterBase(BaseModel):
    category: str
    name: str
    value: str
    description: Optional[str] = None
    is_active: bool = True

class SystemParameterCreate(SystemParameterBase):
    pass

class SystemParameterRead(SystemParameterBase):
    id: int
    class Config:
        from_attributes = True

class SystemParameterUpdate(BaseModel):
    name: Optional[str] = None
    value: Optional[str] = None
    description: Optional[str] = None
    is_active: Optional[bool] = None
