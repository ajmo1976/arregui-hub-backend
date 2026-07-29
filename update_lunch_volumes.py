import sys
import os
from datetime import datetime, date, timedelta
import random
from sqlalchemy import create_engine, text
from sqlmodel import Session, select
from dotenv import load_dotenv

# Add backend to path to import models
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

from app.models.restaurante_models import DailyLog

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./restaurante.db")
engine = create_engine(DATABASE_URL)

def update_lunch_volumes():
    print("📈 Actualizando volúmenes de almuerzos (900 - 1200 diarios)...")
    with Session(engine) as session:
        # Buscamos registros de los últimos 60 días
        start_date = date.today() - timedelta(days=60)
        
        statement = select(DailyLog).where(DailyLog.log_date >= start_date)
        results = session.exec(statement).all()
        
        count = 0
        for log in results:
            # Solo actualizamos registros que parezcan ser de prueba o que tengan volúmenes bajos
            # para no afectar registros reales si los hubiera, 
            # pero como es validación, actualizamos los que tengan el flag de observaciones de la carga anterior.
            if log.observations in ["Carga automática", "Carga automática validación"]:
                log.lunch_sold = random.randint(900, 1200)
                # También escalamos un poco el delivery y desayuno para que tenga sentido con ese volumen
                log.breakfast_revenue = round(random.uniform(2000, 4500), 2)
                log.delivery_revenue = round(random.uniform(3000, 7500), 2)
                session.add(log)
                count += 1
        
        session.commit()
        print(f"✅ Se han actualizado {count} registros con el nuevo volumen operativo (900-1200 almuerzos/día).")

if __name__ == "__main__":
    update_lunch_volumes()
