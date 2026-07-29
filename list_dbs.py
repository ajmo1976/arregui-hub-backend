from app.db import engine
from sqlalchemy import text
with engine.connect() as conn:
    res = conn.execute(text('SELECT datname FROM pg_database WHERE datistemplate = false;')).fetchall()
    print("Databases:", [r[0] for r in res])
