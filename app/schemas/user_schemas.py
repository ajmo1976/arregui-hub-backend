from pydantic import BaseModel, EmailStr
from typing import Optional, List

class Token(BaseModel):
    access_token: str
    token_type: str

class TokenData(BaseModel):
    email: Optional[str] = None

class UserLogin(BaseModel):
    email: EmailStr
    password: str

class UserBase(BaseModel):
    email: EmailStr
    first_name: str
    last_name: str
    phone: Optional[str] = None
    address: Optional[str] = None
    is_active: bool = True
    is_superuser: bool = False
    receive_service_emails: bool = True
    role_id: Optional[int] = None

class UserCreate(UserBase):
    password: str

class UserUpdate(BaseModel):
    email: Optional[EmailStr] = None
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None
    is_active: Optional[bool] = None
    role_id: Optional[int] = None
    receive_service_emails: Optional[bool] = None
    password: Optional[str] = None # For reset

class UserRead(UserBase):
    id: int
    full_name: Optional[str] = None
    role_name: Optional[str] = None
    allowed_modules: List[str] = []

    class Config:
        from_attributes = True

class RoleCreate(BaseModel):
    name: str
    description: Optional[str] = None
    modules: List[str] = []
    is_active: bool = True

class RoleUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    modules: Optional[List[str]] = None
    is_active: Optional[bool] = None

class RoleRead(BaseModel):
    id: int
    name: str
    description: Optional[str] = None
    modules: List[str] = []
    is_active: bool

    class Config:
        from_attributes = True
