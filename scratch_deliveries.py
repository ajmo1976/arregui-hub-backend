import os
import json
import csv
from datetime import datetime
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
    
    csv_file = '/Users/arnaldomartinez/Documents/Documentos - Mac mini de Arnaldo/ArreguiHub/backend/Metropolitano_Deliveries_Julio_2026.csv'
    
    prices = {
        'plc': 12.54,
        'sm': 12.54, # SM Almuerzos/Cenas
        'sc': 10.80, # SM Sobre Cenas
        'conc': 12.54,
        'cenas': 12.54,
        'cnExt': 12.54,
        'csExt': 12.54,
        'cnPlanta': 12.54
    }
    
    total_amounts = {k: 0.0 for k in prices.keys()}
    total_counts = {k: 0 for k in prices.keys()}
    grand_total_amount = 0.0
    
    with open(csv_file, mode='w', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(['Fecha', 'PLC', 'SM (Alm/Cen)', 'SM (Sobre Cenas)', 'Concentrados', 'Cenas', 'ColNorte Ext', 'ColSur Ext', 'ColNorte Planta', 'Monto Total Día ($)'])
        
        for row in res:
            date_val = row[0]
            struct = row[1]
            
            if not struct or not isinstance(struct, dict):
                continue
                
            plc = int(struct.get('plc', 0))
            sm = int(struct.get('sm', 0))
            sc = int(struct.get('sc', 0))
            conc = int(struct.get('conc', 0))
            cenas = int(struct.get('cenas', 0))
            cnext = int(struct.get('cnExt', 0))
            csext = int(struct.get('csExt', 0))
            cnplanta = int(struct.get('cnPlanta', 0))
            
            day_total = (plc * prices['plc'] +
                         sm * prices['sm'] +
                         sc * prices['sc'] +
                         conc * prices['conc'] +
                         cenas * prices['cenas'] +
                         cnext * prices['cnExt'] +
                         csext * prices['csExt'] +
                         cnplanta * prices['cnPlanta'])
                         
            grand_total_amount += day_total
            
            total_counts['plc'] += plc
            total_counts['sm'] += sm
            total_counts['sc'] += sc
            total_counts['conc'] += conc
            total_counts['cenas'] += cenas
            total_counts['cnExt'] += cnext
            total_counts['csExt'] += csext
            total_counts['cnPlanta'] += cnplanta
            
            writer.writerow([
                date_val.strftime('%Y-%m-%d'),
                plc, sm, sc, conc, cenas, cnext, csext, cnplanta,
                f"{day_total:.2f}"
            ])
            
        writer.writerow([])
        writer.writerow(['TOTALES', 
                         total_counts['plc'], total_counts['sm'], total_counts['sc'], 
                         total_counts['conc'], total_counts['cenas'], total_counts['cnExt'], 
                         total_counts['csExt'], total_counts['cnPlanta'], 
                         f"{grand_total_amount:.2f}"])
                         
    print(f"Grand Total Deliveries: {sum(total_counts.values())}")
    print(f"Grand Total Amount: {grand_total_amount:.2f}")
    for k, v in total_counts.items():
        print(f"{k}: {v} (Amount: {v * prices[k]:.2f})")
