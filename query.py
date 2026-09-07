import os
import psycopg2
from urllib.parse import unquote

db_url = "postgresql://postgres:91Vcn%25vq@dbagss.ccboaaw4o86h.us-east-1.rds.amazonaws.com:5432/arregui_hub"

try:
    conn = psycopg2.connect(unquote(db_url))
    cur = conn.cursor()
    
    cur.execute("SELECT count(*) FROM service_event WHERE company='Planificación'")
    print("Total Planificación events:", cur.fetchone()[0])
    
    cur.execute("SELECT count(*) FROM daily_log WHERE log_date >= '2026-07-01' AND log_date <= '2026-07-31'")
    print("Logs in July:", cur.fetchone()[0])
    
    cur.execute("SELECT request_date, id FROM service_event WHERE company='Planificación' ORDER BY request_date DESC LIMIT 5")
    print("Latest 5 Planificación events:", cur.fetchall())
    
    cur.execute("SELECT request_date, id FROM service_event WHERE company='Planificación' ORDER BY request_date ASC LIMIT 5")
    print("Earliest 5 Planificación events:", cur.fetchall())
    
    conn.close()
except Exception as e:
    print(e)
