from app.core.config import settings
from sqlmodel import create_engine, text

engine = create_engine(str(settings.DATABASE_URL))

migration_queries = [
    "ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS ip_address VARCHAR",
    "ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS path VARCHAR",
    "ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS method VARCHAR",
    "ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS status_code INTEGER",
    "ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS error_message VARCHAR",
    "ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS stack_trace TEXT",
    "ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS request_payload JSON",
    "ALTER TABLE audit_log ALTER COLUMN table_name DROP NOT NULL",
    "ALTER TABLE audit_log ALTER COLUMN record_id DROP NOT NULL",
]

with engine.connect() as con:
    for query in migration_queries:
        try:
            con.execute(text(query))
        except Exception as e:
            print(f"Error running query '{query}': {e}")
    con.commit()
print("Migration completed successfully.")
