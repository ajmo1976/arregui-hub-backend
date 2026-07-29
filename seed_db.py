import sys
import os
sys.path.append(os.path.join(os.path.dirname(__file__)))

from sqlmodel import Session, select
from app.db import engine
from app.models.user_models import User, Role
from app.models.inventory_models import MovementReason, MovementType
from passlib.context import CryptContext

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

def seed():
    with Session(engine) as session:
        # 1. Create Roles if they don't exist
        roles_data = [
            {"name": "Admin", "description": "Acceso total", "modules": ["stats", "events", "requests", "inventory", "daily-logs", "clients", "suppliers", "settings"]},
            {"name": "Básico", "description": "Acceso limitado a servicios", "modules": ["events", "requests"]},
            {"name": "Logística", "description": "Gestión de almacén", "modules": ["inventory"]}
        ]
        
        roles_map = {}
        for r_data in roles_data:
            existing_role = session.exec(select(Role).where(Role.name == r_data["name"])).first()
            if not existing_role:
                role = Role(**r_data)
                session.add(role)
                session.commit()
                session.refresh(role)
                roles_map[r_data["name"]] = role
                print(f"Role '{r_data['name']}' created.")
            else:
                roles_map[r_data["name"]] = existing_role
                print(f"Role '{r_data['name']}' already exists.")

        # 2. Create Admin User
        admin_email = "admin@arregui.com"
        existing_user = session.exec(select(User).where(User.email == admin_email)).first()
        if not existing_user:
            admin_user = User(
                email=admin_email,
                full_name="Arnaldo Martinez",
                hashed_password=pwd_context.hash("arregui2026"),
                role_id=roles_map["Admin"].id,
                is_superuser=True
            )
            session.add(admin_user)
            session.commit()
            print(f"Admin user '{admin_email}' created with password 'arregui2026'.")
        else:
            print(f"Admin user '{admin_email}' already exists.")
        # 3. Create Movement Reasons
        reasons_data = [
            {"name": "Ajuste Positivo (+)", "type": MovementType.ENTRADA, "description": "Incremento manual de stock"},
            {"name": "Ajuste Negativo (-)", "type": MovementType.SALIDA, "description": "Disminución manual de stock"},
            {"name": "Consumo Interno (-)", "type": MovementType.SALIDA, "description": "Uso para servicios o cocina"},
            {"name": "Devolución (+)", "type": MovementType.ENTRADA, "description": "Entrada por devolución de mercancia"}
        ]
        
        for r_data in reasons_data:
            existing_reason = session.exec(select(MovementReason).where(MovementReason.name == r_data["name"])).first()
            if not existing_reason:
                reason = MovementReason(**r_data)
                session.add(reason)
                session.commit()
                print(f"Movement Reason '{r_data['name']}' created.")
            else:
                print(f"Movement Reason '{r_data['name']}' already exists.")

        # 4. Create Catering Categories
        from app.models.service_models import CateringCategory
        catering_cats = ["Menús", "Snacks", "Bebidas", "Postres", "Servicios Especiales"]
        for cat_name in catering_cats:
            existing_cat = session.exec(select(CateringCategory).where(CateringCategory.name == cat_name)).first()
            if not existing_cat:
                new_cat = CateringCategory(name=cat_name)
                session.add(new_cat)
                session.commit()
                print(f"Catering Category '{cat_name}' created.")
            else:
                print(f"Catering Category '{cat_name}' already exists.")

if __name__ == "__main__":
    seed()
