from app.db import engine
from sqlalchemy import text

with engine.begin() as conn:
    try:
        conn.execute(text("ALTER TABLE service_event ADD COLUMN category_id INTEGER REFERENCES catering_category(id)"))
        print("Column category_id added successfully")
    except Exception as e:
        print("Error adding column:", e)
