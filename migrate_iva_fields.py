from sqlmodel import create_engine, text
from app.core.config import settings

engine = create_engine(str(settings.DATABASE_URL))

def migrate():
    print("Iniciando migración de la tabla 'service_event' para IVA...")
    with engine.connect() as conn:
        try:
            print("Añadiendo columna 'iva_percentage'...")
            conn.execute(text('ALTER TABLE service_event ADD COLUMN iva_percentage FLOAT DEFAULT 0.0'))
            conn.commit()
            print("Columna 'iva_percentage' añadida exitosamente.")
        except Exception as e:
            if "already exists" in str(e).lower() or "duplicate column" in str(e).lower():
                print("La columna 'iva_percentage' ya existe. Saltando...")
            else:
                print(f"Error al añadir columna 'iva_percentage': {e}")
                
        try:
            print("Añadiendo columna 'total_amount'...")
            conn.execute(text('ALTER TABLE service_event ADD COLUMN total_amount FLOAT DEFAULT 0.0'))
            conn.commit()
            print("Columna 'total_amount' añadida exitosamente.")
        except Exception as e:
            if "already exists" in str(e).lower() or "duplicate column" in str(e).lower():
                print("La columna 'total_amount' ya existe. Saltando...")
            else:
                print(f"Error al añadir columna 'total_amount': {e}")

    print("Migración finalizada.")

if __name__ == "__main__":
    migrate()
