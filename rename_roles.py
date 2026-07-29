from sqlmodel import Session, select
from app.db import engine
from app.models.user_models import Role

def rename_roles():
    with Session(engine) as session:
        # Map current names to desired names
        mapping = {
            "ADMIN": "Admin",
            "BASICO": "Básico",
            "LOGISTICA": "Logística"
        }
        
        for old_name, new_name in mapping.items():
            role = session.exec(select(Role).where(Role.name == old_name)).first()
            if role:
                print(f"Renaming role '{old_name}' (ID {role.id}) to '{new_name}'")
                role.name = new_name
                session.add(role)
        
        session.commit()
        print("Rename complete.")

if __name__ == "__main__":
    rename_roles()
