from fastapi.testclient import TestClient
from app.main import app
from datetime import datetime

client = TestClient(app)

payload = {
    "title": "Test Service",
    "responsible": "Juan",
    "cost_center": "123",
    "company": "Company",
    "status": "Abierto",
    "status_date": datetime.now().isoformat(),
    "invoice_number": "",
    "request_date": datetime.now().isoformat(),
    "details": [
        {
            "service_date": datetime.now().isoformat(),
            "service_time": "12:00 p.m.",
            "location": "",
            "attendees": "15",
            "additional_requirements": "",
            "observations": "",
            "estimated_amount": 0.0,
            "selected_items": []
        }
    ]
}

response = client.post("/api/v1/services/events", json=payload)
print(response.status_code)
print(response.json())
