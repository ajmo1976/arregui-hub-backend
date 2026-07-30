from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import OAuth2PasswordRequestForm, OAuth2PasswordBearer
from sqlmodel import Session, select
from typing import Any, Optional, List
from jose import jwt, JWTError
from pydantic import ValidationError
from ...db import get_session
from ...models.user_models import User, Role
from ...core import security
from ...core.config import settings
from ...schemas.user_schemas import Token, UserRead, TokenData, UserCreate
from ...models.base_models import AuditLog, ActionType
from fastapi import Request, BackgroundTasks

from google.oauth2 import id_token
from google.auth.transport import requests as google_requests
from ...core.security import get_password_hash
import time
import logging

logger = logging.getLogger(__name__)

# Rate limiting for Brute Force protection
MAX_LOGIN_ATTEMPTS = 5
LOCKOUT_SECONDS = 900  # 15 minutes
failed_login_attempts = {} # ip: (count, lockout_until)

router = APIRouter()

reusable_oauth2 = OAuth2PasswordBearer(
    tokenUrl=f"{settings.API_V1_STR}/auth/login"
)

def get_current_user(
    session: Session = Depends(get_session),
    token: str = Depends(reusable_oauth2)
) -> User:
    try:
        payload = jwt.decode(
            token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM]
        )
        user_id = payload.get("sub")
        if not user_id:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED, 
                detail="Invalid token"
            )
    except (JWTError, ValidationError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    user = session.get(User, int(user_id))
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return user

@router.post("/register", response_model=UserRead)
def register(
    *,
    session: Session = Depends(get_session),
    user_in: UserCreate,
) -> Any:
    """
    Register a new user (Native).
    """
    user = session.exec(select(User).where(User.email == user_in.email)).first()
    if user:
        raise HTTPException(
            status_code=400,
            detail="The user with this email already exists.",
        )
    
    # Get BASICO role from DB
    basic_role = session.exec(select(Role).where(Role.name == "Básico")).first()
    if not basic_role:
        # Fallback to BASICO if Básico doesn't exist
        basic_role = session.exec(select(Role).where(Role.name == "BASICO")).first()
    
    if not basic_role:
        raise HTTPException(status_code=500, detail="Default role 'Básico' or 'BASICO' not configured in database")
    
    role_id = basic_role.id

    db_obj = User(
        email=user_in.email,
        first_name=user_in.first_name,
        last_name=user_in.last_name,
        full_name=f"{user_in.first_name} {user_in.last_name}",
        hashed_password=get_password_hash(user_in.password),
        is_active=True,
        role_id=role_id
    )
    session.add(db_obj)
    session.commit()
    session.refresh(db_obj)
    
    return {
        "id": db_obj.id,
        "email": db_obj.email,
        "first_name": db_obj.first_name,
        "last_name": db_obj.last_name,
        "full_name": db_obj.full_name,
        "is_active": db_obj.is_active,
        "is_superuser": db_obj.is_superuser,
        "role_id": db_obj.role_id,
        "role_name": "BASICO",
        "allowed_modules": db_obj.role.modules if db_obj.role else []
    }

@router.post("/login", response_model=Token)
def login(
    request: Request,
    background_tasks: BackgroundTasks,
    session: Session = Depends(get_session),
    form_data: OAuth2PasswordRequestForm = Depends()
) -> Any:
    """
    OAuth2 compatible token login.
    """
    client_ip = request.client.host if request.client else "unknown"
    now = time.time()
    
    # 1. Check if IP is currently locked out
    if client_ip in failed_login_attempts:
        attempts, lockout_until = failed_login_attempts[client_ip]
        if now < lockout_until:
            minutes_left = int((lockout_until - now) / 60) + 1
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Demasiados intentos fallidos. Bloqueo temporal activo. Intente en {minutes_left} minutos."
            )
        elif now >= lockout_until and attempts >= MAX_LOGIN_ATTEMPTS:
            # Lockout expired, reset for this check
            failed_login_attempts[client_ip] = (0, 0)

    user = session.exec(select(User).where(User.email == form_data.username)).first()
    
    def log_auth(action: ActionType, u_id: Optional[int] = None, error: Optional[str] = None):
        log = AuditLog(
            action=action,
            user_id=u_id,
            ip_address=client_ip,
            path=request.url.path,
            method=request.method,
            error_message=error,
            status_code=400 if error else 200
        )
        # Using a new session for background task to avoid closed session issues
        with Session(session.bind) as new_session:
            new_session.add(log)
            new_session.commit()

    if not user or not user.hashed_password or not security.verify_password(form_data.password, user.hashed_password):
        # 2. Record Failure
        attempts, _ = failed_login_attempts.get(client_ip, (0, 0))
        attempts += 1
        lockout = 0
        if attempts >= MAX_LOGIN_ATTEMPTS:
            lockout = now + LOCKOUT_SECONDS
        failed_login_attempts[client_ip] = (attempts, lockout)

        background_tasks.add_task(log_auth, ActionType.ERROR, None, f"Login failed: Invalid credentials (Attempt {attempts}/{MAX_LOGIN_ATTEMPTS})")
        
        error_msg = "Incorrect email or password"
        if attempts >= MAX_LOGIN_ATTEMPTS:
            error_msg = f"Demasiados intentos. Bloqueo activado por 15 minutos."
            
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=error_msg,
        )
    elif not user.is_active:
        background_tasks.add_task(log_auth, ActionType.ERROR, user.id, "Login failed: Inactive user")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Inactive user",
        )
    
    # 3. Record Success (Clear attempts)
    if client_ip in failed_login_attempts:
        del failed_login_attempts[client_ip]

    background_tasks.add_task(log_auth, ActionType.LOGIN, user.id)
    access_token_expires = security.timedelta(minutes=security.settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    return {
        "access_token": security.create_access_token(
            user.id, expires_delta=access_token_expires
        ),
        "token_type": "bearer",
    }

@router.post("/google", response_model=Token)
def google_login(
    *,
    session: Session = Depends(get_session),
    token_in: dict
) -> Any:
    """
    Google OAuth login. Creates user if not exists.
    """
    token = token_in.get("credential")
    if not token:
        raise HTTPException(status_code=400, detail="Missing Google credential")
        
    try:
        idinfo = id_token.verify_oauth2_token(
            token, google_requests.Request(), 
            settings.GOOGLE_CLIENT_ID,
            clock_skew_in_seconds=10
        )
        
        email = idinfo['email']
        google_id = idinfo['sub']
        first_name = idinfo.get('given_name', '')
        last_name = idinfo.get('family_name', '')
        
        user = session.exec(select(User).where(User.email == email)).first()
        
        if not user:
            # Get BASICO role from DB
            basic_role = session.exec(select(Role).where(Role.name == "Básico")).first()
            if not basic_role:
                # Fallback to BASICO if Básico doesn't exist
                basic_role = session.exec(select(Role).where(Role.name == "BASICO")).first()
            
            if not basic_role:
                raise HTTPException(status_code=500, detail="Default role 'Básico' or 'BASICO' not configured in database")
            
            role_id = basic_role.id

            user = User(
                email=email,
                google_id=google_id,
                first_name=first_name,
                last_name=last_name,
                full_name=f"{first_name} {last_name}",
                is_active=True,
                role_id=role_id
            )
            session.add(user)
            session.commit()
            session.refresh(user)
        else:
            if not user.google_id:
                user.google_id = google_id
                session.add(user)
                session.commit()
                session.refresh(user)

        if not user.is_active:
            raise HTTPException(status_code=400, detail="Inactive user")

        access_token_expires = security.timedelta(minutes=security.settings.ACCESS_TOKEN_EXPIRE_MINUTES)
        return {
            "access_token": security.create_access_token(
                user.id, expires_delta=access_token_expires
            ),
            "token_type": "bearer",
        }
    except ValueError as e:
        logger.error(f"Google login validation error: {e}")
        import traceback
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=403, detail=f"Invalid Google token: {str(e)}")

@router.get("/me", response_model=UserRead)
def read_user_me(
    current_user: User = Depends(get_current_user)
) -> Any:
    """
    Get current user profile.
    """
    role_name = current_user.role.name if current_user.role else "Gral"
    allowed_modules = current_user.role.modules if (current_user.role and current_user.role.modules) else []
    
    return {
        "id": current_user.id,
        "email": current_user.email,
        "first_name": current_user.first_name or "",
        "last_name": current_user.last_name or "",
        "full_name": f"{current_user.first_name} {current_user.last_name}".strip() or current_user.email,
        "phone": current_user.phone,
        "address": current_user.address,
        "is_active": current_user.is_active,
        "is_superuser": current_user.is_superuser,
        "role_id": current_user.role_id,
        "role_name": role_name,
        "allowed_modules": allowed_modules
    }
