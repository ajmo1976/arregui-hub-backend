from sqlmodel import create_engine, Session, select
from app.core.config import settings
from app.models.system_models import SystemParameter

engine = create_engine(str(settings.DATABASE_URL))
with Session(engine) as session:
    iva_param = session.exec(select(SystemParameter).where(SystemParameter.name.ilike('%IVA%'), SystemParameter.category == 'tax_rate', SystemParameter.is_active == True)).first()
    iva_percentage = float(iva_param.value) if iva_param and iva_param.value else 0.0
    print("Evaluated iva_percentage:", iva_percentage)
