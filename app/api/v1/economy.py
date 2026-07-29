from fastapi import APIRouter, Depends, HTTPException
from sqlmodel import Session, select, desc
from typing import List, Any
from datetime import date
from ...db import get_session
from ...models.currency_models import ExchangeRate
from ...services.exchange_service import sync_bcv_rate
from .auth import get_current_user
from ...models.user_models import User

router = APIRouter()

@router.get("/rates", response_model=List[ExchangeRate])
def get_exchange_rates(
    *,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user)
) -> Any:
    """
    Get historical exchange rates.
    """
    rates = session.exec(select(ExchangeRate).order_by(desc(ExchangeRate.rate_date))).all()
    return rates

@router.post("/rates/sync")
def trigger_sync(
    *,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user)
) -> Any:
    """
    Manually trigger sync with BCV for today.
    """
    rate = sync_bcv_rate(session)
    if not rate:
        raise HTTPException(status_code=503, detail="Could not fetch rate from BCV")
    return rate

@router.get("/rates/latest")
def get_latest_rate(
    *,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user)
) -> Any:
    """
    Get the most recent rate available.
    """
    rate = session.exec(select(ExchangeRate).order_by(desc(ExchangeRate.rate_date))).first()
    if not rate:
        # Try to sync if none exists
        rate = sync_bcv_rate(session)
        
    return rate or {"rate_value": 0, "status": "no_data"}
