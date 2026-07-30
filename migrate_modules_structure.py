import datetime
from sqlmodel import create_engine, text
from app.core.config import settings

engine = create_engine(str(settings.DATABASE_URL))

def run_migration():
    print("Iniciando migración de categorías por módulo...")
    with engine.connect() as conn:
        # 1. Upsert/Actualizar service_category con IDs modulares
        print("Upserting service_category rows...")
        now = datetime.datetime.utcnow()
        categories = [
            (1, 'Servicios', 'SERVICIOS'),
            (2, 'Registros', 'REGISTROS'),
            (3, 'Clientes', 'CLIENTES'),
            (4, 'Proveedores', 'PROVEEDORES'),
            (5, 'Inventario', 'INVENTARIO')
        ]
        
        for cid, name, code in categories:
            conn.execute(text("""
                INSERT INTO service_category (id, name, code, created_at, updated_at)
                VALUES (:id, :name, :code, :now, :now)
                ON CONFLICT (id) DO UPDATE
                SET name = :name, code = :code, updated_at = :now
            """), {"id": cid, "name": name, "code": code, "now": now})
        
        # 2. Actualizar daily_log a service_category_id = 2 (Registros)
        print("Actualizando daily_log a service_category_id = 2...")
        conn.execute(text("UPDATE daily_log SET service_category_id = 2"))
        
        # 3. Actualizar service_detail de planificaciones a service_category_id = 2 (Registros)
        print("Actualizando service_detail (Planificación) a service_category_id = 2...")
        conn.execute(text("""
            UPDATE service_detail
            SET service_category_id = 2
            FROM service_event
            WHERE service_detail.event_id = service_event.id 
              AND service_event.company = 'Planificación'
        """))
        
        # 4. Actualizar service_detail (Servicios personalizados) a service_category_id = 1 (Servicios)
        print("Actualizando service_detail (Servicios) a service_category_id = 1...")
        conn.execute(text("""
            UPDATE service_detail
            SET service_category_id = 1
            FROM service_event
            WHERE service_detail.event_id = service_event.id 
              AND (service_event.company IS NULL OR service_event.company != 'Planificación')
        """))
        
        conn.commit()
    print("Migración completada exitosamente!")

if __name__ == "__main__":
    run_migration()
