from sqlmodel import create_engine, Session, select
from app.core.config import settings
from app.models.system_models import SystemParameter

engine = create_engine(str(settings.DATABASE_URL))
with Session(engine) as session:
    iva_param = session.exec(select(SystemParameter).where(SystemParameter.name.ilike('%IVA%'), SystemParameter.category == 'tax_rate', SystemParameter.is_active == True)).first()
    print("Found parameter:", iva_param)
