from datetime import datetime, time, date
from sqlmodel import Session, select, func, and_
from app.db import engine
from app.models.service_models import ServiceEvent, ServiceDetail

s_date = date(2026, 6, 1)
e_date = date(2026, 6, 30)
s_dt = datetime.combine(s_date, time.min)
e_dt = datetime.combine(e_date, time.max)

with Session(engine) as session:
    s_stats = session.exec(
        select(func.sum(ServiceDetail.estimated_amount), func.count(ServiceDetail.id))
        .join(ServiceEvent, ServiceDetail.event_id == ServiceEvent.id)
        .where(
            and_(
                ServiceDetail.service_date >= s_dt,
                ServiceDetail.service_date <= e_dt,
                func.lower(ServiceEvent.status).in_(["abierto", "pendiente", "aprobado", "en proceso", "cerrado", "facturado", "cobrado"])
            )
        )
    ).first()
    print("s_stats:", s_stats)
