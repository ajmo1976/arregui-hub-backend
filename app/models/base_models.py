from datetime import datetime, timezone
from typing import Optional, Dict, Any
from sqlmodel import SQLModel, Field, Column, JSON
from sqlalchemy import DateTime, String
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
    table_name: Optional[str] = Field(default=None, sa_column=Column(String(100)))
    record_id: Optional[str] = Field(default=None, sa_column=Column(String(50)))
    action: ActionType
    
    # Audit details
    old_values: Optional[Dict[str, Any]] = Field(default=None, sa_column=Column(JSON))
    new_values: Optional[Dict[str, Any]] = Field(default=None, sa_column=Column(JSON))
    
    # Context
    user_id: Optional[int] = None
    ip_address: Optional[str] = Field(default=None, sa_column=Column(String(50)))
    path: Optional[str] = Field(default=None, sa_column=Column(String(255)))
    method: Optional[str] = Field(default=None, sa_column=Column(String(10)))
    status_code: Optional[int] = None
    
    # Error Handling
    error_message: Optional[str] = None # Unbounded intentionally for stack traces
    stack_trace: Optional[str] = None
    request_payload: Optional[Dict[str, Any]] = Field(default=None, sa_column=Column(JSON))
    
    timestamp: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc), 
        sa_column=Column(DateTime(timezone=True), index=True)
    )

class BaseAuditModel(SQLModel):
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc), 
        sa_type=DateTime(timezone=True)
    )
    updated_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc), 
        sa_type=DateTime(timezone=True)
    )
    created_by: Optional[int] = None
    updated_by: Optional[int] = None
    is_active: bool = Field(default=True)
