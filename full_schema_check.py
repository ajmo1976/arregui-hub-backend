from sqlalchemy import create_engine, text
from app.core.config import settings

engine = create_engine(str(settings.DATABASE_URL))
with engine.connect() as conn:
    schemas = conn.execute(text("SELECT schema_name FROM information_schema.schemata;")).fetchall()
    print("Schemas:", [s[0] for s in schemas])
    
    # Check for tables in all schemas except system ones
    for schema in [s[0] for s in schemas if s[0] not in ('information_schema', 'pg_catalog', 'rdsadmin')]:
        print(f"\n--- Tables in schema: {schema} ---")
        tables = conn.execute(text(f"SELECT table_name FROM information_schema.tables WHERE table_schema='{schema}';")).fetchall()  # nosec B608
        for t in tables:
            count = conn.execute(text(f'SELECT COUNT(*) FROM "{schema}"."{t[0]}"')).scalar()  # nosec B608
            print(f"  {t[0]}: {count}")
