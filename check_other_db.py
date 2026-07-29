from sqlmodel import Session, create_engine, select, text
from sqlalchemy import inspect

db_name = "forms_migration"
url = f"postgresql://postgres:91Vcn%25vq@dbagss.ccboaaw4o86h.us-east-1.rds.amazonaws.com:5432/{db_name}"
print(f"Checking: {url}")
engine = create_engine(url)

with Session(engine) as session:
    inspector = inspect(engine)
    tables = inspector.get_table_names()
    print(f"\n--- {db_name} STATUS REPORT ---")
    for table in tables:
        try:
            count = session.execute(text(f'SELECT COUNT(*) FROM "{table}"')).scalar()  # nosec B608
            print(f"Table '{table}': {count} records")
        except Exception as e:
            print(f"Table '{table}': ERROR ({str(e)[:50]}...)")
    print("------------------------\n")
