import time
import requests
from sqlmodel import create_engine, Session, select
from app.core.config import settings
from app.models.user_models import User
from app.core.security import create_access_token

print("Starting to poll production API...")
engine = create_engine(str(settings.DATABASE_URL))
with Session(engine) as session:
    user = session.exec(select(User).where(User.is_superuser == True)).first()
    token = create_access_token(user.id)

headers = {"Authorization": f"Bearer {token}"}
url = "https://8tf8cywcfa.us-east-1.awsapprunner.com/api/v1/services/events"

while True:
    try:
        res = requests.get(url, headers=headers, timeout=10)
        if res.status_code == 200:
            events = res.json()
            if events:
                latest = events[-1]
                iva = latest.get("iva_percentage")
                if iva is not None:
                    print(f"\n[SUCCESS] Production is updated! iva_percentage = {iva}")
                    break
                else:
                    print(".", end="", flush=True)
            else:
                print("\n[WARNING] No events returned.")
        else:
            print(f"\n[ERROR] Status {res.status_code}")
    except Exception as e:
        print(f"\n[ERROR] {e}")
    time.sleep(15)
