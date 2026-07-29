from sqlmodel import create_engine, text
from app.core.config import settings

engine = create_engine(str(settings.DATABASE_URL))

def migrate_multi_currency():
    print("Iniciando migración para multi-moneda...")
    
    # Table: inventory_purchase
    purch_cols = [
        ("currency", "VARCHAR DEFAULT 'USD'"),
        ("exchange_rate", "DOUBLE PRECISION")
    ]
    
    # Table: inventory_payment
    pay_cols = [
        ("currency", "VARCHAR DEFAULT 'USD'"),
        ("exchange_rate", "DOUBLE PRECISION")
    ]
    
    with engine.connect() as conn:
        # Migrate inventory_purchase
        for col_name, col_type in purch_cols:
            try:
                print(f"Añadiendo columna {col_name} a inventory_purchase...")
                conn.execute(text(f'ALTER TABLE inventory_purchase ADD COLUMN {col_name} {col_type}'))
                conn.commit()
            except Exception as e:
                print(f"Nota: {e}")
                
        # Migrate inventory_payment
        for col_name, col_type in pay_cols:
            try:
                print(f"Añadiendo columna {col_name} a inventory_payment...")
                conn.execute(text(f'ALTER TABLE inventory_payment ADD COLUMN {col_name} {col_type}'))
                conn.commit()
            except Exception as e:
                print(f"Nota: {e}")
                
    print("Migración de multi-moneda finalizada.")

if __name__ == "__main__":
    migrate_multi_currency()
