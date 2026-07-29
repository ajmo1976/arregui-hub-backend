from sqlalchemy import create_engine, text
from sqlalchemy.exc import ProgrammingError

# Conn string without DB to create it
conn_str = "postgresql://postgres:91Vcn%25vq@dbagss.ccboaaw4o86h.us-east-1.rds.amazonaws.com:5432/postgres"

engine = create_engine(conn_str)

def create_db():
    db_name = "arregui_hub"
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        try:
            conn.execute(text(f"CREATE DATABASE {db_name}"))
            print(f"Database '{db_name}' created successfully.")
        except Exception as e:
            if "already exists" in str(e):
                print(f"Database '{db_name}' already exists.")
            else:
                print(f"Error creating database: {e}")

if __name__ == "__main__":
    create_db()
