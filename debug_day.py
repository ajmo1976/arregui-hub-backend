import sys
import os
from datetime import date
from sqlmodel import Session, select
from dotenv import load_dotenv

# Add backend to path to import models
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

from app.models.restaurante_models import DailyLog, MealPrice
from app.models.service_models import ServiceDetail
from app.db import engine

def debug_day_data(target_date):
    print(f"🔍 Investigando datos para la fecha: {target_date}")
    with Session(engine) as session:
        # 1. Daily Log
        log = session.exec(select(DailyLog).where(DailyLog.log_date == target_date)).first()
        if log:
            price = session.exec(
                select(MealPrice).where(
                    MealPrice.type == "ESTANDAR",
                    MealPrice.effective_date <= target_date
                ).order_by(MealPrice.effective_date.desc(), MealPrice.id.desc())
            ).first()
            p_val = price.price if price else 0.0
            
            print(f"-- Registro Diario (DailyLog) --")
            print(f"Almuerzos Vendidos: {log.lunch_sold}")
            print(f"Precio Almuerzo (efectivo): {p_val}")
            print(f"Subtotal Almuerzos: {log.lunch_sold * p_val}")
            print(f"Ingreso Desayuno: {log.breakfast_revenue}")
            print(f"Ingreso Delivery: {log.delivery_revenue}")
            
            sum_no_srv = (log.lunch_sold * p_val) + log.breakfast_revenue + log.delivery_revenue
            print(f"TOTAL (Sin Servicios): {sum_no_srv}")
        else:
            print("❌ No se encontró DailyLog para esta fecha.")

        # 2. Services / Catering
        services = session.exec(
            select(ServiceDetail).where(
                ServiceDetail.service_date >= target_date,
                ServiceDetail.service_date < target_date.replace(day=target_date.day + 1)
            )
        ).all()
        
        print(f"\n-- Servicios (ServiceDetail) --")
        srv_total = 0.0
        if services:
            for s in services:
                print(f"ID: {s.id} | Descripción: {s.description} | Monto: {s.estimated_amount}")
                srv_total += s.estimated_amount
            print(f"TOTAL Servicios: {srv_total}")
        else:
            print("❌ No hay servicios registrados para esta fecha.")

if __name__ == "__main__":
    target = date(2026, 2, 27)
    debug_day_data(target)
