from datetime import datetime
from typing import Optional, Dict, Any
from sqlmodel import SQLModel, Field, Column, JSON
from enum import Enum

class ActionType(str, Enum):
    CREATE = "CREATE"
    UPDATE = "UPDATE"
    DELETE = "DELETE"
    LOGIN = "LOGIN"
    ERROR = "ERROR"
    SYSTEM = "SYSTEM"

class AuditLog(SQLModel, table=True):
    __tablename__: str = "audit_log"
    id: Optional[int] = Field(default=None, primary_key=True)
    table_name: Optional[str] = None
    record_id: Optional[str] = None
    action: ActionType
    
    # Audit details
    old_values: Optional[Dict[str, Any]] = Field(default=None, sa_column=Column(JSON))
    new_values: Optional[Dict[str, Any]] = Field(default=None, sa_column=Column(JSON))
    
    # Context
    user_id: Optional[int] = None
    ip_address: Optional[str] = None
    path: Optional[str] = None
    method: Optional[str] = None
    status_code: Optional[int] = None
    
    # Error Handling
    error_message: Optional[str] = None
    stack_trace: Optional[str] = None
    request_payload: Optional[Dict[str, Any]] = Field(default=None, sa_column=Column(JSON))
    
    timestamp: datetime = Field(default_factory=datetime.utcnow, index=True)

class BaseAuditModel(SQLModel):
    created_at: datetime = Field(default_factory=datetime.utcnow)
    updated_at: datetime = Field(default_factory=datetime.utcnow)
    created_by: Optional[int] = None
    updated_by: Optional[int] = None
    is_active: bool = Field(default=True)
