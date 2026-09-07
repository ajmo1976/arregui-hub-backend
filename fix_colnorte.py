import os
import json
from sqlalchemy import create_engine, text

DATABASE_URL = "postgresql://postgres:91Vcn%25vq@dbagss.ccboaaw4o86h.us-east-1.rds.amazonaws.com:5432/arregui_hub"
engine = create_engine(DATABASE_URL)

with engine.connect() as conn:
    print("--- FIXING COL NORTE -11 ON 17 JUL AND REMOVING cnExt ---")
    
    query = """
    SELECT sd.id, sd.structured_data, sd.service_date
    FROM service_event se
    JOIN service_detail sd ON se.id = sd.event_id
    WHERE EXTRACT(MONTH FROM sd.service_date) = 7
    AND (
        se.cost_center = 'Metropolitano' 
        OR se.title ILIKE '%Metropolitano%'
        OR sd.structured_data::text LIKE '%plc%'
        OR sd.structured_data::text LIKE '%conc%'
    )
    """
    
    res = conn.execute(text(query)).fetchall()
    
    for row in res:
        detail_id = row[0]
        struct = row[1]
        
        if struct and isinstance(struct, dict):
            changed = False
            if 'cnPlanta' in struct and struct['cnPlanta'] == -11:
                struct['cnPlanta'] = 0
                changed = True
                
            if 'cnExt' in struct:
                del struct['cnExt']
                changed = True
                
            if changed:
                update_query = text("UPDATE service_detail SET structured_data = :data WHERE id = :id")
                conn.execute(update_query, {"data": json.dumps(struct), "id": detail_id})
                print(f"Updated record {detail_id}")
                
    conn.commit()
    print("Done fixing database.")
