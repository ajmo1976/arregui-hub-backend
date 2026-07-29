import sys
import os
from datetime import datetime, date, timedelta
import random
from sqlalchemy import create_engine, text
from sqlmodel import Session, select, SQLModel
from dotenv import load_dotenv

# Add backend to path to import models
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

from app.models.user_models import User, Role
from app.models.inventory_models import Product, Category, Provider, InventoryMovement, Warehouse, UnitOfMeasure, ProductType, MovementReason, MovementType
from app.models.restaurante_models import DailyLog, MealPrice, Client, MealType, Event, RequestStatus
from app.models.service_models import CateringCategory, CateringMenuItem, ServiceEvent, ServiceDetail

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./restaurante.db")
engine = create_engine(DATABASE_URL)

def add_indexes():
    print("🚀 Agregando índices para optimización...")
    indexes = [
        # Inventario
        "CREATE INDEX IF NOT EXISTS idx_inv_mov_product_id ON inventory_movement (product_id)",
        "CREATE INDEX IF NOT EXISTS idx_inv_mov_created_at ON inventory_movement (created_at)",
        "CREATE INDEX IF NOT EXISTS idx_inv_mov_type ON inventory_movement (type)",
        "CREATE INDEX IF NOT EXISTS idx_product_category ON product (category_id)",
        
        # Restaurante / Registro Diario
        "CREATE INDEX IF NOT EXISTS idx_daily_log_date ON daily_log (log_date)",
        "CREATE INDEX IF NOT EXISTS idx_meal_price_effective ON meal_price (effective_date)",
        
        # Eventos de Restaurante
        "CREATE INDEX IF NOT EXISTS idx_event_customer ON event (customer_id)",
        "CREATE INDEX IF NOT EXISTS idx_event_start_time ON event (start_time)",
        
        # Servicios / Catering
        "CREATE INDEX IF NOT EXISTS idx_service_event_request_date ON service_event (request_date)",
        "CREATE INDEX IF NOT EXISTS idx_service_detail_service_date ON service_detail (service_date)",
        "CREATE INDEX IF NOT EXISTS idx_service_detail_event ON service_detail (event_id)"
    ]
    
    with engine.connect() as conn:
        for idx in indexes:
            try:
                conn.execute(text(idx))
                conn.commit()
            except Exception as e:
                print(f"⚠️ Nota sobre índice: {e}")

def seed_data():
    with Session(engine) as session:
        print("🌱 Iniciando carga de datos ficticios (2 meses)...")
        
        # 1. Roles y Usuarios
        role = session.exec(select(Role).where(Role.name == "Admin")).first()
        if not role:
            role = Role(name="Admin", description="Administrador General")
            session.add(role)
            session.commit()
            session.refresh(role)
        
        user = session.exec(select(User).where(User.email == "admin@arregui.com")).first()
        if not user:
            user = User(
                email="admin@arregui.com", 
                first_name="Admin", 
                last_name="Sistema", 
                full_name="Admin Sistema", 
                role_id=role.id, 
                hashed_password="hashed_placeholder"
            )
            session.add(user)
            session.commit()
            session.refresh(user)

        # 2. Almacenes y Proveedores
        wh = session.exec(select(Warehouse).where(Warehouse.name == "Almacén Principal")).first()
        if not wh:
            wh = Warehouse(name="Almacén Principal", location="Sede Central")
            session.add(wh)
            session.commit()
            session.refresh(wh)

        prov = session.exec(select(Provider).where(Provider.name == "Distribuidora Arregui")).first()
        if not prov:
            prov = Provider(name="Distribuidora Arregui", ruc_dni="20123456789", contact_person="Juan Pérez")
            session.add(prov)
            session.commit()
            session.refresh(prov)

        # 3. Categorías y Productos
        cats = ["Proteínas", "Vegetales", "Abarrotes"]
        cat_objs = []
        for c in cats:
            obj = session.exec(select(Category).where(Category.name == c)).first()
            if not obj:
                obj = Category(name=c)
                session.add(obj)
            cat_objs.append(obj)
        session.commit()
        for o in cat_objs: session.refresh(o)

        units = ["Kg", "Litro", "Unidad"]
        unit_objs = []
        for u in units:
            obj = session.exec(select(UnitOfMeasure).where(UnitOfMeasure.name == u)).first()
            if not obj:
                obj = UnitOfMeasure(name=u)
                session.add(obj)
            unit_objs.append(obj)
        session.commit()
        for o in unit_objs: session.refresh(o)

        products = [
            ("Lomo de Res", cat_objs[0].id, unit_objs[0].id, 15.0),
            ("Pollo Entero", cat_objs[0].id, unit_objs[0].id, 7.5),
            ("Arroz Extra", cat_objs[2].id, unit_objs[0].id, 3.2),
            ("Aceite Vegetal", cat_objs[2].id, unit_objs[1].id, 6.8),
            ("Cebolla Roja", cat_objs[1].id, unit_objs[0].id, 2.0),
        ]
        
        prod_objs = []
        for p_name, c_id, u_id, cost in products:
            p = session.exec(select(Product).where(Product.name == p_name)).first()
            if not p:
                p = Product(
                    name=p_name,
                    sku=f"SKU-{p_name[:3].upper()}-{random.randint(100,999)}",
                    category_id=c_id,
                    unit_id=u_id,
                    cost_price=cost,
                    main_warehouse_id=wh.id,
                    min_stock=10,
                    current_stock=0
                )
                session.add(p)
            prod_objs.append(p)
        session.commit()
        for p in prod_objs: session.refresh(p)

        # 4. Precios de Platos
        price_std = session.exec(select(MealPrice).where(MealPrice.type == MealType.ESTANDAR)).first()
        if not price_std:
            session.add(MealPrice(type=MealType.ESTANDAR, price=11.5, effective_date=date.today() - timedelta(days=90)))
            session.commit()

        # 5. Clientes
        cl = session.exec(select(Client).where(Client.name == "Compañía Minera Antamina")).first()
        if not cl:
            cl = Client(name="Compañía Minera Antamina", ruc_dni="20456123789", type="Corporativo")
            session.add(cl)
            session.commit()
            session.refresh(cl)

        # 6. Registros Diarios y Movimientos (60 días)
        print("📅 Generando data histórica para 60 días...")
        start_date = date.today() - timedelta(days=60)
        
        for d in range(61):
            curr_date = start_date + timedelta(days=d)
            
            log = session.exec(select(DailyLog).where(DailyLog.log_date == curr_date)).first()
            if not log:
                log = DailyLog(
                    log_date=curr_date,
                    lunch_sold=random.randint(50, 100),
                    breakfast_revenue=round(random.uniform(150, 450), 2),
                    delivery_revenue=round(random.uniform(300, 800), 2),
                    observations="Carga automática validación"
                )
                session.add(log)
            
            for p in prod_objs:
                # Consumo diario
                session.add(InventoryMovement(
                    product_id=p.id,
                    type=MovementType.SALIDA,
                    source="CONSUMO",
                    quantity=random.uniform(3, 8),
                    multiplier=-1,
                    cost_at_time=p.cost_price,
                    warehouse_id=wh.id,
                    created_at=datetime.combine(curr_date, datetime.min.time())
                ))
                
                # Compra (Lunes)
                if curr_date.weekday() == 0:
                    session.add(InventoryMovement(
                        product_id=p.id,
                        type=MovementType.ENTRADA,
                        source="COMPRA",
                        quantity=random.uniform(100, 150),
                        multiplier=1,
                        cost_at_time=p.cost_price,
                        warehouse_id=wh.id,
                        provider_id=prov.id,
                        created_at=datetime.combine(curr_date, datetime.min.time())
                    ))

        # 7. Servicios de Catering
        cat_catering = session.exec(select(CateringCategory).where(CateringCategory.name == "Corporativo")).first()
        if not cat_catering:
            cat_catering = CateringCategory(name="Corporativo", description="Servicios para empresas")
            session.add(cat_catering)
            session.commit()
            session.refresh(cat_catering)

        for i in range(8):
            ev_date = datetime.now() - timedelta(days=random.randint(5, 55))
            ev = ServiceEvent(
                title=f"Catering Minero Nro {i+1}",
                responsible="Asistente Administrativo",
                cost_center="COST-001",
                request_date=ev_date - timedelta(days=3),
                status="Completada"
            )
            session.add(ev)
            session.commit()
            session.refresh(ev)
            
            amnt = random.uniform(1200, 4500)
            session.add(ServiceDetail(
                event_id=ev.id,
                description="Servicio VIP",
                quantity=1,
                unit_price=amnt,
                subtotal=amnt,
                service_date=ev_date,
                service_time="13:00", # Fixed the not-null constraint
                location="Comedor de Minas",
                attendees=random.randint(50, 150),
                estimated_amount=amnt,
                selected_items=[] # Fixed the sa_column JSON issue potentially
            ))

        session.commit()
        print("✅ Simulación y carga exitosa!")

if __name__ == "__main__":
    add_indexes()
    seed_data()
