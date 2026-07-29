from app.db import engine
from sqlalchemy import text
from app.core.config import settings

print(f"Connecting to: {settings.DATABASE_URL}")
with engine.connect() as conn:
    try:
        res = conn.execute(text('SELECT id, email, full_name, role_id, is_superuser, is_active FROM "user"')).fetchall()
        print("\n--- Current Users ---")
        for u in res:
            print(f"ID: {u[0]} | Email: {u[1]} | Name: {u[2]} | RoleID: {u[3]} | Admin: {u[4]} | Active: {u[5]}")
            
        print("\n--- Roles ---")
        roles = conn.execute(text('SELECT id, name, modules FROM "role"')).fetchall()
        for r in roles:
            print(f"ID: {r[0]} | Name: {r[1]} | Modules: {r[2]}")
    except Exception as e:
        print(f"Error: {e}")
