from sqlmodel import create_engine, text
from app.core.config import settings

engine = create_engine(str(settings.DATABASE_URL))

def migrate():
    print("Iniciando migración para añadir 'status_date'...")
    with engine.connect() as conn:
        # 1. Add status_date column
        try:
            print("Añadiendo columna 'status_date'...")
            conn.execute(text('ALTER TABLE service_event ADD COLUMN status_date TIMESTAMP WITHOUT TIME ZONE'))
            conn.commit()
            print("Columna 'status_date' añadida exitosamente.")
        except Exception as e:
            if "already exists" in str(e).lower():
                print("La columna 'status_date' ya existe. Saltando...")
            else:
                print(f"Error al añadir columna 'status_date': {e}")
                
        # 2. Initialize values of status_date with request_date for existing rows
        try:
            print("Inicializando valores de 'status_date' con 'request_date'...")
            conn.execute(text('UPDATE service_event SET status_date = request_date WHERE status_date IS NULL'))
            conn.commit()
            print("Valores de 'status_date' inicializados.")
        except Exception as e:
            print(f"Error al inicializar 'status_date': {e}")
            
    print("Migración finalizada.")

if __name__ == "__main__":
    migrate()
