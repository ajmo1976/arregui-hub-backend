from fastapi import APIRouter, Depends, HTTPException
from sqlmodel import Session, select, desc
from typing import Any, List, Optional
from ...db import get_session
from ...core.config import settings
from ...models.system_models import SystemSetting, SystemParameter
from ...models.currency_models import ExchangeRate
from ...models.user_models import User
from ...models.base_models import AuditLog, ActionType
from ...schemas.system_schemas import (
    SystemSettingRead, SystemSettingUpdate, EmailConfigUpdate, 
    AuditLogRead, AuditLogFilter,
    SystemParameterRead, SystemParameterCreate, SystemParameterUpdate
)
from .auth import get_current_user

router = APIRouter()

@router.get("/config")
def get_system_config(
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user)
) -> Any:
    """
    Get global system configuration including current exchange rate.
    """
    rate = session.exec(select(ExchangeRate).order_by(desc(ExchangeRate.rate_date))).first()
    return {
        "exchange_rate": rate.rate_value if rate else 0.0,
        "currency_base": "USD",
        "last_sync": rate.updated_at if rate else None
    }

@router.get("/settings", response_model=List[SystemSettingRead])
def get_settings(
    *,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user)
) -> Any:
    """
    Get all system settings. Restricted to superusers.
    """
    if not current_user.is_superuser:
        raise HTTPException(status_code=403, detail="Not authorized")
    return session.exec(select(SystemSetting)).all()

@router.get("/settings/email", response_model=EmailConfigUpdate)
def get_email_settings(
    *,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user)
) -> Any:
    """
    Fetch consolidated email settings.
    """
    if not current_user.is_superuser:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    keys = ["SMTP_SERVER", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD", "SMTP_FROM_EMAIL", "ADMIN_EMAILS"]
    settings_query = select(SystemSetting).where(SystemSetting.key.in_(keys))
    db_items = session.exec(settings_query).all()
    
    settings_dict = {item.key: item.value for item in db_items}
    
    return {
        "smtp_server": settings_dict.get("SMTP_SERVER", settings.SMTP_SERVER or "smtp.gmail.com"),
        "smtp_port": int(settings_dict.get("SMTP_PORT", settings.SMTP_PORT or 587)),
        "smtp_user": settings_dict.get("SMTP_USER", settings.SMTP_USER),
        "smtp_password": settings_dict.get("SMTP_PASSWORD", settings.SMTP_PASSWORD),
        "smtp_from_email": settings_dict.get("SMTP_FROM_EMAIL", settings.SMTP_FROM_EMAIL or settings.SMTP_USER),
        "admin_emails": settings_dict.get("ADMIN_EMAILS", settings.ADMIN_EMAILS)
    }

@router.post("/settings/email")
def update_email_settings(
    *,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
    config: EmailConfigUpdate
) -> Any:
    """
    Update or create core email settings in DB.
    """
    if not current_user.is_superuser:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    updates = {
        "SMTP_SERVER": config.smtp_server,
        "SMTP_PORT": str(config.smtp_port),
        "SMTP_USER": config.smtp_user,
        "SMTP_PASSWORD": config.smtp_password,
        "SMTP_FROM_EMAIL": config.smtp_from_email,
        "ADMIN_EMAILS": config.admin_emails
    }
    
    for key, value in updates.items():
        setting = session.exec(select(SystemSetting).where(SystemSetting.key == key)).first()
        if setting:
            setting.value = value
        else:
            setting = SystemSetting(key=key, value=value, category="email")
        session.add(setting)
    
    session.commit()
    return {"ok": True}

@router.get("/logs", response_model=List[AuditLogRead])
def get_audit_logs(
    *,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
    user_id: Optional[int] = None,
    action: Optional[ActionType] = None,
    table_name: Optional[str] = None,
    only_errors: bool = False,
    skip: int = 0,
    limit: int = 50
) -> Any:
    """
    Get audit logs with filtering. Restricted to superusers.
    """
    if not current_user.is_superuser:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    statement = select(AuditLog)
    
    if user_id:
        statement = statement.where(AuditLog.user_id == user_id)
    if action:
        statement = statement.where(AuditLog.action == action)
    if table_name:
        statement = statement.where(AuditLog.table_name == table_name)
    if only_errors:
        statement = statement.where(AuditLog.action == ActionType.ERROR)
        
    statement = statement.order_by(AuditLog.timestamp.desc()).offset(skip).limit(limit)
    logs = session.exec(statement).all()
    
    # Enrich with user email
    enriched_logs = []
    for log in logs:
        log_view = AuditLogRead.model_validate(log)
        if log.user_id:
            user = session.get(User, log.user_id)
            if user:
                log_view.user_email = user.email
        enriched_logs.append(log_view)
        
    return enriched_logs

@router.get("/logs/{log_id}", response_model=AuditLogRead)
def get_audit_log_detail(
    log_id: int,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user)
) -> Any:
    """
    Get full detail of a specific log entry.
    """
    if not current_user.is_superuser:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    log = session.get(AuditLog, log_id)
    if not log:
        raise HTTPException(status_code=404, detail="Log not found")
        
    log_view = AuditLogRead.model_validate(log)
    if log.user_id:
        user = session.get(User, log.user_id)
        if user:
            log_view.user_email = user.email
            
    return log_view

# --- System Parameters CRUD ---

@router.get("/parameters", response_model=List[SystemParameterRead])
def get_system_parameters(
    *,
    session: Session = Depends(get_session),
    category: Optional[str] = None,
    current_user: User = Depends(get_current_user)
) -> Any:
    """
    Get all system parameters, optionally filtered by category.
    """
    statement = select(SystemParameter)
    if category:
        statement = statement.where(SystemParameter.category == category)
    
    return session.exec(statement).all()

@router.post("/parameters", response_model=SystemParameterRead)
def create_system_parameter(
    *,
    session: Session = Depends(get_session),
    obj_in: SystemParameterCreate,
    current_user: User = Depends(get_current_user)
) -> Any:
    """
    Create a new system parameter. Restricted to superusers.
    """
    if not current_user.is_superuser:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    db_obj = SystemParameter.model_validate(obj_in)
    session.add(db_obj)
    session.commit()
    session.refresh(db_obj)
    return db_obj

@router.patch("/parameters/{parameter_id}", response_model=SystemParameterRead)
def update_system_parameter(
    *,
    session: Session = Depends(get_session),
    parameter_id: int,
    obj_in: SystemParameterUpdate,
    current_user: User = Depends(get_current_user)
) -> Any:
    """
    Update a system parameter. Restricted to superusers.
    """
    if not current_user.is_superuser:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    db_obj = session.get(SystemParameter, parameter_id)
    if not db_obj:
        raise HTTPException(status_code=404, detail="Parameter not found")
    
    update_data = obj_in.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        setattr(db_obj, field, value)
    
    session.add(db_obj)
    session.commit()
    session.refresh(db_obj)
    return db_obj

@router.delete("/parameters/{parameter_id}")
def delete_system_parameter(
    *,
    session: Session = Depends(get_session),
    parameter_id: int,
    current_user: User = Depends(get_current_user)
) -> Any:
    """
    Delete a system parameter. Restricted to superusers.
    """
    if not current_user.is_superuser:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    db_obj = session.get(SystemParameter, parameter_id)
    if not db_obj:
        raise HTTPException(status_code=404, detail="Parameter not found")
    
    session.delete(db_obj)
    session.commit()
    return {"ok": True}
