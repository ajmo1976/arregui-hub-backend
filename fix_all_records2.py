from sqlmodel import create_engine, Session, select
from app.core.config import settings
from app.models.service_models import ServiceEvent
from app.models.system_models import SystemParameter

engine = create_engine(str(settings.DATABASE_URL))

with Session(engine) as session:
    iva_param = session.exec(select(SystemParameter).where(SystemParameter.name.ilike('%IVA%'), SystemParameter.is_active == True)).first()
    active_iva = float(iva_param.value) if iva_param else 16.0
    
    events = session.exec(select(ServiceEvent)).all()
    for ev in events:
        ev.iva_percentage = active_iva
        subtotal = sum(d.estimated_amount for d in ev.details)
        ev.total_amount = subtotal * (1 + (active_iva / 100))
        session.add(ev)
    
    session.commit()
    print(f"Fixed {len(events)} events with IVA {active_iva}")
