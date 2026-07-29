from typing import Optional, List, Dict, Any
from sqlmodel import SQLModel, Field, Relationship, Column, JSON
from .base_models import BaseAuditModel

class Role(BaseAuditModel, table=True):
    __tablename__: str = "role"
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(unique=True, index=True)
    description: Optional[str] = None
    modules: List[str] = Field(default=[], sa_column=Column(JSON))
    is_active: bool = Field(default=True)
    users: List["User"] = Relationship(back_populates="role")

class User(BaseAuditModel, table=True):
    __tablename__: str = "user"
    id: Optional[int] = Field(default=None, primary_key=True)
    email: str = Field(unique=True, index=True)
    first_name: str
    last_name: str
    full_name: Optional[str] = None # For compatibility, can be auto-filled
    hashed_password: Optional[str] = None
    google_id: Optional[str] = Field(default=None, index=True)
    phone: Optional[str] = None
    address: Optional[str] = None
    role_id: Optional[int] = Field(default=None, foreign_key="role.id")
    role: Optional[Role] = Relationship(back_populates="users")
    is_superuser: bool = Field(default=False)
    receive_service_emails: bool = Field(default=True)
    profile_image: Optional[str] = None
