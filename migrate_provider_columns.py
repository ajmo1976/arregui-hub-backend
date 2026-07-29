from sqlmodel import create_engine, text
from app.core.config import settings

# AWS RDS Connection
engine = create_engine(str(settings.DATABASE_URL))

def migrate():
    print("Iniciando migración de la tabla 'provider'...")
    columns_to_add = [
        ("bank_name", "VARCHAR"),
        ("account_number", "VARCHAR"),
        ("account_type", "VARCHAR"),
        ("credit_days", "INTEGER DEFAULT 0"),
        ("credit_limit", "DOUBLE PRECISION DEFAULT 0.0"),
        ("ruc_doc_url", "VARCHAR"),
        ("sanitary_cert_url", "VARCHAR"),
        ("is_active", "BOOLEAN DEFAULT TRUE")
    ]
    
    with engine.connect() as conn:
        for col_name, col_type in columns_to_add:
            try:
                print(f"Añadiendo columna {col_name}...")
                conn.execute(text(f'ALTER TABLE provider ADD COLUMN {col_name} {col_type}'))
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
    migrate()
