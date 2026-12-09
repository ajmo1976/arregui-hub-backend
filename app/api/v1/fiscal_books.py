from datetime import date
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from sqlmodel import Session

from .auth import get_current_user
from ...db import get_session
from ...models.user_models import User
from ...services.fiscal_books_service import (
    build_fiscal_book_pdf,
    build_fiscal_book_xlsx,
    compute_purchases_book,
    compute_sales_book,
)

router = APIRouter()


def _validate_period(start_date: date, end_date: date):
    if end_date < start_date:
        raise HTTPException(
            status_code=400,
            detail="La fecha final no puede ser anterior a la fecha inicial.",
        )


def _period_slug(start_date: date, end_date: date) -> str:
    return f"{start_date.strftime('%Y%m%d')}_{end_date.strftime('%Y%m%d')}"


# ---------------------------------------------------------------------------
# LIBRO DE VENTAS (Providencia SNAT/2011/0071)
# ---------------------------------------------------------------------------

@router.get("/sales")
def get_sales_fiscal_book(
    start_date: date = Query(..., description="Fecha inicio YYYY-MM-DD"),
    end_date: date = Query(..., description="Fecha fin YYYY-MM-DD"),
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    _validate_period(start_date, end_date)
    return compute_sales_book(session, start_date, end_date)


@router.get("/sales/pdf")
def export_sales_fiscal_book_pdf(
    start_date: date = Query(...),
    end_date: date = Query(...),
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    _validate_period(start_date, end_date)
    data = compute_sales_book(session, start_date, end_date)
    pdf_bytes = build_fiscal_book_pdf(data)
    filename = f"Libro_Ventas_SENIAT_{_period_slug(start_date, end_date)}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/sales/xlsx")
def export_sales_fiscal_book_xlsx(
    start_date: date = Query(...),
    end_date: date = Query(...),
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    _validate_period(start_date, end_date)
    data = compute_sales_book(session, start_date, end_date)
    xlsx_bytes = build_fiscal_book_xlsx(data)
    filename = f"Libro_Ventas_SENIAT_{_period_slug(start_date, end_date)}.xlsx"
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


# ---------------------------------------------------------------------------
# LIBRO DE COMPRAS (SENIAT)
# ---------------------------------------------------------------------------

@router.get("/purchases")
def get_purchases_fiscal_book(
    start_date: date = Query(..., description="Fecha inicio YYYY-MM-DD"),
    end_date: date = Query(..., description="Fecha fin YYYY-MM-DD"),
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    _validate_period(start_date, end_date)
    return compute_purchases_book(session, start_date, end_date)


@router.get("/purchases/pdf")
def export_purchases_fiscal_book_pdf(
    start_date: date = Query(...),
    end_date: date = Query(...),
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    _validate_period(start_date, end_date)
    data = compute_purchases_book(session, start_date, end_date)
    pdf_bytes = build_fiscal_book_pdf(data)
    filename = f"Libro_Compras_SENIAT_{_period_slug(start_date, end_date)}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/purchases/xlsx")
def export_purchases_fiscal_book_xlsx(
    start_date: date = Query(...),
    end_date: date = Query(...),
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    _validate_period(start_date, end_date)
    data = compute_purchases_book(session, start_date, end_date)
    xlsx_bytes = build_fiscal_book_xlsx(data)
    filename = f"Libro_Compras_SENIAT_{_period_slug(start_date, end_date)}.xlsx"
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )
