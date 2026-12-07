from fastapi import APIRouter, Depends, HTTPException, status, BackgroundTasks
from sqlmodel import Session, select
from typing import Any, List
from datetime import datetime
from ...db import get_session
from ...models.service_models import ServiceEvent, ServiceDetail, CateringCategory, CateringMenuItem
from ...models.receivables_models import Customer, SalesInvoice
from ...models.system_models import SystemParameter
from ...schemas.service_schemas import (
    ServiceEventCreate, 
    ServiceEventRead, 
    ServiceEventUpdate,
    ServiceStatusUpdate,
    LinkedInvoiceSummary,
    ServiceDetailRead,
    CateringCategoryCreate,
    CateringCategoryRead,
    CateringMenuItemCreate,
    CateringMenuItemRead,
    CateringMenuItemUpdate
)
from ...schemas.user_schemas import UserRead
from ...models.user_models import User
from .auth import get_current_user
from app.core.config import settings
from app.utils.email import send_service_notification_email, get_service_notification_body
import logging

logger = logging.getLogger(__name__)

router = APIRouter()

def resolve_detail_prices(detail_data: dict, session: Session):
    selected_items = detail_data.get("selected_items") or []
    
    # Check if the service cost item (SKU: SERV-001) is already in selected_items
    has_service_cost = False
    for item in selected_items:
        if item.get("sku") == "SERV-001" or item.get("name", "").strip() == "Servicio":
            has_service_cost = True
            break
            
    if not has_service_cost:
        # Fetch the service cost item from the database
        db_service_item = session.exec(
            select(CateringMenuItem).where(
                (CateringMenuItem.sku == "SERV-001") | (CateringMenuItem.name == "Servicio ")
            )
        ).first()
        if db_service_item:
            selected_items.append({
                "id": db_service_item.id,
                "sku": db_service_item.sku,
                "name": db_service_item.name,
                "price": float(db_service_item.price or 0.0),
                "quantity": 1,
                "unit": "Unidad",
                "is_sold_by_case": db_service_item.is_sold_by_case,
                "units_per_case": db_service_item.units_per_case
            })
            
    if not selected_items:
        detail_data["estimated_amount"] = 0.0
        return detail_data
    
    # Fetch menu items
    menu_item_ids = [item.get("id") for item in selected_items if item.get("id") is not None]
    if not menu_item_ids:
        detail_data["selected_items"] = selected_items
        detail_data["estimated_amount"] = 0.0
        return detail_data
        
    db_items = session.exec(select(CateringMenuItem).where(CateringMenuItem.id.in_(menu_item_ids))).all()
    items_map = {item.id: item for item in db_items}
    
    total_amount = 0.0
    updated_items = []
    for item in selected_items:
        item_id = item.get("id")
        db_item = items_map.get(item_id)
        if db_item:
            price = float(db_item.price or 0.0)
            # Overwrite properties in the selected item dict from the database
            item["price"] = price
            item["name"] = db_item.name
            item["is_sold_by_case"] = db_item.is_sold_by_case
            item["units_per_case"] = db_item.units_per_case
            
            qty = float(item.get("quantity") or 1)
            unit = item.get("unit") or "Unidad"
            
            multiplier = int(db_item.units_per_case or 1) if (unit == "Caja" and db_item.is_sold_by_case) else 1
            item_subtotal = qty * price * multiplier
            total_amount += item_subtotal
        updated_items.append(item)
        
    detail_data["selected_items"] = updated_items
    detail_data["estimated_amount"] = round(total_amount, 2)
    return detail_data

# Catering Menu Management Endpoints
@router.get("/menu/categories", response_model=List[CateringCategoryRead])
def get_catering_categories(
    *,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user)
) -> Any:
    return session.exec(select(CateringCategory)).all()

@router.post("/menu/categories", response_model=CateringCategoryRead)
def create_catering_category(
    *,
    session: Session = Depends(get_session),
    category_in: CateringCategoryCreate,
    current_user: User = Depends(get_current_user)
) -> Any:
    db_category = CateringCategory(**category_in.model_dump())
    session.add(db_category)
    session.commit()
    session.refresh(db_category)
    return db_category

@router.patch("/menu/categories/{category_id}", response_model=CateringCategoryRead)
def update_catering_category(
    *,
    session: Session = Depends(get_session),
    category_id: int,
    category_in: CateringCategoryCreate, # Using Create schema for now as it only has 'name' and 'description'
    current_user: User = Depends(get_current_user)
) -> Any:
    db_category = session.get(CateringCategory, category_id)
    if not db_category:
        raise HTTPException(status_code=404, detail="Categoría no encontrada")
    
    update_data = category_in.model_dump(exclude_unset=True)
    for key, value in update_data.items():
        setattr(db_category, key, value)
    
    session.add(db_category)
    session.commit()
    session.refresh(db_category)
    return db_category

@router.get("/menu/items", response_model=List[CateringMenuItemRead])
def get_catering_menu_items(
    *,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user)
) -> Any:
    return session.exec(select(CateringMenuItem)).all()

@router.post("/menu/items", response_model=CateringMenuItemRead)
def create_catering_menu_item(
    *,
    session: Session = Depends(get_session),
    item_in: CateringMenuItemCreate,
    current_user: User = Depends(get_current_user)
) -> Any:
    from sqlalchemy.exc import IntegrityError
    db_item = CateringMenuItem(**item_in.model_dump())
    try:
        session.add(db_item)
        session.commit()
        session.refresh(db_item)
        return db_item
    except IntegrityError as e:
        session.rollback()
        if "ix_catering_menu_item_sku" in str(e):
            raise HTTPException(
                status_code=400, 
                detail=f"El SKU '{db_item.sku}' ya está registrado. Por favor use un código diferente."
            )
        raise HTTPException(status_code=400, detail="Error de integridad: Verifique que los códigos sean únicos.")

@router.patch("/menu/items/{item_id}", response_model=CateringMenuItemRead)
def update_catering_menu_item(
    *,
    session: Session = Depends(get_session),
    item_id: int,
    item_in: CateringMenuItemUpdate,
    current_user: User = Depends(get_current_user)
) -> Any:
    db_item = session.get(CateringMenuItem, item_id)
    if not db_item:
        raise HTTPException(status_code=404, detail="Item not found")
    
    update_data = item_in.model_dump(exclude_unset=True)
    for key, value in update_data.items():
        setattr(db_item, key, value)
    
    session.add(db_item)
    session.commit()
    session.refresh(db_item)
    return db_item

@router.delete("/menu/items/{item_id}")
def delete_catering_menu_item(
    *,
    session: Session = Depends(get_session),
    item_id: int,
    current_user: User = Depends(get_current_user)
) -> Any:
    db_item = session.get(CateringMenuItem, item_id)
    if not db_item:
        raise HTTPException(status_code=404, detail="Item not found")
    session.delete(db_item)
    session.commit()
    return {"ok": True}

# Service Events Endpoints

def _enrich_service_event(
    event: ServiceEvent,
    session: Session,
    gestor_name: str = None,
    customers_map: dict = None,
    invoices_map: dict = None,
) -> ServiceEventRead:
    event_read = ServiceEventRead.model_validate(event)
    event_read.gestor = gestor_name or "Sistema/WhatsApp"

    if event.customer_id:
        cust = (customers_map.get(event.customer_id) if customers_map is not None else None) or session.get(Customer, event.customer_id)
        if cust:
            event_read.customer_rif = cust.rif
            event_read.customer_legal_name = cust.legal_name
            event_read.customer_credit_days = cust.credit_days
            event_read.customer_iva_condition = cust.iva_condition

    inv_ids = set()
    if event.sales_invoice_id:
        inv_ids.add(event.sales_invoice_id)
    for d in (event.details or []):
        if d.sales_invoice_id:
            inv_ids.add(d.sales_invoice_id)

    linked = []
    for iid in sorted(inv_ids):
        inv = (invoices_map.get(iid) if invoices_map is not None else None) or session.get(SalesInvoice, iid)
        if inv and inv.status != "Anulada":
            linked.append(
                LinkedInvoiceSummary(
                    id=inv.id,
                    invoice_number=inv.invoice_number,
                    status=inv.status,
                    total_amount=float(inv.total_amount or 0.0),
                    currency=inv.currency or "USD",
                )
            )
    event_read.linked_invoices = linked
    return event_read


@router.get("/events", response_model=List[ServiceEventRead])
def get_service_events(
    *,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
    skip: int = 0,
    limit: int = 100,
    exclude_company: str = None
) -> Any:
    """
    Retrieve service events. Users only see their own events unless they are superusers.
    """
    if current_user.is_superuser:
        statement = select(ServiceEvent, User.full_name.label("gestor_name"))\
            .join(User, ServiceEvent.created_by == User.id, isouter=True)
        if exclude_company:
            statement = statement.where(ServiceEvent.company != exclude_company)
        statement = statement.order_by(ServiceEvent.created_at.desc())\
            .offset(skip).limit(limit)
        results = session.exec(statement).all()
    else:
        statement = select(ServiceEvent, User.full_name.label("gestor_name"))\
            .join(User, ServiceEvent.created_by == User.id, isouter=True)\
            .where(ServiceEvent.created_by == current_user.id)
        if exclude_company:
            statement = statement.where(ServiceEvent.company != exclude_company)
        statement = statement.order_by(ServiceEvent.created_at.desc())\
            .offset(skip).limit(limit)
        results = session.exec(statement).all()

    # Batch preload referenced customers and invoices for fast serialization
    cust_ids = {ev.customer_id for ev, _ in results if ev.customer_id}
    inv_ids = set()
    for ev, _ in results:
        if ev.sales_invoice_id:
            inv_ids.add(ev.sales_invoice_id)
        for d in (ev.details or []):
            if d.sales_invoice_id:
                inv_ids.add(d.sales_invoice_id)

    customers_map = (
        {c.id: c for c in session.exec(select(Customer).where(Customer.id.in_(cust_ids))).all()}
        if cust_ids else {}
    )
    invoices_map = (
        {i.id: i for i in session.exec(select(SalesInvoice).where(SalesInvoice.id.in_(inv_ids))).all()}
        if inv_ids else {}
    )

    return [
        _enrich_service_event(event, session, gestor_name, customers_map, invoices_map)
        for event, gestor_name in results
    ]

@router.post("/events", response_model=ServiceEventRead)
def create_service_event(
    *,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
    background_tasks: BackgroundTasks,
    event_in: ServiceEventCreate
) -> Any:
    """
    Create a new service event with its details.
    """
    # Fetch current IVA
    iva_param = session.exec(select(SystemParameter).where(SystemParameter.name.ilike('%IVA%'), SystemParameter.category == 'tax_rate', SystemParameter.is_active == True)).first()
    iva_percentage = float(iva_param.value) if iva_param and iva_param.value else 16.0

    # Resolve linked Customer (if selected)
    resolved_company = event_in.company
    if event_in.customer_id:
        linked_cust = session.get(Customer, event_in.customer_id)
        if not linked_cust:
            raise HTTPException(status_code=404, detail="Cliente seleccionado no encontrado.")
        resolved_company = linked_cust.legal_name

    # Create the main event
    db_event = ServiceEvent(
        title=event_in.title,
        responsible=event_in.responsible,
        cost_center=event_in.cost_center,
        company=resolved_company,
        customer_id=event_in.customer_id,
        status=event_in.status or "Abierto",
        status_date=event_in.status_date or datetime.utcnow(),
        request_date=event_in.request_date or datetime.utcnow(),
        created_by=current_user.id,
        iva_percentage=iva_percentage
    )
    session.add(db_event)
    session.commit()
    session.refresh(db_event)
    
    # Create the service details
    for detail_in in event_in.details:
        detail_dict = detail_in.model_dump()
        resolved_detail_dict = resolve_detail_prices(detail_dict, session)
        db_detail = ServiceDetail(
            **resolved_detail_dict,
            event_id=db_event.id,
            created_by=current_user.id
        )
        session.add(db_detail)
    
    session.commit()
    session.refresh(db_event)

    subtotal = sum(d.estimated_amount for d in db_event.details)
    db_event.total_amount = subtotal * (1 + (db_event.iva_percentage / 100))
    session.add(db_event)
    session.commit()
    session.refresh(db_event)

    # Send Notification Email
    try:
        # Step 1: Force load details to ensure they are available for serialization
        session.refresh(db_event)
        # Accessing the property ensures lazy relationships are populated
        _ = db_event.details 
        
        # Step 2: Serialización completa usando el Schema de Lectura
        # Esto garantiza que todos los campos del modelo y sus relaciones se conviertan a dict correctamente
        event_dict = ServiceEventRead.model_validate(db_event).model_dump()
        
        # Step 3: Identificar destinatarios (Iniciador + Admins)
        admin_query = select(User.email).where(User.is_superuser == True, User.receive_service_emails == True)
        admins = session.exec(admin_query).all()
        
        # El email del usuario actual (quien hace la accion)
        current_user_email = current_user.email
        
        # Consolidar lista única de correos
        recipients_set = set()
        if current_user.receive_service_emails:
            recipients_set.add(current_user_email)
            
        for a_email in admins:
            if a_email: recipients_set.add(a_email)
            
        recipients = [r for r in recipients_set if "@" in r]

        if recipients:
            details_list = event_dict.get("details") or []
            total_details = len(details_list)
            sender_name_display = current_user.full_name or f"{current_user.first_name} {current_user.last_name}".strip() or current_user.email
            
            for idx in range(total_details):
                subject = f"NUEVA SOLICITUD #{db_event.id}{'.' + str(idx + 1) if total_details > 1 else ''}: {db_event.title}"
                
                # 1. Enviar a Administradores (CON costos)
                admin_emails = {a for a in admins if a}
                admin_recipients = [r for r in recipients if r in admin_emails]
                
                if admin_recipients:
                    body_admin = get_service_notification_body("CREACION", event_dict, sender_name_display, show_prices=True, detail_index=idx)
                    background_tasks.add_task(send_service_notification_email, subject, body_admin, admin_recipients, sender_name_display)
                
                # 2. Enviar al Iniciador (SIN costos si no es admin)
                if current_user_email in recipients and not current_user.is_superuser:
                    body_user = get_service_notification_body("CREACION", event_dict, sender_name_display, show_prices=False, detail_index=idx)
                    background_tasks.add_task(send_service_notification_email, subject, body_user, [current_user_email], sender_name_display)
                elif current_user_email in recipients and current_user.is_superuser and current_user_email not in admin_recipients:
                    body_admin = get_service_notification_body("CREACION", event_dict, sender_name_display, show_prices=True, detail_index=idx)
                    background_tasks.add_task(send_service_notification_email, subject, body_admin, [current_user_email], sender_name_display)
    except Exception as e:
        logger.error(f"Error triggering creation email: {e}")
        import traceback
        logger.error(traceback.format_exc())

    return _enrich_service_event(db_event, session, current_user.full_name)

@router.get("/events/{event_id}", response_model=ServiceEventRead)
def get_service_event(
    *,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
    event_id: int
) -> Any:
    """
    Get a specific service event by ID.
    """
    event = session.get(ServiceEvent, event_id)
    if not event:
        raise HTTPException(status_code=404, detail="Service event not found")
    
    if not current_user.is_superuser and event.created_by != current_user.id:
        raise HTTPException(status_code=403, detail="No tiene permisos para ver este servicio")
    
    # Fetch gestor name
    gestor_name = "Sistema/WhatsApp"
    if event.created_by:
        creator_user = session.get(User, event.created_by)
        if creator_user:
            gestor_name = creator_user.full_name
            
    return _enrich_service_event(event, session, gestor_name)

@router.patch("/events/{event_id}/status", response_model=ServiceEventRead)
def update_service_event_status(
    *,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
    event_id: int,
    payload: ServiceStatusUpdate,
) -> Any:
    """
    Transición rápida de estado operativo del Servicio:
    Abierto -> Ejecutado / Cancelado, Ejecutado -> Cancelado / Abierto (si no tiene sub-servicios facturados).
    El estado 'Facturado' solo se asigna al emitir la factura desde Cuentas por Cobrar.
    """
    db_event = session.exec(
        select(ServiceEvent).where(ServiceEvent.id == event_id).with_for_update()
    ).first()
    if not db_event:
        raise HTTPException(status_code=404, detail="Servicio no encontrado.")
    if not current_user.is_superuser and db_event.created_by != current_user.id:
        raise HTTPException(status_code=403, detail="No tiene permisos para modificar este servicio.")

    target = (payload.status or "").strip()
    if target not in ("Abierto", "Ejecutado", "Cancelado"):
        raise HTTPException(
            status_code=400,
            detail="Estado inválido. Los cambios manuales permitidos son: Abierto, Ejecutado o Cancelado.",
        )

    if db_event.status == "Facturado":
        raise HTTPException(
            status_code=400,
            detail="Este servicio ya está Facturado y bloqueado. Anula la factura asociada en Cuentas por Cobrar para modificarlo.",
        )

    has_billed_details = any(d.sales_invoice_id is not None for d in (db_event.details or []))
    if has_billed_details and target in ("Abierto", "Cancelado"):
        raise HTTPException(
            status_code=400,
            detail="Este multiservicio ya tiene jornadas facturadas parcialmente y no puede volver a Abierto ni Cancelarse.",
        )

    db_event.status = target
    db_event.status_date = datetime.utcnow()
    db_event.updated_by = current_user.id
    session.add(db_event)
    session.commit()
    session.refresh(db_event)

    gestor_name = "Sistema/WhatsApp"
    if db_event.created_by:
        u = session.get(User, db_event.created_by)
        if u:
            gestor_name = u.full_name
    return _enrich_service_event(db_event, session, gestor_name)

@router.patch("/events/{event_id}", response_model=ServiceEventRead)
def update_service_event(
    *,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
    background_tasks: BackgroundTasks,
    event_id: int,
    event_in: ServiceEventUpdate
) -> Any:
    """
    Update a service event.
    """
    # Bloqueo Pesimista (FOR UPDATE) para evitar Lost Updates concurrentes
    db_event = session.exec(
        select(ServiceEvent)
        .where(ServiceEvent.id == event_id)
        .with_for_update()
    ).first()
    
    if not db_event:
        raise HTTPException(status_code=404, detail="Service event not found")
    
    if not current_user.is_superuser and db_event.created_by != current_user.id:
        raise HTTPException(status_code=403, detail="No tiene permisos para modificar este servicio")

    if db_event.status == "Facturado":
        raise HTTPException(
            status_code=400,
            detail="Este servicio ya está Facturado y su edición está bloqueada. Anula la factura en Cuentas por Cobrar si necesitas corregir montos o ítems.",
        )
    if db_event.status == "Cancelado":
        raise HTTPException(
            status_code=400,
            detail="Este servicio está Cancelado (solo lectura) y no puede ser editado.",
        )
    if any(d.sales_invoice_id is not None for d in (db_event.details or [])):
        raise HTTPException(
            status_code=400,
            detail="Este multiservicio posee jornadas ya facturadas y no permite editar los ítems.",
        )

    # --- Detección de Cambios ---
    changes = []
    old_title = db_event.title
    old_center = db_event.cost_center
    old_company = db_event.company
    old_status = db_event.status
    old_detail = db_event.details[0] if db_event.details else None
    
    event_data = event_in.model_dump(exclude_unset=True)
    if event_data.get("customer_id"):
        linked_cust = session.get(Customer, event_data["customer_id"])
        if not linked_cust:
            raise HTTPException(status_code=404, detail="Cliente seleccionado no encontrado.")
        event_data["company"] = linked_cust.legal_name
    if event_data.get("status") == "Facturado":
        raise HTTPException(status_code=400, detail="Usa la acción 'Convertir a Factura' para pasar el servicio a Facturado.")
    details_data = event_data.pop("details", None)
    
    # Básicos
    if "title" in event_data and event_data["title"] != old_title:
        changes.append(f"Título: '{old_title}' → '{event_data['title']}'")
    if "cost_center" in event_data and event_data["cost_center"] != old_center:
        changes.append(f"Centro de Costo: '{old_center}' → '{event_data['cost_center']}'")
    if "company" in event_data and event_data["company"] != old_company:
        changes.append(f"Empresa: '{old_company}' → '{event_data['company']}'")
    if "status" in event_data and event_data["status"] != old_status:
        changes.append(f"Estado: '{old_status}' → '{event_data['status']}'")
        if "status_date" not in event_data:
            event_data["status_date"] = datetime.utcnow()
    
    for key, value in event_data.items():
        setattr(db_event, key, value)
    
    db_event.updated_by = current_user.id
    
    if details_data is not None:
        new_main = details_data[0] if details_data else {}
        if old_detail:
            if new_main.get("location") != old_detail.location:
                changes.append(f"Ubicación: '{old_detail.location}' → '{new_main.get('location')}'")
            # Normalización de fecha para evitar falsos positivos por zona horaria (Solo YYYY-MM-DD)
            old_date_fmt = old_detail.service_date.strftime("%Y-%m-%d") if old_detail.service_date else ""
            new_date_fmt = new_main.get("service_date").strftime("%Y-%m-%d") if new_main.get("service_date") else ""
            
            if new_date_fmt and new_date_fmt != old_date_fmt:
                changes.append(f"Fecha: '{old_date_fmt}' → '{new_date_fmt}'")
            
            # Menú Items: Usamos 'id' (id del producto) para comparar
            old_it = {str(i.get('id')): i for i in (old_detail.selected_items or []) if i.get('id')}
            new_it = {str(i.get('id')): i for i in (new_main.get('selected_items') or []) if i.get('id')}
            
            # 1. Agregados
            added = [i.get('name', 'Item') for id_val, i in new_it.items() if id_val not in old_it]
            if added: changes.append(f"Platos añadidos: {', '.join(added)}")
            
            # 2. Removidos
            removed = [i.get('name', 'Item') for id_val, i in old_it.items() if id_val not in new_it]
            if removed: changes.append(f"Platos removidos: {', '.join(removed)}")
            
            # 3. Modificados (Cantidad o Unidad)
            for id_val, n_item in new_it.items():
                if id_val in old_it:
                    o_item = old_it[id_val]
                    name = n_item.get('name', 'Item')
                    
                    n_qty = n_item.get('quantity')
                    o_qty = o_item.get('quantity')
                    if n_qty != o_qty:
                        changes.append(f"Cantidad de '{name}': {o_qty} → {n_qty}")
                        
                    n_unit = n_item.get('unit')
                    o_unit = o_item.get('unit')
                    if n_unit and o_unit and n_unit != o_unit:
                        changes.append(f"Unidad de '{name}': {o_unit} → {n_unit}")

        new_details = []
        for d in details_data:
            d.pop("id", None)
            d.pop("event_id", None)
            resolved_d = resolve_detail_prices(d, session)
            new_detail = ServiceDetail(**resolved_d)
            new_detail.created_by = current_user.id
            new_details.append(new_detail)
        db_event.details = new_details
    
    session.add(db_event)
    session.commit()
    session.refresh(db_event)

    subtotal = sum(d.estimated_amount for d in db_event.details)
    db_event.total_amount = subtotal * (1 + (db_event.iva_percentage / 100))
    session.add(db_event)
    session.commit()
    session.refresh(db_event)

    # Send Notification Email
    try:
        # REFRESH is critical here to load the newly replaced 'details' collection
        session.refresh(db_event)
        _ = db_event.details
        
        event_dict = ServiceEventRead.model_validate(db_event).model_dump()
        
        # Determine action based on status change
        action = "CONFIRMACION" if db_event.status in ["Cerrado", "Facturado"] else "ACTUALIZACION"
        
        # Step 3: Identificar destinatarios
        admin_query = select(User.email).where(User.is_superuser == True, User.receive_service_emails == True)
        admins = session.exec(admin_query).all()
        
        recipients_set = set()
        if current_user.receive_service_emails:
            recipients_set.add(current_user.email)
        
        # Buscar el email del creador original si no es el usuario actual
        if db_event.created_by and db_event.created_by != current_user.id:
            creator = session.get(User, db_event.created_by)
            if creator and creator.email and getattr(creator, "receive_service_emails", True):
                recipients_set.add(creator.email)
        
        for a_email in admins:
            if a_email: recipients_set.add(a_email)
            
        recipients = [r for r in recipients_set if "@" in r]

        if recipients:
            details_list = event_dict.get("details") or []
            total_details = len(details_list)
            sender_name_display = current_user.full_name or f"{current_user.first_name} {current_user.last_name}".strip() or current_user.email
            
            for idx in range(total_details):
                subject = f"{action} #{db_event.id}{'.' + str(idx + 1) if total_details > 1 else ''}: {db_event.title}"
                
                # 1. Enviar a Administradores (CON costos)
                admin_emails = {a for a in admins if a}
                admin_recipients = [r for r in recipients if r in admin_emails]
                
                if admin_recipients:
                    body_admin = get_service_notification_body(action, event_dict, sender_name_display, changes=changes, show_prices=True, detail_index=idx)
                    background_tasks.add_task(send_service_notification_email, subject, body_admin, admin_recipients, sender_name_display)
                
                # 2. Enviar a Otros (SIN costos si no son admin)
                other_recipients = [r for r in recipients if r not in admin_emails]
                if other_recipients:
                    body_other = get_service_notification_body(action, event_dict, sender_name_display, changes=changes, show_prices=False, detail_index=idx)
                    background_tasks.add_task(send_service_notification_email, subject, body_other, other_recipients, sender_name_display)
                
                # Caso especial: El propio usuario que hace el update es Admin pero no estaba en la lista de admin_emails
                if current_user.email not in admin_recipients and current_user.is_superuser and current_user.receive_service_emails:
                    body_admin = get_service_notification_body(action, event_dict, sender_name_display, changes=changes, show_prices=True, detail_index=idx)
                    background_tasks.add_task(send_service_notification_email, subject, body_admin, [current_user.email], sender_name_display)
    except Exception as e:
        logger.error(f"Error triggering update email: {e}")

    return _enrich_service_event(db_event, session, current_user.full_name)

@router.delete("/events/{event_id}")
def delete_service_event(
    *,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
    event_id: int
) -> Any:
    """
    Delete a service event.
    """
    event = session.get(ServiceEvent, event_id)
    if not event:
        raise HTTPException(status_code=404, detail="Service event not found")
    
    if not current_user.is_superuser and event.created_by != current_user.id:
        raise HTTPException(status_code=403, detail="No tiene permisos para eliminar este servicio")

    if event.status == "Facturado" or event.sales_invoice_id or any(d.sales_invoice_id for d in (event.details or [])):
        raise HTTPException(
            status_code=400,
            detail="No puedes eliminar un servicio que ya tiene una factura de venta vinculada.",
        )
    
    # Store data for email before deleting (including details for final report)
    event_title = event.title
    event_data = ServiceEventRead.model_validate(event).model_dump()

    session.delete(event)
    session.commit()

    # Send Notification Email
    try:
        # Step 3: Identificar destinatarios
        admin_query = select(User.email).where(User.is_superuser == True, User.receive_service_emails == True)
        admins = session.exec(admin_query).all()
        
        recipients_set = {current_user.email}
        
        # Buscar el email del creador original (usando el ID guardado antes de borrar)
        creator_id = event_data.get("created_by")
        if creator_id and creator_id != current_user.id:
            creator = session.get(User, creator_id)
            if creator and creator.email:
                recipients_set.add(creator.email)
        
        for a_email in admins:
            if a_email: recipients_set.add(a_email)
            
        recipients = list(set([r for r in recipients_set if r and "@" in r]))

        if recipients:
            details_list = event_data.get("details") or []
            total_details = len(details_list)
            sender_name_display = current_user.full_name or f"{current_user.first_name} {current_user.last_name}".strip() or current_user.email
            
            loop_range = range(total_details) if total_details > 0 else range(1)
            for idx in loop_range:
                detail_suffix = f".{idx + 1}" if total_details > 1 else ""
                subject = f"ELIMINACION #{event_data.get('id', '')}{detail_suffix}: {event_title}"
                
                # 1. Enviar a Administradores (CON costos)
                admin_emails = {a for a in admins if a}
                admin_recipients = [r for r in recipients if r in admin_emails]
                
                if admin_recipients:
                    body_admin = get_service_notification_body("ELIMINACION", event_data, sender_name_display, show_prices=True, detail_index=idx if total_details > 0 else None)
                    send_service_notification_email(subject, body_admin, admin_recipients, sender_name=sender_name_display)
                
                # 2. Enviar a Otros (SIN costos si no son admin)
                other_recipients = [r for r in recipients if r not in admin_emails]
                if other_recipients:
                    body_other = get_service_notification_body("ELIMINACION", event_data, sender_name_display, show_prices=False, detail_index=idx if total_details > 0 else None)
                    send_service_notification_email(subject, body_other, other_recipients, sender_name=sender_name_display)
    except Exception as e:
        logger.error(f"Error triggering deletion email: {e}")

    return {"ok": True}
