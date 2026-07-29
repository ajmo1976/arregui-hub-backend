from sqlmodel import create_engine, text
from app.core.config import settings

# AWS RDS Connection
engine = create_engine(str(settings.DATABASE_URL))

def migrate_purchases():
    print("Iniciando migración de la tabla 'inventory_purchase'...")
    columns_to_add = [
        ("amount_paid", "DOUBLE PRECISION DEFAULT 0.0"),
        ("payment_status", "VARCHAR DEFAULT 'Pendiente'")
    ]
    
    with engine.connect() as conn:
        for col_name, col_type in columns_to_add:
            try:
                print(f"Añadiendo columna {col_name}...")
                conn.execute(text(f'ALTER TABLE inventory_purchase ADD COLUMN {col_name} {col_type}'))
                conn.commit()
                print(f"Columna {col_name} añadida exitosamente.")
            except Exception as e:
                if "already exists" in str(e).lower():
                    print(f"La columna {col_name} ya existe. Saltando...")
                else:
                    print(f"Error al añadir {col_name}: {e}")
        conn.commit()
    print("Migración finalizada.")

if __name__ == "__main__":
    migrate_purchases()
