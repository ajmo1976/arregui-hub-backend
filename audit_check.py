from app.db import engine
from sqlalchemy import text
with engine.connect() as conn:
    c = conn.execute(text('SELECT COUNT(*) FROM audit_log')).scalar()
    print("Audit Log Records:", c)
