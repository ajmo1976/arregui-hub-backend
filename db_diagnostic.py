from sqlmodel import Session, create_engine, select, text
from app.core.config import settings
from sqlalchemy import inspect

print(f"Connecting to: {settings.DATABASE_URL}")
engine = create_engine(str(settings.DATABASE_URL))

with Session(engine) as session:
    inspector = inspect(engine)
    tables = inspector.get_table_names()
    print("\n--- DB STATUS REPORT ---")
    for table in tables:
        try:
            count = session.execute(text(f'SELECT COUNT(*) FROM "{table}"')).scalar()  # nosec B608
            print(f"Table '{table}': {count} records")
        except Exception as e:
            print(f"Table '{table}': ERROR ({str(e)[:50]}...)")
    print("------------------------\n")
