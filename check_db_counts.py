from sqlmodel import Session, create_engine, select, func
from app.models.inventory_models import Product, Provider, InventoryMovement
from app.core.config import settings

engine = create_engine(str(settings.DATABASE_URL))

with Session(engine) as session:
    p_count = session.exec(select(func.count(Product.id))).one()
    pv_count = session.exec(select(func.count(Provider.id))).one()
    m_count = session.exec(select(func.count(InventoryMovement.id))).one()
    print(f"Products: {p_count}")
    print(f"Providers: {pv_count}")
    print(f"Movements: {m_count}")
