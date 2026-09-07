import requests
import json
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

response = requests.post("http://127.0.0.1:8000/api/v1/services", json=payload)
print(response.status_code)
print(response.json())
