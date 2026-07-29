import sys
sys.path.insert(0, '.')
import requests
from app.core.config import settings

def send_whatsapp_template(to_number: str):
    """Envía la plantilla hello_world por WhatsApp."""
    url = f"https://graph.facebook.com/v25.0/{settings.WHATSAPP_PHONE_NUMBER_ID}/messages"
    
    headers = {
        "Authorization": f"Bearer {settings.WHATSAPP_ACCESS_TOKEN}",
        "Content-Type": "application/json"
    }
    
    payload = {
        "messaging_product": "whatsapp",
        "to": to_number,
        "type": "template",
        "template": {
            "name": "hello_world",
            "language": {
                "code": "en_US"
            }
        }
    }
    
    response = requests.post(url, json=payload, headers=headers, timeout=10)
    print(f"Status: {response.status_code}")
    print(f"Response: {response.json()}")
    return response.status_code, response.json()

if __name__ == "__main__":
    TO_NUMBER = "584166138013"
    
    print(f"Enviando plantilla hello_world a {TO_NUMBER}...")
    status, result = send_whatsapp_template(TO_NUMBER)
    
    if status == 200:
        print(f"\n✅ ¡PLANTILLA ENVIADA!")
    else:
        print(f"\n❌ Error al enviar")
