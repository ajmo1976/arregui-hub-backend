from sqlalchemy import inspect, create_engine
from app.db import settings

engine = create_engine(settings.DATABASE_URL, echo=False)
inspector = inspect(engine)
try:
    columns = [c['name'] for c in inspector.get_columns('inventory_purchase')]
    print(f"Columns in inventory_purchase: {columns}")
except Exception as e:
    print(f"Error checking inventory_purchase: {e}")

try:
    columns_pay = [c['name'] for c in inspector.get_columns('inventory_payment')]
    print(f"Columns in inventory_payment: {columns_pay}")
except Exception as e:
    print(f"Error checking inventory_payment: {e}")
