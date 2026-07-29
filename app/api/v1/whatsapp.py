import json
import logging
import requests
from datetime import datetime
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlmodel import Session, select

from ...core.config import settings
from ...core.ai_service import process_whatsapp_message
from ...db import get_session
from ...models.service_models import ServiceEvent, ServiceDetail
from app.utils.email import send_service_notification_email, get_service_notification_body
from ...schemas.service_schemas import ServiceEventRead

router = APIRouter()
logger = logging.getLogger(__name__)

# Cache de mensajes procesados para evitar duplicados (Meta reenvía webhooks)
_processed_messages = set()


def send_whatsapp_reply(to_number: str, message: str):
    """Envía un mensaje de texto por WhatsApp al cliente."""
    # Ensure to_number is just digits
    to_number = "".join(filter(str.isdigit, to_number))
    
    url = f"https://graph.facebook.com/v25.0/{settings.WHATSAPP_PHONE_NUMBER_ID}/messages"
    
    headers = {
        "Authorization": f"Bearer {settings.WHATSAPP_ACCESS_TOKEN}",
        "Content-Type": "application/json"
    }
    
    payload = {
        "messaging_product": "whatsapp",
        "to": to_number,
        "type": "text",
        "text": {"body": message}
    }
    
    try:
        resp = requests.post(url, json=payload, headers=headers, timeout=10)
        if resp.status_code == 200:
            logger.info(f"✅ WhatsApp reply sent to {to_number}: {resp.status_code}")
            return True
        else:
            logger.error(f"❌ WhatsApp reply failed to {to_number}: {resp.status_code} - {resp.text}")
            return False
    except Exception as e:
        logger.error(f"Error sending WhatsApp reply: {e}")
        return False


def format_confirmation(event_id: int, ai_result: dict, app_url: str = "https://arreguihub.itagss.com") -> str:
    """Formatea la confirmación del pedido para WhatsApp."""
    event = ai_result.get("event", {})
    details = ai_result.get("details", [])
    
    msg = f"""🍽️ *ARREGUI HUB - CONFIRMACIÓN FORMAL*
    
Estimado(a) *{event.get('responsible', 'Usuario')}*, su solicitud ha sido procesada y registrada en nuestro sistema central.

📋 *Detalles del Servicio #{event_id}:*
• *Evento:* {event.get('title', 'Catering')}
• *Centro de Costo:* {event.get('cost_center', 'N/A')}"""

    for d in details:
        if d.get("service_date"):
            msg += f"\n• *Fecha:* {d['service_date']}"
        if d.get("service_time"):
            msg += f"\n• *Hora:* {d['service_time']}"
        if d.get("location"):
            msg += f"\n• *Lugar:* {d['location']}"
        
        items = d.get("items", [])
        if items:
            msg += "\n\n🍴 *Menú Solicitado:*"
            for item in items:
                obs = f" ({item['observations']})" if item.get('observations') else ""
                msg += f"\n- {item['name']} x {item['quantity']}{obs}"
    
    msg += "\n\n✅ *Estado:* Pendiente de Aprobación"
    msg += f"\n\n🌐 *Acceso al Aplicativo:*\nPuedes validar, editar o descargar el reporte de este servicio ingresando aquí:\n{app_url}"
    msg += "\n\n_Este es un mensaje automático del Sistema de Gestión Arregui Hub._"
    
    return msg


def download_whatsapp_media(media_id: str) -> bytes:
    """Descarga un archivo multimedia (audio) de la API de Meta."""
    # 1. Obtener la URL de descarga
    url_info = f"https://graph.facebook.com/v25.0/{media_id}"
    headers = {"Authorization": f"Bearer {settings.WHATSAPP_ACCESS_TOKEN}"}
    
    try:
        resp = requests.get(url_info, headers=headers, timeout=10)
        resp.raise_for_status()
        download_url = resp.json().get("url")
        
        if not download_url:
            return None
            
        # 2. Descargar el contenido binario
        media_resp = requests.get(download_url, headers=headers, timeout=20)
        media_resp.raise_for_status()
        return media_resp.content
    except Exception as e:
        logger.error(f"Error downloading media {media_id}: {e}")
        return None


def get_order_context(session: Session, order_id: int) -> str:
    """Obtiene un resumen en JSON de la orden actual para darle contexto a la IA."""
    try:
        from app.models.service_models import ServiceEvent
        event = session.get(ServiceEvent, order_id)
        if not event:
            return None
        
        details = []
        for d in event.details:
            items = []
            for item in (d.selected_items or []):
                name = item.get('name', 'N/A')
                qty = item.get('quantity', 1)
                items.append(f"{name} (Cantidad: {qty})")
            
            details.append({
                "fecha": d.service_date.strftime("%Y-%m-%d") if d.service_date else "Pendiente",
                "hora": d.service_time or "Pendiente",
                "lugar": d.location or "Pendiente",
                "asistentes": d.attendees or 0,
                "items_actuales": items,
                "observaciones": d.observations
            })
        
        context_data = {
            "orden_id": event.id,
            "titulo": event.title,
            "responsable": event.responsible,
            "centro_costo": event.cost_center,
            "detalles": details
        }
        return json.dumps(context_data, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.error(f"Error generando contexto para orden {order_id}: {e}")
        return None


def notify_service_creation(
    session: Session, 
    db_event: ServiceEvent, 
    user_match: Any = None, 
    is_update: bool = False,
    changes: list[str] = None,
    action_override: str = None
):
    """Envía notificaciones por correo al crear, actualizar o cancelar un servicio desde WhatsApp."""
    try:
        session.refresh(db_event)
        # Forzar carga de detalles
        _ = db_event.details
        
        # Serializar
        event_dict = ServiceEventRead.model_validate(db_event).model_dump()
        
        # Destinatarios
        from app.models.user_models import User
        admin_query = select(User.email).where(User.is_superuser == True, User.receive_service_emails == True)
        admins = session.exec(admin_query).all()
        
        recipients_set = set()
        if user_match and user_match.email:
            recipients_set.add(user_match.email)
            
        for a_email in admins:
            if a_email: recipients_set.add(a_email)
            
        recipients = [r for r in recipients_set if "@" in r]
        
        if recipients:
            initiator_name = user_match.full_name if user_match else db_event.responsible
            
            if action_override == "ELIMINACION":
                action_label = "ELIMINACIÓN"
                body_type = "ELIMINACION"
            else:
                action_label = "ACTUALIZACIÓN" if is_update else "NUEVA SOLICITUD"
                body_type = "ACTUALIZACION" if is_update else "CREACION"
                
            subject = f"{action_label} (WHATSAPP): {db_event.title}"
            
            # 1. Enviar a Administradores (CON costos)
            admin_recipients = [r for r in recipients if r in admins]
            if admin_recipients:
                body_admin = get_service_notification_body(body_type, event_dict, initiator_name, changes=changes, show_prices=True)
                send_service_notification_email(subject, body_admin, admin_recipients, sender_name=initiator_name)
            
            # 2. Enviar al Solicitante (SIN costos)
            if user_match and user_match.email and user_match.email in recipients:
                is_admin = user_match.is_superuser or (user_match.role and user_match.role.name == "Admin")
                if not is_admin: # Solo si no es admin, enviamos versión sin costos
                    body_user = get_service_notification_body(body_type, event_dict, initiator_name, changes=changes, show_prices=False)
                    send_service_notification_email(subject, body_user, [user_match.email], sender_name=initiator_name)

            logger.info(f"📧 Notificación por correo enviada para Evento #{db_event.id} ({action_label})")
            
    except Exception as e:
        logger.error(f"Error triggering WhatsApp creation/update email: {e}")
        import traceback
        logger.error(traceback.format_exc())


def validate_new_order_details(details: dict) -> list[str]:
    """Valida los campos obligatorios para un nuevo pedido. Devuelve una lista de campos faltantes."""
    missing = []
    
    # 1. Fecha
    service_date = details.get("service_date")
    if not service_date or service_date == "null" or service_date == "None":
        missing.append("Fecha del servicio (Ej: para mañana, 15 de julio)")
        
    # 2. Hora
    service_time = details.get("service_time")
    if not service_time or service_time in ["null", "None", "Pendiente"]:
        missing.append("Hora del servicio (Ej: a las 10:00 AM)")
        
    # 3. Ubicación
    location = details.get("location")
    if not location or location in ["null", "None", "Pendiente"]:
        missing.append("Ubicación/Lugar (Ej: en el piso 2, sala de juntas)")
        
    # 4. Cantidad de personas
    attendees = details.get("attendees")
    if not attendees or int(attendees) <= 0:
        missing.append("Cantidad de personas (Ej: para 15 personas)")
        
    # 5. Ítems del menú
    items = details.get("items")
    if not items or len(items) == 0:
        missing.append("Ítems del menú (Ej: cafés, jugos, empanadas, etc.)")
        
    return missing


def process_and_save_whatsapp_order(session: Session, ai_result: dict, user_match: Any, from_num: str, msg_id: str, is_audio: bool = False):
    """Procesa el resultado de la IA y lo guarda como nuevo evento o actualización."""
    event_data = ai_result.get("event", {})
    details_list = ai_result.get("details", [])
    user_id = user_match.id if user_match else None
    
    existing_id = event_data.get("existing_event_id")
    event = None
    is_update = False
    changes = []
    
    if existing_id:
        # Intentar buscar evento existente
        event = session.get(ServiceEvent, existing_id)
        if event:
            # Validar permisos: creador original o admin
            is_admin = user_match.is_superuser or (user_match.role and user_match.role.name == "Admin") if user_match else False
            if user_id and (event.created_by == user_id or is_admin):
                is_update = True
                logger.info(f"🔄 Actualizando evento existente #{existing_id} vía WhatsApp")
            else:
                logger.warning(f"🚫 Usuario {user_id} intentó modificar evento #{existing_id} sin permiso")
                send_whatsapp_reply(from_num, f"❌ No tienes permisos para modificar el pedido #{existing_id} o el pedido no te pertenece.")
                return None, False, []

    if is_update:
        old_title = event.title
        old_resp = event.responsible
        old_cc = event.cost_center

    if not is_update:
        event = ServiceEvent(
            title=event_data.get("title") or (f"Pedido Voz {from_num}" if is_audio else f"Pedido WhatsApp {from_num}"),
            responsible=event_data.get("responsible") or (user_match.full_name if user_match else f"Tel: {from_num}"),
            cost_center=event_data.get("cost_center") or "No especificado",
            status="Pendiente",
            whatsapp_message_id=msg_id,
            created_by=user_id
        )
        session.add(event)
    else:
        # Actualizar campos básicos si la IA los detectó
        if event_data.get("title"):
            new_title = event_data["title"]
            if new_title != old_title:
                changes.append(f"Título: '{old_title}' → '{new_title}'")
            event.title = new_title
        if event_data.get("responsible"):
            new_resp = event_data["responsible"]
            if new_resp != old_resp:
                changes.append(f"Responsable: '{old_resp}' → '{new_resp}'")
            event.responsible = new_resp
        if event_data.get("cost_center"):
            new_cc = event_data["cost_center"]
            if new_cc != old_cc:
                changes.append(f"Centro de Costo: '{old_cc}' → '{new_cc}'")
            event.cost_center = new_cc
        # Marcar como modificado por WhatsApp
        event.whatsapp_message_id = msg_id

    session.flush()

    from app.models.service_models import CateringMenuItem
    all_menu_items = {i.name.lower(): i for i in session.exec(select(CateringMenuItem).where(CateringMenuItem.is_active == True)).all()}

    # Si es actualización, capturamos los valores actuales para no perderlos
    existing_detail = None
    if is_update and event.details:
        existing_detail = event.details[0]

    for d in details_list:
        # 1. FECHA (Preservar o default)
        service_date = None
        if d.get("service_date") and d["service_date"] != "null":
            try:
                service_date = datetime.strptime(d["service_date"], "%Y-%m-%d")
                # Si el año es del pasado, cambiarlo al año en curso
                current_year = datetime.now().year
                if service_date.year < current_year:
                    service_date = service_date.replace(year=current_year)
            except:
                logger.warning(f"Invalid date format from AI: {d['service_date']}")
        
        if not service_date and existing_detail:
            service_date = existing_detail.service_date
        
        if not service_date:
            service_date = datetime.now() # Fallback final para evitar error DB

        # 2. HORA, LUGAR, ASISTENTES (Preservar)
        service_time = d.get("service_time")
        if (not service_time or service_time == "Pendiente") and existing_detail:
            service_time = existing_detail.service_time
        
        location = d.get("location")
        if (not location or location == "Pendiente") and existing_detail:
            location = existing_detail.location

        attendees = d.get("attendees")
        if (not attendees or attendees == 0) and existing_detail:
            attendees = existing_detail.attendees

        # 3. ITEMS (Si la IA no devuelve items, mantenemos los viejos)
        items_to_save = []
        total_cost = 0.0
        ai_items = d.get("items", [])
        
        if not ai_items and existing_detail:
            items_to_save = existing_detail.selected_items
            total_cost = existing_detail.estimated_amount
        else:
            for item_data in ai_items:
                name_lower = item_data.get("name", "").lower()
                qty = item_data.get("quantity") or attendees or 1
                matched = all_menu_items.get(name_lower)
                
                if not matched:
                    for m_name, m_obj in all_menu_items.items():
                        if name_lower in m_name or m_name in name_lower:
                            matched = m_obj
                            break
                
                if matched:
                    items_to_save.append({
                        "id": matched.id,
                        "name": matched.name,
                        "price": matched.price,
                        "quantity": qty,
                        "unit": "Ud"
                    })
                    total_cost += matched.price * qty
                else:
                    items_to_save.append({
                        "name": item_data.get("name"),
                        "price": 0.0,
                        "quantity": qty,
                        "unit": "Ud"
                    })

        if existing_detail:
            if location and location != "Pendiente" and location != existing_detail.location:
                changes.append(f"Ubicación: '{existing_detail.location}' → '{location}'")
            
            old_date_fmt = existing_detail.service_date.strftime("%Y-%m-%d") if existing_detail.service_date else ""
            new_date_fmt = service_date.strftime("%Y-%m-%d") if service_date else ""
            if new_date_fmt and new_date_fmt != old_date_fmt:
                changes.append(f"Fecha: '{old_date_fmt}' → '{new_date_fmt}'")
                
            if service_time and service_time != "Pendiente" and service_time != existing_detail.service_time:
                changes.append(f"Hora: '{existing_detail.service_time}' → '{service_time}'")
                
            if attendees and attendees != 0 and attendees != existing_detail.attendees:
                changes.append(f"Asistentes (PAX): {existing_detail.attendees} → {attendees}")
                
            if ai_items:
                old_it = {str(i.get('id', i.get('name'))): i for i in (existing_detail.selected_items or [])}
                new_it = {str(i.get('id', i.get('name'))): i for i in items_to_save}
                
                added = [i.get('name', 'Item') for id_val, i in new_it.items() if id_val not in old_it]
                if added: 
                    changes.append(f"Platos añadidos: {', '.join(added)}")
                    
                removed = [i.get('name', 'Item') for id_val, i in old_it.items() if id_val not in new_it]
                if removed: 
                    changes.append(f"Platos removidos: {', '.join(removed)}")
                    
                for id_val, n_item in new_it.items():
                    if id_val in old_it:
                        o_item = old_it[id_val]
                        name = n_item.get('name', 'Item')
                        n_qty = n_item.get('quantity')
                        o_qty = o_item.get('quantity')
                        if n_qty != o_qty:
                            changes.append(f"Cantidad de '{name}': {o_qty} → {n_qty}")

        # Si es actualización, borramos los detalles viejos justo antes de insertar el nuevo (para evitar duplicados en V1.0)
        if is_update:
            for old_detail in event.details:
                session.delete(old_detail)
            session.flush()

        detail = ServiceDetail(
            event_id=event.id,
            service_date=service_date,
            service_time=service_time or "Pendiente",
            location=location or "Pendiente",
            attendees=attendees or 0,
            observations=d.get("observations", "Modificado vía WhatsApp" if is_update else ""),
            selected_items=items_to_save,
            estimated_amount=total_cost,
            created_by=user_id
        )
        session.add(detail)
    
    session.commit()
    session.refresh(event)
    return event, is_update, changes


# --- WEBHOOK VERIFICATION (GET) ---
# ... (líneas 82-148 se mantienen igual) ...
@router.get("/webhook")
def verify_webhook(request: Request):
    """
    Endpoint for Meta to verify the webhook. 
    """
    mode = request.query_params.get("hub.mode")
    token = request.query_params.get("hub.verify_token")
    challenge = request.query_params.get("hub.challenge")

    if mode == "subscribe" and token == settings.WHATSAPP_VERIFY_TOKEN:
        logger.info("WhatsApp Webhook Verified Successfully")
        return Response(content=challenge, media_type="text/plain")
    else:
        logger.warning(f"WhatsApp Verification Failed: mode={mode}, token={token}")
        raise HTTPException(status_code=403, detail="Verification failed")


# --- MESSAGE HANDLING (POST) ---
@router.post("/webhook")
async def handle_whatsapp_message(request: Request, session: Session = Depends(get_session)):
    """
    Endpoint que recibe mensajes de WhatsApp.
    1. Recibe el mensaje del cliente
    2. Lo procesa con IA (Gemini)
    3. Guarda el pedido en la BD
    4. Responde al cliente con la confirmación
    """
    body = await request.json()
    logger.info(f"WhatsApp Webhook Received: {json.dumps(body)}")

    # Check if it's a valid message entry
    if not (body.get("object") == "whatsapp_business_account" and "entry" in body):
        return {"status": "skipped"}

    for entry in body["entry"]:
        for change in entry.get("changes", []):
            value = change.get("value", {})
            messages = value.get("messages", [])
            
            # Skip status updates (delivery confirmations, etc.)
            if not messages:
                continue
            
            for msg in messages:
                msg_id = msg.get("id")
                from_num = msg.get("from")
                msg_type = msg.get("type")

                # 0. IDENTIFICAR USUARIO POR TELÉFONO
                user_id = None
                from app.models.user_models import User
                # Buscamos coincidencias de teléfono (intentando limpiar formatos)
                clean_from = "".join(filter(str.isdigit, from_num))
                # Buscamos usuarios que tengan este teléfono (o que el campo phone esté contenido o contenga el número)
                user_match = session.execute(
                    select(User).where(User.phone.contains(clean_from[-10:])) # Ultimos 10 digitos para mayor flexibilidad
                ).scalar_one_or_none()
                
                if user_match:
                    user_id = user_match.id
                    logger.info(f"👤 Mensaje vinculado al usuario: {user_match.full_name} (ID: {user_id})")
                else:
                    # REGLA DE SEGURIDAD: Usuario no registrado
                    logger.warning(f"🚫 Acceso denegado: El número {from_num} no está registrado en ArreguiHub.")
                    send_whatsapp_reply(
                        from_num, 
                        "⚠️ *Acceso No Autorizado*\n\n"
                        "Tu número de teléfono no está vinculado a ninguna cuenta activa en ArreguiHub.\n\n"
                        "Por seguridad, solo usuarios registrados pueden realizar pedidos por esta vía. "
                        "Por favor, regístrate o inicia sesión en nuestra plataforma para vincular tu número:\n"
                        "https://arreguihub.itagss.com"
                    )
                    continue

                # Deduplicación: ignorar mensajes ya procesados
                if msg_id:
                    # Check first in local cache (faster)
                    if msg_id in _processed_messages:
                        logger.info(f"⏭️ Mensaje duplicado ignorado (cache): {msg_id}")
                        continue
                    
                    # Then check in database (persistent)
                    db_exists = session.execute(
                        select(ServiceEvent).where(ServiceEvent.whatsapp_message_id == msg_id)
                    ).first()
                    
                    if db_exists:
                        logger.info(f"⏭️ Mensaje duplicado ignorado (DB): {msg_id}")
                        _processed_messages.add(msg_id)
                        continue
                        
                    _processed_messages.add(msg_id)

                if msg_type == "text":
                    text_body = msg.get("text", {}).get("body")
                    logger.info(f"📩 Text message from {from_num}: {text_body}")
                    
                    # 1. SEND TO AI
                    ai_result = process_whatsapp_message(text_body)
                    
                    if "error" in ai_result:
                        logger.error(f"AI Error: {ai_result['error']}")
                        send_whatsapp_reply(
                            from_num,
                            "❌ Lo sentimos, hubo un error procesando tu solicitud. "
                            "Por favor intenta de nuevo o contacta al administrador."
                        )
                        continue

                    # 1.1 PROCESAR ACCIÓN DELETE (CANCELACIÓN) - SOLO ADMINS
                    action = ai_result.get("action", "CREATE")
                    if action == "DELETE":
                        is_admin = user_match.is_superuser or (user_match.role and user_match.role.name == "Admin")
                        if not is_admin:
                            logger.warning(f"🚫 Usuario {user_match.id} no administrador intentó eliminar servicio via WhatsApp")
                            send_whatsapp_reply(from_num, "❌ *Acceso Denegado*\n\nSolo los administradores autorizados pueden eliminar o cancelar servicios en ArreguiHub.")
                            continue
                            
                        existing_id = ai_result.get("event", {}).get("existing_event_id")
                        if not existing_id:
                            send_whatsapp_reply(from_num, "❌ No logramos identificar el número de servicio que deseas cancelar. Por favor indica el número de pedido (ej: \"cancela el pedido 12\").")
                            continue
                            
                        event = session.get(ServiceEvent, existing_id)
                        if not event:
                            send_whatsapp_reply(from_num, f"❌ El servicio #{existing_id} no existe o no fue encontrado en el sistema.")
                            continue
                            
                        event.status = "Cancelado"
                        event.whatsapp_message_id = msg_id
                        session.add(event)
                        session.commit()
                        session.refresh(event)
                        
                        notify_service_creation(session, event, user_match, is_update=True, changes=["Estado: → 'Cancelado'"], action_override="ELIMINACION")
                        
                        send_whatsapp_reply(
                            from_num, 
                            f"✅ *Servicio #{event.id} Cancelado Exitosamente*\n\n"
                            f"• *Título:* {event.title}\n"
                            f"• *Responsable:* {event.responsible}\n"
                            f"• *Centro de Costo:* {event.cost_center}\n"
                            f"• *Estado:* Cancelado\n\n"
                            f"🌐 Puedes verificar los detalles en la plataforma:\nhttps://arreguihub.itagss.com"
                        )
                        continue

                    # 1.1 VALIDACIÓN PREVIA: Verificar si es una solicitud de catering/bebidas procesable
                    is_actionable = ai_result.get("is_actionable", True)
                    details_list = ai_result.get("details", [])
                    has_items = False
                    has_logistics = False
                    
                    if details_list:
                        d = details_list[0]
                        if d.get("items"):
                            has_items = True
                        if (d.get("service_date") and d["service_date"] != "null") or (d.get("location") and d["location"] != "Pendiente" and d["location"] != "null") or d.get("attendees", 0) > 0:
                            has_logistics = True
                            
                    action = ai_result.get("action", "CREATE")
                    if is_actionable and action == "CREATE" and details_list:
                        missing_fields = validate_new_order_details(details_list[0])
                        if missing_fields:
                            reply_msg = (
                                "⚠️ *Solicitud Incompleta*\n\n"
                                "Tu servicio no ha terminado de procesarse ya que le falta la siguiente información obligatoria:\n\n"
                                + "\n".join([f"- {field}" for field in missing_fields]) +
                                "\n\nPor favor, responde indicando los detalles faltantes para poder agendar tu servicio."
                            )
                            send_whatsapp_reply(from_num, reply_msg)
                            continue
                            
                    if not is_actionable or (not has_items and not has_logistics):
                        logger.warning(f"⚠️ Mensaje de texto omitido por no ser accionable (is_actionable={is_actionable}, has_items={has_items}, has_logistics={has_logistics})")
                        reason = ""
                        if details_list and details_list[0].get("observations"):
                            reason = details_list[0]["observations"]
                        
                        reply_msg = "⚠️ *Solicitud no procesada*\n\n"
                        if reason:
                            reply_msg += f"Motivo: {reason}\n\n"
                        else:
                            reply_msg += "No logramos identificar los detalles de un pedido o evento de catering en tu mensaje.\n\n"
                        reply_msg += "Por favor, indícanos claramente la fecha, hora, lugar, cantidad de personas e ítems del menú que deseas solicitar."
                        
                        send_whatsapp_reply(from_num, reply_msg)
                        continue

                    # 2. SAVE TO DB
                    try:
                        event, is_update, changes = process_and_save_whatsapp_order(session, ai_result, user_match, from_num, msg_id)
                        
                        if event:
                            # NOTIFICAR POR CORREO
                            notify_service_creation(session, event, user_match, is_update=is_update, changes=changes)
                            # REPLY TO CLIENT
                            confirmation = format_confirmation(event.id, ai_result)
                            if is_update:
                                send_whatsapp_reply(from_num, f"✅ *Pedido #{event.id} actualizado:*\n\n{confirmation}")
                            else:
                                send_whatsapp_reply(from_num, confirmation)
                    except Exception as e:
                        logger.error(f"Error saving WhatsApp event to DB: {e}")
                        send_whatsapp_reply(
                            from_num,
                            "❌ Error al registrar tu solicitud. Intenta de nuevo."
                        )
                
                elif msg_type == "audio":
                    media_id = msg.get("audio", {}).get("id")
                    logger.info(f"🎙️ Audio message from {from_num} (ID: {media_id})")
                    
                    # 1. DOWNLOAD MEDIA
                    audio_bytes = download_whatsapp_media(media_id)
                    
                    if not audio_bytes:
                        send_whatsapp_reply(from_num, "❌ No pude procesar tu audio. ¿Podrías repetirlo o escribirlo?")
                        continue

                    # 2. SEND TO AI
                    ai_result = process_whatsapp_message(audio_bytes=audio_bytes)
                    
                    if "error" in ai_result:
                        logger.error(f"AI Audio Error: {ai_result['error']}")
                        send_whatsapp_reply(from_num, "❌ Hubo un fallo al analizar el audio. Intenta de nuevo por favor.")
                        continue

                    # 2.0 PROCESAR ACCIÓN DELETE (CANCELACIÓN) - SOLO ADMINS
                    action = ai_result.get("action", "CREATE")
                    if action == "DELETE":
                        is_admin = user_match.is_superuser or (user_match.role and user_match.role.name == "Admin")
                        if not is_admin:
                            logger.warning(f"🚫 Usuario {user_match.id} no administrador intentó eliminar servicio via WhatsApp")
                            send_whatsapp_reply(from_num, "❌ *Acceso Denegado*\n\nSolo los administradores autorizados pueden eliminar o cancelar servicios en ArreguiHub.")
                            continue
                            
                        existing_id = ai_result.get("event", {}).get("existing_event_id")
                        if not existing_id:
                            send_whatsapp_reply(from_num, "❌ No logramos identificar el número de servicio que deseas cancelar. Por favor indica el número de pedido en tu nota de voz.")
                            continue
                            
                        event = session.get(ServiceEvent, existing_id)
                        if not event:
                            send_whatsapp_reply(from_num, f"❌ El servicio #{existing_id} no existe o no fue encontrado en el sistema.")
                            continue
                            
                        event.status = "Cancelado"
                        event.whatsapp_message_id = msg_id
                        session.add(event)
                        session.commit()
                        session.refresh(event)
                        
                        notify_service_creation(session, event, user_match, is_update=True, changes=["Estado: → 'Cancelado'"], action_override="ELIMINACION")
                        
                        send_whatsapp_reply(
                            from_num, 
                            f"🎙️ *Nota de voz (Servicio #{event.id} Cancelado Exitosamente):*\n\n"
                            f"• *Título:* {event.title}\n"
                            f"• *Responsable:* {event.responsible}\n"
                            f"• *Centro de Costo:* {event.cost_center}\n"
                            f"• *Estado:* Cancelado\n\n"
                            f"🌐 Puedes verificar los detalles en la plataforma:\nhttps://arreguihub.itagss.com"
                        )
                        continue

                    # 2.1 VALIDACIÓN PREVIA: Verificar si es un audio de catering/bebidas procesable
                    is_actionable = ai_result.get("is_actionable", True)
                    details_list = ai_result.get("details", [])
                    has_items = False
                    has_logistics = False
                    
                    if details_list:
                        d = details_list[0]
                        if d.get("items"):
                            has_items = True
                        if (d.get("service_date") and d["service_date"] != "null") or (d.get("location") and d["location"] != "Pendiente" and d["location"] != "null") or d.get("attendees", 0) > 0:
                            has_logistics = True
                            
                    action = ai_result.get("action", "CREATE")
                    if is_actionable and action == "CREATE" and details_list:
                        missing_fields = validate_new_order_details(details_list[0])
                        if missing_fields:
                            reply_msg = (
                                "⚠️ *Solicitud Incompleta*\n\n"
                                "Tu servicio no ha terminado de procesarse ya que le falta la siguiente información obligatoria:\n\n"
                                + "\n".join([f"- {field}" for field in missing_fields]) +
                                "\n\nPor favor, responde indicando los detalles faltantes en un nuevo mensaje o nota de voz."
                            )
                            send_whatsapp_reply(from_num, reply_msg)
                            continue
                            
                    if not is_actionable or (not has_items and not has_logistics):
                        logger.warning(f"⚠️ Audio de WhatsApp omitido por no ser accionable (is_actionable={is_actionable}, has_items={has_items}, has_logistics={has_logistics})")
                        reason = ""
                        if details_list and details_list[0].get("observations"):
                            reason = details_list[0]["observations"]
                        
                        reply_msg = "⚠️ *Audio no procesado*\n\n"
                        if reason:
                            reply_msg += f"Motivo: {reason}\n\n"
                        else:
                            reply_msg += "No logramos identificar los detalles de un pedido o evento de catering en tu nota de voz.\n\n"
                        reply_msg += "Por favor, repite tu mensaje indicando la fecha, hora, lugar, asistentes e ítems de menú de forma clara."
                        
                        send_whatsapp_reply(from_num, reply_msg)
                        continue

                    # 3. SAVE TO DB
                    try:
                        event, is_update, changes = process_and_save_whatsapp_order(session, ai_result, user_match, from_num, msg_id, is_audio=True)
                        
                        if event:
                            # NOTIFICAR POR CORREO
                            notify_service_creation(session, event, user_match, is_update=is_update, changes=changes)
                            # REPLY TO CLIENT
                            confirmation = format_confirmation(event.id, ai_result)
                            label = "actualizado" if is_update else "procesada"
                            send_whatsapp_reply(from_num, f"🎙️ *Nota de voz {label}:*\n\n{confirmation}")
                        
                    except Exception as e:
                        logger.error(f"Error saving Audio event to DB: {e}")
                        send_whatsapp_reply(from_num, "❌ Registré tu nota de voz pero hubo un error al guardarla.")

    return {"status": "ok"}
