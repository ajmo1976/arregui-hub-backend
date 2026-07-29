import sys
sys.path.insert(0, '.')
from app.core.config import settings
from app.core.ai_service import process_whatsapp_message, get_menu_items

if __name__ == "__main__":
    if not settings.GEMINI_API_KEY:
        print("ERROR: GEMINI_API_KEY no encontrada en .env")
        exit(1)

    print(f"--- SIMULACIÓN DE PEDIDO POR WHATSAPP ---")
    menu = get_menu_items()
    print(f"Menú cargado: {len(menu)} platillos disponibles.")
    
    mensaje_cliente = "Buenas socio, soy Arnaldo. Para el lunes a las 8 de la mañana necesito 50 tequeños y 20 cafés guayoyo para la Sala de Conferencias A. El centro de costo es TCN-500."
    
    print(f"\nMensaje del Cliente:\n\"{mensaje_cliente}\"")
    print("\nProcesando con Google Gemini...\n")
    
    result = process_whatsapp_message(mensaje_cliente)
    
    print("--- RESULTADO ESTRUCTURADO (JSON) ---")
    import json
    print(json.dumps(result, indent=2, ensure_ascii=False))
    print("\n--- FIN DE LA PRUEBA ---")
