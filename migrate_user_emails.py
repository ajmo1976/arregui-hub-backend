from sqlmodel import text
from app.db import engine

def migrate():
    with engine.begin() as conn:
        print("Adding receive_service_emails column to user table...")
        # Add column (PostgreSQL syntax)
        conn.execute(text("ALTER TABLE \"user\" ADD COLUMN receive_service_emails BOOLEAN DEFAULT TRUE"))
        print("Column added successfully.")

if __name__ == "__main__":
    migrate()
