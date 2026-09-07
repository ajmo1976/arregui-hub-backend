from typing import Optional
from datetime import date, datetime
from pydantic import BaseModel

class DailyLogBase(BaseModel):
    service_category_id: Optional[int] = None
    log_date: date
    lunch_sold: int = 0
    breakfast_revenue: float = 0.0
    delivery_lunch: int = 0
    delivery_dinner: int = 0
    delivery_night: int = 0
    delivery_revenue: float = 0.0
    observations: Optional[str] = None
    structured_data: Optional[dict] = None

class DailyLogCreate(DailyLogBase):
    pass

class DailyLogUpdate(BaseModel):
    service_category_id: Optional[int] = None
    lunch_sold: Optional[int] = None
    breakfast_revenue: Optional[float] = None
    delivery_lunch: Optional[int] = None
    delivery_dinner: Optional[int] = None
    delivery_night: Optional[int] = None
    delivery_revenue: Optional[float] = None
    observations: Optional[str] = None
    structured_data: Optional[dict] = None

class DailyLogRead(DailyLogBase):
    id: int

    
    class Config:
        from_attributes = True

# Meal Prices
class MealPriceCreate(BaseModel):
    type: str # "Estándar" or "Sobre Cena"
    price: float
    effective_date: Optional[date] = None

class MealPriceRead(BaseModel):
    id: int
    type: str
    price: float
    effective_date: date
    created_at: Optional[datetime] = None
    
    class Config:
        from_attributes = True
