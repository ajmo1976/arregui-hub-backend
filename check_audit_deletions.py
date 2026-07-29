from sqlmodel import Session, create_engine, select
from app.core.config import settings
from app.models.base_models import AuditLog, ActionType

engine = create_engine(str(settings.DATABASE_URL))

with Session(engine) as session:
    logs = session.exec(select(AuditLog).where(AuditLog.table_name == "product").where(AuditLog.action == ActionType.DELETE)).all()
    print(f"Product deletions found: {len(logs)}")
    for log in logs:
        print(f"  ID: {log.record_id}, Time: {log.timestamp}")
