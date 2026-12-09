import os
import traceback
import json
from datetime import datetime
from fastapi import FastAPI, Depends, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import JSONResponse
from sqlmodel import Session
from .core.config import settings
from .db import init_db
from .models import user_models, inventory_models, restaurante_models, service_models, system_models, currency_models, receivables_models # Import all models to register with metadata

app = FastAPI(
    title=settings.PROJECT_NAME,
    openapi_url=f"{settings.API_V1_STR}/openapi.json"
)

# Set all CORS enabled origins
app.add_middleware(
    CORSMiddleware,
    allow_origins=[str(origin).rstrip("/") for origin in settings.BACKEND_CORS_ORIGINS],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition", "X-Missing-Attachments"],
)
app.add_middleware(GZipMiddleware, minimum_size=1024)

from .db import engine, AuditLog, ActionType

# --- Global Error Handler ---
@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    # Capture stack trace
    stack_trace = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    
    # Try to get request body (payload)
    payload = None
    try:
        body = await request.body()
        if body:
            payload = json.loads(body)
    except:
        pass

    # Log error to DB
    try:
        with Session(engine) as session:
            error_log = AuditLog(
                action=ActionType.ERROR,
                path=request.url.path,
                method=request.method,
                ip_address=request.client.host if request.client else None,
                status_code=500,
                error_message=str(exc),
                stack_trace=stack_trace,
                request_payload=payload,
                timestamp=datetime.utcnow()
            )
            session.add(error_log)
            session.commit()
            session.refresh(error_log)
            error_id = error_log.id
    except Exception as db_err:
        print(f"Failed to log error to DB: {db_err}")
        error_id = "N/A"

    return JSONResponse(
        status_code=500,
        content={
            "detail": "Ha ocurrido un error interno en el servidor.",
            "error_type": type(exc).__name__,
            "trace_id": error_id
        },
    )

# --- Middleware for Context ---
@app.middleware("http")
async def audit_context_middleware(request: Request, call_next):
    # Add context to request state so listeners can access it
    request.state.ip = request.client.host if request.client else None
    request.state.path = request.url.path
    
    response = await call_next(request)
    return response

# Ensure static dir exists
if not os.path.exists("static"):
    os.makedirs("static")

# Mount static for uploads
app.mount("/static", StaticFiles(directory="static"), name="static")

from .api.v1 import (
    inventory, auth, users, services, 
    system, operational, dashboard, 
    economy, whatsapp, receivables, fiscal_books
)
from .scheduler import setup_scheduler

@app.on_event("startup")
def on_startup():
    init_db()
    setup_scheduler()

@app.get("/")
def root():
    return {"message": "Arregui Hub API is running", "version": "1.0.0"}

# Include routers
app.include_router(auth.router, prefix=f"{settings.API_V1_STR}/auth", tags=["auth"])
app.include_router(inventory.router, prefix=f"{settings.API_V1_STR}/inventory", tags=["inventory"])
app.include_router(services.router, prefix=f"{settings.API_V1_STR}/services", tags=["services"])
app.include_router(users.router, prefix=f"{settings.API_V1_STR}/users", tags=["users"])
app.include_router(system.router, prefix=f"{settings.API_V1_STR}/system", tags=["system"])
app.include_router(operational.router, prefix=f"{settings.API_V1_STR}/operational", tags=["operational"])
app.include_router(dashboard.router, prefix=f"{settings.API_V1_STR}/dashboard", tags=["dashboard"])
app.include_router(economy.router, prefix=f"{settings.API_V1_STR}/economy", tags=["economy"])
app.include_router(whatsapp.router, prefix=f"{settings.API_V1_STR}/whatsapp", tags=["whatsapp"])
app.include_router(receivables.router, prefix=f"{settings.API_V1_STR}/receivables", tags=["receivables"])
app.include_router(fiscal_books.router, prefix=f"{settings.API_V1_STR}/fiscal-books", tags=["fiscal-books"])
