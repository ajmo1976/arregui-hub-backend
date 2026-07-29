import requests
from sqlmodel import create_engine, Session, select
from app.core.config import settings
from app.models.user_models import User
from app.core.security import create_access_token

engine = create_engine(str(settings.DATABASE_URL))
with Session(engine) as session:
    user = session.exec(select(User).where(User.is_superuser == True)).first()
    token = create_access_token(user.id)

headers = {"Authorization": f"Bearer {token}"}
url = "https://8tf8cywcfa.us-east-1.awsapprunner.com/api/v1/services/events"

res = requests.get(url, headers=headers, timeout=10)
print("STATUS CODE:", res.status_code)
if res.status_code == 200:
    events = res.json()
    if events:
        latest = events[-1]
        print(f"LATEST EVENT ID: {latest.get('id')}")
        print(f"LATEST EVENT IVA: {latest.get('iva_percentage')}")
        
        # Print a few others
        for event in events[-5:]:
            print(f"ID {event.get('id')} - IVA: {event.get('iva_percentage')}")
