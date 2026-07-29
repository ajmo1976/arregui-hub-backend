import sys
sys.path.insert(0, '.')
import json
from datetime import datetime
from app.core.config import settings
from app.core.ai_service import process_whatsapp_message, get_menu_items
from app.db import engine
from app.models.service_models import ServiceEvent, ServiceDetail
from sqlmodel import Session

if __name__ == "__main__":
    print("--- GUARDANDO PEDIDO DE PRUEBA EN LA BASE DE DATOS ---\n")
    
    mensaje_cliente = "Buenas socio, soy Arnaldo. Para el lunes a las 8 de la mañana necesito 50 tequeños y 20 cafés guayoyo para la Sala de Conferencias A. El centro de costo es TCN-500."
    
    print(f"Mensaje del Cliente:\n\"{mensaje_cliente}\"\n")
    print("Procesando con Google Gemini...\n")
    
    result = process_whatsapp_message(mensaje_cliente)
    
    if "error" in result:
        print(f"ERROR: {result['error']}")
        exit(1)
    
    print("Resultado IA:")
    print(json.dumps(result, indent=2, ensure_ascii=False))
    
    # Guardar en la base de datos
    print("\n--- GUARDANDO EN BASE DE DATOS ---")
    
    with Session(engine) as session:
        event_data = result.get("event", {})
        details_list = result.get("details", [])
        
        new_event = ServiceEvent(
            title=event_data.get("title", "Pedido WhatsApp"),
            responsible=event_data.get("responsible", "WhatsApp"),
            cost_center=event_data.get("cost_center", "WhatsApp"),
            status="Pendiente"
        )
        session.add(new_event)
        session.flush()  # Get the ID
        
        print(f"✅ Evento creado: ID={new_event.id}, Título='{new_event.title}'")
        
        for d in details_list:
            # Parse date safely
            service_date = None
            if d.get("service_date"):
                try:
                    service_date = datetime.strptime(d["service_date"], "%Y-%m-%d")
                except:
                    service_date = datetime.utcnow()
            else:
                service_date = datetime.utcnow()
            
            detail = ServiceDetail(
                event_id=new_event.id,
                service_date=service_date,
                service_time=d.get("service_time", "Pendiente"),
                location=d.get("location", "Pendiente"),
                attendees=d.get("attendees") or 0,
                observations=d.get("observations", ""),
                selected_items=d.get("items", [])
            )
            session.add(detail)
            print(f"  📋 Detalle: {d.get('service_time')} en {d.get('location')}")
            for item in d.get("items", []):
                print(f"     🍽️  {item['name']} x {item['quantity']}")
        
        session.commit()
        print(f"\n🎉 ¡PEDIDO GUARDADO EXITOSAMENTE! ID del Evento: {new_event.id}")
        print("Ve al panel de Solicitudes de Servicio para verlo.")
