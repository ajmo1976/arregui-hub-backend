from sqlmodel import create_engine, text
from app.core.config import settings

engine = create_engine(str(settings.DATABASE_URL))

def migrate_payment_proof():
    print("Iniciando migración para comprobantes de pago...")
    
    with engine.connect() as conn:
        try:
            print("Añadiendo columna proof_image_url a inventory_payment...")
            conn.execute(text('ALTER TABLE inventory_payment ADD COLUMN proof_image_url VARCHAR'))
            conn.commit()
            print("Columna añadida con éxito.")
        except Exception as e:
            print(f"Nota: {e}")
                
    print("Migración finalizada.")

if __name__ == "__main__":
    migrate_payment_proof()
