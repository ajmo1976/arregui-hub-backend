from sqlmodel import create_engine, select, Session
from app.core.config import settings
from app.models.service_models import ServiceEvent

engine = create_engine(str(settings.DATABASE_URL))
with Session(engine) as session:
    events = session.exec(select(ServiceEvent)).all()
    for event in events:
        event.iva_percentage = 16.0
        subtotal = sum(d.estimated_amount for d in event.details)
        event.total_amount = subtotal * 1.16
        session.add(event)
    session.commit()
    print("All records updated to 16% IVA.")
