from sqlmodel import create_engine, text
from datetime import date
from app.core.config import settings

engine = create_engine(str(settings.DATABASE_URL))

def migrate():
    print("Iniciando migración de precios de platos...")
    with engine.connect() as conn:
        trans = conn.begin()
        try:
            # 1. Alterar tipo de columna 'type' a VARCHAR en meal_price
            # Usando CAST para convertir los valores del Enum anterior
            conn.execute(text("""
                ALTER TABLE meal_price 
                ALTER COLUMN type TYPE VARCHAR(255) 
                USING type::VARCHAR;
            """))
            print("Columna 'type' en tabla 'meal_price' convertida a VARCHAR(255).")
            
            # 2. Definir los 16 conceptos base con sus respectivos precios
            concept_prices = [
                # Almuerzos Comedor y SM (Sobre Cenas) a $10.80
                ('almuerzo_comedor', 10.80),
                ('sm_sobre_cenas', 10.80),
                # El resto a $12.54
                ('cenas_choferes', 12.54),
                ('cenas_quintas', 12.54),
                ('almuerzos_pilotos', 12.54),
                ('sistemas_cep', 12.54),
                ('seguridad_plc', 12.54),
                ('seguridad_ruices', 12.54),
                ('seguridad_central', 12.54),
                ('plc', 12.54),
                ('sm_almuerzos', 12.54),
                ('sm_cenas', 12.54),
                ('col_norte', 12.54),
                ('concentrados', 12.54),
                ('col_norte_ext', 12.54),
                ('col_sur', 12.54)
            ]
            
            # Eliminar precios anteriores de la fecha de referencia para evitar duplicados en la semilla
            reference_date = date(2025, 1, 1)
            conn.execute(text("DELETE FROM meal_price WHERE effective_date = :ref_date"), {"ref_date": reference_date})
            
            # Insertar los nuevos precios base
            for type_key, price in concept_prices:
                conn.execute(text("""
                    INSERT INTO meal_price (type, price, effective_date, created_at, updated_at, created_by, is_active)
                    VALUES (:type, :price, :effective_date, now(), now(), 1, true)
                """), {
                    "type": type_key,
                    "price": price,
                    "effective_date": reference_date
                })
                print(f"Semilla insertada: {type_key} -> ${price}")
                
            trans.commit()
            print("Migración de precios completada con éxito.")
        except Exception as e:
            trans.rollback()
            print(f"Error en la migración: {e}")
            raise e

if __name__ == "__main__":
    migrate()
