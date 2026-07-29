from sqlmodel import Session, create_engine, select, text
from app.core.config import settings

engine = create_engine(settings.SQLALCHEMY_DATABASE_URI)

def check_db():
    with Session(engine) as session:
        print("Checking daily_log table columns...")
        try:
            result = session.execute(text("PRAGMA table_info(daily_log)"))
            columns = result.fetchall()
            for col in columns:
                print(f"Column: {col[1]}, Type: {col[2]}")
        except Exception as e:
            print(f"Error checking daily_log: {e}")

if __name__ == "__main__":
    check_db()
