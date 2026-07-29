import sys
sys.path.insert(0, '.')
import requests
from app.core.config import settings

def send_whatsapp_message(to_number: str, message: str):
    """Envía un mensaje de texto por WhatsApp usando la Cloud API de Meta."""
    url = f"https://graph.facebook.com/v25.0/{settings.WHATSAPP_PHONE_NUMBER_ID}/messages"
    
    headers = {
        "Authorization": f"Bearer {settings.WHATSAPP_ACCESS_TOKEN}",
        "Content-Type": "application/json"
    }
    
    payload = {
        "messaging_product": "whatsapp",
        "to": to_number,
        "type": "text",
        "text": {
            "body": message
        }
    }
    
    response = requests.post(url, json=payload, headers=headers, timeout=10)
    return response.status_code, response.json()

if __name__ == "__main__":
    # Tu número personal de WhatsApp (con código de país, sin +)
    # CAMBIA ESTO por tu número real
    TO_NUMBER = input("Ingresa tu número de WhatsApp (con código de país, sin +, ej: 584141234567): ").strip()
    
    message = """🍽️ *ArreguiHub - Confirmación de Pedido*

✅ Tu solicitud ha sido registrada exitosamente.

📋 *Resumen del Pedido #20:*
• Responsable: Arnaldo
• Centro de Costo: TCN-500
• Fecha: Lunes 08:00 AM
• Lugar: Sala de Conferencias A

🍽️ *Items solicitados:*
• Tequeños x 50
• Café guayoyo x 20

📌 Estado: *Pendiente de Aprobación*

_Gracias por usar ArreguiHub. Un administrador revisará tu solicitud._"""
    
    print(f"\nEnviando mensaje a {TO_NUMBER}...")
    status, result = send_whatsapp_message(TO_NUMBER, message)
    
    if status == 200:
        print(f"✅ ¡MENSAJE ENVIADO EXITOSAMENTE!")
        print(f"   Message ID: {result.get('messages', [{}])[0].get('id', 'N/A')}")
    else:
        print(f"❌ Error {status}: {result}")
