import sys
import os
from datetime import date
from sqlmodel import Session, select, delete
from dotenv import load_dotenv

# Add backend to path to import models
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

from app.models.restaurante_models import MealPrice, MealType
from app.db import engine

load_dotenv()

def fix_prices():
    print("🛠️ Limpiando y unificando precios de platos...")
    with Session(engine) as session:
        # 1. Identificar los precios que el usuario quiere mantener (los del 2026-03-03)
        # Según el dump anterior: ID 5 ($10.8) y ID 6 ($11.7)
        # Vamos a borrar TODO lo demás y hacer que estos dos apliquen desde siempre (2025)
        
        # Primero obtenemos los valores para recrearlos o actualizarlos
        p_estandar = session.exec(select(MealPrice).where(MealPrice.id == 5)).first()
        p_sobrecena = session.exec(select(MealPrice).where(MealPrice.id == 6)).first()
        
        val_estandar = p_estandar.price if p_estandar else 10.8
        val_sobrecena = p_sobrecena.price if p_sobrecena else 11.7
        
        # 2. Borrar todos los precios existentes
        session.exec(delete(MealPrice))
        session.commit()
        
        # 3. Insertar los precios correctos con fecha efectiva antigua para que cubra todo el historial
        new_prices = [
            MealPrice(type=MealType.ESTANDAR, price=val_estandar, effective_date=date(2025, 1, 1)),
            MealPrice(type=MealType.SOBRE_CENA, price=val_sobrecena, effective_date=date(2025, 1, 1))
        ]
        
        for p in new_prices:
            session.add(p)
        
        session.commit()
        print(f"✅ Precios unificados: Estándar = ${val_estandar} | Sobre Cena = ${val_sobrecena}")
        print("💡 Ahora todos los cálculos históricos usarán estos valores.")

if __name__ == "__main__":
    fix_prices()
