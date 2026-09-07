import os
from sqlalchemy import create_engine, text

DATABASE_URL = "postgresql://postgres:91Vcn%25vq@dbagss.ccboaaw4o86h.us-east-1.rds.amazonaws.com:5432/arregui_hub"
engine = create_engine(DATABASE_URL)

with engine.connect() as conn:
    print("--- MEAL PRICES ---")
    prices = conn.execute(text("SELECT type, price, effective_date FROM meal_price ORDER BY effective_date")).fetchall()
    for row in prices:
        print(row)
    
    print("\n--- DAILY LOGS JULY (METROPOLITANO) ---")
    res_logs = conn.execute(text("SELECT log_date, lunch_sold, structured_data FROM daily_log WHERE EXTRACT(MONTH FROM log_date) = 7 AND service_category_id = 1 ORDER BY log_date")).fetchall()
    for row in res_logs:
        print(row)
