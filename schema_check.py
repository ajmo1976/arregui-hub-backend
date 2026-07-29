from sqlalchemy import create_engine, inspect
from app.core.config import settings

engine = create_engine(str(settings.DATABASE_URL))
inspector = inspect(engine)
columns = inspector.get_columns("user")
print("User table columns:", [c['name'] for c in columns])
