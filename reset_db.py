from sqlmodel import SQLModel, create_engine, Session, select, text as SQLALC_TEXT
from app.core.config import settings
from app.models.user_models import User, Role
from app.models.inventory_models import Product, Category, UnitOfMeasure, Warehouse, ProductType, Provider
from app.core.security import get_password_hash

# AWS RDS Connection
engine = create_engine(str(settings.DATABASE_URL))

def reset_db():
    print("Dropping tables (CASCADE)...")
    # Postgres specific drop cascade
    with engine.connect() as conn:
        conn.execute(SQLALC_TEXT("DROP TABLE IF EXISTS audit_log, inventory_movement, inventory_purchase, provider, product, category, unit_of_measure, warehouse, product_type, event, service_order, role, \"user\" CASCADE"))
        conn.commit()
    print("Creating tables...")
    SQLModel.metadata.create_all(engine)

    with Session(engine) as session:
        # 1. ROLES
        admin_role = Role(name="Admin", modules=["dashboard", "events", "catering", "inventory", "logs", "clients", "suppliers", "settings"])
        basic_role = Role(name="Básico", modules=["dashboard", "events"])
        logis_role = Role(name="Logística", modules=["inventory", "suppliers"])
        session.add_all([admin_role, basic_role, logis_role])
        session.commit()
        
        # 2. ADMIN USER
        admin_user = User(
            email="admin@arregui.com",
            hashed_password=get_password_hash("arregui2026"),
            full_name="Arnaldo Martinez",
            is_active=True,
            is_superuser=True,
            role_id=admin_role.id
        )
        session.add(admin_user)
        
        # 3. INITIAL CLASSIFICATIONS
        # Units
        units = [
            UnitOfMeasure(name="Kilogramos (kg)"),
            UnitOfMeasure(name="Litros (L)"),
            UnitOfMeasure(name="Unidades (Und)"),
            UnitOfMeasure(name="Cajas (Cj)"),
            UnitOfMeasure(name="Gramos (g)")
        ]
        session.add_all(units)
        
        # Categories
        cats = [
            Category(name="Proteínas"),
            Category(name="Vegetales"),
            Category(name="Lácteos"),
            Category(name="Abarrotes"),
            Category(name="Limpieza"),
            Category(name="Desechables")
        ]
        session.add_all(cats)
        
        # Warehouses
        whs = [
            Warehouse(name="Almacén Principal", location="Planta Baja"),
            Warehouse(name="Cava Refrigerada", location="Sector Cocina"),
            Warehouse(name="Depósito Seco", location="Pasillo A")
        ]
        session.add_all(whs)
        
        # Product Types
        pts = [
            ProductType(name="Materia Prima", description="Ingredientes básicos"),
            ProductType(name="Producto Terminado", description="Listos para servir"),
            ProductType(name="Insumo", description="Suministros operativos"),
            ProductType(name="Servicio", description="Servicios no tangibles")
        ]
        session.add_all(pts)
        
        # 5. PROVIDERS
        providers = [
            Provider(name="Alimentos Polar", ruc="J-00012345-1", email="ventas@polar.com"),
            Provider(name="Distribuidora Arregui", ruc="J-99887766-5", email="logistica@arregui.com"),
            Provider(name="Servicios Globales C.A.", ruc="J-11223344-0")
        ]
        session.add_all(providers)
        
        session.commit()
        print("Database reset and seeded successfully!")

if __name__ == "__main__":
    reset_db()
