import sys
import os
from datetime import date
from sqlmodel import Session, select
from dotenv import load_dotenv

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
from app.models.restaurante_models import DailyLog, MealPrice
from app.db import engine

def fetch_precise_log(target_date):
    with Session(engine) as session:
        log = session.exec(select(DailyLog).where(DailyLog.log_date == target_date)).first()
        if log:
            for key, val in log.__dict__.items():
                if not key.startswith('_'):
                    print(f"{key}: {val}")

if __name__ == "__main__":
    fetch_precise_log(date(2026, 2, 27))
