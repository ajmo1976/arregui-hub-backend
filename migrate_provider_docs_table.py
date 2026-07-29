from sqlmodel import create_engine, text
from app.core.config import settings

# AWS RDS Connection
engine = create_engine(str(settings.DATABASE_URL))

def migrate_docs():
    print("Iniciando creación de la tabla 'provider_document'...")
    
    # SQL to create table
    create_table_sql = """
    CREATE TABLE IF NOT EXISTS provider_document (
        id SERIAL PRIMARY KEY,
        provider_id INTEGER NOT NULL REFERENCES provider(id) ON DELETE CASCADE,
        name VARCHAR NOT NULL,
        file_path VARCHAR NOT NULL,
        file_type VARCHAR,
        timestamp TIMESTAMP WITHOUT TIME ZONE DEFAULT (now() at time zone 'utc'),
        created_at TIMESTAMP WITHOUT TIME ZONE DEFAULT (now() at time zone 'utc'),
        updated_at TIMESTAMP WITHOUT TIME ZONE DEFAULT (now() at time zone 'utc'),
        created_by_id INTEGER,
        updated_by_id INTEGER
    );
    """
    
    with engine.connect() as conn:
        try:
            conn.execute(text(create_table_sql))
            conn.commit()
            print("Tabla 'provider_document' creada/verificada exitosamente.")
        except Exception as e:
            print(f"Error al crear tabla: {e}")
            conn.rollback()

if __name__ == "__main__":
    migrate_docs()
