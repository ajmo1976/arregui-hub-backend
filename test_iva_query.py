from sqlmodel import create_engine, select, Session
from app.core.config import settings
from app.models.system_models import SystemParameter

engine = create_engine(str(settings.DATABASE_URL))
with Session(engine) as session:
    query = select(SystemParameter).where(SystemParameter.name.ilike('%IVA%'), SystemParameter.category == 'tax_rate', SystemParameter.is_active == True)
    iva_param = session.exec(query).first()
    print("IVA Param:", iva_param)
