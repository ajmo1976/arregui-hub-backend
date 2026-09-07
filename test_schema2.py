from app.schemas.service_schemas import ServiceEventCreate
from datetime import datetime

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
            "attendees": "10",
            "additional_requirements": "",
            "observations": "",
            "estimated_amount": 0.0,
            "selected_items": []
        }
    ]
}

try:
    event = ServiceEventCreate(**payload)
    print("Success")
except Exception as e:
    print(e)
