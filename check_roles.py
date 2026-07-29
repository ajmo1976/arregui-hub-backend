from sqlmodel import Session, select
from app.db import engine
from app.models.user_models import User, Role
import json

def check_roles():
    with Session(engine) as session:
        roles = session.exec(select(Role)).all()
        roles_data = []
        for r in roles:
            users_count = session.exec(select(User).where(User.role_id == r.id)).all()
            roles_data.append({
                "id": r.id,
                "name": r.name,
                "description": r.description,
                "users_count": len(users_count),
                "modules": r.modules
            })
        print(json.dumps(roles_data, indent=2))

if __name__ == "__main__":
    check_roles()
