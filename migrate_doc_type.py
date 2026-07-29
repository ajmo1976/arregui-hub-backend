import os
from sqlalchemy import create_engine, text
from dotenv import load_dotenv

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL")
if DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg2://", 1)

engine = create_engine(DATABASE_URL)

def run_migration():
    with engine.connect() as conn:
        print("Checking inventory_purchase table...")
        # Check if document_type exists
        res = conn.execute(text("SELECT column_name FROM information_schema.columns WHERE table_name='inventory_purchase' AND column_name='document_type'"))
        if not res.fetchone():
            print("Adding document_type column to inventory_purchase...")
            conn.execute(text("ALTER TABLE inventory_purchase ADD COLUMN document_type VARCHAR DEFAULT 'Factura'"))
            conn.commit()
            print("Successfully added document_type column.")
        else:
            print("Column document_type already exists.")

if __name__ == "__main__":
    try:
        run_migration()
    except Exception as e:
        print(f"Error: {e}")
