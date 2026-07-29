from sqlmodel import create_engine, text
from app.core.config import settings

def migrate():
    engine = create_engine(settings.DATABASE_URL)
    
    commands = [
        """
        CREATE TABLE IF NOT EXISTS meal_price (
            id SERIAL PRIMARY KEY,
            type VARCHAR(50) NOT NULL,
            price FLOAT NOT NULL DEFAULT 0.0,
            effective_date DATE NOT NULL,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            created_by INTEGER,
            updated_by INTEGER,
            is_active BOOLEAN DEFAULT TRUE
        );
        """
    ]
    
    with engine.connect() as conn:
        print("Creating meal_price table...")
        for cmd in commands:
            try:
                conn.execute(text(cmd))
                conn.commit()
                print("Table created/verified.")
            except Exception as e:
                print(f"Error: {e}")

if __name__ == "__main__":
    migrate()
