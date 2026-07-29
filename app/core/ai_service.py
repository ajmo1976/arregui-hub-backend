import json
import logging
import requests
import base64
from sqlmodel import Session, select
from ..db import engine
from ..models.service_models import CateringMenuItem
from ..core.config import settings

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """
Eres un asistente logístico de 'ArreguiHub'. 
Tu objetivo es transformar mensajes de clientes en un JSON para crear solicitudes de servicio.

REGLAS:
1. Formato ESTRICTO JSON. No incluyas explicaciones, solo el JSON.
2. Identifica: Título del evento, Responsable, Centro de Costo, y si el usuario se refiere a una orden existente (ID).
3. MODIFICACIONES: Si el usuario menciona un número de orden (ej: "modifica el pedido 123", "cambia la hora de la orden #45"), captura ese número en 'existing_event_id'.
4. IMPORTANTE: El campo 'responsible' debe ser el nombre del cliente/solicitante mencionado en el mensaje (ej: 'Servicio para [Nombre]'). Si no se menciona explícitamente, usa null. 
5. Items: Mapea a la lista oficial. Si no está en la lista, usa el nombre que dio el cliente.
6. CANTIDAD DE ITEMS: Si el mensaje indica que el servicio es para N personas (asistentes), la 'quantity' de cada ítem de comida o bebida debe ser igual a ese número N, a menos que el cliente especifique una cantidad diferente para un ítem puntual.
7. Detalles: fecha (YYYY-MM-DD), hora (HH:MM AM/PM), lugar, asistentes.
8. Si falta un dato (como fecha), usa null.
9: campo 'is_actionable': Define este booleano como true si el mensaje contiene una solicitud inteligible de servicio de catering, bebidas, refrigerio, o una solicitud clara de modificación de un pedido existente. Coloca false si el mensaje es ininteligible, ruido, un saludo simple sin detalles de pedido, o si no contiene suficiente información para agendar o modificar un servicio.
10. campo 'action': Define este valor como "CREATE" si se solicita registrar un nuevo servicio. Define el valor como "UPDATE" si se solicita modificar, actualizar o cambiar campos de un servicio/pedido existente (ej: "cambia la hora", "modifica el pedido 12"). Define el valor como "DELETE" si se solicita cancelar, borrar, anular o eliminar un servicio (ej: "elimina el pedido 5", "anula el catering 3").

LISTA OFICIAL DE MENÚ:
{menu_context}

ESTRUCTURA:
{{
  "is_actionable": bool,
  "action": "CREATE | UPDATE | DELETE",
  "event": {{
    "existing_event_id": int | null,
    "title": "str",
    "responsible": "str",
    "cost_center": "str | null",
    "status": "Abierto"
  }},
  "details": [
    {{
      "service_date": "str | null",
      "service_time": "str | null",
      "location": "str | null",
      "attendees": int,
      "items": [
        {{ "name": "oficial_name", "quantity": float, "observations": "str" }}
      ],
      "observations": "str"
    }}
  ]
}}
"""

GEMINI_API_URL = "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash-lite:generateContent"

def get_menu_items():
    with Session(engine) as session:
        items = session.exec(select(CateringMenuItem).where(CateringMenuItem.is_active == True)).all()
        return [(i.name, i.price) for i in items]

def process_whatsapp_message(text: str = None, audio_bytes: bytes = None):
    """Procesa mensajes de texto o audio (voz) usando Gemini."""
    if not settings.GEMINI_API_KEY:
        return {"error": "GEMINI_API_KEY not configured"}

    menu_items = get_menu_items()
    menu_str = "\n".join([f"- {name}" for name, _ in menu_items])
    
    system_prompt_full = f"{SYSTEM_PROMPT.format(menu_context=menu_str)}"
    
    parts = []
    
    if audio_bytes:
        logger.info("🎤 Processing voice note with Gemini AI...")
        audio_b64 = base64.b64encode(audio_bytes).decode('utf-8')
        parts.append({"text": f"{system_prompt_full}\n\nEste es un mensaje de audio del cliente. Por favor, analízalo y genera el JSON siguiendo las reglas."})
        parts.append({
            "inline_data": {
                "mime_type": "audio/ogg",
                "data": audio_b64
            }
        })
    else:
        logger.info(f"📩 Processing text message from WhatsApp: \"{text[:50]}...\"")
        prompt = f"{system_prompt_full}\n\nMENSAJE:\n\"{text}\"\n\nJSON:"
        parts.append({"text": prompt})
    
    url = f"{GEMINI_API_URL}?key={settings.GEMINI_API_KEY}"
    
    payload = {
        "contents": [{
            "parts": parts
        }],
        "generationConfig": {
            "temperature": 0.1,
            "maxOutputTokens": 2048,
            "response_mime_type": "application/json"
        }
    }
    
    try:
        response = requests.post(url, json=payload, timeout=30)
        response.raise_for_status()
        
        data = response.json()
        raw_text = data["candidates"][0]["content"]["parts"][0]["text"]
        
        # Clean up Markdown formatting and non-JSON noise
        raw_text = raw_text.strip()
        if "```" in raw_text:
            parts = raw_text.split("```")
            for part in parts:
                cleaned = part.strip()
                if cleaned.startswith("json"):
                    cleaned = cleaned[4:].strip()
                if cleaned.startswith("{") and cleaned.endswith("}"):
                    raw_text = cleaned
                    break
        
        try:
            return json.loads(raw_text)
        except json.JSONDecodeError as e:
            logger.error(f"Failed to parse JSON directly. Raw: {raw_text[:200]}...")
            raise e

    except requests.exceptions.HTTPError as e:
        return {"error": f"HTTP {e.response.status_code}: {e.response.text[:500]}"}
    except Exception as e:
        return {"error": str(e)}
