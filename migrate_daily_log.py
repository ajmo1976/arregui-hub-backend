import sys
import os
from sqlmodel import create_engine, text
from app.core.config import settings

def migrate():
    engine = create_engine(settings.DATABASE_URL)
    
    commands = [
        "ALTER TABLE daily_log ADD COLUMN IF NOT EXISTS delivery_lunch INTEGER DEFAULT 0;",
        "ALTER TABLE daily_log ADD COLUMN IF NOT EXISTS delivery_dinner INTEGER DEFAULT 0;",
        "ALTER TABLE daily_log ADD COLUMN IF NOT EXISTS delivery_night INTEGER DEFAULT 0;",
        "ALTER TABLE daily_log ADD COLUMN IF NOT EXISTS delivery_revenue FLOAT DEFAULT 0.0;",
        "ALTER TABLE daily_log ADD COLUMN IF NOT EXISTS created_by INTEGER;",
        "ALTER TABLE daily_log ADD COLUMN IF NOT EXISTS updated_by INTEGER;",
        "ALTER TABLE daily_log ADD COLUMN IF NOT EXISTS is_active BOOLEAN DEFAULT TRUE;"
    ]
    
    with engine.connect() as conn:
        print("Starting migration for daily_log table...")
        for cmd in commands:
            try:
                conn.execute(text(cmd))
                conn.commit()
                print(f"Executed: {cmd}")
            except Exception as e:
                print(f"Error executing {cmd}: {e}")
        print("Migration finished.")

if __name__ == "__main__":
    migrate()
