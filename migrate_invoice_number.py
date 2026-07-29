from sqlmodel import create_engine, text
from app.core.config import settings

engine = create_engine(str(settings.DATABASE_URL))

def migrate():
    print("Iniciando migración para añadir 'invoice_number'...")
    with engine.connect() as conn:
        try:
            print("Añadiendo columna 'invoice_number'...")
            conn.execute(text('ALTER TABLE service_event ADD COLUMN invoice_number VARCHAR(100)'))
            conn.commit()
            print("Columna 'invoice_number' añadida exitosamente.")
        except Exception as e:
            if "already exists" in str(e).lower():
                print("La columna 'invoice_number' ya existe. Saltando...")
            else:
                print(f"Error al añadir columna 'invoice_number': {e}")
                
    print("Migración finalizada.")

if __name__ == "__main__":
    migrate()
