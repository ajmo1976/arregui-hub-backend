from sqlmodel import create_engine, Session, SQLModel, select
from sqlalchemy import event, inspect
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
    SQLModel.metadata.create_all(engine)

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
