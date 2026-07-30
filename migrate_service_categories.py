from sqlmodel import create_engine, text
import json
import re
from app.core.config import settings

engine = create_engine(str(settings.DATABASE_URL))

def migrate():
    print("Iniciando migración de categorías de servicio...")
    with engine.connect() as conn:
        # 1. Crear tabla service_category si no existe
        conn.execute(text("""
        CREATE TABLE IF NOT EXISTS service_category (
            id SERIAL PRIMARY KEY,
            name VARCHAR NOT NULL UNIQUE,
            code VARCHAR NOT NULL UNIQUE,
            created_at TIMESTAMP WITHOUT TIME ZONE DEFAULT now(),
            updated_at TIMESTAMP WITHOUT TIME ZONE DEFAULT now(),
            created_by VARCHAR,
            updated_by VARCHAR
        )
        """))
        print("Tabla service_category asegurada.")
        
        # 2. Insertar categorías base
        categories = [
            (1, 'Almuerzos Comedor', 'ALMUERZO'),
            (2, 'Servicios Especiales', 'ESPECIAL'),
            (3, 'Planificación CEP', 'CEP'),
            (4, 'Planificación Metropolitano', 'METRO')
        ]
        
        for cat_id, name, code in categories:
            conn.execute(text("""
                INSERT INTO service_category (id, name, code)
                VALUES (:id, :name, :code)
                ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name, code = EXCLUDED.code
            """), {"id": cat_id, "name": name, "code": code})
        print("Categorías base insertadas.")
        
        # Resetear secuencia
        conn.execute(text("SELECT setval('service_category_id_seq', (SELECT MAX(id) FROM service_category))"))

        # 3. Agregar columnas a daily_log
        for col, col_def in [("service_category_id", "INTEGER REFERENCES service_category(id)"), ("structured_data", "JSONB DEFAULT '{}'")]:
            try:
                conn.execute(text(f"ALTER TABLE daily_log ADD COLUMN {col} {col_def}"))
                print(f"Columna {col} añadida a daily_log.")
            except Exception as e:
                if "already exists" in str(e).lower():
                    print(f"La columna {col} ya existe en daily_log.")
                else:
                    print(f"Error al añadir {col} en daily_log: {e}")

        # 4. Agregar columnas a service_detail
        for col, col_def in [("service_category_id", "INTEGER REFERENCES service_category(id)"), ("structured_data", "JSONB DEFAULT '{}'")]:
            try:
                conn.execute(text(f"ALTER TABLE service_detail ADD COLUMN {col} {col_def}"))
                print(f"Columna {col} añadida a service_detail.")
            except Exception as e:
                if "already exists" in str(e).lower():
                    print(f"La columna {col} ya existe en service_detail.")
                else:
                    print(f"Error al añadir {col} en service_detail: {e}")
        
        conn.commit()
        
        # 5. Migrar datos de daily_log
        print("Migrando daily_log...")
        logs = conn.execute(text("SELECT id, observations FROM daily_log WHERE observations IS NOT NULL")).fetchall()
        for log_id, obs in logs:
            if not obs: continue
            
            # Buscar DESGLOSE_ALMUERZOS
            match1 = re.search(r'\[DESGLOSE_ALMUERZOS:\s*T1=(\d+|),\s*T2=(\d+|),\s*T3=(\d+|),\s*T4=(\d+|),\s*M=(\d+|)\]', obs)
            match2 = re.search(r'\[DESGLOSE_ALMUERZOS:\s*T1=(\d+|),\s*T2=(\d+|),\s*M=(\d+|)\]', obs)
            
            structured_data = {}
            clean_obs = obs
            
            if match1:
                structured_data = {
                    "t1": int(match1.group(1)) if match1.group(1) else 0,
                    "t2": int(match1.group(2)) if match1.group(2) else 0,
                    "t3": int(match1.group(3)) if match1.group(3) else 0,
                    "t4": int(match1.group(4)) if match1.group(4) else 0,
                    "manual": int(match1.group(5)) if match1.group(5) else 0
                }
                clean_obs = re.sub(r'\[DESGLOSE_ALMUERZOS:.*?\]\s*', '', obs)
            elif match2:
                structured_data = {
                    "t1": int(match2.group(1)) if match2.group(1) else 0,
                    "t2": int(match2.group(2)) if match2.group(2) else 0,
                    "t3": 0,
                    "t4": 0,
                    "manual": int(match2.group(3)) if match2.group(3) else 0
                }
                clean_obs = re.sub(r'\[DESGLOSE_ALMUERZOS:.*?\]\s*', '', obs)
                
            if structured_data:
                conn.execute(text("""
                    UPDATE daily_log 
                    SET service_category_id = 1, structured_data = :sd, observations = :obs
                    WHERE id = :id
                """), {"sd": json.dumps(structured_data), "obs": clean_obs.strip() or None, "id": log_id})
                
        conn.commit()

        # 6. Migrar datos de service_detail (Registros operativos de Eventos)
        print("Migrando service_detail...")
        details = conn.execute(text("""
            SELECT sd.id, sd.observations, se.company 
            FROM service_detail sd
            JOIN service_event se ON sd.event_id = se.id
            WHERE se.company = 'Planificación' AND sd.observations IS NOT NULL
        """)).fetchall()
        
        for d_id, obs, company in details:
            if not obs: continue
            
            structured_data = {}
            clean_obs = obs
            cat_id = None
            
            # Buscar Especiales
            match_esp = re.search(r'\[JSON_ESPECIALES:(.*)\]', obs)
            # Buscar CEP
            match_cep = re.search(r'\[DESGLOSE_PLANIFICACION_CEP:\s*SISTEMAS_CEP=(\d+),\s*SEG_PLC=(\d+),\s*SEG_RUICES=(\d+),\s*SEG_CENTRAL=(\d+)\]', obs)
            # Buscar Metro
            match_metro = re.search(r'\[DESGLOSE_PLANIFICACION:\s*PLC=(\d+),\s*SM=(\d+),\s*CN_PLANTA=(\d+),\s*CENAS=(\d+),\s*SC=(\d+),\s*CONC=(\d+),\s*CN_EXT=(\d+),\s*CS_EXT=(\d+)\]', obs)
            
            if match_esp:
                cat_id = 2 # ESPECIAL
                try:
                    structured_data = json.loads(match_esp.group(1))
                except:
                    pass
                clean_obs = re.sub(r'\[JSON_ESPECIALES:.*?\]\s*', '', obs)
            elif match_cep:
                cat_id = 3 # CEP
                structured_data = {
                    "sistemasCep": int(match_cep.group(1)),
                    "segPlc": int(match_cep.group(2)),
                    "segRuices": int(match_cep.group(3)),
                    "segCentral": int(match_cep.group(4))
                }
                clean_obs = re.sub(r'\[DESGLOSE_PLANIFICACION_CEP:.*?\]\s*', '', obs)
            elif match_metro:
                cat_id = 4 # METRO
                structured_data = {
                    "plc": int(match_metro.group(1)),
                    "sm": int(match_metro.group(2)),
                    "cnPlanta": int(match_metro.group(3)),
                    "cenas": int(match_metro.group(4)),
                    "sc": int(match_metro.group(5)),
                    "conc": int(match_metro.group(6)),
                    "cnExt": int(match_metro.group(7)),
                    "csExt": int(match_metro.group(8))
                }
                clean_obs = re.sub(r'\[DESGLOSE_PLANIFICACION:.*?\]\s*', '', obs)
            else:
                # legacy fallbacks?
                if "SISTEMAS_CEP=" in obs or "SEG_PLC=" in obs:
                    cat_id = 3
                    s_cep = re.search(r'SISTEMAS_CEP=(\d+)', obs)
                    s_plc = re.search(r'SEG_PLC=(\d+)', obs)
                    s_rui = re.search(r'SEG_RUICES=(\d+)', obs)
                    s_cen = re.search(r'SEG_CENTRAL=(\d+)', obs)
                    structured_data = {
                        "sistemasCep": int(s_cep.group(1)) if s_cep else 0,
                        "segPlc": int(s_plc.group(1)) if s_plc else 0,
                        "segRuices": int(s_rui.group(1)) if s_rui else 0,
                        "segCentral": int(s_cen.group(1)) if s_cen else 0
                    }
                    clean_obs = "" # Just clear it for legacy
                elif "PLC=" in obs or "SM=" in obs:
                    cat_id = 4
                    p1 = re.search(r'PLC=(\d+)', obs)
                    p2 = re.search(r'SM=(\d+)', obs)
                    p3 = re.search(r'CN_PLANTA=(\d+)', obs)
                    p4 = re.search(r'CENAS=(\d+)', obs)
                    p5 = re.search(r'SC=(\d+)', obs)
                    p6 = re.search(r'CONC=(\d+)', obs)
                    p7 = re.search(r'CN_EXT=(\d+)', obs)
                    p8 = re.search(r'CS_EXT=(\d+)', obs)
                    structured_data = {
                        "plc": int(p1.group(1)) if p1 else 0,
                        "sm": int(p2.group(1)) if p2 else 0,
                        "cnPlanta": int(p3.group(1)) if p3 else 0,
                        "cenas": int(p4.group(1)) if p4 else 0,
                        "sc": int(p5.group(1)) if p5 else 0,
                        "conc": int(p6.group(1)) if p6 else 0,
                        "cnExt": int(p7.group(1)) if p7 else 0,
                        "csExt": int(p8.group(1)) if p8 else 0
                    }
                    clean_obs = ""
                    
            if cat_id is not None:
                conn.execute(text("""
                    UPDATE service_detail 
                    SET service_category_id = :cat_id, structured_data = :sd, observations = :obs
                    WHERE id = :id
                """), {"cat_id": cat_id, "sd": json.dumps(structured_data), "obs": clean_obs.strip() or None, "id": d_id})

        conn.commit()
        print("Migración completada exitosamente.")

if __name__ == "__main__":
    migrate()
