from sqlmodel import Session, select
from app.db import engine, AuditLog
from datetime import datetime
import json

def check_errors():
    with Session(engine) as session:
        # Get last 10 errors
        statement = select(AuditLog).where(AuditLog.path.like("%whatsapp%")).order_by(AuditLog.timestamp.desc()).limit(10)
        results = session.exec(statement).all()
        
        if not results:
            print("No errors found in AuditLog for WhatsApp.")
            return

        for err in results:
            print(f"--- ERROR {err.id} ---")
            print(f"Time: {err.timestamp}")
            print(f"Method: {err.method} {err.path}")
            print(f"Message: {err.error_message}")
            if err.stack_trace:
                print(f"Stack Trace: {err.stack_trace[:500]}...") # Only first 500 chars
            if err.request_payload:
                print(f"Payload: {json.dumps(err.request_payload, indent=2)}")
            print("-" * 20)

if __name__ == "__main__":
    check_errors()
