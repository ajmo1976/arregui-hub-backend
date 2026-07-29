from fastapi import APIRouter, Depends, HTTPException, status
from sqlmodel import Session, select
from typing import List, Any
from ...db import get_session
from ...models.user_models import User, Role
from ...schemas.user_schemas import (
    UserRead, UserCreate, UserUpdate, 
    RoleRead, RoleCreate, RoleUpdate
)
from ...core.security import get_password_hash
from .auth import get_current_user

router = APIRouter()

@router.get("/", response_model=List[UserRead])
def get_users(
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user)
) -> Any:
    """
    Retrieve users.
    """
    if not current_user.is_superuser:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized")
    # Use select(User) and handle relationships carefully
    statement = select(User)
    users = session.exec(statement).all()
    
    results = []
    for u in users:
        # Very defensive mapping
        try:
            r_name = "BASICO"
            a_modules = []
            if u.role:
                r_name = u.role.name or "BASICO"
                a_modules = u.role.modules if u.role.modules else []
            
            f_name = u.first_name or ""
            l_name = u.last_name or ""
            
            results.append({
                "id": u.id,
                "email": u.email,
                "first_name": f_name,
                "last_name": l_name,
                "full_name": f"{f_name} {l_name}".strip() or u.email,
                "phone": u.phone or "",
                "address": u.address or "",
                "is_active": bool(u.is_active),
                "is_superuser": bool(u.is_superuser),
                "receive_service_emails": bool(getattr(u, 'receive_service_emails', True)),
                "role_id": u.role_id,
                "role_name": r_name,
                "allowed_modules": a_modules
            })
        except Exception as e:
            print(f"Error processing user {u.id}: {e}")
            continue
    return results

@router.post("/", response_model=UserRead)
def create_user(
    *,
    session: Session = Depends(get_session),
    user_in: UserCreate,
    current_user: User = Depends(get_current_user)
) -> Any:
    """
    Create new user.
    """
    if not current_user.is_superuser:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized")
    user = session.exec(select(User).where(User.email == user_in.email)).first()
    if user:
        raise HTTPException(
            status_code=400,
            detail="The user with this username already exists in the system.",
        )
    
    # Fetch the role to check its name
    is_admin_role = False
    if user_in.role_id:
        role = session.get(Role, user_in.role_id)
        if role and role.name == "Admin":
            is_admin_role = True

    db_obj = User(
        email=user_in.email,
        first_name=user_in.first_name,
        last_name=user_in.last_name,
        full_name=f"{user_in.first_name} {user_in.last_name}",
        hashed_password=get_password_hash(user_in.password),
        phone=user_in.phone,
        address=user_in.address,
        is_active=user_in.is_active,
        is_superuser=user_in.is_superuser or is_admin_role,
        role_id=user_in.role_id,
        receive_service_emails=getattr(user_in, 'receive_service_emails', True)
    )
    session.add(db_obj)
    session.commit()
    session.refresh(db_obj)
    
    role_name = db_obj.role.name if db_obj.role else "BASICO"
    return {
        **db_obj.model_dump(),
        "full_name": f"{db_obj.first_name} {db_obj.last_name}",
        "role_name": role_name,
        "allowed_modules": db_obj.role.modules if db_obj.role else []
    }

@router.put("/{user_id}", response_model=UserRead)
def update_user(
    *,
    session: Session = Depends(get_session),
    user_id: int,
    user_in: UserUpdate,
    current_user: User = Depends(get_current_user)
) -> Any:
    """
    Update a user.
    """
    if not current_user.is_superuser:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized")
    db_obj = session.get(User, user_id)
    if not db_obj:
        raise HTTPException(status_code=404, detail="User not found")
    
    update_data = user_in.model_dump(exclude_unset=True)
    if "password" in update_data:
        if update_data["password"]:
            hashed_password = get_password_hash(update_data["password"])
            db_obj.hashed_password = hashed_password
        del update_data["password"]
    
    for field, value in update_data.items():
        setattr(db_obj, field, value)
    
    # Auto-adjust is_superuser status based on role name
    if db_obj.role_id:
        role = session.get(Role, db_obj.role_id)
        if role and role.name == "Admin":
            db_obj.is_superuser = True
        else:
            db_obj.is_superuser = False
    
    db_obj.full_name = f"{db_obj.first_name} {db_obj.last_name}"
    session.add(db_obj)
    session.commit()
    session.refresh(db_obj)

    role_name = db_obj.role.name if db_obj.role else "BASICO"
    return {
        **db_obj.model_dump(),
        "full_name": db_obj.full_name,
        "role_name": role_name,
        "allowed_modules": db_obj.role.modules if db_obj.role else []
    }

@router.get("/roles", response_model=List[RoleRead])
def get_roles(
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user)
) -> Any:
    """
    Retrieve roles.
    """
    if not current_user.is_superuser:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized")
    roles = session.exec(select(Role)).all()
    results = []
    for r in roles:
        results.append({
            "id": r.id,
            "name": r.name,
            "description": r.description or "",
            "modules": r.modules if r.modules else [],
            "is_active": r.is_active
        })
    return results

@router.post("/roles", response_model=RoleRead)
def create_role(
    *,
    session: Session = Depends(get_session),
    role_in: RoleCreate,
    current_user: User = Depends(get_current_user)
) -> Any:
    """
    Create a new role.
    """
    if not current_user.is_superuser:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized")
    existing = session.exec(select(Role).where(Role.name == role_in.name)).first()
    if existing:
        raise HTTPException(status_code=400, detail="Role name already exists")

    db_obj = Role(**role_in.model_dump())
    session.add(db_obj)
    session.commit()
    session.refresh(db_obj)
    return db_obj

@router.put("/roles/{role_id}", response_model=RoleRead)
def update_role(
    *,
    session: Session = Depends(get_session),
    role_id: int,
    role_in: RoleUpdate,
    current_user: User = Depends(get_current_user)
) -> Any:
    """
    Update a role.
    """
    if not current_user.is_superuser:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized")
    db_obj = session.get(Role, role_id)
    if not db_obj:
        raise HTTPException(status_code=404, detail="Role not found")

    update_data = role_in.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        setattr(db_obj, field, value)

    session.add(db_obj)
    session.commit()
    session.refresh(db_obj)
    return db_obj

@router.delete("/roles/{role_id}")
def delete_role(
    *,
    session: Session = Depends(get_session),
    role_id: int,
    current_user: User = Depends(get_current_user)
) -> Any:
    """
    Delete a role.
    """
    if not current_user.is_superuser:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized")
    db_obj = session.get(Role, role_id)
    if not db_obj:
        raise HTTPException(status_code=404, detail="Role not found")

    # Check if any users are assigned to this role
    users_with_role = session.exec(select(User).where(User.role_id == role_id)).first()
    if users_with_role:
        raise HTTPException(
            status_code=400,
            detail="Cannot delete role: linked to existing users. Reassign users first."
        )

    session.delete(db_obj)
    session.commit()
    return {"status": "success", "message": "Role deleted"}
