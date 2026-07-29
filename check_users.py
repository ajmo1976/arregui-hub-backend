from sqlmodel import Session, select
from app.db import engine
from app.models.user_models import User, Role
import json

def check_users():
    with Session(engine) as session:
        users = session.exec(select(User)).all()
        users_data = []
        for u in users:
            users_data.append({
                "id": u.id,
                "email": u.email,
                "full_name": u.full_name,
                "role_id": u.role_id,
                "role_name": u.role.name if u.role else None,
                "is_superuser": u.is_superuser
            })
        print(json.dumps(users_data, indent=2))

if __name__ == "__main__":
    check_users()
