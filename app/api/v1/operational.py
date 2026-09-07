from typing import Any, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlmodel import Session, select, func
from datetime import date

from ...db import get_session
from ...models.user_models import User
from ...models.restaurante_models import DailyLog, MealPrice
from ...schemas.operational_schemas import DailyLogCreate, DailyLogRead, DailyLogUpdate, MealPriceCreate, MealPriceRead
from .auth import get_current_user

router = APIRouter()

@router.get("/", response_model=List[DailyLogRead])
def get_daily_logs(
    *,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
    query: Optional[str] = None,
    category_id: Optional[int] = Query(None),
    skip: int = 0,
    limit: int = 100
) -> Any:
    """
    Retrieve daily logs, optionally filtered by date query and category_id.
    """
    statement = select(DailyLog)
    if query:
        # Assuming query could be a date string YYYY-MM-DD
        statement = statement.where(func.cast(DailyLog.log_date, func.String).contains(query))
    
    if category_id is not None:
        statement = statement.where(DailyLog.service_category_id == category_id)
    
    statement = statement.order_by(DailyLog.log_date.desc()).offset(skip).limit(limit)
    logs = session.exec(statement).all()
    return logs

@router.post("/", response_model=DailyLogRead)
def create_daily_log(
    *,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
    log_in: DailyLogCreate
) -> Any:
    """
    Create a new daily log.
    """
    # Check if a log already exists for this date and category_id
    stmt = select(DailyLog).where(DailyLog.log_date == log_in.log_date)
    if log_in.service_category_id is not None:
        stmt = stmt.where(DailyLog.service_category_id == log_in.service_category_id)
    else:
        stmt = stmt.where(DailyLog.service_category_id.is_(None))
        
    existing = session.exec(stmt).first()
    if existing:
        raise HTTPException(
            status_code=400,
            detail=f"Ya existe un registro para la fecha {log_in.log_date}"
        )
    
    db_log = DailyLog.model_validate(log_in)
    db_log.created_by = current_user.id
    
    session.add(db_log)
    session.commit()
    session.refresh(db_log)
    return db_log

@router.patch("/{log_id}", response_model=DailyLogRead)
def update_daily_log(
    *,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
    log_id: int,
    log_in: DailyLogUpdate
) -> Any:
    """
    Update a daily log.
    """
    db_log = session.get(DailyLog, log_id)
    if not db_log:
        raise HTTPException(status_code=404, detail="Registro no encontrado")
    
    log_data = log_in.model_dump(exclude_unset=True)
    for key, value in log_data.items():
        setattr(db_log, key, value)
    
    db_log.updated_by = current_user.id
    session.add(db_log)
    session.commit()
    session.refresh(db_log)
    return db_log

@router.delete("/{log_id}")
def delete_daily_log(
    *,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
    log_id: int
) -> Any:
    """
    Delete a daily log.
    """
    db_log = session.get(DailyLog, log_id)
    if not db_log:
        raise HTTPException(status_code=404, detail="Registro no encontrado")
    
    session.delete(db_log)
    session.commit()
    return {"status": "success"}
@router.get("/meal-prices", response_model=List[MealPriceRead])
def get_meal_prices(
    *,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user)
) -> Any:
    """
    Retrieve meal prices history.
    """
    statement = select(MealPrice).order_by(MealPrice.effective_date.desc(), MealPrice.id.desc())
    prices = session.exec(statement).all()
    return prices

@router.post("/meal-prices", response_model=MealPriceRead)
def create_meal_price(
    *,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
    price_in: MealPriceCreate
) -> Any:
    """
    Create a new meal price entry.
    """
    db_price = MealPrice.model_validate(price_in)
    db_price.created_by = current_user.id
    if not db_price.effective_date:
        db_price.effective_date = date.today()
        
    session.add(db_price)
    session.commit()
    session.refresh(db_price)
    return db_price

@router.delete("/meal-prices/{price_id}")
def delete_meal_price(
    *,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
    price_id: int
) -> Any:
    """
    Delete a meal price entry.
    """
    db_price = session.get(MealPrice, price_id)
    if not db_price:
        raise HTTPException(status_code=404, detail="Precio no encontrado")
    
    session.delete(db_price)
    session.commit()
    return {"status": "success"}
