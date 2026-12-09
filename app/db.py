from sqlmodel import create_engine, Session, SQLModel, select
from sqlalchemy import event, inspect, text
from .core.config import settings
from .models.base_models import AuditLog, ActionType
from datetime import datetime, date
import json

def json_serial(obj):
    """JSON serializer for objects not serializable by default json code"""
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    raise TypeError ("Type %s not serializable" % type(obj))

engine = create_engine(
    settings.DATABASE_URL, 
    echo=False,
    pool_size=30,
    max_overflow=10,
    pool_timeout=30
)

# Debug pool info at startup
print(f"--- DB ENGINE INITIALIZED: pool_size={engine.pool.size()} ---")

def init_db():
    # Idempotent table creation, column migrations, and default fiscal seeds
    # Serialized with a PostgreSQL advisory transaction lock for multi-worker App Runner startups
    with engine.begin() as conn:
        if conn.dialect.name == "postgresql":
            conn.execute(text("SELECT pg_advisory_xact_lock(77202612)"))
        SQLModel.metadata.create_all(bind=conn)

        # Product migrations
        conn.execute(text("ALTER TABLE product ADD COLUMN IF NOT EXISTS is_tax_exempt BOOLEAN DEFAULT FALSE"))

        # Provider migrations
        conn.execute(text("ALTER TABLE provider ADD COLUMN IF NOT EXISTS islr_concept_id INTEGER REFERENCES islr_retention_concept(id)"))
        conn.execute(text("ALTER TABLE provider ADD COLUMN IF NOT EXISTS iva_retention_percentage DOUBLE PRECISION DEFAULT 0.0"))

        # InventoryPurchase migrations
        conn.execute(text("ALTER TABLE inventory_purchase ADD COLUMN IF NOT EXISTS purchase_type VARCHAR(50) DEFAULT 'Inventario'"))
        conn.execute(text("ALTER TABLE inventory_purchase ADD COLUMN IF NOT EXISTS expense_category VARCHAR(100)"))
        conn.execute(text("ALTER TABLE inventory_purchase ADD COLUMN IF NOT EXISTS subtotal_exempt DOUBLE PRECISION DEFAULT 0.0"))
        conn.execute(text("ALTER TABLE inventory_purchase ADD COLUMN IF NOT EXISTS subtotal_taxable DOUBLE PRECISION DEFAULT 0.0"))
        conn.execute(text("ALTER TABLE inventory_purchase ADD COLUMN IF NOT EXISTS tax_amount DOUBLE PRECISION DEFAULT 0.0"))
        conn.execute(text("ALTER TABLE inventory_purchase ADD COLUMN IF NOT EXISTS islr_retention DOUBLE PRECISION DEFAULT 0.0"))
        conn.execute(text("ALTER TABLE inventory_purchase ADD COLUMN IF NOT EXISTS iva_retention DOUBLE PRECISION DEFAULT 0.0"))
        conn.execute(text("ALTER TABLE inventory_purchase ADD COLUMN IF NOT EXISTS iva_retention_percentage DOUBLE PRECISION DEFAULT 0.0"))
        conn.execute(text("ALTER TABLE inventory_purchase ADD COLUMN IF NOT EXISTS iva_retention_number VARCHAR(30)"))
        conn.execute(text("ALTER TABLE inventory_purchase ADD COLUMN IF NOT EXISTS iva_retention_date TIMESTAMPTZ"))
        conn.execute(text("ALTER TABLE inventory_purchase ADD COLUMN IF NOT EXISTS original_amount DOUBLE PRECISION"))
        conn.execute(text("ALTER TABLE inventory_purchase ADD COLUMN IF NOT EXISTS expense_items JSON"))
        conn.execute(text("ALTER TABLE inventory_purchase ADD COLUMN IF NOT EXISTS notes TEXT"))
        conn.execute(text("ALTER TABLE inventory_purchase ADD COLUMN IF NOT EXISTS invoice_image_url VARCHAR"))
        conn.execute(text("ALTER TABLE inventory_purchase ADD COLUMN IF NOT EXISTS retention_proof_url VARCHAR"))
        conn.execute(text("ALTER TABLE inventory_purchase ADD COLUMN IF NOT EXISTS parent_invoice_id INTEGER REFERENCES inventory_purchase(id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_inventory_purchase_iva_retention_number ON inventory_purchase (iva_retention_number)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_inventory_purchase_parent_invoice_id ON inventory_purchase (parent_invoice_id)"))
        # Performance indexes for Fiscal Books, Accounts Payable, Inventory Kardex & Receivables
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_inventory_purchase_invoice_date ON inventory_purchase (invoice_date)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_inventory_purchase_doc_type_date ON inventory_purchase (document_type, invoice_date)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_inventory_purchase_provider_id ON inventory_purchase (provider_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_inventory_purchase_payment_status ON inventory_purchase (payment_status)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_inventory_payment_purchase_id ON inventory_payment (purchase_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_inventory_payment_payment_date ON inventory_payment (payment_date)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_inventory_movement_purchase_id ON inventory_movement (purchase_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_inventory_movement_product_id ON inventory_movement (product_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_inventory_movement_warehouse_id ON inventory_movement (warehouse_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_inventory_movement_timestamp ON inventory_movement (timestamp)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_provider_document_provider_id ON provider_document (provider_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_sales_invoice_issue_date_id ON sales_invoice (issue_date, id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_sales_invoice_status_due_date ON sales_invoice (status, due_date)"))

        # Services <-> Receivables bidirectional integration migrations
        conn.execute(text("ALTER TABLE catering_menu_item ADD COLUMN IF NOT EXISTS product_id INTEGER REFERENCES product(id)"))
        conn.execute(text("ALTER TABLE service_event ADD COLUMN IF NOT EXISTS customer_id INTEGER REFERENCES customer(id)"))
        conn.execute(text("ALTER TABLE service_event ADD COLUMN IF NOT EXISTS sales_invoice_id INTEGER REFERENCES sales_invoice(id)"))
        conn.execute(text("ALTER TABLE service_detail ADD COLUMN IF NOT EXISTS sales_invoice_id INTEGER REFERENCES sales_invoice(id)"))
        conn.execute(text("ALTER TABLE service_detail ADD COLUMN IF NOT EXISTS invoice_number VARCHAR(60)"))
        conn.execute(text("ALTER TABLE sales_invoice ADD COLUMN IF NOT EXISTS source_type VARCHAR(30) DEFAULT 'manual'"))
        conn.execute(text("ALTER TABLE sales_invoice ADD COLUMN IF NOT EXISTS service_event_ids JSON"))
        conn.execute(text("ALTER TABLE sales_invoice ADD COLUMN IF NOT EXISTS service_reference_data JSON"))
        conn.execute(text("ALTER TABLE sales_invoice ADD COLUMN IF NOT EXISTS concept VARCHAR(250)"))
        conn.execute(text("ALTER TABLE sales_receipt ADD COLUMN IF NOT EXISTS batch_id INTEGER REFERENCES sales_receipt_batch(id)"))
        conn.execute(text("ALTER TABLE customer_credit_ledger ADD COLUMN IF NOT EXISTS batch_id INTEGER REFERENCES sales_receipt_batch(id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_sales_receipt_batch_id ON sales_receipt (batch_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_customer_credit_ledger_batch_id ON customer_credit_ledger (batch_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_service_event_customer_id ON service_event (customer_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_service_event_sales_invoice_id ON service_event (sales_invoice_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_service_detail_sales_invoice_id ON service_detail (sales_invoice_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_sales_invoice_source_type ON sales_invoice (source_type)"))

        # Seed default company fiscal data (Agente de Retención) if not present yet
        company_defaults = [
            (
                "COMPANY_LEGAL_NAME",
                "INVERSIONES ARREGUI, C.A.",
                "Razón Social del Agente de Retención",
                "company",
            ),
            (
                "COMPANY_RIF",
                "J-00206701-2",
                "RIF del Agente de Retención",
                "company",
            ),
            (
                "COMPANY_FISCAL_ADDRESS",
                "Avenida Los Palos Grandes 3ra, entre tercera y cuarta transversal, quinta Naranjal N° 27, Sector Los Palos Grandes, Municipio Chacao, Estado Miranda, Caracas, Venezuela.",
                "Dirección Fiscal completa del Agente de Retención",
                "company",
            ),
            (
                "COMPANY_FISCAL_PHONE",
                "(0212) 202.37.60",
                "Teléfono Fiscal del Agente de Retención",
                "company",
            ),
            (
                "COMPANY_SIGNATURE_STAMP_URL",
                "",
                "URL de imagen PNG de Firma y Sello Digital",
                "company",
            ),
            (
                "SALES_INVOICE_PREFIX",
                "FAC-",
                "Prefijo correlativo de Facturas de Venta",
                "receivables",
            ),
            (
                "SALES_INVOICE_LAST_CORRELATIVE",
                "0",
                "Último correlativo de Facturas de Venta",
                "receivables",
            ),
            (
                "SALES_INVOICE_PADDING",
                "6",
                "Cantidad de dígitos para correlativo de Factura de Venta",
                "receivables",
            ),
            (
                "SALES_CONTROL_PREFIX",
                "00-",
                "Prefijo correlativo de N° de Control de Ventas",
                "receivables",
            ),
            (
                "SALES_CONTROL_LAST_CORRELATIVE",
                "0",
                "Último correlativo de N° de Control de Ventas",
                "receivables",
            ),
            (
                "SALES_CONTROL_PADDING",
                "6",
                "Cantidad de dígitos para correlativo de N° de Control de Ventas",
                "receivables",
            ),
            (
                "SALES_RECEIPT_LAST_CORRELATIVE",
                "0",
                "Último correlativo de Recibos de Cobro (RC-AAAAMM-XXXXX)",
                "receivables",
            ),
        ]
        for key, value, description, category in company_defaults:
            conn.execute(
                text(
                    "INSERT INTO system_setting (key, value, description, category) "
                    "VALUES (:key, :value, :description, :category) "
                    "ON CONFLICT (key) DO NOTHING"
                ),
                {"key": key, "value": value, "description": description, "category": category},
            )

def get_session():
    with Session(engine) as session:
        yield session

def get_request_context():
    """Helper to try to get request context from FastAPI"""
    try:
        from fastapi import Request
        import inspect
        # Look for request in the call stack
        for frame in inspect.stack():
            if 'request' in frame.frame.f_locals:
                req = frame.frame.f_locals['request']
                if isinstance(req, Request):
                    return {
                        "ip": req.client.host if req.client else None,
                        "path": req.url.path,
                        "method": req.method
                    }
    except:
        pass
    return {}

# --- Audit Listener ---
@event.listens_for(Session, "after_flush")
def receive_after_flush(session, flush_context):
    """
    Captures changes and writes them to the AuditLog table.
    """
    ctx = get_request_context()
    for obj in session.new:
        if isinstance(obj, SQLModel) and not isinstance(obj, AuditLog):
            # Capture CREATE
            rec_id = str(getattr(obj, "id", "NEW"))
            if rec_id == "NEW" and hasattr(obj, "__dict__") and "id" in obj.__dict__:
                rec_id = str(obj.id)
                
            new_audit = AuditLog(
                table_name=obj.__tablename__,
                record_id=rec_id,
                action=ActionType.CREATE,
                new_values=json.loads(obj.model_dump_json()),
                timestamp=datetime.utcnow(),
                ip_address=ctx.get("ip"),
                path=ctx.get("path"),
                method=ctx.get("method"),
                user_id=getattr(obj, "created_by", None) or getattr(obj, "updated_by", None)
            )
            session.add(new_audit)

    for obj in session.dirty:
        if isinstance(obj, SQLModel) and not isinstance(obj, AuditLog):
            # Capture UPDATE
            state = inspect(obj)
            old_values = {}
            new_values = {}
            for attr_key, attr_state in state.attrs.items():
                # Only log column changes, ignore relationships
                if attr_key in state.mapper.relationships.keys():
                    continue
                    
                hist = attr_state.history
                if hist.has_changes():
                    val_old = hist.deleted[0] if hist.deleted else None
                    val_new = hist.added[0] if hist.added else None
                    
                    # Ensure serializability for datetimes/dates
                    if isinstance(val_old, (datetime, date)): val_old = val_old.isoformat()
                    if isinstance(val_new, (datetime, date)): val_new = val_new.isoformat()
                    
                    old_values[attr_key] = val_old
                    new_values[attr_key] = val_new
            
            if old_values or new_values:
                new_audit = AuditLog(
                    table_name=obj.__tablename__,
                    record_id=str(getattr(obj, "id", "UPDATED")),
                    action=ActionType.UPDATE,
                    old_values=old_values,
                    new_values=new_values,
                    timestamp=datetime.utcnow(),
                    ip_address=ctx.get("ip"),
                    path=ctx.get("path"),
                    method=ctx.get("method"),
                    user_id=getattr(obj, "updated_by", None)
                )
                session.add(new_audit)

    for obj in session.deleted:
        if isinstance(obj, SQLModel) and not isinstance(obj, AuditLog):
            # Capture DELETE
            new_audit = AuditLog(
                table_name=obj.__tablename__,
                record_id=str(getattr(obj, "id", "DELETED")),
                action=ActionType.DELETE,
                old_values=json.loads(obj.model_dump_json()),
                timestamp=datetime.utcnow(),
                ip_address=ctx.get("ip"),
                path=ctx.get("path"),
                method=ctx.get("method")
            )
            session.add(new_audit)
