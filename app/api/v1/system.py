from fastapi import APIRouter, Depends, HTTPException, UploadFile, File
from sqlmodel import Session, select, desc
from typing import Any, Dict, List, Optional
from ...db import get_session
from ...core.config import settings
from ...models.system_models import SystemSetting, SystemParameter
from ...models.currency_models import ExchangeRate
from ...models.user_models import User
from ...models.base_models import AuditLog, ActionType
from ...utils.s3 import upload_file_to_s3, normalize_asset_url
from datetime import datetime, timezone, timedelta
from ...schemas.system_schemas import (
    SystemSettingRead, SystemSettingUpdate, EmailConfigUpdate,
    RetentionConfigRead, RetentionConfigUpdate,
    CompanyFiscalConfigRead, CompanyFiscalConfigUpdate,
    AuditLogRead, AuditLogFilter,
    SystemParameterRead, SystemParameterCreate, SystemParameterUpdate
)
from .auth import get_current_user

router = APIRouter()

DEFAULT_COMPANY_FISCAL: Dict[str, str] = {
    "legal_name": "INVERSIONES ARREGUI, C.A.",
    "rif": "J-00206701-2",
    "fiscal_address": "Avenida Los Palos Grandes 3ra, entre tercera y cuarta transversal, quinta Naranjal N° 27, Sector Los Palos Grandes, Municipio Chacao, Estado Miranda, Caracas, Venezuela.",
    "fiscal_phone": "(0212) 202.37.60",
    "signature_stamp_url": "",
}

COMPANY_FISCAL_KEY_MAP: Dict[str, str] = {
    "COMPANY_LEGAL_NAME": "legal_name",
    "COMPANY_RIF": "rif",
    "COMPANY_FISCAL_ADDRESS": "fiscal_address",
    "COMPANY_FISCAL_PHONE": "fiscal_phone",
    "COMPANY_SIGNATURE_STAMP_URL": "signature_stamp_url",
}


def get_company_fiscal_data(session: Session) -> Dict[str, Any]:
    """
    Lee los datos fiscales centralizados de la empresa (Agente de Retención) desde SystemSetting,
    garantizando valores por defecto de INVERSIONES ARREGUI, C.A. si aún no fueron modificados.
    """
    keys = list(COMPANY_FISCAL_KEY_MAP.keys())
    items = session.exec(select(SystemSetting).where(SystemSetting.key.in_(keys))).all()
    cfg_map = {item.key: item.value for item in items}

    legal_name = (cfg_map.get("COMPANY_LEGAL_NAME") or "").strip() or DEFAULT_COMPANY_FISCAL["legal_name"]
    rif = (cfg_map.get("COMPANY_RIF") or "").strip() or DEFAULT_COMPANY_FISCAL["rif"]
    fiscal_address = (cfg_map.get("COMPANY_FISCAL_ADDRESS") or "").strip() or DEFAULT_COMPANY_FISCAL["fiscal_address"]
    fiscal_phone = (cfg_map.get("COMPANY_FISCAL_PHONE") or "").strip() or DEFAULT_COMPANY_FISCAL["fiscal_phone"]
    sig_url = (cfg_map.get("COMPANY_SIGNATURE_STAMP_URL") or "").strip() or None

    return {
        "legal_name": legal_name,
        "rif": rif,
        "fiscal_address": fiscal_address,
        "fiscal_phone": fiscal_phone,
        "signature_stamp_url": sig_url,
    }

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

@router.get("/settings/retention", response_model=RetentionConfigRead)
def get_retention_settings(
    *,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user)
) -> Any:
    """
    Obtiene la configuración fiscal SENIAT de la empresa:
    - Si es Contribuyente Especial (Agente de Retención de IVA)
    - Último correlativo SENIAT de retención IVA
    - Valor de la Unidad Tributaria (UT)
    """
    keys = ["IS_SPECIAL_TAXPAYER", "IVA_RETENTION_LAST_CORRELATIVE", "TAX_UNIT_VALUE"]
    items = session.exec(select(SystemSetting).where(SystemSetting.key.in_(keys))).all()
    cfg_map = {item.key: item.value for item in items}

    raw_special = str(cfg_map.get("IS_SPECIAL_TAXPAYER", "true")).strip().lower()
    is_special = raw_special in ("true", "1", "yes", "si", "sí")

    try:
        last_seq = max(0, int(cfg_map.get("IVA_RETENTION_LAST_CORRELATIVE", "0") or 0))
    except (ValueError, TypeError):
        last_seq = 0

    try:
        ut_val = max(0.01, float(cfg_map.get("TAX_UNIT_VALUE", "43.0") or 43.0))
    except (ValueError, TypeError):
        ut_val = 43.0

    vet_now = datetime.now(timezone(timedelta(hours=-4)))
    next_preview = f"{vet_now.strftime('%Y%m')}{(last_seq + 1):08d}"
    return {
        "is_special_taxpayer": is_special,
        "iva_last_correlative": last_seq,
        "tax_unit_value": ut_val,
        "next_preview": next_preview,
    }

@router.post("/settings/retention", response_model=RetentionConfigRead)
def update_retention_settings(
    *,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
    config: RetentionConfigUpdate
) -> Any:
    """
    Actualiza la condición de Contribuyente Especial, correlativo SENIAT de IVA y Unidad Tributaria.
    """
    if not current_user.is_superuser:
        raise HTTPException(status_code=403, detail="Solo administradores pueden modificar la configuración fiscal.")
    if config.iva_last_correlative is not None and config.iva_last_correlative < 0:
        raise HTTPException(status_code=400, detail="El correlativo no puede ser negativo.")
    if config.tax_unit_value is not None and config.tax_unit_value <= 0:
        raise HTTPException(status_code=400, detail="El valor de la Unidad Tributaria debe ser mayor a 0.")

    def _upsert(key: str, val: str, desc: str):
        st = session.exec(select(SystemSetting).where(SystemSetting.key == key)).first()
        if st:
            st.value = val
        else:
            st = SystemSetting(key=key, value=val, description=desc, category="fiscal")
        session.add(st)

    if config.is_special_taxpayer is not None:
        _upsert(
            "IS_SPECIAL_TAXPAYER",
            "true" if config.is_special_taxpayer else "false",
            "Indica si la empresa es Contribuyente Especial (Agente de Retención IVA SENIAT)",
        )
    if config.iva_last_correlative is not None:
        _upsert(
            "IVA_RETENTION_LAST_CORRELATIVE",
            str(config.iva_last_correlative),
            "Último correlativo SENIAT de retención IVA (8 dígitos)",
        )
    if config.tax_unit_value is not None:
        _upsert(
            "TAX_UNIT_VALUE",
            f"{float(config.tax_unit_value):.2f}",
            "Valor vigente de la Unidad Tributaria (UT) en Bolívares",
        )

    session.commit()
    return get_retention_settings(session=session, current_user=current_user)


@router.get("/settings/company", response_model=CompanyFiscalConfigRead)
def get_company_fiscal_settings(
    *,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> Any:
    """
    Obtiene los datos fiscales de la empresa (Agente de Retención) configurados en la plataforma.
    """
    return get_company_fiscal_data(session)


@router.post("/settings/company", response_model=CompanyFiscalConfigRead)
def update_company_fiscal_settings(
    *,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
    config: CompanyFiscalConfigUpdate,
) -> Any:
    """
    Actualiza y persiste los datos fiscales del Agente de Retención en SystemSetting.
    """
    if not current_user.is_superuser:
        raise HTTPException(
            status_code=403,
            detail="Solo administradores pueden modificar los datos fiscales de la empresa.",
        )

    def _upsert(key: str, val: str, desc_text: str):
        st = session.exec(select(SystemSetting).where(SystemSetting.key == key)).first()
        if st:
            st.value = val
            st.category = "company"
        else:
            st = SystemSetting(key=key, value=val, description=desc_text, category="company")
        session.add(st)

    if config.legal_name is not None:
        val = config.legal_name.strip()
        if not val:
            raise HTTPException(status_code=400, detail="La Razón Social es obligatoria.")
        _upsert("COMPANY_LEGAL_NAME", val, "Razón Social del Agente de Retención")
    if config.rif is not None:
        val = config.rif.strip().upper()
        if not val:
            raise HTTPException(status_code=400, detail="El RIF fiscal es obligatorio.")
        _upsert("COMPANY_RIF", val, "RIF del Agente de Retención")
    if config.fiscal_address is not None:
        val = config.fiscal_address.strip()
        if not val:
            raise HTTPException(status_code=400, detail="La Dirección Fiscal es obligatoria.")
        _upsert("COMPANY_FISCAL_ADDRESS", val, "Dirección Fiscal completa del Agente de Retención")
    if config.fiscal_phone is not None:
        _upsert("COMPANY_FISCAL_PHONE", config.fiscal_phone.strip(), "Teléfono Fiscal del Agente de Retención")
    if config.signature_stamp_url is not None:
        _upsert("COMPANY_SIGNATURE_STAMP_URL", normalize_asset_url(config.signature_stamp_url) or "", "URL de imagen PNG de Firma y Sello Digital")

    session.commit()
    return get_company_fiscal_data(session)


@router.post("/settings/company/signature-stamp", response_model=CompanyFiscalConfigRead)
async def upload_company_signature_stamp(
    *,
    file: UploadFile = File(...),
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> Any:
    """
    Carga y guarda la imagen de Firma y Sello Digital (PNG transparente recomendado)
    para estampar automáticamente en los Comprobantes de Retención oficiales.
    """
    if not current_user.is_superuser:
        raise HTTPException(
            status_code=403,
            detail="Solo administradores pueden actualizar la firma y sello digital.",
        )

    ct = (file.content_type or "").lower()
    fname = (file.filename or "").lower()
    allowed_exts = (".png", ".jpg", ".jpeg", ".webp")
    if not (ct.startswith("image/") or fname.endswith(allowed_exts)):
        raise HTTPException(
            status_code=400,
            detail="Formato no soportado. Sube una imagen PNG (preferiblemente con fondo transparente), JPG o WEBP.",
        )

    saved_url = await upload_file_to_s3(file, prefix="uploads/company")
    if not saved_url:
        raise HTTPException(status_code=500, detail="No se pudo guardar la imagen de firma y sello.")

    st = session.exec(
        select(SystemSetting).where(SystemSetting.key == "COMPANY_SIGNATURE_STAMP_URL")
    ).first()
    if st:
        st.value = saved_url
        st.category = "company"
    else:
        st = SystemSetting(
            key="COMPANY_SIGNATURE_STAMP_URL",
            value=saved_url,
            description="URL de imagen PNG de Firma y Sello Digital",
            category="company",
        )
    session.add(st)
    session.commit()
    return get_company_fiscal_data(session)


@router.delete("/settings/company/signature-stamp", response_model=CompanyFiscalConfigRead)
def delete_company_signature_stamp(
    *,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> Any:
    """
    Elimina la imagen de Firma y Sello Digital configurada.
    """
    if not current_user.is_superuser:
        raise HTTPException(
            status_code=403,
            detail="Solo administradores pueden eliminar la firma y sello digital.",
        )

    st = session.exec(
        select(SystemSetting).where(SystemSetting.key == "COMPANY_SIGNATURE_STAMP_URL")
    ).first()
    if st:
        st.value = ""
        session.add(st)
        session.commit()
    return get_company_fiscal_data(session)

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
