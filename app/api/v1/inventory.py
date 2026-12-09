from fastapi import APIRouter, Depends, HTTPException, Query, Response, File, UploadFile, Form
from fastapi.responses import StreamingResponse
from fastapi.concurrency import run_in_threadpool
import shutil
import os
import uuid
import csv
import io
import json
from datetime import datetime
import datetime as dt
from sqlmodel import Session, select, func
from sqlalchemy.orm import joinedload # Add joinedload for better relationship handling
from typing import List, Optional
from ...db import get_session
from ...models.inventory_models import Product, Category, UnitOfMeasure, InventoryMovement, Warehouse, Provider, MovementType, ProductType, InventoryPurchase, MovementSource, MovementReason, ProviderDocument, InventoryPayment, ProviderProductAlias, IslrRetentionConcept
from ...models.currency_models import ExchangeRate
from ...models.system_models import SystemSetting
from ...models.user_models import User
from .auth import get_current_user
from .system import get_company_fiscal_data
from sqlalchemy.orm import selectinload
from ...schemas import inventory_schemas
from ...utils.s3 import upload_file_to_s3, upload_bytes_to_s3, normalize_asset_url, sign_asset_url
from ...services.invoice_parser_service import (
    parse_invoice_files,
    parse_payment_proof_files,
    normalize_code,
    normalize_text,
)
from ...services.accounting_pdf_service import (
    merge_uploads_to_pdf,
    build_accounting_packet_pdf,
    build_accounting_batch_zip,
    build_payment_voucher_pdf,
    build_retention_certificate_pdf,
    can_generate_retention_certificate,
)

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
def _find_duplicate_product(
    session: Session,
    name: str,
    sku: Optional[str] = None,
    exclude_id: Optional[int] = None,
) -> Optional[Product]:
    """
    Detects duplicate products by normalized name (case/accent/whitespace-insensitive)
    or exact SKU (case-insensitive).
    """
    norm_name = normalize_text(name)
    norm_sku = (sku or "").strip().upper()

    stmt = select(Product)
    if exclude_id is not None:
        stmt = stmt.where(Product.id != exclude_id)
    all_prods = session.exec(stmt).all()

    for p in all_prods:
        if norm_sku and p.sku and p.sku.strip().upper() == norm_sku:
            return p
        if norm_name and p.name and normalize_text(p.name) == norm_name:
            return p
    return None


def _load_enriched_product(product_id: int, session: Session) -> inventory_schemas.ProductRead:
    prod = session.exec(
        select(Product)
        .options(
            joinedload(Product.category),
            joinedload(Product.unit),
            joinedload(Product.type_rel),
        )
        .where(Product.id == product_id)
    ).one()
    current_stock = session.exec(
        select(func.sum(InventoryMovement.quantity * InventoryMovement.multiplier)).where(
            InventoryMovement.product_id == prod.id
        )
    ).first()
    p_read = inventory_schemas.ProductRead.model_validate(prod)
    p_read.current_stock = float(current_stock or 0.0)
    return p_read


@router.post("/products/bulk-create", response_model=inventory_schemas.BulkProductCreateResponse)
def bulk_create_products(
    payload: inventory_schemas.BulkProductCreateRequest,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Crea en bloque productos nuevos de forma 100% idempotente (cero duplicados):
    - Deduplica contra todo el catálogo existente (nombre normalizado sin tildes/mayúsculas)
      y también dentro del mismo lote.
    - Si un producto ya existe, lo reutiliza y lo devuelve con `created=False`.
    """
    if not payload.items:
        return inventory_schemas.BulkProductCreateResponse(created_count=0, reused_count=0, results=[])

    existing_products = session.exec(select(Product)).all()
    by_norm_name = {}
    used_skus = set()
    for p in existing_products:
        if p.sku:
            used_skus.add(p.sku.strip().upper())
        nn = normalize_text(p.name)
        if nn and nn not in by_norm_name:
            by_norm_name[nn] = p

    created_count = 0
    reused_count = 0
    result_pairs = []  # (client_key, created_bool, product_id)

    for item in payload.items:
        clean_name = (item.name or "").strip()
        if not clean_name:
            continue
        nn = normalize_text(clean_name)

        # Reuse existing product if normalized name matches (in DB or already created in this batch)
        if nn in by_norm_name:
            existing = by_norm_name[nn]
            reused_count += 1
            result_pairs.append((item.client_key, False, existing.id))
            continue

        # Ensure unique SKU
        base_sku = (item.sku or "").strip().upper()
        if not base_sku:
            base_sku = f"INV-{uuid.uuid4().hex[:5].upper()}"
        final_sku = base_sku
        suffix = 2
        while final_sku in used_skus:
            final_sku = f"{base_sku}-{suffix}"
            suffix += 1
        used_skus.add(final_sku)

        db_prod = Product(
            sku=final_sku,
            name=clean_name,
            cost_price=round(float(item.cost_price or 0.0), 4),
            selling_price=round(float(item.selling_price or 0.0), 2),
            category_id=item.category_id,
            unit_id=item.unit_id,
            main_warehouse_id=item.main_warehouse_id,
            min_stock=float(item.min_stock or 0.0),
            critical_stock=float(item.critical_stock or 0.0),
            is_tax_exempt=bool(item.is_tax_exempt),
            is_active=True,
            created_by=current_user.id,
        )
        session.add(db_prod)
        session.flush()
        by_norm_name[nn] = db_prod
        created_count += 1
        result_pairs.append((item.client_key, True, db_prod.id))

    session.commit()

    results = [
        inventory_schemas.BulkProductResultItem(
            client_key=ck,
            created=was_created,
            product=_load_enriched_product(pid, session),
        )
        for ck, was_created, pid in result_pairs
    ]
    return inventory_schemas.BulkProductCreateResponse(
        created_count=created_count,
        reused_count=reused_count,
        results=results,
    )


@router.post("/products", response_model=inventory_schemas.ProductRead)
def create_product(product: inventory_schemas.ProductCreate, session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    clean_name = (product.name or "").strip()
    clean_sku = (product.sku or "").strip()
    if not clean_name or not clean_sku:
        raise HTTPException(status_code=400, detail="El nombre y el SKU del producto son obligatorios.")

    dup = _find_duplicate_product(session, clean_name, clean_sku)
    if dup:
        raise HTTPException(
            status_code=409,
            detail=f"Ya existe un producto igual en el catálogo: [{dup.sku}] {dup.name} (ID {dup.id}). Vincúlalo en lugar de duplicarlo.",
        )

    db_product = Product.model_validate(product)
    db_product.name = clean_name
    db_product.sku = clean_sku
    db_product.created_by = current_user.id
    session.add(db_product)
    session.commit()
    return _load_enriched_product(db_product.id, session)

@router.get("/products", response_model=List[inventory_schemas.ProductRead])
def read_products(
    skip: int = 0, 
    limit: int = 2000, 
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
    
    products_db = session.exec(statement.order_by(Product.name.asc()).offset(skip).limit(limit)).all()
    
    # Aggregate stock for all products in one fast SQL query instead of N+1 queries
    stock_rows = session.exec(
        select(
            InventoryMovement.product_id,
            func.sum(InventoryMovement.quantity * InventoryMovement.multiplier),
        ).group_by(InventoryMovement.product_id)
    ).all()
    stock_map = {pid: float(total or 0.0) for pid, total in stock_rows}

    results = []
    for prod in products_db:
        prod_read = inventory_schemas.ProductRead.model_validate(prod)
        prod_read.current_stock = stock_map.get(prod.id, 0.0)
        results.append(prod_read)
        
    return results

@router.patch("/products/{id}", response_model=inventory_schemas.ProductRead)
def update_product(id: int, item: inventory_schemas.ProductBase, session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    db_item = session.get(Product, id)
    if not db_item: raise HTTPException(status_code=404, detail="Producto no encontrado")
    
    item_data = item.model_dump(exclude_unset=True)
    new_name = (item_data.get("name") if "name" in item_data else db_item.name) or ""
    new_sku = (item_data.get("sku") if "sku" in item_data else db_item.sku) or ""
    dup = _find_duplicate_product(session, new_name, new_sku, exclude_id=id)
    if dup:
        raise HTTPException(
            status_code=409,
            detail=f"Ya existe otro producto con ese nombre o SKU: [{dup.sku}] {dup.name}.",
        )

    for key, value in item_data.items():
        if key in ("name", "sku") and isinstance(value, str):
            value = value.strip()
        setattr(db_item, key, value)
    db_item.updated_by = current_user.id
        
    session.add(db_item)
    session.commit()
    return _load_enriched_product(id, session)


@router.delete("/products/{id}")
def delete_product(id: int, session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    db_item = session.get(Product, id)
    if not db_item:
        raise HTTPException(status_code=404, detail="Producto no encontrado")

    has_movs = session.exec(
        select(InventoryMovement.id).where(InventoryMovement.product_id == id).limit(1)
    ).first()
    if has_movs:
        raise HTTPException(
            status_code=400,
            detail="No se puede eliminar un producto que ya tiene movimientos de inventario registrados. Considere desactivarlo.",
        )

    # Remove any learned aliases pointing to this unused product
    aliases = session.exec(select(ProviderProductAlias).where(ProviderProductAlias.product_id == id)).all()
    for al in aliases:
        session.delete(al)

    name = db_item.name
    sku = db_item.sku
    session.delete(db_item)
    session.commit()
    return {"message": f"Producto [{sku}] {name} eliminado correctamente."}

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

# --- ISLR Retention Concepts (SENIAT Decreto 1808) ---
DEFAULT_ISLR_CONCEPTS = [
    ("001", "SUELDOS Y SALARIOS", 0.00, 0.00),
    ("002", "HONORARIOS PROFESIONALES (PNR)", 3.00, 107.50),
    ("004", "HONORARIOS PROFESIONALES (PJD)", 5.00, 0.00),
    ("021", "COMISION DISTINTAS A REMUNERACIONES (PJND)", 5.00, 0.00),
    ("053", "PAGOS A EMPRESAS CONTRATISTAS, POR SERVICIOS EN BASE A VALUACIONES Y ORDENES DE TRABAJO (PNR)", 1.00, 35.83),
    ("055", "PAGOS A EMPRESAS DOMICILIADAS O NO, POR EJECUCIÓN DE OBRAS O PRESTACIÓN DE SERVICIOS (PJD)", 2.00, 0.00),
    ("059", "Pagos a los Arrendadores de los bienes inmuebles situados en el país (PJD)", 5.00, 0.00),
    ("071", "PAGOS POR GASTOS DE TRANSPORTE CONFORMADOS POR FLETES (PNR)", 1.00, 35.83),
    ("072", "PAGOS POR GASTOS DE TRANSPORTE CONFORMADOS POR FLETES (PJD)", 3.00, 0.00),
]


def _ensure_default_islr_concepts(session: Session):
    existing = session.exec(select(IslrRetentionConcept).limit(1)).first()
    if existing:
        return
    for code, desc, pct, sust in DEFAULT_ISLR_CONCEPTS:
        session.add(
            IslrRetentionConcept(
                code=code,
                description=desc,
                retention_percentage=pct,
                sustraendo=sust,
                is_active=True,
            )
        )
    session.commit()


@router.get("/islr-concepts", response_model=List[inventory_schemas.IslrRetentionConceptRead])
def read_islr_concepts(
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    _ensure_default_islr_concepts(session)
    return session.exec(
        select(IslrRetentionConcept).order_by(IslrRetentionConcept.code.asc())
    ).all()


@router.post("/islr-concepts", response_model=inventory_schemas.IslrRetentionConceptRead)
def create_islr_concept(
    concept_in: inventory_schemas.IslrRetentionConceptCreate,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    code_clean = concept_in.code.strip()
    if not code_clean or not concept_in.description.strip():
        raise HTTPException(status_code=400, detail="El código y la descripción son obligatorios.")
    dup = session.exec(
        select(IslrRetentionConcept).where(func.lower(IslrRetentionConcept.code) == code_clean.lower())
    ).first()
    if dup:
        raise HTTPException(status_code=409, detail=f"Ya existe un concepto de retención con el código '{code_clean}'.")

    db_obj = IslrRetentionConcept(
        code=code_clean,
        description=concept_in.description.strip(),
        retention_percentage=round(max(0.0, float(concept_in.retention_percentage or 0.0)), 2),
        sustraendo=round(max(0.0, float(concept_in.sustraendo or 0.0)), 2),
        is_active=concept_in.is_active,
        created_by=current_user.id,
    )
    session.add(db_obj)
    session.commit()
    session.refresh(db_obj)
    return db_obj


@router.put("/islr-concepts/{id}", response_model=inventory_schemas.IslrRetentionConceptRead)
def update_islr_concept(
    id: int,
    concept_in: inventory_schemas.IslrRetentionConceptUpdate,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    db_obj = session.get(IslrRetentionConcept, id)
    if not db_obj:
        raise HTTPException(status_code=404, detail="Concepto de retención no encontrado.")

    data = concept_in.model_dump(exclude_unset=True)
    if "code" in data and data["code"] is not None:
        code_clean = data["code"].strip()
        if not code_clean:
            raise HTTPException(status_code=400, detail="El código no puede estar vacío.")
        dup = session.exec(
            select(IslrRetentionConcept).where(
                func.lower(IslrRetentionConcept.code) == code_clean.lower(),
                IslrRetentionConcept.id != id,
            )
        ).first()
        if dup:
            raise HTTPException(status_code=409, detail=f"Ya existe otro concepto con el código '{code_clean}'.")
        db_obj.code = code_clean
    if "description" in data and data["description"] is not None:
        db_obj.description = data["description"].strip()
    if "retention_percentage" in data and data["retention_percentage"] is not None:
        db_obj.retention_percentage = round(max(0.0, float(data["retention_percentage"])), 2)
    if "sustraendo" in data and data["sustraendo"] is not None:
        db_obj.sustraendo = round(max(0.0, float(data["sustraendo"])), 2)
    if "is_active" in data and data["is_active"] is not None:
        db_obj.is_active = bool(data["is_active"])

    db_obj.updated_by = current_user.id
    session.add(db_obj)
    session.commit()
    session.refresh(db_obj)
    return db_obj


@router.delete("/islr-concepts/{id}")
def delete_islr_concept(
    id: int,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    db_obj = session.get(IslrRetentionConcept, id)
    if not db_obj:
        raise HTTPException(status_code=404, detail="Concepto de retención no encontrado.")

    assigned_providers = session.exec(
        select(Provider).where(Provider.islr_concept_id == id)
    ).all()
    if assigned_providers:
        names = ", ".join(p.name for p in assigned_providers[:3])
        extra = f" y {len(assigned_providers) - 3} más" if len(assigned_providers) > 3 else ""
        raise HTTPException(
            status_code=400,
            detail=f"No se puede eliminar este concepto porque está asignado a {len(assigned_providers)} proveedor(es): {names}{extra}. Reasígnalos primero.",
        )

    session.delete(db_obj)
    session.commit()
    return {"message": f"Concepto '{db_obj.code}' eliminado correctamente."}


# --- Providers ---
def _get_enriched_provider(provider_id: int, session: Session) -> Provider:
    return session.exec(
        select(Provider)
        .where(Provider.id == provider_id)
        .options(selectinload(Provider.documents), joinedload(Provider.islr_concept))
    ).first()


@router.post("/providers", response_model=inventory_schemas.ProviderRead)
def create_provider(provider: inventory_schemas.ProviderCreate, session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    db_provider = Provider.model_validate(provider)
    session.add(db_provider)
    session.commit()
    session.refresh(db_provider)
    return _get_enriched_provider(db_provider.id, session)

@router.get("/providers", response_model=List[inventory_schemas.ProviderRead])
def read_providers(
    query: Optional[str] = Query(None),
    skip: int = 0,
    limit: int = 100,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user)
):
    statement = select(Provider).options(
        selectinload(Provider.documents),
        joinedload(Provider.islr_concept),
    )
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
    return _get_enriched_provider(db_item.id, session)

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
    return _get_enriched_provider(db_provider.id, session)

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
    # 1. Check Product with Pessimistic Lock
    db_product = session.exec(
        select(Product)
        .where(Product.id == movement.product_id)
        .with_for_update()
    ).first()
    
    if not db_product:
        raise HTTPException(status_code=404, detail="Product not found")
        
    # 2. Assign multiplier (1 for Entrada, -1 for Salida)
    # If reason_id is provided, use its type
    if movement.reason_id:
        db_reason = session.get(MovementReason, movement.reason_id)
        if db_reason:
            movement.type = db_reason.type
            
    multiplier = 1 if movement.type == MovementType.ENTRADA else -1
    
    # 3. Validar stock para salidas para prevenir saldos negativos concurrentes
    if multiplier == -1:
        current_stock = session.exec(
            select(func.sum(InventoryMovement.quantity * InventoryMovement.multiplier))
            .where(InventoryMovement.product_id == db_product.id)
        ).first() or 0.0
        
        if current_stock < movement.quantity:
            raise HTTPException(
                status_code=400, 
                detail=f"Stock insuficiente para esta operación. Stock actual: {current_stock}"
            )
    
    # 4. Create Movement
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
        "total_cost": round(float(db_movement.quantity or 0.0) * float(db_movement.cost_at_time or 0.0), 2),
        "product_name": db_product.name,
        "product_sku": db_product.sku,
        "product_barcode": db_product.barcode,
        "product_category_id": db_product.category_id,
        "warehouse_name": session.get(Warehouse, movement.warehouse_id).name if movement.warehouse_id else None,
        "reason": session.get(MovementReason, movement.reason_id) if movement.reason_id else None
    }

@router.get("/movements", response_model=List[inventory_schemas.MovementRead])
def read_movements(
    product_id: Optional[int] = Query(None),
    category_id: Optional[int] = Query(None),
    movement_type: Optional[MovementType] = Query(None),
    reason_id: Optional[int] = Query(None),
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    query: Optional[str] = Query(None),
    skip: int = 0, 
    limit: int = 500, 
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user)
):
    statement = select(InventoryMovement).join(Product).options(
        joinedload(InventoryMovement.product).joinedload(Product.category).joinedload(Category.parent),
        joinedload(InventoryMovement.warehouse),
        joinedload(InventoryMovement.reason)
    )
    if product_id:
        statement = statement.where(InventoryMovement.product_id == product_id)
    if category_id:
        statement = statement.where(Product.category_id == category_id)
    if movement_type:
        statement = statement.where(InventoryMovement.type == movement_type)
    if reason_id:
        statement = statement.where(InventoryMovement.reason_id == reason_id)
    vet_tz = dt.timezone(dt.timedelta(hours=-4))
    if start_date:
        try:
            s_date = datetime.strptime(start_date, "%Y-%m-%d").date()
            start_dt = datetime.combine(s_date, dt.time.min, tzinfo=vet_tz)
            statement = statement.where(InventoryMovement.timestamp >= start_dt)
        except ValueError:
            pass
    if end_date:
        try:
            e_date = datetime.strptime(end_date, "%Y-%m-%d").date()
            end_dt = datetime.combine(e_date, dt.time.max, tzinfo=vet_tz)
            statement = statement.where(InventoryMovement.timestamp <= end_dt)
        except ValueError:
            pass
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
        unit_cost = float(mov.cost_at_time or 0.0)
        mov_read.total_cost = round(float(mov.quantity or 0.0) * unit_cost, 2)
        if mov.product:
            mov_read.product_name = mov.product.name
            mov_read.product_sku = mov.product.sku
            mov_read.product_barcode = mov.product.barcode
            mov_read.product_category_id = mov.product.category_id
            if mov.product.category:
                mov_read.product_category_name = (
                    f"{mov.product.category.parent.name} > {mov.product.category.name}"
                    if mov.product.category.parent
                    else mov.product.category.name
                )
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
    movement_type: Optional[MovementType] = Query(None),
    reason_id: Optional[int] = Query(None),
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    query: Optional[str] = Query(None),
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user)
):
    # fecha, tipo, motivo, producto, deposito, cantidad, costo unitario, costo total y usuario
    statement = select(InventoryMovement).join(Product).options(
        joinedload(InventoryMovement.product).joinedload(Product.category).joinedload(Category.parent),
        joinedload(InventoryMovement.warehouse),
        joinedload(InventoryMovement.reason)
    )
    if category_id:
        statement = statement.where(Product.category_id == category_id)
    if movement_type:
        statement = statement.where(InventoryMovement.type == movement_type)
    if reason_id:
        statement = statement.where(InventoryMovement.reason_id == reason_id)
    vet_tz = dt.timezone(dt.timedelta(hours=-4))
    if start_date:
        try:
            s_date = datetime.strptime(start_date, "%Y-%m-%d").date()
            start_dt = datetime.combine(s_date, dt.time.min, tzinfo=vet_tz)
            statement = statement.where(InventoryMovement.timestamp >= start_dt)
        except ValueError:
            pass
    if end_date:
        try:
            e_date = datetime.strptime(end_date, "%Y-%m-%d").date()
            end_dt = datetime.combine(e_date, dt.time.max, tzinfo=vet_tz)
            statement = statement.where(InventoryMovement.timestamp <= end_dt)
        except ValueError:
            pass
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
    writer.writerow(["Fecha", "Tipo", "Origen/Motivo", "Producto", "Deposito", "Cantidad", "Costo Unit.", "Costo Total", "Usuario"])
    
    for m in movements_db:
        user_name = users_map.get(m.created_by, "Admin" if not m.created_by else f"User {m.created_by}")
        reason_name = m.reason.name if m.reason else m.source
        
        cat_name = "---"
        if m.product and m.product.category:
            cat_name = f"{m.product.category.parent.name} > {m.product.category.name}" if m.product.category.parent else m.product.category.name
        
        unit_cost = float(m.cost_at_time or 0.0)
        total_cost = float(m.quantity or 0.0) * unit_cost
        sign = '+' if m.type == 'Entrada' else '-'
        writer.writerow([
            m.timestamp.strftime("%Y-%m-%d %H:%M:%S"),
            m.type,
            reason_name,
            f"[{cat_name}] {m.product.name}",
            m.warehouse.name if m.warehouse else "N/A",
            f"{sign}{m.quantity}",
            f"{unit_cost:.2f}",
            f"{sign}{total_cost:.2f}",
            user_name
        ])

    output.seek(0)
    filename = f"movimientos_{dt.date.today()}.csv"
    headers = {'Content-Disposition': f'attachment; filename="{filename}"'}
    return StreamingResponse(io.BytesIO(output.getvalue().encode('utf-8')), media_type="text/csv", headers=headers)
ALLOWED_INVOICE_MIME = {
    "image/jpeg": "image/jpeg",
    "image/jpg": "image/jpeg",
    "image/png": "image/png",
    "image/webp": "image/webp",
    "image/heic": "image/heic",
    "image/heif": "image/heif",
    "application/pdf": "application/pdf",
}

EXT_TO_MIME = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".pdf": "application/pdf",
}

async def _validate_and_read_uploads(files: List[UploadFile], max_files: int = 5):
    if not files:
        raise HTTPException(status_code=400, detail="Debe adjuntar al menos una imagen o PDF.")
    if len(files) > max_files:
        raise HTTPException(status_code=400, detail=f"Máximo {max_files} archivos por carga.")

    file_tuples = []
    first_filename = files[0].filename or "documento.bin"
    for f in files:
        content = await f.read()
        if not content:
            raise HTTPException(status_code=400, detail=f"El archivo '{f.filename}' está vacío.")
        if len(content) > 20 * 1024 * 1024:
            raise HTTPException(status_code=400, detail=f"El archivo '{f.filename}' excede el límite de 20 MB.")

        ct = (f.content_type or "").lower()
        mime = ALLOWED_INVOICE_MIME.get(ct)
        if not mime and f.filename:
            ext = os.path.splitext(f.filename)[1].lower()
            mime = EXT_TO_MIME.get(ext)
        if not mime:
            raise HTTPException(
                status_code=400,
                detail=f"Formato no soportado para '{f.filename}'. Use JPG, PNG, WEBP o PDF."
            )
        file_tuples.append((content, mime))
    return file_tuples, first_filename


async def _persist_uploads(file_tuples, first_filename: str, prefix: str = "uploads/purchases") -> Optional[str]:
    """
    Persists 1 file directly, or merges multiple photos/PDFs into a single PDF so no page is lost.
    """
    try:
        if len(file_tuples) == 1:
            raw_bytes, mime = file_tuples[0]
            return await upload_bytes_to_s3(
                raw_bytes=raw_bytes,
                original_filename=first_filename,
                content_type=mime,
                prefix=prefix,
            )
        merged_pdf = merge_uploads_to_pdf(file_tuples)
        return await upload_bytes_to_s3(
            raw_bytes=merged_pdf,
            original_filename="documento_multipagina.pdf",
            content_type="application/pdf",
            prefix=prefix,
        )
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:
        print(f"Warning: could not persist uploaded document: {e}")
        return None


def _check_duplicate_purchase(
    session: Session,
    provider_id: int,
    invoice_number: str,
    document_type: str,
    exclude_id: Optional[int] = None,
):
    num_clean = (invoice_number or "").strip()
    if not num_clean:
        return
    stmt = (
        select(InventoryPurchase)
        .where(
            InventoryPurchase.provider_id == provider_id,
            InventoryPurchase.document_type == document_type,
            func.lower(func.trim(InventoryPurchase.invoice_number)) == num_clean.lower(),
        )
    )
    if exclude_id is not None:
        stmt = stmt.where(InventoryPurchase.id != exclude_id)
    dup = session.exec(stmt).first()
    if dup:
        raise HTTPException(
            status_code=409,
            detail=f"Ya existe un documento ({document_type}) con el N° '{num_clean}' registrado para este proveedor.",
        )


def _recompute_purchase_payment_totals(purchase: InventoryPurchase, session: Session):
    payments = session.exec(
        select(InventoryPayment).where(InventoryPayment.purchase_id == purchase.id)
    ).all()
    total_paid = round(sum(float(p.amount or 0.0) for p in payments), 2)
    purchase.amount_paid = total_paid
    if total_paid + 0.009 >= float(purchase.total_amount or 0.0) and float(purchase.total_amount or 0.0) > 0:
        purchase.payment_status = "Pagado"
    elif total_paid > 0:
        purchase.payment_status = "Parcial"
    else:
        purchase.payment_status = "Pendiente"
    session.add(purchase)


@router.post("/purchases/upload-attachment")
async def upload_standalone_purchase_attachment(
    files: List[UploadFile] = File(...),
    prefix: str = Form("uploads/purchases"),
    current_user: User = Depends(get_current_user),
):
    safe_prefix = prefix if prefix in ("uploads/purchases", "uploads/payments", "uploads/retentions") else "uploads/purchases"
    file_tuples, first_filename = await _validate_and_read_uploads(files, max_files=8)
    saved_url = await _persist_uploads(file_tuples, first_filename, prefix=safe_prefix)
    if not saved_url:
        raise HTTPException(status_code=500, detail="No se pudo guardar el archivo adjunto.")
    return {
        "url": sign_asset_url(saved_url),
        "canonical_url": saved_url,
        "files_count": len(file_tuples),
    }


@router.post("/purchases/parse-payment", response_model=inventory_schemas.ParsedPaymentResponse)
async def parse_payment_proof(
    files: List[UploadFile] = File(...),
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    file_tuples, first_filename = await _validate_and_read_uploads(files, max_files=3)
    saved_url = await _persist_uploads(file_tuples, first_filename, prefix="uploads/payments")
    try:
        return await run_in_threadpool(
            parse_payment_proof_files, file_tuples, session, saved_url
        )
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error al analizar comprobante de pago: {str(e)}")


@router.get("/purchases/accounting-batch.zip")
def download_accounting_batch_zip(
    provider_id: Optional[int] = Query(None),
    payment_status: Optional[str] = Query(None),
    purchase_type: Optional[str] = Query(None),
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    include_cover: bool = Query(True),
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    statement = (
        select(InventoryPurchase)
        .where(InventoryPurchase.document_type == "Factura")
        .options(
            joinedload(InventoryPurchase.provider).joinedload(Provider.islr_concept),
            joinedload(InventoryPurchase.provider).selectinload(Provider.documents),
            selectinload(InventoryPurchase.items).joinedload(InventoryMovement.product),
            selectinload(InventoryPurchase.items).joinedload(InventoryMovement.warehouse),
            selectinload(InventoryPurchase.payments),
        )
    )
    if provider_id:
        statement = statement.where(InventoryPurchase.provider_id == provider_id)
    if payment_status:
        statement = statement.where(InventoryPurchase.payment_status == payment_status)
    if purchase_type:
        statement = statement.where(InventoryPurchase.purchase_type == purchase_type)

    vet_tz = dt.timezone(dt.timedelta(hours=-4))
    if start_date:
        try:
            s_date = datetime.strptime(start_date, "%Y-%m-%d").date()
            statement = statement.where(InventoryPurchase.invoice_date >= datetime.combine(s_date, dt.time.min, tzinfo=vet_tz))
        except ValueError:
            pass
    if end_date:
        try:
            e_date = datetime.strptime(end_date, "%Y-%m-%d").date()
            statement = statement.where(InventoryPurchase.invoice_date <= datetime.combine(e_date, dt.time.max, tzinfo=vet_tz))
        except ValueError:
            pass

    invoices = session.exec(
        statement.order_by(InventoryPurchase.invoice_date.asc(), InventoryPurchase.id.asc())
    ).all()

    if not invoices:
        raise HTTPException(status_code=404, detail="No hay facturas en el rango seleccionado para generar la carpeta contable.")

    invoice_ids = [inv.id for inv in invoices if inv.id]
    notes_by_parent = {}
    if invoice_ids:
        child_notes = session.exec(
            select(InventoryPurchase)
            .where(InventoryPurchase.parent_invoice_id.in_(invoice_ids))
            .options(
                selectinload(InventoryPurchase.items).joinedload(InventoryMovement.product),
                selectinload(InventoryPurchase.items).joinedload(InventoryMovement.warehouse),
            )
            .order_by(InventoryPurchase.invoice_date.asc(), InventoryPurchase.id.asc())
        ).all()
        for cn in child_notes:
            notes_by_parent.setdefault(cn.parent_invoice_id, []).append(cn)

    pairs = [(inv, notes_by_parent.get(inv.id, [])) for inv in invoices]
    company_fiscal = get_company_fiscal_data(session)
    latest_rate_obj = session.exec(
        select(ExchangeRate).order_by(ExchangeRate.rate_date.desc(), ExchangeRate.id.desc())
    ).first()
    fallback_bcv = float(latest_rate_obj.rate_value) if latest_rate_obj and latest_rate_obj.rate_value else None

    zip_bytes = build_accounting_batch_zip(
        pairs,
        include_cover=include_cover,
        company_fiscal=company_fiscal,
        fallback_bcv_rate=fallback_bcv,
    )
    label = f"{start_date or 'inicio'}_{end_date or dt.date.today().isoformat()}"
    filename = f"carpeta_contable_{label}.zip"
    return StreamingResponse(
        io.BytesIO(zip_bytes),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/purchases/parse-invoice", response_model=inventory_schemas.ParsedInvoiceResponse)
async def parse_purchase_invoice(
    files: List[UploadFile] = File(...),
    page_from: Optional[int] = Form(None),
    page_to: Optional[int] = Form(None),
    mode: str = Form("inventory"),
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user)
):
    file_tuples, first_filename = await _validate_and_read_uploads(files, max_files=5)

    # Persist all uploaded pages (single file or merged multi-page PDF) as backup
    saved_url = await _persist_uploads(file_tuples, first_filename, prefix="uploads/purchases")

    try:
        return await run_in_threadpool(
            parse_invoice_files,
            file_tuples,
            session,
            saved_url,
            page_from,
            page_to,
            mode,
        )
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error al analizar el documento: {str(e)}")


def _is_special_taxpayer(session: Session) -> bool:
    """
    Indica si la empresa está configurada como Sujeto Pasivo Especial (Contribuyente Especial)
    para actuar legalmente como Agente de Retención de IVA (SENIAT).
    """
    setting = session.exec(
        select(SystemSetting).where(SystemSetting.key == "IS_SPECIAL_TAXPAYER")
    ).first()
    if not setting:
        return True
    return str(setting.value or "true").strip().lower() in ("true", "1", "yes", "si", "sí")


def _resolve_iva_retention_percentage(
    iva_retention: float,
    tax_amount: float,
    explicit_pct: Optional[float],
    provider: Optional[Provider],
) -> float:
    if float(iva_retention or 0.0) <= 0.0:
        return 0.0
    if explicit_pct is not None and float(explicit_pct) > 0.0:
        return round(float(explicit_pct), 2)
    if provider and float(provider.iva_retention_percentage or 0.0) > 0.0:
        return round(float(provider.iva_retention_percentage), 2)
    if float(tax_amount or 0.0) > 0.0:
        return round((float(iva_retention) / float(tax_amount)) * 100.0, 2)
    return 0.0


def _assign_iva_retention_number_if_needed(
    purchase: InventoryPurchase,
    ref_date: Optional[datetime],
    session: Session,
) -> Optional[str]:
    """
    Asigna de forma atómica el número correlativo SENIAT (AAAAMM00000001, 14 dígitos)
    para retenciones de IVA al momento de registrar el pago de la factura.
    Nunca se asigna a Notas de Entrega ni se sobreescribe si ya fue emitido.
    """
    if (purchase.document_type or "Factura") != "Factura":
        return None
    if not _is_special_taxpayer(session):
        return None
    if float(purchase.iva_retention or 0.0) <= 0.0:
        return None
    if purchase.iva_retention_number:
        return purchase.iva_retention_number

    setting = session.exec(
        select(SystemSetting)
        .where(SystemSetting.key == "IVA_RETENTION_LAST_CORRELATIVE")
        .with_for_update()
    ).first()
    if not setting:
        setting = SystemSetting(
            key="IVA_RETENTION_LAST_CORRELATIVE",
            value="0",
            description="Último correlativo SENIAT de retención IVA (8 dígitos)",
            category="fiscal",
        )
        session.add(setting)
        session.flush()

    try:
        last_seq = max(0, int(setting.value or 0))
    except (ValueError, TypeError):
        last_seq = 0

    next_seq = last_seq + 1
    setting.value = str(next_seq)
    session.add(setting)

    vet_tz = dt.timezone(dt.timedelta(hours=-4))
    period_dt = ref_date or datetime.now(vet_tz)
    correlative = f"{period_dt.strftime('%Y%m')}{next_seq:08d}"

    purchase.iva_retention_number = correlative
    purchase.iva_retention_date = period_dt
    session.add(purchase)
    return correlative


@router.post("/purchases/expense", response_model=inventory_schemas.PurchaseRead)
def create_expense_purchase(
    expense_in: inventory_schemas.ExpensePurchaseCreate,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Registra una Factura de Gasto / Servicio directamente en el módulo de Facturas,
    SIN generar movimientos de inventario ni exigir productos en el catálogo.
    """
    provider = session.get(Provider, expense_in.provider_id)
    if not provider:
        raise HTTPException(status_code=400, detail="El proveedor seleccionado no existe.")

    doc_type = expense_in.document_type or "Factura"
    _check_duplicate_purchase(session, expense_in.provider_id, expense_in.invoice_number, doc_type)

    net_total_usd = round(max(0.0, float(expense_in.total_amount or 0.0)), 2)
    is_paid = bool(expense_in.mark_as_paid)

    tax_amt = round(float(expense_in.tax_amount or 0.0), 2)
    iva_ret_amt = round(max(0.0, float(expense_in.iva_retention or 0.0)), 2)
    iva_ret_pct = _resolve_iva_retention_percentage(
        iva_ret_amt, tax_amt, expense_in.iva_retention_percentage, provider
    )

    db_purchase = InventoryPurchase(
        invoice_date=expense_in.invoice_date,
        invoice_number=expense_in.invoice_number.strip(),
        control_number=expense_in.control_number.strip() if expense_in.control_number else None,
        document_type=doc_type,
        purchase_type="Gasto / Servicio",
        expense_category=expense_in.expense_category or "Otros Gastos",
        provider_id=expense_in.provider_id,
        currency=expense_in.currency or "USD",
        exchange_rate=expense_in.exchange_rate,
        subtotal_exempt=round(float(expense_in.subtotal_exempt or 0.0), 2),
        subtotal_taxable=round(float(expense_in.subtotal_taxable or 0.0), 2),
        tax_amount=tax_amt,
        islr_retention=round(float(expense_in.islr_retention or 0.0), 2),
        iva_retention=iva_ret_amt,
        iva_retention_percentage=iva_ret_pct,
        total_amount=net_total_usd,
        original_amount=round(float(expense_in.original_amount), 2) if expense_in.original_amount is not None else None,
        amount_paid=net_total_usd if is_paid else 0.0,
        status="Completada",
        payment_status="Pagado" if is_paid else "Pendiente",
        invoice_image_url=expense_in.invoice_image_url,
        retention_proof_url=expense_in.retention_proof_url,
        expense_items=[it.model_dump() for it in expense_in.expense_items],
        notes=expense_in.notes,
        created_by=current_user.id,
    )
    session.add(db_purchase)
    session.flush()

    if is_paid and net_total_usd > 0:
        session.add(
            InventoryPayment(
                purchase_id=db_purchase.id,
                amount=net_total_usd,
                currency=db_purchase.currency,
                exchange_rate=db_purchase.exchange_rate,
                payment_date=db_purchase.invoice_date,
                payment_method=expense_in.payment_method or "Tarjeta",
                reference_number=expense_in.payment_reference,
                observations="Pago de contado registrado al cargar factura de gasto/servicio",
                created_by=current_user.id,
            )
        )
        _assign_iva_retention_number_if_needed(db_purchase, db_purchase.invoice_date, session)

    session.commit()
    return _build_enriched_purchase(db_purchase.id, session)


@router.post("/purchases/consolidate-delivery-notes", response_model=inventory_schemas.PurchaseRead)
async def consolidate_delivery_notes(
    note_ids_json: str = Form(...),
    invoice_number: str = Form(...),
    invoice_date: str = Form(...),
    control_number: Optional[str] = Form(None),
    item_taxes_json: Optional[str] = Form(None),
    iva_retention: Optional[float] = Form(None),
    iva_retention_percentage: Optional[float] = Form(None),
    invoice_file: Optional[UploadFile] = File(None),
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Consolida 1 o varias Notas de Entrega (del mismo proveedor) en UNA sola Factura fiscal,
    sin duplicar movimientos de inventario y conservando el respaldo de cada Nota de Entrega.
    Permite definir IVA (Exento 0% vs Gravado 16%) por cada elemento incluido.
    """
    try:
        raw_ids = json.loads(note_ids_json)
        note_ids = list(dict.fromkeys(int(x) for x in raw_ids))
    except Exception:
        raise HTTPException(status_code=400, detail="Lista de Notas de Entrega inválida.")

    if not note_ids:
        raise HTTPException(status_code=400, detail="Debe seleccionar al menos una Nota de Entrega.")

    # Parse optional per-item IVA overrides: {movement_id: tax_percentage}
    tax_overrides = {}
    if item_taxes_json:
        try:
            parsed_taxes = json.loads(item_taxes_json)
            if isinstance(parsed_taxes, dict):
                tax_overrides = {int(k): float(v) for k, v in parsed_taxes.items()}
            elif isinstance(parsed_taxes, list):
                for entry in parsed_taxes:
                    tax_overrides[int(entry["movement_id"])] = float(entry["tax_percentage"])
        except Exception:
            raise HTTPException(status_code=400, detail="Formato de IVA por elemento inválido.")

    # Load all selected delivery notes with their items
    notes = session.exec(
        select(InventoryPurchase)
        .where(InventoryPurchase.id.in_(note_ids))
        .options(
            selectinload(InventoryPurchase.items),
            selectinload(InventoryPurchase.payments),
        )
    ).all()

    if len(notes) != len(note_ids):
        raise HTTPException(status_code=404, detail="Una o más Notas de Entrega no existen.")

    provider_ids = set()
    currencies = set()
    for n in notes:
        if n.document_type != "Nota de Entrega":
            raise HTTPException(
                status_code=400,
                detail=f"El documento '{n.invoice_number}' no es una Nota de Entrega."
            )
        if n.parent_invoice_id is not None or n.status == "Facturada":
            raise HTTPException(
                status_code=400,
                detail=f"La Nota de Entrega '{n.invoice_number}' ya fue convertida en factura anteriormente."
            )
        provider_ids.add(n.provider_id)
        currencies.add((n.currency or "USD").upper())

    if len(provider_ids) != 1:
        raise HTTPException(
            status_code=400,
            detail="Todas las Notas de Entrega a consolidar deben pertenecer al mismo proveedor."
        )
    if len(currencies) != 1:
        raise HTTPException(
            status_code=400,
            detail="Todas las Notas de Entrega a consolidar deben estar en la misma moneda (USD o Bs.)."
        )

    provider_id = next(iter(provider_ids))

    # Parse invoice date
    try:
        if "T" in invoice_date:
            inv_dt = datetime.fromisoformat(invoice_date.replace("Z", "+00:00"))
        else:
            vet_tz = dt.timezone(dt.timedelta(hours=-4))
            inv_dt = datetime.combine(datetime.strptime(invoice_date, "%Y-%m-%d").date(), dt.time(12, 0), tzinfo=vet_tz)
    except Exception:
        raise HTTPException(status_code=400, detail="Fecha de factura inválida (use YYYY-MM-DD).")

    # Upload optional fiscal invoice file
    fiscal_image_url = None
    if invoice_file and invoice_file.filename:
        try:
            fiscal_image_url = await upload_file_to_s3(invoice_file, prefix="uploads/purchases")
        except Exception as e:
            print(f"Warning: could not persist fiscal invoice file: {e}")

    # Recalculate per-item IVA & fiscal breakdown across all notes (NO new InventoryMovements created -> zero stock duplication)
    consolidated_exempt = 0.0
    consolidated_taxable = 0.0
    consolidated_tax_raw = 0.0
    carried_paid = 0.0
    for n in notes:
        for mov in n.items:
            if mov.id in tax_overrides:
                mov.tax_percentage = tax_overrides[mov.id]
                session.add(mov)
            qty_val = float(mov.quantity or 0.0)
            cost_val = float(mov.cost_at_time or 0.0)
            tax_pct = float(mov.tax_percentage or 0.0)
            line_base = qty_val * cost_val
            if tax_pct <= 0.0:
                consolidated_exempt += line_base
            else:
                consolidated_taxable += line_base
                consolidated_tax_raw += line_base * (tax_pct / 100.0)
        carried_paid += float(n.amount_paid or 0.0)

    consolidated_exempt = round(consolidated_exempt, 2)
    consolidated_taxable = round(consolidated_taxable, 2)
    consolidated_tax = round(consolidated_tax_raw, 2)
    consolidated_gross = round(consolidated_exempt + consolidated_taxable + consolidated_tax, 2)

    provider_obj = session.get(Provider, provider_id)
    is_special = _is_special_taxpayer(session)
    if not is_special:
        consolidated_iva_ret = 0.0
        consolidated_iva_ret_pct = 0.0
    elif iva_retention is not None:
        consolidated_iva_ret = round(max(0.0, float(iva_retention)), 2)
        consolidated_iva_ret_pct = _resolve_iva_retention_percentage(
            consolidated_iva_ret, consolidated_tax, iva_retention_percentage, provider_obj
        )
    else:
        prov_iva_pct = float(provider_obj.iva_retention_percentage or 0.0) if provider_obj else 0.0
        if prov_iva_pct > 0.0 and consolidated_tax > 0.0:
            consolidated_iva_ret = round(consolidated_tax * (prov_iva_pct / 100.0), 2)
            consolidated_iva_ret_pct = round(prov_iva_pct, 2)
        else:
            consolidated_iva_ret = 0.0
            consolidated_iva_ret_pct = 0.0

    consolidated_total = round(max(0.0, consolidated_gross - consolidated_iva_ret), 2)
    if carried_paid >= consolidated_total and consolidated_total > 0:
        pay_status = "Pagado"
    elif carried_paid > 0:
        pay_status = "Parcial"
    else:
        pay_status = "Pendiente"

    # Create master consolidated invoice
    db_invoice = InventoryPurchase(
        invoice_date=inv_dt,
        invoice_number=invoice_number.strip(),
        control_number=control_number.strip() if control_number else None,
        document_type="Factura",
        provider_id=provider_id,
        subtotal_exempt=consolidated_exempt,
        subtotal_taxable=consolidated_taxable,
        tax_amount=consolidated_tax,
        iva_retention=consolidated_iva_ret,
        iva_retention_percentage=consolidated_iva_ret_pct,
        total_amount=consolidated_total,
        amount_paid=carried_paid,
        currency=notes[0].currency or "USD",
        exchange_rate=notes[0].exchange_rate,
        status="Completada",
        payment_status=pay_status,
        invoice_image_url=fiscal_image_url,
        created_by=current_user.id,
    )
    session.add(db_invoice)
    session.flush()

    # Link every selected delivery note to this master invoice
    for n in notes:
        n.parent_invoice_id = db_invoice.id
        n.status = "Facturada"
        n.updated_by = current_user.id
        session.add(n)

    session.commit()
    return _build_enriched_purchase(db_invoice.id, session)


@router.post("/purchases", response_model=inventory_schemas.PurchaseRead)
def create_purchase(purchase_in: inventory_schemas.PurchaseCreate, session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    # Validate provider exists
    provider = session.get(Provider, purchase_in.provider_id)
    if not provider:
        raise HTTPException(status_code=400, detail="El proveedor seleccionado no existe.")

    _check_duplicate_purchase(session, purchase_in.provider_id, purchase_in.invoice_number, purchase_in.document_type)

    # Validate all products exist before inserting
    products_map = {}
    for item in purchase_in.items:
        prod = session.get(Product, item.product_id)
        if not prod:
            raise HTTPException(status_code=400, detail=f"El producto ID {item.product_id} no existe en el catálogo.")
        products_map[item.product_id] = prod

    initial_status = "Pendiente de Facturar" if purchase_in.document_type == "Nota de Entrega" else "Completada"

    # 1. Create Purchase Header
    db_purchase = InventoryPurchase(
        invoice_date=purchase_in.invoice_date,
        invoice_number=purchase_in.invoice_number.strip(),
        control_number=purchase_in.control_number.strip() if purchase_in.control_number else None,
        document_type=purchase_in.document_type,
        provider_id=purchase_in.provider_id,
        currency=purchase_in.currency or "USD",
        exchange_rate=purchase_in.exchange_rate,
        invoice_image_url=purchase_in.invoice_image_url,
        retention_proof_url=purchase_in.retention_proof_url,
        notes=purchase_in.notes,
        status=initial_status,
        total_amount=0.0,
        created_by=current_user.id,
    )
    session.add(db_purchase)
    session.flush() # Get ID
    
    subtotal_exempt = 0.0
    subtotal_taxable = 0.0
    tax_raw = 0.0
    
    # 2. Process Items
    for item in purchase_in.items:
        product = products_map[item.product_id]
            
        # Update cost price to latest
        product.cost_price = item.cost_price
        session.add(product)
        
        line_base = float(item.quantity or 0.0) * float(item.cost_price or 0.0)
        tax_pct = float(item.tax_percentage or 0.0)
        if tax_pct <= 0.0:
            subtotal_exempt += line_base
        else:
            subtotal_taxable += line_base
            tax_raw += line_base * (tax_pct / 100.0)
        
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
            observations=f"{purchase_in.document_type}: {purchase_in.invoice_number}",
            created_by=current_user.id,
        )
        session.add(movement)

        # Learn/Update ProviderProductAlias if scanned metadata was provided
        if item.provider_code or item.provider_description:
            norm_code = normalize_code(item.provider_code) if item.provider_code else None
            norm_desc = normalize_text(item.provider_description) if item.provider_description else None
            existing_alias = None
            if norm_code:
                existing_alias = session.exec(
                    select(ProviderProductAlias).where(
                        ProviderProductAlias.provider_id == purchase_in.provider_id,
                        ProviderProductAlias.provider_code == norm_code,
                    )
                ).first()
            if not existing_alias and norm_desc:
                existing_alias = session.exec(
                    select(ProviderProductAlias).where(
                        ProviderProductAlias.provider_id == purchase_in.provider_id,
                        ProviderProductAlias.normalized_description == norm_desc,
                    )
                ).first()

            if existing_alias:
                existing_alias.product_id = item.product_id
                if norm_code:
                    existing_alias.provider_code = norm_code
                if item.provider_description:
                    existing_alias.provider_description = item.provider_description[:255]
                    existing_alias.normalized_description = norm_desc[:255] if norm_desc else None
                existing_alias.pack_factor = float(item.pack_factor or 1.0)
                existing_alias.updated_by = current_user.id
                session.add(existing_alias)
            else:
                session.add(
                    ProviderProductAlias(
                        provider_id=purchase_in.provider_id,
                        product_id=item.product_id,
                        provider_code=norm_code,
                        provider_description=(item.provider_description[:255] if item.provider_description else None),
                        normalized_description=(norm_desc[:255] if norm_desc else None),
                        pack_factor=float(item.pack_factor or 1.0),
                        created_by=current_user.id,
                    )
                )
        
    is_delivery_note = (purchase_in.document_type == "Nota de Entrega")
    islr_ret = 0.0 if is_delivery_note else round(max(0.0, float(purchase_in.islr_retention or 0.0)), 2)
    iva_ret = 0.0 if is_delivery_note else round(max(0.0, float(purchase_in.iva_retention or 0.0)), 2)
    tax_rounded = round(tax_raw, 2)
    iva_ret_pct = 0.0 if is_delivery_note else _resolve_iva_retention_percentage(
        iva_ret, tax_rounded, purchase_in.iva_retention_percentage, provider
    )
    db_purchase.subtotal_exempt = round(subtotal_exempt, 2)
    db_purchase.subtotal_taxable = round(subtotal_taxable, 2)
    db_purchase.tax_amount = tax_rounded
    db_purchase.islr_retention = islr_ret
    db_purchase.iva_retention = iva_ret
    db_purchase.iva_retention_percentage = iva_ret_pct
    gross_total = round(db_purchase.subtotal_exempt + db_purchase.subtotal_taxable + db_purchase.tax_amount, 2)
    db_purchase.total_amount = round(max(0.0, gross_total - islr_ret - iva_ret), 2)
    session.add(db_purchase)
    session.commit()
    return _build_enriched_purchase(db_purchase.id, session)

@router.put("/purchases/{id}", response_model=inventory_schemas.PurchaseRead)
def full_update_purchase(
    id: int,
    purchase_in: inventory_schemas.PurchaseFullUpdate,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Edición completa de una Factura o Nota de Entrega (encabezado + líneas).
    Si es compra directa de Inventario, sincroniza los InventoryMovement asociados y actualiza stock y total.
    """
    db_purchase = session.get(InventoryPurchase, id)
    if not db_purchase:
        raise HTTPException(status_code=404, detail="Documento no encontrado.")

    provider = session.get(Provider, purchase_in.provider_id)
    if not provider:
        raise HTTPException(status_code=400, detail="El proveedor seleccionado no existe.")

    _check_duplicate_purchase(
        session,
        purchase_in.provider_id,
        purchase_in.invoice_number,
        purchase_in.document_type,
        exclude_id=id,
    )

    child_notes = session.exec(
        select(InventoryPurchase).where(InventoryPurchase.parent_invoice_id == id)
    ).all()

    db_purchase.invoice_date = purchase_in.invoice_date
    db_purchase.invoice_number = purchase_in.invoice_number.strip()
    db_purchase.control_number = purchase_in.control_number.strip() if purchase_in.control_number else None
    db_purchase.document_type = purchase_in.document_type or db_purchase.document_type
    db_purchase.provider_id = purchase_in.provider_id
    db_purchase.currency = purchase_in.currency or db_purchase.currency or "USD"
    db_purchase.exchange_rate = purchase_in.exchange_rate
    if purchase_in.invoice_image_url is not None:
        db_purchase.invoice_image_url = purchase_in.invoice_image_url or None
    if purchase_in.retention_proof_url is not None:
        db_purchase.retention_proof_url = purchase_in.retention_proof_url or None
    if purchase_in.notes is not None:
        db_purchase.notes = purchase_in.notes.strip() or None
    db_purchase.updated_by = current_user.id

    if db_purchase.purchase_type == "Gasto / Servicio":
        if purchase_in.expense_category is not None:
            db_purchase.expense_category = purchase_in.expense_category
        if purchase_in.subtotal_exempt is not None:
            db_purchase.subtotal_exempt = round(float(purchase_in.subtotal_exempt), 2)
        if purchase_in.subtotal_taxable is not None:
            db_purchase.subtotal_taxable = round(float(purchase_in.subtotal_taxable), 2)
        if purchase_in.tax_amount is not None:
            db_purchase.tax_amount = round(float(purchase_in.tax_amount), 2)
        if purchase_in.islr_retention is not None:
            db_purchase.islr_retention = round(float(purchase_in.islr_retention), 2)
        if purchase_in.iva_retention is not None:
            db_purchase.iva_retention = round(float(purchase_in.iva_retention), 2)
        if purchase_in.iva_retention is not None or purchase_in.iva_retention_percentage is not None:
            db_purchase.iva_retention_percentage = _resolve_iva_retention_percentage(
                float(db_purchase.iva_retention or 0.0),
                float(db_purchase.tax_amount or 0.0),
                purchase_in.iva_retention_percentage,
                provider,
            )
        if purchase_in.expense_items is not None:
            db_purchase.expense_items = [it.model_dump() for it in purchase_in.expense_items]
        if purchase_in.total_amount is not None:
            db_purchase.total_amount = round(max(0.0, float(purchase_in.total_amount)), 2)
    else:
        if purchase_in.islr_retention is not None:
            db_purchase.islr_retention = round(max(0.0, float(purchase_in.islr_retention)), 2)
        if purchase_in.iva_retention is not None:
            db_purchase.iva_retention = round(max(0.0, float(purchase_in.iva_retention)), 2)
        if purchase_in.iva_retention is not None or purchase_in.iva_retention_percentage is not None:
            db_purchase.iva_retention_percentage = _resolve_iva_retention_percentage(
                float(db_purchase.iva_retention or 0.0),
                float(db_purchase.tax_amount or 0.0),
                purchase_in.iva_retention_percentage,
                provider,
            )

        # Inventory purchase / delivery note: sync InventoryMovement rows unless this is a consolidated invoice
        if purchase_in.items is not None and len(child_notes) == 0:
            products_map = {}
            for item in purchase_in.items:
                prod = session.get(Product, item.product_id)
                if not prod:
                    raise HTTPException(status_code=400, detail=f"El producto ID {item.product_id} no existe en el catálogo.")
                products_map[item.product_id] = prod

            # Remove previous movements belonging directly to this purchase
            old_movs = session.exec(
                select(InventoryMovement).where(InventoryMovement.purchase_id == db_purchase.id)
            ).all()
            for old_mov in old_movs:
                session.delete(old_mov)
            session.flush()

            subtotal_exempt = 0.0
            subtotal_taxable = 0.0
            tax_raw = 0.0
            for item in purchase_in.items:
                product = products_map[item.product_id]
                product.cost_price = item.cost_price
                session.add(product)

                line_base = float(item.quantity or 0.0) * float(item.cost_price or 0.0)
                tax_pct = float(item.tax_percentage or 0.0)
                if tax_pct <= 0.0:
                    subtotal_exempt += line_base
                else:
                    subtotal_taxable += line_base
                    tax_raw += line_base * (tax_pct / 100.0)

                session.add(
                    InventoryMovement(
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
                        observations=f"{db_purchase.document_type}: {db_purchase.invoice_number}",
                        created_by=current_user.id,
                    )
                )
            db_purchase.subtotal_exempt = round(subtotal_exempt, 2)
            db_purchase.subtotal_taxable = round(subtotal_taxable, 2)
            db_purchase.tax_amount = round(tax_raw, 2)
            gross_total = round(db_purchase.subtotal_exempt + db_purchase.subtotal_taxable + db_purchase.tax_amount, 2)
            db_purchase.total_amount = round(
                max(0.0, gross_total - float(db_purchase.islr_retention or 0.0) - float(db_purchase.iva_retention or 0.0)),
                2,
            )
        elif purchase_in.islr_retention is not None or purchase_in.iva_retention is not None:
            # Consolidated invoice with retention updates (no direct movements)
            gross_total = round(
                float(db_purchase.subtotal_exempt or 0.0)
                + float(db_purchase.subtotal_taxable or 0.0)
                + float(db_purchase.tax_amount or 0.0),
                2,
            )
            if gross_total > 0:
                db_purchase.total_amount = round(
                    max(0.0, gross_total - float(db_purchase.islr_retention or 0.0) - float(db_purchase.iva_retention or 0.0)),
                    2,
                )

    session.add(db_purchase)
    session.flush()
    _recompute_purchase_payment_totals(db_purchase, session)
    session.commit()
    return _build_enriched_purchase(db_purchase.id, session)


@router.get("/purchases/{id}/delete-preview", response_model=inventory_schemas.PurchaseDeletePreview)
def preview_delete_purchase(
    id: int,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    purchase = session.exec(
        select(InventoryPurchase)
        .where(InventoryPurchase.id == id)
        .options(
            selectinload(InventoryPurchase.items).joinedload(InventoryMovement.product),
            selectinload(InventoryPurchase.items).joinedload(InventoryMovement.warehouse),
            selectinload(InventoryPurchase.payments),
        )
    ).first()
    if not purchase:
        raise HTTPException(status_code=404, detail="Documento no encontrado.")

    child_notes = session.exec(
        select(InventoryPurchase).where(InventoryPurchase.parent_invoice_id == id)
    ).all()

    if purchase.document_type == "Nota de Entrega" and (purchase.parent_invoice_id is not None or purchase.status == "Facturada"):
        return inventory_schemas.PurchaseDeletePreview(
            can_delete=False,
            block_reason="Esta Nota de Entrega ya está consolidada en una factura fiscal. Elimina primero la factura consolidada para liberarla.",
            document_type=purchase.document_type,
            purchase_type=purchase.purchase_type or "Inventario",
            invoice_number=purchase.invoice_number,
            movements_count=len(purchase.items or []),
            payments_count=len(purchase.payments or []),
            linked_notes_count=0,
        )

    # Check if reverting inventory entry movements would leave any product in negative stock
    neg_warnings: List[str] = []
    if (purchase.purchase_type or "Inventario") != "Gasto / Servicio" and len(child_notes) == 0 and purchase.items:
        qty_by_key = {}
        meta_by_key = {}
        for mov in purchase.items:
            key = (mov.product_id, mov.warehouse_id)
            qty_by_key[key] = qty_by_key.get(key, 0.0) + float(mov.quantity or 0.0)
            meta_by_key[key] = (
                mov.product.name if mov.product else f"Producto #{mov.product_id}",
                mov.warehouse.name if mov.warehouse else "Almacén",
            )
        for (prod_id, wh_id), entry_qty in qty_by_key.items():
            cur_stock = session.exec(
                select(func.sum(InventoryMovement.quantity * InventoryMovement.multiplier)).where(
                    InventoryMovement.product_id == prod_id,
                    InventoryMovement.warehouse_id == wh_id,
                )
            ).one() or 0.0
            after_stock = round(float(cur_stock) - float(entry_qty), 4)
            if after_stock < -0.0001:
                p_name, w_name = meta_by_key[(prod_id, wh_id)]
                neg_warnings.append(
                    f"{p_name} ({w_name}): stock actual {cur_stock:g} → quedaría en {after_stock:g}"
                )

    return inventory_schemas.PurchaseDeletePreview(
        can_delete=True,
        document_type=purchase.document_type or "Factura",
        purchase_type=purchase.purchase_type or "Inventario",
        invoice_number=purchase.invoice_number,
        movements_count=len(purchase.items or []) if len(child_notes) == 0 else 0,
        payments_count=len(purchase.payments or []),
        linked_notes_count=len(child_notes),
        negative_stock_warnings=neg_warnings,
    )


@router.delete("/purchases/{id}")
def delete_purchase(
    id: int,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Elimina una Factura o Nota de Entrega:
      - Inventario directa / Nota pendiente: elimina sus InventoryMovement (revierte stock) y sus pagos.
      - Gasto / Servicio: elimina la factura y sus pagos.
      - Factura consolidada: libera las Notas de Entrega soporte (Pendiente de Facturar) sin tocar su stock.
    """
    purchase = session.get(InventoryPurchase, id)
    if not purchase:
        raise HTTPException(status_code=404, detail="Documento no encontrado.")

    if purchase.document_type == "Nota de Entrega" and (purchase.parent_invoice_id is not None or purchase.status == "Facturada"):
        raise HTTPException(
            status_code=400,
            detail="Esta Nota de Entrega ya fue facturada. Elimina primero la factura consolidada asociada.",
        )

    child_notes = session.exec(
        select(InventoryPurchase).where(InventoryPurchase.parent_invoice_id == id)
    ).all()

    released_notes = 0
    for cn in child_notes:
        cn.parent_invoice_id = None
        cn.status = "Pendiente de Facturar"
        cn.updated_by = current_user.id
        session.add(cn)
        released_notes += 1

    old_movs = session.exec(
        select(InventoryMovement).where(InventoryMovement.purchase_id == id)
    ).all()
    reverted_movements = 0
    for mov in old_movs:
        session.delete(mov)
        reverted_movements += 1

    old_pays = session.exec(
        select(InventoryPayment).where(InventoryPayment.purchase_id == id)
    ).all()
    deleted_payments = 0
    for pay in old_pays:
        session.delete(pay)
        deleted_payments += 1

    inv_num = purchase.invoice_number
    doc_type = purchase.document_type
    session.flush()
    session.delete(purchase)
    session.commit()

    return {
        "message": f"{doc_type} #{inv_num} eliminada correctamente.",
        "reverted_movements": reverted_movements,
        "deleted_payments": deleted_payments,
        "released_notes": released_notes,
    }


@router.post("/purchases/{id}/attachment", response_model=inventory_schemas.PurchaseRead)
async def upload_existing_purchase_attachment(
    id: int,
    files: List[UploadFile] = File(...),
    target: str = Form("invoice"),  # invoice | retention
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    purchase = session.get(InventoryPurchase, id)
    if not purchase:
        raise HTTPException(status_code=404, detail="Documento no encontrado.")

    file_tuples, first_filename = await _validate_and_read_uploads(files, max_files=8)
    prefix = "uploads/retentions" if target == "retention" else "uploads/purchases"
    saved_url = await _persist_uploads(file_tuples, first_filename, prefix=prefix)
    if not saved_url:
        raise HTTPException(status_code=500, detail="No se pudo guardar el archivo adjunto.")

    if target == "retention":
        purchase.retention_proof_url = saved_url
    else:
        purchase.invoice_image_url = saved_url
    purchase.updated_by = current_user.id
    session.add(purchase)
    session.commit()
    return _build_enriched_purchase(purchase.id, session)


@router.get("/purchases/{id}/accounting-packet.pdf")
def get_accounting_packet_pdf(
    id: int,
    include_cover: bool = Query(True),
    include_notes: bool = Query(True),
    include_retention: bool = Query(True),
    download: bool = Query(False),
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    purchase = session.exec(
        select(InventoryPurchase)
        .where(InventoryPurchase.id == id)
        .options(
            joinedload(InventoryPurchase.provider).joinedload(Provider.islr_concept),
            joinedload(InventoryPurchase.provider).selectinload(Provider.documents),
            selectinload(InventoryPurchase.items).joinedload(InventoryMovement.product),
            selectinload(InventoryPurchase.items).joinedload(InventoryMovement.warehouse),
            selectinload(InventoryPurchase.payments),
        )
    ).first()
    if not purchase:
        raise HTTPException(status_code=404, detail="Documento no encontrado.")

    child_notes = session.exec(
        select(InventoryPurchase)
        .where(InventoryPurchase.parent_invoice_id == id)
        .options(
            selectinload(InventoryPurchase.items).joinedload(InventoryMovement.product),
            selectinload(InventoryPurchase.items).joinedload(InventoryMovement.warehouse),
        )
        .order_by(InventoryPurchase.invoice_date.asc(), InventoryPurchase.id.asc())
    ).all()

    # Ensure official SENIAT IVA correlative is assigned if paid and missing
    if float(purchase.iva_retention or 0.0) > 0.0 and not purchase.iva_retention_number and purchase.payments:
        latest_pay_dt = max(
            (p.payment_date for p in purchase.payments if p.payment_date),
            default=purchase.invoice_date,
        )
        assigned = _assign_iva_retention_number_if_needed(purchase, latest_pay_dt, session)
        if assigned:
            session.commit()

    company_fiscal = get_company_fiscal_data(session)
    latest_rate_obj = session.exec(
        select(ExchangeRate).order_by(ExchangeRate.rate_date.desc(), ExchangeRate.id.desc())
    ).first()
    fallback_bcv = float(latest_rate_obj.rate_value) if latest_rate_obj and latest_rate_obj.rate_value else None

    missing_attachments: List[str] = []
    pdf_bytes = build_accounting_packet_pdf(
        purchase,
        list(child_notes),
        include_cover=include_cover,
        include_notes=include_notes,
        include_retention=include_retention,
        company_fiscal=company_fiscal,
        fallback_bcv_rate=fallback_bcv,
        missing_out=missing_attachments,
    )
    date_part = purchase.invoice_date.strftime("%Y-%m-%d") if purchase.invoice_date else "SIN_FECHA"
    prov_part = "".join(c if c.isalnum() else "_" for c in (purchase.provider.name if purchase.provider else "PROVEEDOR"))[:28].strip("_")
    inv_part = "".join(c if c.isalnum() else "_" for c in (purchase.invoice_number or str(id)))[:20]
    filename = f"{date_part}_{prov_part}_{inv_part}.pdf"
    disposition = "attachment" if download else "inline"

    resp_headers = {"Content-Disposition": f'{disposition}; filename="{filename}"'}
    if missing_attachments:
        resp_headers["X-Missing-Attachments"] = str(len(missing_attachments))

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers=resp_headers,
    )


@router.get("/purchases/{id}/retention-certificate.pdf")
def get_retention_certificate_pdf(
    id: int,
    download: bool = Query(True),
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Genera y descarga automáticamente el Comprobante de Retención oficial en PDF:
      - Página 1: Comprobante de Retención de IVA (Providencia SNAT/2015/0049) si Ret. IVA > 0
      - Página 2: Comprobante de Retención de ISLR (Decreto N° 1.808) si Ret. ISLR > 0
    """
    purchase = session.exec(
        select(InventoryPurchase)
        .where(InventoryPurchase.id == id)
        .options(
            joinedload(InventoryPurchase.provider).joinedload(Provider.islr_concept),
            selectinload(InventoryPurchase.items).joinedload(InventoryMovement.product),
            selectinload(InventoryPurchase.payments),
        )
    ).first()
    if not purchase:
        raise HTTPException(status_code=404, detail="Factura no encontrada.")

    if (purchase.document_type or "Factura") != "Factura":
        raise HTTPException(status_code=400, detail="Los comprobantes de retención solo aplican a facturas fiscales.")

    has_iva = float(purchase.iva_retention or 0.0) > 0.0
    has_islr = float(purchase.islr_retention or 0.0) > 0.0
    if not has_iva and not has_islr:
        raise HTTPException(status_code=400, detail="Esta factura no tiene retenciones de IVA ni de ISLR aplicadas.")

    if not purchase.payments and not (purchase.iva_retention_number or "").strip():
        raise HTTPException(
            status_code=400,
            detail="Registra al menos un pago o asigna un correlativo antes de emitir el Comprobante de Retención.",
        )

    # Ensure official SENIAT correlative exists when IVA retention > 0 and a payment was recorded
    if has_iva and not purchase.iva_retention_number and purchase.payments:
        latest_pay_dt = max(
            (p.payment_date for p in purchase.payments if p.payment_date),
            default=purchase.invoice_date,
        )
        assigned = _assign_iva_retention_number_if_needed(purchase, latest_pay_dt, session)
        if assigned:
            session.commit()

    child_notes = session.exec(
        select(InventoryPurchase)
        .where(InventoryPurchase.parent_invoice_id == id)
        .options(selectinload(InventoryPurchase.items).joinedload(InventoryMovement.product))
        .order_by(InventoryPurchase.invoice_date.asc(), InventoryPurchase.id.asc())
    ).all()

    company_fiscal = get_company_fiscal_data(session)
    latest_rate_obj = session.exec(
        select(ExchangeRate).order_by(ExchangeRate.rate_date.desc(), ExchangeRate.id.desc())
    ).first()
    fallback_bcv = float(latest_rate_obj.rate_value) if latest_rate_obj and latest_rate_obj.rate_value else None

    pdf_bytes = build_retention_certificate_pdf(
        purchase,
        list(child_notes),
        company_fiscal=company_fiscal,
        fallback_bcv_rate=fallback_bcv,
    )

    ref_code = (purchase.iva_retention_number or "").strip() or f"Fact_{purchase.invoice_number or id}"
    ref_clean = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in ref_code)[:32]
    prov_part = "".join(c if c.isalnum() else "_" for c in (purchase.provider.name if purchase.provider else "PROVEEDOR"))[:24].strip("_")
    filename = f"Comprobante_Retencion_{ref_clean}_{prov_part}.pdf"
    disposition = "attachment" if download else "inline"

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'{disposition}; filename="{filename}"'},
    )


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
    proof_image_url: Optional[str] = Form(None),
    proof_image: Optional[UploadFile] = File(None),
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user)
):
    purchase = session.get(InventoryPurchase, id)
    if not purchase:
        raise HTTPException(status_code=404, detail="Factura no encontrada")

    ref_clean = (reference_number or "").strip() or None
    if ref_clean and len(ref_clean) >= 4:
        dup_pay = session.exec(
            select(InventoryPayment).where(
                InventoryPayment.purchase_id == id,
                func.lower(func.trim(InventoryPayment.reference_number)) == ref_clean.lower(),
            )
        ).first()
        if dup_pay:
            raise HTTPException(
                status_code=409,
                detail=f"Ya existe un pago registrado en esta factura con el N° de Referencia '{ref_clean}'.",
            )

    # Handle Proof Image (newly uploaded file takes precedence over pre-saved scanned URL)
    proof_url = normalize_asset_url(proof_image_url)
    if proof_image and proof_image.filename:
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
        amount=round(float(amount), 2),
        payment_method=payment_method,
        bank_name=(bank_name or "").strip() or None,
        reference_number=ref_clean,
        observations=(observations or "").strip() or None,
        payment_date=p_date,
        proof_image_url=proof_url,
        currency=purchase.currency,
        exchange_rate=purchase.exchange_rate,
        created_by=current_user.id,
    )
    session.add(db_payment)
    session.flush()
    _assign_iva_retention_number_if_needed(purchase, p_date, session)
    _recompute_purchase_payment_totals(purchase, session)
    session.commit()
    session.refresh(db_payment)
    return db_payment


@router.get("/purchases/{id}/payments/{payment_id}/voucher.pdf")
def get_payment_voucher_pdf(
    id: int,
    payment_id: int,
    download: bool = Query(False),
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Genera y descarga el Comprobante de Pago (PDF) para un pago específico,
    incluyendo el desglose de retención de IVA (con correlativo SENIAT) y la evidencia
    de la transferencia bancaria adjunta.
    """
    purchase = session.exec(
        select(InventoryPurchase)
        .where(InventoryPurchase.id == id)
        .options(
            joinedload(InventoryPurchase.provider).joinedload(Provider.islr_concept),
            selectinload(InventoryPurchase.items).joinedload(InventoryMovement.product),
            selectinload(InventoryPurchase.payments),
        )
    ).first()
    if not purchase:
        raise HTTPException(status_code=404, detail="Factura no encontrada.")

    payment = next((p for p in (purchase.payments or []) if p.id == payment_id), None)
    if not payment:
        raise HTTPException(status_code=404, detail="Pago no encontrado en esta factura.")

    child_notes = session.exec(
        select(InventoryPurchase)
        .where(InventoryPurchase.parent_invoice_id == id)
        .options(selectinload(InventoryPurchase.items).joinedload(InventoryMovement.product))
        .order_by(InventoryPurchase.invoice_date.asc(), InventoryPurchase.id.asc())
    ).all()

    company_fiscal = get_company_fiscal_data(session)
    missing_attachments: List[str] = []
    pdf_bytes = build_payment_voucher_pdf(
        purchase,
        payment,
        list(child_notes),
        company_fiscal=company_fiscal,
        missing_out=missing_attachments,
    )
    pay_dt = payment.payment_date.strftime("%Y-%m-%d") if payment.payment_date else "SIN_FECHA"
    inv_part = "".join(c if c.isalnum() else "_" for c in (purchase.invoice_number or str(id)))[:20]
    filename = f"Comprobante_Pago_{pay_dt}_Fact_{inv_part}_P{payment.id}.pdf"
    disposition = "attachment" if download else "inline"

    resp_headers = {"Content-Disposition": f'{disposition}; filename="{filename}"'}
    if missing_attachments:
        resp_headers["X-Missing-Attachments"] = str(len(missing_attachments))

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers=resp_headers,
    )


@router.patch("/purchases/{id}/payments/{payment_id}", response_model=inventory_schemas.PaymentRead)
async def update_payment(
    id: int,
    payment_id: int,
    amount: Optional[float] = Form(None),
    payment_method: Optional[str] = Form(None),
    bank_name: Optional[str] = Form(None),
    reference_number: Optional[str] = Form(None),
    payment_date: Optional[str] = Form(None),
    observations: Optional[str] = Form(None),
    proof_image_url: Optional[str] = Form(None),
    proof_image: Optional[UploadFile] = File(None),
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    purchase = session.get(InventoryPurchase, id)
    if not purchase:
        raise HTTPException(status_code=404, detail="Factura no encontrada")
    db_payment = session.get(InventoryPayment, payment_id)
    if not db_payment or db_payment.purchase_id != id:
        raise HTTPException(status_code=404, detail="Pago no encontrado")

    if amount is not None:
        db_payment.amount = round(float(amount), 2)
    if payment_method is not None:
        db_payment.payment_method = payment_method
    if bank_name is not None:
        db_payment.bank_name = bank_name.strip() or None
    if reference_number is not None:
        db_payment.reference_number = reference_number.strip() or None
    if observations is not None:
        db_payment.observations = observations.strip() or None
    if payment_date:
        try:
            if 'T' in payment_date:
                db_payment.payment_date = datetime.fromisoformat(payment_date.replace('Z', '+00:00'))
            else:
                db_payment.payment_date = datetime.strptime(payment_date, "%Y-%m-%d")
        except Exception:
            pass
    if proof_image and proof_image.filename:
        db_payment.proof_image_url = await upload_file_to_s3(proof_image, prefix="uploads/payments")
    elif proof_image_url is not None:
        db_payment.proof_image_url = normalize_asset_url(proof_image_url)

    db_payment.updated_by = current_user.id
    session.add(db_payment)
    session.flush()
    _recompute_purchase_payment_totals(purchase, session)
    session.commit()
    session.refresh(db_payment)
    return db_payment


@router.delete("/purchases/{id}/payments/{payment_id}", response_model=inventory_schemas.PurchaseRead)
def delete_payment(
    id: int,
    payment_id: int,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    purchase = session.get(InventoryPurchase, id)
    if not purchase:
        raise HTTPException(status_code=404, detail="Factura no encontrada")
    db_payment = session.get(InventoryPayment, payment_id)
    if not db_payment or db_payment.purchase_id != id:
        raise HTTPException(status_code=404, detail="Pago no encontrado")

    session.delete(db_payment)
    session.flush()
    _recompute_purchase_payment_totals(purchase, session)
    session.commit()
    return _build_enriched_purchase(id, session)

def _enrich_movement_item(item: InventoryMovement) -> inventory_schemas.MovementRead:
    item_read = inventory_schemas.MovementRead.model_validate(item)
    item_read.total_cost = round(float(item.quantity or 0.0) * float(item.cost_at_time or 0.0), 2)
    if item.product:
        item_read.product_name = item.product.name
        item_read.product_sku = item.product.sku
        item_read.product_is_tax_exempt = bool(item.product.is_tax_exempt)
    if item.warehouse:
        item_read.warehouse_name = item.warehouse.name
    return item_read


def _build_enriched_purchase(purchase_id: int, session: Session) -> inventory_schemas.PurchaseRead:
    purchase = session.exec(
        select(InventoryPurchase)
        .where(InventoryPurchase.id == purchase_id)
        .options(
            joinedload(InventoryPurchase.provider).joinedload(Provider.islr_concept),
            joinedload(InventoryPurchase.provider).selectinload(Provider.documents),
            selectinload(InventoryPurchase.items).joinedload(InventoryMovement.product),
            selectinload(InventoryPurchase.items).joinedload(InventoryMovement.warehouse),
            selectinload(InventoryPurchase.payments),
        )
    ).first()

    if not purchase:
        raise HTTPException(status_code=404, detail="Documento no encontrado")

    # Fetch any delivery notes linked to this consolidated invoice
    child_notes = session.exec(
        select(InventoryPurchase)
        .where(InventoryPurchase.parent_invoice_id == purchase.id)
        .options(
            selectinload(InventoryPurchase.items).joinedload(InventoryMovement.product),
            selectinload(InventoryPurchase.items).joinedload(InventoryMovement.warehouse),
        )
        .order_by(InventoryPurchase.invoice_date.asc(), InventoryPurchase.id.asc())
    ).all()

    p_read = inventory_schemas.PurchaseRead.model_validate(purchase)
    enriched_items = [_enrich_movement_item(it) for it in purchase.items]

    linked_notes_read = []
    for note in child_notes:
        linked_notes_read.append(
            inventory_schemas.LinkedDeliveryNoteRead(
                id=note.id,
                invoice_number=note.invoice_number,
                invoice_date=note.invoice_date,
                total_amount=float(note.total_amount or 0.0),
                status=note.status,
                invoice_image_url=note.invoice_image_url,
                items_count=len(note.items),
            )
        )
        for note_item in note.items:
            enriched_items.append(_enrich_movement_item(note_item))

    p_read.linked_delivery_notes = linked_notes_read
    p_read.items = enriched_items
    return p_read


@router.get("/purchases/{id}", response_model=inventory_schemas.PurchaseRead)
def get_purchase(id: int, session: Session = Depends(get_session), current_user: User = Depends(get_current_user)):
    return _build_enriched_purchase(id, session)

@router.get("/purchases", response_model=List[inventory_schemas.PurchaseRead])
def read_purchases(
    provider_id: Optional[int] = Query(None),
    payment_status: Optional[str] = Query(None),
    document_type: Optional[str] = Query(None),
    purchase_type: Optional[str] = Query(None),
    expense_category: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    query: Optional[str] = Query(None),
    skip: int = 0, 
    limit: int = 500, 
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user)
):
    statement = (
        select(InventoryPurchase)
        .options(
            joinedload(InventoryPurchase.provider).joinedload(Provider.islr_concept),
            joinedload(InventoryPurchase.provider).selectinload(Provider.documents),
            selectinload(InventoryPurchase.items).joinedload(InventoryMovement.product),
            selectinload(InventoryPurchase.items).joinedload(InventoryMovement.warehouse),
            selectinload(InventoryPurchase.payments),
        )
    )
    if provider_id:
        statement = statement.where(InventoryPurchase.provider_id == provider_id)
    if payment_status:
        statement = statement.where(InventoryPurchase.payment_status == payment_status)
    if document_type:
        statement = statement.where(InventoryPurchase.document_type == document_type)
    if purchase_type:
        statement = statement.where(InventoryPurchase.purchase_type == purchase_type)
    if expense_category:
        statement = statement.where(InventoryPurchase.expense_category == expense_category)
    if status:
        statement = statement.where(InventoryPurchase.status == status)

    vet_tz = dt.timezone(dt.timedelta(hours=-4))
    if start_date:
        try:
            s_date = datetime.strptime(start_date, "%Y-%m-%d").date()
            statement = statement.where(InventoryPurchase.invoice_date >= datetime.combine(s_date, dt.time.min, tzinfo=vet_tz))
        except ValueError:
            pass
    if end_date:
        try:
            e_date = datetime.strptime(end_date, "%Y-%m-%d").date()
            statement = statement.where(InventoryPurchase.invoice_date <= datetime.combine(e_date, dt.time.max, tzinfo=vet_tz))
        except ValueError:
            pass
    if query:
        statement = statement.join(Provider).where(
            (InventoryPurchase.invoice_number.contains(query))
            | (InventoryPurchase.control_number.contains(query))
            | (Provider.name.contains(query))
        )

    statement = statement.order_by(InventoryPurchase.invoice_date.desc(), InventoryPurchase.id.desc()).offset(skip).limit(limit)
    purchases_db = session.exec(statement).all()

    # Prefetch linked delivery notes for all returned invoices in one query
    invoice_ids = [p.id for p in purchases_db if p.id and p.document_type == "Factura"]
    notes_by_parent = {}
    if invoice_ids:
        child_notes = session.exec(
            select(InventoryPurchase)
            .where(InventoryPurchase.parent_invoice_id.in_(invoice_ids))
            .options(
                selectinload(InventoryPurchase.items).joinedload(InventoryMovement.product),
                selectinload(InventoryPurchase.items).joinedload(InventoryMovement.warehouse),
            )
            .order_by(InventoryPurchase.invoice_date.asc(), InventoryPurchase.id.asc())
        ).all()
        for cn in child_notes:
            notes_by_parent.setdefault(cn.parent_invoice_id, []).append(cn)

    results = []
    for p in purchases_db:
        p_read = inventory_schemas.PurchaseRead.model_validate(p)
        enriched_items = [_enrich_movement_item(it) for it in p.items]
        linked_list = []
        for cn in notes_by_parent.get(p.id, []):
            linked_list.append(
                inventory_schemas.LinkedDeliveryNoteRead(
                    id=cn.id,
                    invoice_number=cn.invoice_number,
                    invoice_date=cn.invoice_date,
                    total_amount=float(cn.total_amount or 0.0),
                    status=cn.status,
                    invoice_image_url=cn.invoice_image_url,
                    items_count=len(cn.items),
                )
            )
            for cn_item in cn.items:
                enriched_items.append(_enrich_movement_item(cn_item))
        p_read.linked_delivery_notes = linked_list
        p_read.items = enriched_items
        results.append(p_read)

    return results
