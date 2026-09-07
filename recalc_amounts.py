import os
import json
from sqlalchemy import create_engine, text

DATABASE_URL = "postgresql://postgres:91Vcn%25vq@dbagss.ccboaaw4o86h.us-east-1.rds.amazonaws.com:5432/arregui_hub"
engine = create_engine(DATABASE_URL)

prices = {
    'plc': 12.54,
    'sm': 12.54,
    'sc': 10.80,
    'conc': 12.54,
    'cenas': 12.54,
    'cnExt': 12.54,
    'csExt': 12.54,
    'cnPlanta': 12.54
}

with engine.connect() as conn:
    print("--- RECALCULATING AMOUNTS FOR JULY METROPOLITANO ---")
    
    query = """
    SELECT sd.id as sd_id, se.id as se_id, sd.structured_data, se.total_amount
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
        sd_id = row[0]
        se_id = row[1]
        struct = row[2]
        old_total = row[3]
        
        if struct and isinstance(struct, dict):
            new_estimated_amount = 0.0
            
            # Recalculate based on struct
            plc = int(struct.get('plc', 0))
            sm = int(struct.get('sm', 0))
            sc = int(struct.get('sc', 0))
            conc = int(struct.get('conc', 0))
            cenas = int(struct.get('cenas', 0))
            cnext = int(struct.get('cnExt', 0))
            csext = int(struct.get('csExt', 0))
            cnplanta = int(struct.get('cnPlanta', 0))
            
            new_estimated_amount = (plc * prices['plc'] +
                                    sm * prices['sm'] +
                                    sc * prices['sc'] +
                                    conc * prices['conc'] +
                                    cenas * prices['cenas'] +
                                    cnext * prices['cnExt'] +
                                    csext * prices['csExt'] +
                                    cnplanta * prices['cnPlanta'])
            
            # Update ServiceDetail
            conn.execute(
                text("UPDATE service_detail SET estimated_amount = :amt WHERE id = :id"),
                {"amt": new_estimated_amount, "id": sd_id}
            )
            
            # Since there's one detail per event for Metropolitano (usually), update ServiceEvent too
            # We fetch all details for this event to sum them properly
            all_details_for_se = conn.execute(
                text("SELECT SUM(estimated_amount) FROM service_detail WHERE event_id = :eid"),
                {"eid": se_id}
            ).fetchone()[0]
            
            if all_details_for_se is not None:
                conn.execute(
                    text("UPDATE service_event SET total_amount = :amt WHERE id = :id"),
                    {"amt": float(all_details_for_se), "id": se_id}
                )
                print(f"Updated Event {se_id}: Amount changed to {all_details_for_se}")
                
    conn.commit()
    print("Finished recalculating amounts.")
