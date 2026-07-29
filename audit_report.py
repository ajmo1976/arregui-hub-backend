from sqlmodel import Session, create_engine, select, text
from app.core.config import settings

engine = create_engine(str(settings.DATABASE_URL))

with Session(engine) as session:
    try:
        logs = session.execute(text('SELECT table_name, action, record_id, timestamp FROM audit_log ORDER BY timestamp DESC')).fetchall()
        print("\n--- AUDIT LOG SUMMARY ---")
        for log in logs:
            print(f"[{log.timestamp}] Table: {log.table_name}, Action: {log.action}, ID: {log.record_id}")
        if not logs:
            print("No audit logs found.")
    except Exception as e:
        print(f"Error reading audit_log: {e}")
    print("-------------------------\n")
