from app.db import engine
from sqlalchemy import text
with engine.connect() as conn:
    res = conn.execute(text('SELECT full_name, role FROM "user"')).fetchall()
    print("Users:", res)
