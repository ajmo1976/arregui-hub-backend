from sqlmodel import create_engine, text
from app.core.config import settings

engine = create_engine(str(settings.DATABASE_URL))

def migrate():
    print("Iniciando migración de la tabla 'service_event'...")
    with engine.connect() as conn:
        # 1. Add company column
        try:
            print("Añadiendo columna 'company'...")
            conn.execute(text('ALTER TABLE service_event ADD COLUMN company VARCHAR'))
            conn.commit()
            print("Columna 'company' añadida exitosamente.")
        except Exception as e:
            if "already exists" in str(e).lower():
                print("La columna 'company' ya existe. Saltando...")
            else:
                print(f"Error al añadir columna 'company': {e}")
        
        # 2. Drop NOT NULL constraint on cost_center
        try:
            print("Haciendo 'cost_center' opcional (permitir NULL)...")
            conn.execute(text('ALTER TABLE service_event ALTER COLUMN cost_center DROP NOT NULL'))
            conn.commit()
            print("Columna 'cost_center' ahora es opcional.")
        except Exception as e:
            print(f"Error al modificar 'cost_center': {e}")
            
    print("Migración finalizada.")

if __name__ == "__main__":
    migrate()
