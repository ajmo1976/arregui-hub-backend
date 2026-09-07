from sqlalchemy import create_engine, text

DATABASE_URL = "postgresql://postgres:91Vcn%25vq@dbagss.ccboaaw4o86h.us-east-1.rds.amazonaws.com:5432/arregui_hub"
engine = create_engine(DATABASE_URL)

with engine.connect() as conn:
    # 1. Index for daily_log(log_date) - although already exists, ensure it's there
    conn.execute(text("CREATE INDEX IF NOT EXISTS idx_daily_log_log_date_perf ON daily_log(log_date);"))
    
    # 2. Composite index on service_detail(service_date)
    conn.execute(text("CREATE INDEX IF NOT EXISTS idx_service_detail_service_date_perf ON service_detail(service_date);"))
    
    # 3. Composite index on service_event(company, status)
    conn.execute(text("CREATE INDEX IF NOT EXISTS idx_service_event_company_status ON service_event(company, status);"))
    
    conn.commit()
    print("Indexes created successfully!")
