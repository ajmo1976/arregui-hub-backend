import os
import json
from sqlalchemy import create_engine, text

DATABASE_URL = "postgresql://postgres:91Vcn%25vq@dbagss.ccboaaw4o86h.us-east-1.rds.amazonaws.com:5432/arregui_hub"
engine = create_engine(DATABASE_URL)

with engine.connect() as conn:
    query = """
    SELECT 
        sd.service_date,
        sd.structured_data
    FROM service_event se
    JOIN service_detail sd ON se.id = sd.event_id
    WHERE EXTRACT(MONTH FROM sd.service_date) = 7
    AND (
        se.cost_center = 'Metropolitano' 
        OR se.title ILIKE '%Metropolitano%'
        OR sd.structured_data::text LIKE '%plc%'
        OR sd.structured_data::text LIKE '%conc%'
    )
    ORDER BY sd.service_date
    """
    
    res = conn.execute(text(query)).fetchall()
    
    print("--- COL NORTE DATA IN DATABASE ---")
    print(f"{'Date':<15} | {'cnPlanta':<10} | {'cnExt':<10} | {'Any other cn keys':<20} | {'Raw JSON'}")
    
    for row in res:
        date_val = row[0].strftime('%d %b')
        struct = row[1]
        
        if not struct or not isinstance(struct, dict):
            continue
            
        cnplanta = struct.get('cnPlanta', 0)
        cnext = struct.get('cnExt', 0)
        
        # Find any other key that starts with 'cn' or has 'norte'
        other_cn_keys = {k: v for k, v in struct.items() if ('cn' in k.lower() or 'norte' in k.lower()) and k not in ['cnPlanta', 'cnExt']}
        
        print(f"{date_val:<15} | {cnplanta:<10} | {cnext:<10} | {str(other_cn_keys):<20} | {struct}")
