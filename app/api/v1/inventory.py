from fastapi import APIRouter, Depends, HTTPException, Query, Response, File, UploadFile, Form
from fastapi.responses import StreamingResponse
import shutil
import os
import uuid
import csv
import io
from datetime import datetime
import datetime as dt
from sqlmodel import Session, select, func
from sqlalchemy.orm import joinedload # Add joinedload for better relationship handling
from typing import List, Optional
from ...db import get_session
from ...models.inventory_models import Product, Category, UnitOfMeasure, InventoryMovement, Warehouse, Provider, MovementType, ProductType, InventoryPurchase, MovementSource, MovementReason, ProviderDocument, InventoryPayment
from ...models.user_models import User
from .auth import get_current_user
from sqlalchemy.orm import selectinload
from ...schemas import inventory_schemas
from ...utils.s3 import upload_file_to_s3

router = APIRouter()

# --- Movement Reasons ---
@router.post("/reasons", response_model=inventory_schemas.MovementReasonRead)
def create_reason(
    reason: inventory_schemas.MovementReasonCreate,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user)
):
    db_reason = MovementReason.model_validate(reason)
    session.add(db_reason)
    session.commit()
    session.refresh(db_reason)
    return db_reason

@router.get("/reasons", response_model=List[inventory_schemas.MovementReasonRead])
def read_reasons(
    type: Optional[MovementType] = Query(None),
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user)
):
    statement = select(MovementReason).where(MovementReason.is_active == True)
    if type:
        statement = statement.where(MovementReason.type == type)
    return session.exec(statement).all()

@router.delete("/reasons/{id}")
def delete_reason(id: int, session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    db_item = session.get(MovementReason, id)
    if not db_item: 
        raise HTTPException(status_code=404, detail="Motivo no encontrado")
    
    # Check if reason has movements
    statement = select(InventoryMovement).where(InventoryMovement.reason_id == id)
    has_movements = session.exec(statement).first()
    if has_movements:
        raise HTTPException(status_code=400, detail="No se puede eliminar un motivo que ya tiene movimientos registrados")
        
    session.delete(db_item)
    session.commit()
    return {"message": "Dato eliminado exitosamente"}

# --- Products ---
@router.post("/products", response_model=inventory_schemas.ProductRead)
def create_product(product: inventory_schemas.ProductCreate, session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    db_product = Product.model_validate(product)
    session.add(db_product)
    session.commit()
    session.refresh(db_product)
    return db_product

@router.get("/products", response_model=List[inventory_schemas.ProductRead])
def read_products(
    skip: int = 0, 
    limit: int = 100, 
    category_id: Optional[int] = Query(None),
    query: Optional[str] = Query(None),
    session: Session = Depends(get_session)
):
    # Use joinedload to get categories, units and types in one shot
    statement = select(Product).options(
        joinedload(Product.category),
        joinedload(Product.unit),
        joinedload(Product.type_rel)
    )
    
    if category_id:
        statement = statement.where(Product.category_id == category_id)
    if query:
        search_filter = (Product.name.contains(query)) | (Product.sku.contains(query)) | (Product.barcode.contains(query))
        statement = statement.where(search_filter)
    
    products_db = session.exec(statement.offset(skip).limit(limit)).all()
    
    results = []
    # Calculate stock for each product
    for prod in products_db:
        # Scalar will return the value directly from the first column if only one column selected
        current_stock = session.exec(select(func.sum(InventoryMovement.quantity * InventoryMovement.multiplier)).where(InventoryMovement.product_id == prod.id)).first()
        
        # Validate to schema and add calculated stock
        prod_read = inventory_schemas.ProductRead.model_validate(prod)
        prod_read.current_stock = float(current_stock or 0.0)
        results.append(prod_read)
        
    return results

@router.patch("/products/{id}", response_model=inventory_schemas.ProductRead)
def update_product(id: int, item: inventory_schemas.ProductBase, session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    db_item = session.get(Product, id)
    if not db_item: raise HTTPException(status_code=404, detail="Producto no encontrado")
    
    item_data = item.model_dump(exclude_unset=True)
    for key, value in item_data.items():
        setattr(db_item, key, value)
        
    session.add(db_item)
    session.commit()
    session.refresh(db_item)
    
    # Reload with relationships
    return session.exec(select(Product).options(
        joinedload(Product.category),
        joinedload(Product.unit),
        joinedload(Product.type_rel)
    ).where(Product.id == id)).one()

# --- Categories ---
@router.get("/categories", response_model=List[inventory_schemas.CategoryRead])
def read_categories(session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    all_cats = session.exec(select(Category).options(joinedload(Category.parent)).order_by(Category.name)).all()
    # Hierarchical sorting: Roots followed by their direct children
    roots = [c for c in all_cats if not c.parent_id]
    children = [c for c in all_cats if c.parent_id]
    
    sorted_cats = []
    for r in roots:
        sorted_cats.append(r)
        for c in children:
            if c.parent_id == r.id:
                sorted_cats.append(c)
    
    # Add any orphans if exist for some reason
    seen_ids = {c.id for c in sorted_cats}
    for c in all_cats:
        if c.id not in seen_ids:
            sorted_cats.append(c)
            
    return sorted_cats

@router.get("/categories/export")
def export_categories_csv(session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    cats = read_categories(session)
    output = io.StringIO()
    output.write('\ufeff')
    writer = csv.writer(output)
    writer.writerow(["Categoría Principal", "Subcategoría", "Estado"])
    
    for c in cats:
        main = c.parent.name if c.parent else c.name
        sub = c.name if c.parent else "Nivel Principal"
        writer.writerow([main, sub, "Activa" if c.is_active else "Inactiva"])
        
    output.seek(0)
    filename = f"categorias_{dt.date.today()}.csv"
    headers = {'Content-Disposition': f'attachment; filename="{filename}"'}
    return StreamingResponse(io.BytesIO(output.getvalue().encode('utf-8')), media_type="text/csv", headers=headers)

@router.post("/categories", response_model=inventory_schemas.CategoryRead)
def create_category(category: inventory_schemas.CategoryCreate, session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    db_cat = Category.model_validate(category)
    session.add(db_cat)
    session.commit()
    session.refresh(db_cat)
    return db_cat

@router.delete("/categories/{id}")
def delete_category(id: int, session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    db_item = session.get(Category, id)
    if not db_item: 
        raise HTTPException(status_code=404, detail="Categoría no encontrada")
    
    # Check if has subcategories (strict check for hierarchical structure)
    if db_item.subcategories:
        raise HTTPException(status_code=400, detail="No se puede eliminar una categoría que tiene subcategorías. Elimine o mueva primero las subcategorías.")
    
    # If has products, we allow deletion but nullify their relationship
    if db_item.products:
        for product in db_item.products:
            product.category_id = None
            session.add(product)

    session.delete(db_item)
    session.commit()
    return {"message": "Categoría eliminada exitosamente"}

@router.patch("/categories/{id}/toggle", response_model=inventory_schemas.CategoryRead)
def toggle_category_status(id: int, session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    db_item = session.get(Category, id)
    if not db_item: raise HTTPException(status_code=404, detail="Categoría no encontrada")
    db_item.is_active = not db_item.is_active
    session.add(db_item)
    session.commit()
    session.refresh(db_item)
    return db_item

# --- Units ---
@router.get("/units", response_model=List[inventory_schemas.UnitRead])
def read_units(session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    return session.exec(select(UnitOfMeasure)).all()

@router.post("/units", response_model=inventory_schemas.UnitRead)
def create_unit(unit: inventory_schemas.UnitCreate, session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    db_unit = UnitOfMeasure.model_validate(unit)
    session.add(db_unit)
    session.commit()
    session.refresh(db_unit)
    return db_unit

@router.delete("/units/{id}")
def delete_unit(id: int, session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    db_item = session.get(UnitOfMeasure, id)
    if not db_item: raise HTTPException(status_code=404, detail="Unidad no encontrada")
    if db_item.products:
        # Move products to null unit instead of blocking
        for prod in db_item.products:
            prod.unit_id = None
            session.add(prod)
            
    session.delete(db_item)
    session.commit()
    return {"message": "Unidad eliminada exitosamente"}

@router.patch("/units/{id}/toggle", response_model=inventory_schemas.UnitRead)
def toggle_unit_status(id: int, session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    db_item = session.get(UnitOfMeasure, id)
    if not db_item: raise HTTPException(status_code=404, detail="Unidad no encontrada")
    db_item.is_active = not db_item.is_active
    session.add(db_item)
    session.commit()
    session.refresh(db_item)
    return db_item

# --- Product Types ---
@router.get("/product-types", response_model=List[inventory_schemas.ProductTypeRead])
def read_product_types(session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    return session.exec(select(ProductType)).all()

@router.post("/product-types", response_model=inventory_schemas.ProductTypeRead)
def create_product_type(item: inventory_schemas.ProductTypeCreate, session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    db_item = ProductType.model_validate(item)
    session.add(db_item)
    session.commit()
    session.refresh(db_item)
    return db_item

@router.delete("/product-types/{id}")
def delete_product_type(id: int, session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    db_item = session.get(ProductType, id)
    if not db_item: raise HTTPException(status_code=404, detail="Tipo de producto no encontrado")
    if db_item.products:
        for prod in db_item.products:
            prod.product_type_id = None
            session.add(prod)
    session.delete(db_item)
    session.commit()
    return {"message": "Tipo eliminado exitosamente"}

@router.patch("/product-types/{id}/toggle", response_model=inventory_schemas.ProductTypeRead)
def toggle_product_type_status(id: int, session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    db_item = session.get(ProductType, id)
    if not db_item: raise HTTPException(status_code=404, detail="Tipo no encontrado")
    db_item.is_active = not db_item.is_active
    session.add(db_item)
    session.commit()
    session.refresh(db_item)
    return db_item

# --- Warehouses ---
@router.get("/warehouses", response_model=List[inventory_schemas.WarehouseRead])
def read_warehouses(session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    return session.exec(select(Warehouse)).all()

@router.post("/warehouses", response_model=inventory_schemas.WarehouseRead)
def create_warehouse(item: inventory_schemas.WarehouseCreate, session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    db_item = Warehouse.model_validate(item)
    session.add(db_item)
    session.commit()
    session.refresh(db_item)
    return db_item

@router.delete("/warehouses/{id}")
def delete_warehouse(id: int, session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    db_item = session.get(Warehouse, id)
    if not db_item: raise HTTPException(status_code=404, detail="Almacén no encontrado")
    if db_item.movements:
        raise HTTPException(status_code=400, detail="No se puede eliminar un almacén con historial de movimientos. Considere desactivarlo.")
        
    session.delete(db_item)
    session.commit()
    return {"message": "Almacén eliminado exitosamente"}

@router.patch("/warehouses/{id}/toggle", response_model=inventory_schemas.WarehouseRead)
def toggle_warehouse_status(id: int, session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    db_item = session.get(Warehouse, id)
    if not db_item: raise HTTPException(status_code=404, detail="Almacén no encontrado")
    db_item.is_active = not db_item.is_active
    session.add(db_item)
    session.commit()
    session.refresh(db_item)
    return db_item

# --- Providers ---
@router.post("/providers", response_model=inventory_schemas.ProviderRead)
def create_provider(provider: inventory_schemas.ProviderCreate, session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    db_provider = Provider.model_validate(provider)
    session.add(db_provider)
    session.commit()
    session.refresh(db_provider)
    return db_provider

@router.get("/providers", response_model=List[inventory_schemas.ProviderRead])
def read_providers(
    query: Optional[str] = Query(None),
    skip: int = 0,
    limit: int = 100,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user)
):
    statement = select(Provider).options(selectinload(Provider.documents))
    if query:
        search_filter = (Provider.name.contains(query)) | (Provider.ruc.contains(query)) | (Provider.category.contains(query))
        statement = statement.where(search_filter)
    
    statement = statement.offset(skip).limit(limit).order_by(Provider.name)
    return session.exec(statement).all()

# --- Provider Documents (Attachments) ---
@router.post("/providers/{id}/documents", response_model=inventory_schemas.ProviderDocumentRead)
async def upload_provider_document(
    id: int,
    name: str = Form(...),
    file: UploadFile = File(...),
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user)
):
    db_provider = session.get(Provider, id)
    if not db_provider: raise HTTPException(status_code=404, detail="Proveedor no encontrado")
    
    # Upload to S3
    file_url = await upload_file_to_s3(file, prefix="uploads/documents")
        
    db_doc = ProviderDocument(
        provider_id=id,
        name=name,
        file_path=file_url,
        file_type=file.content_type
    )
    session.add(db_doc)
    session.commit()
    session.refresh(db_doc)
    return db_doc

@router.delete("/providers/documents/{doc_id}")
def delete_provider_document(
    doc_id: int,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user)
):
    db_doc = session.get(ProviderDocument, doc_id)
    if not db_doc: raise HTTPException(status_code=404, detail="Documento no encontrado")
    
    # Try to remove physical file
    try:
        real_path = db_doc.file_path.lstrip("/")
        if os.path.exists(real_path):
            os.remove(real_path)
    except Exception as e:
        print(f"Error removing file: {e}")
        
    session.delete(db_doc)
    session.commit()
    return {"message": "Documento eliminado"}

@router.get("/providers/{id}/stats", response_model=inventory_schemas.ProviderStats)
def get_provider_stats(id: int, session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    # Get all active purchases for this provider with items and products loaded
    from sqlalchemy.orm import selectinload
    purchases_db = session.exec(
        select(InventoryPurchase)
        .where(InventoryPurchase.provider_id == id)
        .where(InventoryPurchase.status == "Completada")
        .options(
            selectinload(InventoryPurchase.items).joinedload(InventoryMovement.product),
            selectinload(InventoryPurchase.items).joinedload(InventoryMovement.warehouse)
        )
        .order_by(InventoryPurchase.timestamp.desc())
    ).all()
    
    total_purchased = sum(p.total_amount for p in purchases_db)
    total_due = sum(p.total_amount - p.amount_paid for p in purchases_db)
    
    # Manually populate the Result to ensure nested names are there
    purchases_result = []
    for p in purchases_db:
        p_read = inventory_schemas.PurchaseRead.model_validate(p)
        # Populate item detail names
        enriched_items = []
        for item in p.items:
            item_read = inventory_schemas.MovementRead.model_validate(item)
            if item.product:
                item_read.product_name = item.product.name
                item_read.product_sku = item.product.sku
            if item.warehouse:
                item_read.warehouse_name = item.warehouse.name
            enriched_items.append(item_read)
        p_read.items = enriched_items
        purchases_result.append(p_read)
    
    return {
        "total_purchased": total_purchased,
        "total_due": total_due,
        "purchases": purchases_result
    }

@router.patch("/providers/{id}", response_model=inventory_schemas.ProviderRead)
def update_provider(id: int, provider: inventory_schemas.ProviderBase, session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    db_item = session.get(Provider, id)
    if not db_item: raise HTTPException(status_code=404, detail="Proveedor no encontrado")
    
    item_data = provider.model_dump(exclude_unset=True)
    for key, value in item_data.items():
        setattr(db_item, key, value)
        
    session.add(db_item)
    session.commit()
    session.refresh(db_item)
    return db_item

@router.delete("/providers/{id}")
def delete_provider(id: int, session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    db_item = session.get(Provider, id)
    if not db_item: raise HTTPException(status_code=404, detail="Proveedor no encontrado")
    
    # Check if has purchases or movements
    purchase_stat = select(InventoryPurchase).where(InventoryPurchase.provider_id == id)
    has_purchases = session.exec(purchase_stat).first()
    
    move_stat = select(InventoryMovement).where(InventoryMovement.provider_id == id)
    has_moves = session.exec(move_stat).first()
    
    if has_purchases or has_moves:
        raise HTTPException(status_code=400, detail="No se puede eliminar un proveedor que ya tiene facturas o movimientos registrados. Considere desactivarlo.")
        
    session.delete(db_item)
    session.commit()
    return {"message": "Proveedor eliminado exitosamente"}

@router.patch("/providers/{id}/toggle", response_model=inventory_schemas.ProviderRead)
def toggle_provider_status(id: int, session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    db_provider = session.get(Provider, id)
    if not db_provider: raise HTTPException(status_code=404, detail="Proveedor no encontrado")
    db_provider.is_active = not db_provider.is_active
    session.add(db_provider)
    session.commit()
    session.refresh(db_provider)
    return db_provider

@router.get("/providers/export")
def export_providers_csv(
    query: Optional[str] = Query(None),
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user)
):
    statement = select(Provider)
    if query:
        search_filter = (Provider.name.contains(query)) | (Provider.ruc.contains(query)) | (Provider.category.contains(query))
        statement = statement.where(search_filter)
    
    providers = session.exec(statement.order_by(Provider.name)).all()
    
    output = io.StringIO()
    output.write('\ufeff')
    writer = csv.writer(output)
    writer.writerow(["Nombre de Proveedor", "RUC", "Email", "Teléfono", "Persona de Contacto", "Categoría", "Banco", "Nro Cuenta", "Tipo Cuenta", "Días Crédito", "Límite Crédito", "Doc. RUC", "Cert. Sanitario", "Estado"])
    
    for p in providers:
        writer.writerow([
            p.name,
            p.ruc or "N/A",
            p.email or "N/A",
            p.phone or "N/A",
            p.contact_person or "N/A",
            p.category or "Gral.",
            p.bank_name or "N/A",
            p.account_number or "N/A",
            p.account_type or "N/A",
            p.credit_days,
            f"{p.credit_limit:.2f}",
            p.ruc_doc_url or "---",
            p.sanitary_cert_url or "---",
            "Activo" if p.is_active else "Inactivo"
        ])
        
    output.seek(0)
    filename = f"proveedores_{dt.date.today()}.csv"
    headers = {'Content-Disposition': f'attachment; filename="{filename}"'}
    return StreamingResponse(io.BytesIO(output.getvalue().encode('utf-8')), media_type="text/csv", headers=headers)

# --- Inventory Movements ---
@router.post("/movements", response_model=inventory_schemas.MovementRead)
def create_movement(movement: inventory_schemas.MovementCreate, session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    # 1. Check Product
    db_product = session.get(Product, movement.product_id)
    if not db_product:
        raise HTTPException(status_code=404, detail="Product not found")
        
    # 2. Assign multiplier (1 for Entrada, -1 for Salida)
    # If reason_id is provided, use its type
    if movement.reason_id:
        db_reason = session.get(MovementReason, movement.reason_id)
        if db_reason:
            movement.type = db_reason.type
            
    multiplier = 1 if movement.type == MovementType.ENTRADA else -1
    
    # 3. Create Movement
    db_movement = InventoryMovement(
        **movement.model_dump(),
        multiplier=multiplier,
        cost_at_time=db_product.cost_price # Record current cost price
    )
    
    session.add(db_movement)
    session.commit()
    session.refresh(db_movement)
    
    # Enrich with details
    return {
        **db_movement.model_dump(),
        "product_name": db_product.name,
        "warehouse_name": session.get(Warehouse, movement.warehouse_id).name if movement.warehouse_id else None,
        "reason": session.get(MovementReason, movement.reason_id) if movement.reason_id else None
    }

@router.get("/movements", response_model=List[inventory_schemas.MovementRead])
def read_movements(
    product_id: Optional[int] = Query(None),
    category_id: Optional[int] = Query(None),
    query: Optional[str] = Query(None),
    skip: int = 0, 
    limit: int = 100, 
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user)
):
    statement = select(InventoryMovement).join(Product).options(
        joinedload(InventoryMovement.product).joinedload(Product.category),
        joinedload(InventoryMovement.warehouse),
        joinedload(InventoryMovement.reason)
    )
    if product_id:
        statement = statement.where(InventoryMovement.product_id == product_id)
    if category_id:
        statement = statement.where(Product.category_id == category_id)
    if query:
        search_filter = (Product.name.contains(query)) | (Product.sku.contains(query)) | (Product.barcode.contains(query))
        statement = statement.where(search_filter)
    
    statement = statement.order_by(InventoryMovement.timestamp.desc()).offset(skip).limit(limit)
    movements_db = session.exec(statement).all()
    
    # Prefetch users
    user_ids = {m.created_by for m in movements_db if m.created_by}
    users_map = {}
    if user_ids:
        users = session.exec(select(User).where(User.id.in_(list(user_ids)))).all()
        users_map = {u.id: u.full_name for u in users}

    results = []
    # Add names for listing
    for mov in movements_db:
        mov_read = inventory_schemas.MovementRead.model_validate(mov)
        if mov.product:
            mov_read.product_name = mov.product.name
            mov_read.product_sku = mov.product.sku
            mov_read.product_barcode = mov.product.barcode
        else:
            mov_read.product_name = "N/A"
            mov_read.product_sku = "N/A"
            
        mov_read.warehouse_name = mov.warehouse.name if mov.warehouse else "N/A"
        mov_read.user_name = users_map.get(mov.created_by, "Admin" if not mov.created_by else f"User {mov.created_by}")
        results.append(mov_read)
        
    return results

# --- CSV Export Endpoints ---

@router.get("/products/export")
def export_products_csv(
    category_id: Optional[int] = Query(None),
    query: Optional[str] = Query(None),
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user)
):
    statement = select(Product).options(
        joinedload(Product.category),
        joinedload(Product.unit),
        joinedload(Product.type_rel)
    )
    if category_id:
        statement = statement.where(Product.category_id == category_id)
    if query:
        search_filter = (Product.name.contains(query)) | (Product.sku.contains(query)) | (Product.barcode.contains(query))
        statement = statement.where(search_filter)
    
    products_db = session.exec(statement).all()
    
    output = io.StringIO()
    # Write UTF-8 BOM for Excel
    output.write('\ufeff')
    writer = csv.writer(output)
    writer.writerow(["SKU", "Nombre", "Código de Barras", "Categoría", "Tipo", "Precio Venta", "Stock Actual"])
    
    for prod in products_db:
        # Get stock
        current_stock = session.exec(select(func.sum(InventoryMovement.quantity * InventoryMovement.multiplier)).where(InventoryMovement.product_id == prod.id)).first() or 0.0
        
        # Path logic: Parent > Name
        cat_name = "---"
        if prod.category:
            cat_name = f"{prod.category.parent.name} > {prod.category.name}" if prod.category.parent else prod.category.name
            
        writer.writerow([
            prod.sku,
            prod.name,
            prod.barcode or 'N/A',
            cat_name,
            prod.type_rel.name if prod.type_rel else '---',
            f"{prod.selling_price:.2f}",
            current_stock
        ])

    output.seek(0)
    filename = f"catalogo_productos_{dt.date.today()}.csv"
    headers = {'Content-Disposition': f'attachment; filename="{filename}"'}
    return StreamingResponse(io.BytesIO(output.getvalue().encode('utf-8')), media_type="text/csv", headers=headers)

@router.get("/stock/export")
def export_stock_csv(
    category_id: Optional[int] = Query(None),
    query: Optional[str] = Query(None),
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user)
):
    # Stock report usually has cost details
    statement = select(Product).options(joinedload(Product.category), joinedload(Product.unit))
    if category_id:
        statement = statement.where(Product.category_id == category_id)
    if query:
        search_filter = (Product.name.contains(query)) | (Product.sku.contains(query)) | (Product.barcode.contains(query))
        statement = statement.where(search_filter)
    
    products_db = session.exec(statement).all()
    
    output = io.StringIO()
    output.write('\ufeff')
    writer = csv.writer(output)
    writer.writerow(["SKU", "Producto", "Categoría", "Stock Actual", "Stock Mínimo", "Costo Unit", "Valor Total"])
    
    for p in products_db:
        stock = session.exec(select(func.sum(InventoryMovement.quantity * InventoryMovement.multiplier)).where(InventoryMovement.product_id == p.id)).first() or 0.0
        
        cat_name = "---"
        if p.category:
            cat_name = f"{p.category.parent.name} > {p.category.name}" if p.category.parent else p.category.name

        writer.writerow([
            p.sku,
            p.name,
            cat_name,
            stock,
            p.min_stock,
            f"{p.cost_price:.2f}",
            f"{(stock * p.cost_price):.2f}"
        ])

    output.seek(0)
    filename = f"stock_actual_{dt.date.today()}.csv"
    headers = {'Content-Disposition': f'attachment; filename="{filename}"'}
    return StreamingResponse(io.BytesIO(output.getvalue().encode('utf-8')), media_type="text/csv", headers=headers)

@router.get("/movements/export")
def export_movements_csv(
    category_id: Optional[int] = Query(None),
    query: Optional[str] = Query(None),
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user)
):
    # fecha, tipo, motivo, producto, deposito, cantidad y usuario
    statement = select(InventoryMovement).join(Product).options(
        joinedload(InventoryMovement.product),
        joinedload(InventoryMovement.warehouse),
        joinedload(InventoryMovement.reason)
    )
    if category_id:
        statement = statement.where(Product.category_id == category_id)
    if query:
        search_filter = (Product.name.contains(query)) | (Product.sku.contains(query)) | (Product.barcode.contains(query))
        statement = statement.where(search_filter)
    
    movements_db = session.exec(statement.order_by(InventoryMovement.timestamp.desc())).all()
    
    # Map user IDs to names (for Admin etc)
    user_ids = {m.created_by for m in movements_db if m.created_by}
    users_map = {}
    if user_ids:
        users = session.exec(select(User).where(User.id.in_(list(user_ids)))).all()
        users_map = {u.id: u.full_name for u in users}

    output = io.StringIO()
    output.write('\ufeff')
    writer = csv.writer(output)
    writer.writerow(["Fecha", "Tipo", "Origen/Motivo", "Producto", "Deposito", "Cantidad", "Usuario"])
    
    for m in movements_db:
        user_name = users_map.get(m.created_by, "Admin" if not m.created_by else f"User {m.created_by}")
        reason_name = m.reason.name if m.reason else m.source
        
        cat_name = "---"
        if m.product and m.product.category:
            cat_name = f"{m.product.category.parent.name} > {m.product.category.name}" if m.product.category.parent else m.product.category.name
        
        writer.writerow([
            m.timestamp.strftime("%Y-%m-%d %H:%M:%S"),
            m.type,
            reason_name,
            f"[{cat_name}] {m.product.name}",
            m.warehouse.name if m.warehouse else "N/A",
            f"{'+' if m.type == 'Entrada' else '-'}{m.quantity}",
            user_name
        ])

    output.seek(0)
    filename = f"movimientos_{dt.date.today()}.csv"
    headers = {'Content-Disposition': f'attachment; filename="{filename}"'}
    return StreamingResponse(io.BytesIO(output.getvalue().encode('utf-8')), media_type="text/csv", headers=headers)
@router.post("/purchases", response_model=inventory_schemas.PurchaseRead)
def create_purchase(purchase_in: inventory_schemas.PurchaseCreate, session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    # 1. Create Purchase Header
    db_purchase = InventoryPurchase(
        invoice_date=purchase_in.invoice_date,
        invoice_number=purchase_in.invoice_number,
        control_number=purchase_in.control_number,
        document_type=purchase_in.document_type,
        provider_id=purchase_in.provider_id,
        total_amount=0.0
    )
    session.add(db_purchase)
    session.flush() # Get ID
    
    total_doc = 0.0
    
    # 2. Process Items
    for item in purchase_in.items:
        # Get product to update cost if needed
        product = session.get(Product, item.product_id)
        if not product:
            continue
            
        # Update cost price to latest
        product.cost_price = item.cost_price
        session.add(product)
        
        line_total = item.quantity * item.cost_price * (1 + (item.tax_percentage / 100))
        total_doc += line_total
        
        # Create Movement
        movement = InventoryMovement(
            product_id=item.product_id,
            type=MovementType.ENTRADA,
            source=MovementSource.COMPRA,
            quantity=item.quantity,
            multiplier=1,
            cost_at_time=item.cost_price,
            tax_percentage=item.tax_percentage,
            warehouse_id=item.warehouse_id,
            provider_id=purchase_in.provider_id,
            purchase_id=db_purchase.id,
            lot_number=item.lot_number,
            expiration_date=item.expiration_date,
            observations=f"{purchase_in.document_type}: {purchase_in.invoice_number}"
        )
        session.add(movement)
        
    db_purchase.total_amount = total_doc
    session.add(db_purchase)
    session.commit()
    session.refresh(db_purchase)
    return db_purchase

@router.patch("/purchases/{id}", response_model=inventory_schemas.PurchaseRead)
def update_purchase(id: int, purchase_in: inventory_schemas.PurchaseUpdate, session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    db_purchase = session.get(InventoryPurchase, id)
    if not db_purchase:
        raise HTTPException(status_code=404, detail="Purchase not found")
        
    update_data = purchase_in.model_dump(exclude_unset=True)
    for key, value in update_data.items():
        setattr(db_purchase, key, value)
        
    # Also update related movements observations if invoice_number or type changed
    if "invoice_number" in update_data or "document_type" in update_data:
        for m in db_purchase.items:
            m.observations = f"{db_purchase.document_type}: {db_purchase.invoice_number}"
            session.add(m)
            
    session.add(db_purchase)
    session.commit()
    session.refresh(db_purchase)
    return db_purchase

@router.post("/purchases/{id}/payments", response_model=inventory_schemas.PaymentRead)
async def record_payment(
    id: int, 
    amount: float = Form(...),
    payment_method: str = Form(...),
    bank_name: Optional[str] = Form(None),
    reference_number: Optional[str] = Form(None),
    payment_date: Optional[str] = Form(None),
    observations: Optional[str] = Form(None),
    proof_image: Optional[UploadFile] = File(None),
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user)
):
    purchase = session.get(InventoryPurchase, id)
    if not purchase:
        raise HTTPException(status_code=404, detail="Factura no encontrada")
    
    # Handle Proof Image
    proof_url = None
    if proof_image:
        proof_url = await upload_file_to_s3(proof_image, prefix="uploads/payments")

    # Parse date
    p_date = datetime.utcnow()
    if payment_date:
        try:
            if 'T' in payment_date:
                p_date = datetime.fromisoformat(payment_date.replace('Z', '+00:00'))
            else:
                p_date = datetime.strptime(payment_date, "%Y-%m-%d")
        except Exception as e:
            print(f"Error parsing date: {e}")
            p_date = datetime.utcnow()

    db_payment = InventoryPayment(
        purchase_id=id,
        amount=amount,
        payment_method=payment_method,
        bank_name=bank_name,
        reference_number=reference_number,
        observations=observations,
        payment_date=p_date,
        proof_image_url=proof_url,
        currency=purchase.currency,
        exchange_rate=purchase.exchange_rate
    )
    session.add(db_payment)
    
    # Update purchase amount paid
    if purchase.amount_paid is None:
        purchase.amount_paid = 0.0
    purchase.amount_paid += amount
    
    # Update payment status
    if purchase.amount_paid >= purchase.total_amount:
        purchase.payment_status = "Pagado"
    elif purchase.amount_paid > 0:
        purchase.payment_status = "Parcial"
    else:
        purchase.payment_status = "Pendiente"
        
    session.add(purchase)
    session.commit()
    session.refresh(db_payment)
    return db_payment

@router.get("/purchases/{id}", response_model=inventory_schemas.PurchaseRead)
def get_purchase(id: int, session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    from sqlalchemy.orm import joinedload
    purchase = session.exec(
        select(InventoryPurchase)
        .where(InventoryPurchase.id == id)
        .options(
            joinedload(InventoryPurchase.provider),
            joinedload(InventoryPurchase.items).joinedload(InventoryMovement.product),
            joinedload(InventoryPurchase.items).joinedload(InventoryMovement.warehouse),
            joinedload(InventoryPurchase.payments)
        )
    ).first()
    
    if not purchase:
        raise HTTPException(status_code=404, detail="Factura no encontrada")
        
    # Manual enrichment like in get_provider_stats
    p_read = inventory_schemas.PurchaseRead.model_validate(purchase)
    enriched_items = []
    for item in purchase.items:
        item_read = inventory_schemas.MovementRead.model_validate(item)
        if item.product:
            item_read.product_name = item.product.name
            item_read.product_sku = item.product.sku
        if item.warehouse:
            item_read.warehouse_name = item.warehouse.name
        enriched_items.append(item_read)
    p_read.items = enriched_items
    
    return p_read

@router.get("/purchases", response_model=List[inventory_schemas.PurchaseRead])
def read_purchases(
    skip: int = 0, 
    limit: int = 100, 
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user)
):
    statement = select(InventoryPurchase).options(joinedload(InventoryPurchase.provider)).order_by(InventoryPurchase.timestamp.desc()).offset(skip).limit(limit)
    return session.exec(statement).all()
