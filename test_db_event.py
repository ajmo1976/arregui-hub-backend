from sqlmodel import create_engine, Session, select
from app.core.config import settings
from app.models.service_models import ServiceEvent
from app.schemas.service_schemas import ServiceEventRead

engine = create_engine(str(settings.DATABASE_URL))
with Session(engine) as session:
    event = session.exec(select(ServiceEvent).where(ServiceEvent.id == 36)).first()
    event_dict = ServiceEventRead.model_validate(event).model_dump()
    print("KEYS:", event_dict.keys())
    print("IVA:", event_dict.get('iva_percentage'))
