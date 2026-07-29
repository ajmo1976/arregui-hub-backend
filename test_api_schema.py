from app.core.config import settings
from sqlmodel import create_engine, select, Session
from app.models.service_models import ServiceEvent
from app.schemas.service_schemas import ServiceEventRead

engine = create_engine(str(settings.DATABASE_URL))
with Session(engine) as session:
    event = session.exec(select(ServiceEvent).where(ServiceEvent.id == 35)).first()
    if event:
        print("DB iva_percentage:", event.iva_percentage)
        print("DB total_amount:", event.total_amount)
        
        # Test serialization
        event_read = ServiceEventRead.model_validate(event)
        print("Schema iva_percentage:", event_read.iva_percentage)
        print("Schema total_amount:", event_read.total_amount)
        
        event_dict = event_read.model_dump()
        print("Dict iva_percentage:", event_dict.get('iva_percentage'))
        print("Dict total_amount:", event_dict.get('total_amount'))
