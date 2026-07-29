from app.db import engine
from sqlalchemy import text
with engine.connect() as conn:
    res = conn.execute(text('SELECT full_name, email FROM "user"')).fetchall()
    print("Users:", res)
