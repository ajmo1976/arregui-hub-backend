from app.core.security import create_access_token
from app.models.user_models import User
from sqlmodel import create_engine, Session, select
from app.core.config import settings
import requests

engine = create_engine(str(settings.DATABASE_URL))
with Session(engine) as session:
    user = session.exec(select(User).where(User.is_superuser == True)).first()
    token = create_access_token(user.id)

headers = {"Authorization": f"Bearer {token}"}
res = requests.get("http://localhost:8000/api/v1/services/events", headers=headers, timeout=10)
events = res.json()
print("Total events fetched via API:", len(events))
if events:
    print("Latest event keys:", events[-1].keys())
    print("Latest event iva_percentage:", events[-1].get("iva_percentage"))
    print("Latest event total_amount:", events[-1].get("total_amount"))
