from sqlmodel import Session, select
from app.db import engine
from app.models.user_models import User, Role

def cleanup_roles():
    with Session(engine) as session:
        # 1. Find ADMIN and Admin
        admin_caps = session.exec(select(Role).where(Role.name == "ADMIN")).first()
        admin_mixed = session.exec(select(Role).where(Role.name == "Admin")).first()
        
        if admin_caps and admin_mixed:
            print(f"Found both ADMIN (ID {admin_caps.id}) and Admin (ID {admin_mixed.id})")
            
            # Check users of the duplicate
            users_with_mixed = session.exec(select(User).where(User.role_id == admin_mixed.id)).all()
            if len(users_with_mixed) == 0:
                print(f"Deleting duplicate role 'Admin' (ID {admin_mixed.id}) as it has no users.")
                session.delete(admin_mixed)
                session.commit()
            else:
                print(f"Role 'Admin' has {len(users_with_mixed)} users. Moving them to 'ADMIN'.")
                for u in users_with_mixed:
                    u.role_id = admin_caps.id
                    session.add(u)
                session.commit()
                print(f"Deleting role 'Admin' (ID {admin_mixed.id}).")
                session.delete(admin_mixed)
                session.commit()
        
        # 2. Harmonize names to Caps if that's the current consistent state
        # Or maybe the user wants mixed case?
        # Let's look at the other roles
        basico_role = session.exec(select(Role).where(Role.name == "BASICO")).first()
        logistica_role = session.exec(select(Role).where(Role.name == "LOGISTICA")).first()
        
        # If the user mentioned "ajustar los roles", maybe they want them to look nice?
        # But if they are all caps in the system, I'll leave them as is for now, just removing the duplicate.
        
        print("Cleanup complete.")

if __name__ == "__main__":
    cleanup_roles()
