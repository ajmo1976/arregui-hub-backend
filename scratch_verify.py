import os
import json
from sqlalchemy import create_engine, text

DATABASE_URL = "postgresql://postgres:91Vcn%25vq@dbagss.ccboaaw4o86h.us-east-1.rds.amazonaws.com:5432/arregui_hub"
engine = create_engine(DATABASE_URL)

with engine.connect() as conn:
    print("--- CHECKING COL NORTE ON 17 JUL ---")
    query = """
    SELECT sd.id, sd.structured_data, sd.service_date
    FROM service_event se
    JOIN service_detail sd ON se.id = sd.event_id
    WHERE EXTRACT(MONTH FROM sd.service_date) = 7
    AND se.cost_center = 'Metropolitano'
    AND sd.service_date = '2026-07-17'
    """
    
    res = conn.execute(text(query)).fetchall()
    
    for row in res:
        print(f"Date: {row[2]}, ID: {row[0]}, struct: {row[1]}")
