from sqlmodel import create_engine, Session, select
from app.core.config import settings
from app.models.service_models import ServiceEvent

engine = create_engine(str(settings.DATABASE_URL))
with Session(engine) as session:
    events = session.exec(select(ServiceEvent)).all()
    for ev in events:
        print(f"Event {ev.id}: iva_percentage = {ev.iva_percentage}")
