import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from app.core.config import settings
import logging
from app.db import engine
from sqlmodel import Session, select
from app.models.system_models import SystemSetting

logger = logging.getLogger(__name__)

def get_email_config_from_db():
    """Fetches email configuration from the database SystemSetting table."""
    keys = ["SMTP_SERVER", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD", "SMTP_FROM_EMAIL", "ADMIN_EMAILS"]
    config = {
        "SMTP_SERVER": settings.SMTP_SERVER,
        "SMTP_PORT": settings.SMTP_PORT,
        "SMTP_USER": settings.SMTP_USER,
        "SMTP_PASSWORD": settings.SMTP_PASSWORD,
        "SMTP_FROM_EMAIL": settings.SMTP_FROM_EMAIL or settings.SMTP_USER,
        "ADMIN_EMAILS": settings.ADMIN_EMAILS
    }
    
    try:
        with Session(engine) as session:
            db_settings = session.exec(select(SystemSetting).where(SystemSetting.key.in_(keys))).all()
            for item in db_settings:
                if item.key == "SMTP_PORT":
                    config[item.key] = int(item.value)
                else:
                    config[item.key] = item.value
    except Exception as e:
        logger.error(f"Error fetching email config from DB: {e}")
        
    return config

def send_service_notification_email(
    subject: str,
    body_html: str,
    to_emails: list[str],
    sender_name: str = None
):
    """
    Sends a notification email for service events using DB or Env config.
    The sender_name is used to personalize the 'From' header.
    """
    config = get_email_config_from_db()

    if not config["SMTP_USER"] or not config["SMTP_PASSWORD"]:
        logger.warning("SMTP credentials not configured. Email NOT sent.")
        print(f"--- MOCK EMAIL ---")
        print(f"To: {to_emails}")
        print(f"Subject: {subject}")
        # print(f"Body: {body_html}")
        return

    try:
        logger.info(f"Iniciando envío secuencial para: {to_emails}")
        # Base email from config
        base_from = config["SMTP_FROM_EMAIL"]
        
        # If we have a specific sender name, format as "Name <email>"
        # Note: We must use the authenticated SMTP_USER as the actual address for Gmail
        from_header = f"{sender_name} <{config['SMTP_USER']}>" if sender_name else base_from
        
        for email in to_emails:
            try:
                # Build message
                msg = MIMEMultipart()
                msg['From'] = from_header
                msg['To'] = email
                msg['Subject'] = subject
                msg.attach(MIMEText(body_html, 'html'))
                
                # OPEN connection for this specific email
                server = smtplib.SMTP(config["SMTP_SERVER"], config["SMTP_PORT"])
                server.ehlo()
                server.starttls()
                server.ehlo()
                server.login(config["SMTP_USER"], config["SMTP_PASSWORD"])
                
                # SEND & CLOSE
                server.sendmail(config["SMTP_USER"], [email], msg.as_string())
                server.quit()
                
                logger.info(f"Entrega confirmada a: {email}")
            except Exception as single_err:
                logger.error(f"Error entregando a {email}: {single_err}")
                
        logger.info("Envío secuencial finalizado.")
    except Exception as e:
        logger.error(f"ERROR CRITICO EN MOTOR SMTP: {e}")
        raise e

def get_service_notification_body(action: str, event_data: dict, initiator_name: str, changes: list[str] = None, show_prices: bool = True, detail_index: int = None):
    """
    Generates a professional HTML body for service notifications with full menu details.
    """
    
    # Action-based branding
    status_colors = {
        "CREACION": "#4f46e5",     # Indigo
        "ACTUALIZACION": "#0ea5e9", # Sky Blue
        "ELIMINACION": "#ef4444",   # Red
        "CONFIRMACION": "#10b981"   # Emerald Green
    }
    
    brand_color = status_colors.get(action.upper(), "#4f46e5")
    
    # Process Service Details
    main_detail = {}
    details = event_data.get('details') or []
    if details:
        if detail_index is not None and 0 <= detail_index < len(details):
            main_detail = details[detail_index]
        else:
            main_detail = details[0]
            
    event_title = event_data.get('title', 'Notificación de Servicio')
    if len(details) > 1 and detail_index is not None:
        event_title = f"{event_title} (Servicio {detail_index + 1} de {len(details)})"
    
    formatted_date = "N/A"
    if main_detail.get('service_date'):
        try:
            from datetime import datetime
            if isinstance(main_detail['service_date'], str):
                dt = datetime.fromisoformat(main_detail['service_date'].replace('Z', '+00:00'))
            else:
                dt = main_detail['service_date']
            formatted_date = dt.strftime("%d/%m/%Y")
        except:
            formatted_date = str(main_detail['service_date'])

    # Build Menu Table
    menu_rows = ""
    total_amount = 0
    items_list = main_detail.get('selected_items', [])
    
    if items_list:
        for item in items_list:
            qty = item.get('quantity', 1)
            price = item.get('price', 0)
            unit = item.get('unit', 'Unidad')
            
            # Logic for subtotal (handling cases if metadata exists in item dict)
            multiplier = 1
            if unit == 'Caja':
                multiplier = item.get('units_per_case', 1)
            
            subtotal = qty * price * multiplier
            total_amount += subtotal
            
            unit_display = f"x{multiplier}" if unit == 'Caja' else "Unidad"
            
            menu_rows += f"""
            <tr style="border-bottom: 1px solid #f3f4f6;">
                <td style="padding: 12px 0; font-size: 13px;">
                    <div style="font-weight: bold; color: #111827;">{item.get('name', 'Producto')}</div>
                    {f'<div style="font-size: 11px; color: #9ca3af;">${price:.2f} / {unit_display}</div>' if show_prices else ''}
                </td>
                <td align="center" style="padding: 12px 0; font-size: 13px; color: #4b5563;">{qty}</td>
                {f'<td align="right" style="padding: 12px 0; font-size: 13px; font-weight: bold; color: #111827;">${subtotal:.2f}</td>' if show_prices else '<td align="right" style="padding: 12px 0; font-size: 11px; color: #9ca3af;">-</td>'}
            </tr>
            """
    else:
        menu_rows = '<tr><td colspan="3" style="padding: 20px 0; text-align: center; color: #9ca3af; font-style: italic;">No se detallaron platos en esta versión.</td></tr>'

    return f"""
    <div style="background-color: #f3f4f6; padding: 40px 20px; font-family: 'Segoe UI', Arial, sans-serif; color: #374151;">
        <div style="max-width: 600px; margin: 0 auto; background: #ffffff; border-radius: 24px; overflow: hidden; box-shadow: 0 10px 25px -5px rgba(0, 0, 0, 0.1);">
            
            <!-- Header -->
            <div style="background-color: {brand_color}; padding: 40px 30px; text-align: center;">
                <div style="display: inline-block; background: rgba(255,255,255,0.2); padding: 8px 16px; border-radius: 100px; color: #ffffff; font-size: 10px; font-weight: 800; text-transform: uppercase; letter-spacing: 0.1em; margin-bottom: 15px;">
                    {action}
                </div>
                <h1 style="color: #ffffff; margin: 0; font-size: 26px; font-weight: 900; letter-spacing: -0.02em;">
                    {event_title}
                </h1>
                <p style="color: rgba(255,255,255,0.8); margin-top: 10px; font-size: 14px; font-weight: 500;">
                    Estado: {event_data.get('status', 'Abierto')}
                </p>
            </div>

            <!-- Content -->
            <div style="padding: 40px 35px;">
                <p style="margin: 0 0 25px 0; font-size: 16px; line-height: 1.5;">
                    Hola, se ha registrado una actividad realizada por <strong>{initiator_name}</strong> en el sistema Arregui Hub.
                </p>

                <!-- Status Changes Info -->
                {f'''
                <div style="background: #fef2f2; border-left: 4px solid {brand_color}; padding: 20px; border-radius: 12px; margin-bottom: 30px;">
                    <div style="font-size: 11px; font-weight: 800; color: {brand_color}; text-transform: uppercase; letter-spacing: 0.1em; margin-bottom: 10px;">Resumen de Cambios:</div>
                    <ul style="margin: 0; padding-left: 20px; font-size: 14px; color: #b91c1c; font-weight: 500;">
                        {"".join([f'<li style="margin-bottom: 5px;">{c}</li>' for c in changes])}
                    </ul>
                </div>
                ''' if changes else ""}

                <!-- Logistics Card -->
                <div style="background: #f9fafb; border: 1px solid #f3f4f6; border-radius: 20px; padding: 25px; margin-bottom: 35px;">
                    <table width="100%" cellpadding="0" cellspacing="0">
                        <tr>
                            <td style="padding-bottom: 20px; width: 50%;">
                                <div style="font-size: 10px; font-weight: 800; color: #9ca3af; text-transform: uppercase; letter-spacing: 0.05em; margin-bottom: 5px;">Fecha y Hora</div>
                                <div style="font-size: 14px; font-weight: 700; color: #111827;">{formatted_date} • {main_detail.get('service_time', 'N/A')}</div>
                            </td>
                            <td style="padding-bottom: 20px; width: 50%;">
                                <div style="font-size: 10px; font-weight: 800; color: #9ca3af; text-transform: uppercase; letter-spacing: 0.05em; margin-bottom: 5px;">Personas (PAX)</div>
                                <div style="font-size: 14px; font-weight: 700; color: #111827;">{main_detail.get('attendees', '0')} PAX</div>
                            </td>
                        </tr>
                        <tr>
                            <td style="padding-bottom: 20px;">
                                <div style="font-size: 10px; font-weight: 800; color: #9ca3af; text-transform: uppercase; letter-spacing: 0.05em; margin-bottom: 5px;">Ubicación</div>
                                <div style="font-size: 14px; font-weight: 700; color: #111827;">{main_detail.get('location', 'N/A')}</div>
                            </td>
                            <td style="padding-bottom: 20px;">
                                <div style="font-size: 10px; font-weight: 800; color: #9ca3af; text-transform: uppercase; letter-spacing: 0.05em; margin-bottom: 5px;">Centro de Costo</div>
                                <div style="font-size: 14px; font-weight: 700; color: #111827;">{event_data.get('cost_center') or 'N/A'}</div>
                            </td>
                        </tr>
                        <tr>
                            <td colspan="2">
                                <div style="font-size: 10px; font-weight: 800; color: #9ca3af; text-transform: uppercase; letter-spacing: 0.05em; margin-bottom: 5px;">Empresa</div>
                                <div style="font-size: 14px; font-weight: 700; color: #111827;">{event_data.get('company') or 'N/A'}</div>
                            </td>
                        </tr>
                    </table>
                </div>

                <!-- Menu Table -->
                <h3 style="font-size: 12px; font-weight: 800; color: #111827; text-transform: uppercase; letter-spacing: 0.1em; margin: 0 0 15px 0; border-bottom: 2px solid #f3f4f6; padding-bottom: 10px;">
                    Detalle del Menú
                </h3>
                <table width="100%" cellpadding="0" cellspacing="0" style="margin-bottom: 20px;">
                    <thead>
                        <tr>
                            <th align="left" style="font-size: 10px; font-weight: 800; color: #9ca3af; text-transform: uppercase; padding-bottom: 10px;">Descripción</th>
                            <th align="center" style="font-size: 10px; font-weight: 800; color: #9ca3af; text-transform: uppercase; padding-bottom: 10px;">Cant.</th>
                            {f'<th align="right" style="font-size: 10px; font-weight: 800; color: #9ca3af; text-transform: uppercase; padding-bottom: 10px;">Subtotal</th>' if show_prices else ''}
                        </tr>
                    </thead>
                    <tbody>
                        {menu_rows}
                    </tbody>
                    <tfoot>
                        {f'''
                        <tr>
                            <td colspan="2" align="right" style="padding-top: 20px; font-size: 14px; font-weight: 700; color: #6b7280;">Monto Estimado:</td>
                            <td align="right" style="padding-top: 20px; font-size: 18px; font-weight: 900; color: {brand_color};">${total_amount:.2f}</td>
                        </tr>
                        ''' if show_prices else ""}
                    </tfoot>
                </table>
                
                <!-- Additional Info -->
                <div style="margin-top: 30px; border-top: 1px dashed #e5e7eb; padding-top: 20px;">
                    <div style="margin-bottom: 20px;">
                        <div style="font-size: 10px; font-weight: 800; color: #9ca3af; text-transform: uppercase; letter-spacing: 0.1em; margin-bottom: 8px;">Logística / Requerimientos:</div>
                        <div style="font-size: 13px; color: #4b5563; line-height: 1.5; background: #fffbeb; border: 1px solid #fef3c7; padding: 12px; border-radius: 12px;">
                            {main_detail.get('additional_requirements') or 'Sin requerimientos específicos.'}
                        </div>
                    </div>
                    <div>
                        <div style="font-size: 10px; font-weight: 800; color: #9ca3af; text-transform: uppercase; letter-spacing: 0.1em; margin-bottom: 8px;">Observaciones Adicionales:</div>
                        <div style="font-size: 13px; color: #4b5563; line-height: 1.5; font-style: italic; padding: 0 5px;">
                            {main_detail.get('observations') or 'Sin observaciones adicionales.'}
                        </div>
                    </div>
                </div>

                <!-- CTA -->
                <div style="text-align: center; margin-top: 40px;">
                    <a href="https://arreguihub.itagss.com/services" style="display: inline-block; background-color: #111827; color: #ffffff; padding: 18px 35px; border-radius: 16px; text-decoration: none; font-weight: 700; font-size: 14px; box-shadow: 0 10px 15px -3px rgba(0,0,0,0.1);">
                        Ver Detalles en el Sistema
                    </a>
                </div>
            </div>

            <!-- Footer -->
            <div style="background: #f9fafb; padding: 30px; text-align: center; border-top: 1px solid #f3f4f6;">
                <p style="margin: 0; font-size: 11px; color: #9ca3af; line-height: 1.6;">
                    Este es un mensaje automático de <strong>Arregui Hub Catering</strong>.<br>
                    Por favor no responda a este correo.
                </p>
            </div>
        </div>
    </div>
    """
