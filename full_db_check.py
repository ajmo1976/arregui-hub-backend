from sqlmodel import Session, create_engine, select, text
from app.core.config import settings
from sqlalchemy import inspect

engine = create_engine(str(settings.DATABASE_URL))

with Session(engine) as session:
    inspector = inspect(engine)
    tables = inspector.get_table_names()
    print("Database Counts:")
    for table in tables:
        try:
            count = session.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar()  # nosec B608
            print(f"  {table}: {count}")
        except Exception as e:
            print(f"  {table}: ERROR ({e})")
