"""Real authentication: signup, login with password + OTP, admin user creation."""

import secrets

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import otp, serialize
from ..audit import record
from ..config import get_settings
from ..db import get_db
from ..errors import AppError, conflict, forbidden, invalid
from ..models import User
from ..security import can, current_user, hash_password, issue_token, verify_password

router = APIRouter()

VALID_ROLES = {"employee", "manager", "hr_officer", "payroll_officer"}
ADMIN_CREATABLE_ROLES = {"manager", "hr_officer", "payroll_officer"}
DEPARTMENTS = ["HR Operations", "Payroll", "Finance", "IT", "Legal", "Engineering", "Sales", "Marketing"]


class SignUpBody(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    email: str = Field(min_length=5, max_length=200)
    password: str = Field(min_length=8, max_length=128)
    emp_id: str = Field(min_length=1, max_length=40)
    department: str = Field(min_length=1, max_length=60)
    country: str = Field(default="India", max_length=60)
    role: str = Field(default="employee", max_length=30)


class LoginBody(BaseModel):
    email: str = Field(min_length=1, max_length=200)
    password: str = Field(min_length=1, max_length=128)


class VerifyOtpBody(BaseModel):
    session_token: str
    code: str = Field(min_length=6, max_length=6, pattern=r"^\d{6}$")


class ResendOtpBody(BaseModel):
    session_token: str


class SetPasswordBody(BaseModel):
    new_password: str = Field(min_length=8, max_length=128)


class AdminCreateUserBody(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    email: str = Field(min_length=5, max_length=200)
    role: str = Field(min_length=1, max_length=30)
    department: str = Field(min_length=1, max_length=60)
    country: str = Field(default="India", max_length=60)


@router.post("/auth/signup", status_code=201)
def signup(body: SignUpBody, db: Session = Depends(get_db)):
    if get_settings().auth_mode not in ("real",):
        raise forbidden("Self-registration is not enabled.")
    email = body.email.strip().lower()
    if db.scalar(select(User.id).where(User.email == email)):
        raise conflict("An account with this email already exists.", "Sign in instead.")
    if db.scalar(select(User.id).where(User.emp_id == body.emp_id.strip())):
        raise conflict("This employee ID is already registered.", "Check your ID or contact HR.")

    role = body.role.strip().lower() if body.role else "employee"
    if role not in VALID_ROLES:
        raise invalid(f"Invalid role. Choose from: {', '.join(sorted(VALID_ROLES))}.")

    user = User(
        email=email,
        name=body.name.strip(),
        role=role,
        department=body.department.strip(),
        country=body.country.strip(),
        password_hash=hash_password(body.password),
        emp_id=body.emp_id.strip(),
        must_change_password=False,
        email_verified=False,
    )
    db.add(user)
    db.commit()
    record(db, email, "signup", "auth", user.id, f"{role} self-registration")
    db.commit()
    return {"message": "Account created. Sign in to continue.", "email": email}


@router.post("/auth/login")
def login(body: LoginBody, db: Session = Depends(get_db)):
    if get_settings().auth_mode not in ("real",):
        raise forbidden("Password login is not enabled.")
    email = body.email.strip().lower()
    user = db.scalar(select(User).where(User.email == email, User.active))
    if not user or not user.password_hash:
        raise invalid("Invalid email or password.", "Check your credentials and try again.")
    if not verify_password(body.password, user.password_hash):
        raise invalid("Invalid email or password.", "Check your credentials and try again.")

    session_token, plaintext_code = otp.create_otp(db, user)
    resp: dict = {"otp_session_id": session_token, "email": user.email}
    if plaintext_code:
        resp["otp_code"] = plaintext_code
    return resp


@router.post("/auth/verify-otp")
def verify_otp_endpoint(body: VerifyOtpBody, db: Session = Depends(get_db)):
    session = otp.verify_otp(db, body.session_token, body.code)
    user = db.get(User, session.user_id)
    if not user or not user.active:
        raise invalid("Account not found or inactive.")

    user.email_verified = True
    db.commit()

    token = issue_token(user)
    record(db, user.email, "otp_verified", "auth", user.id, "OTP verification successful")
    db.commit()

    return {
        "access_token": token,
        "user": serialize.user_full(db, user),
        "must_change_password": user.must_change_password,
    }


@router.post("/auth/resend-otp")
def resend_otp(body: ResendOtpBody, db: Session = Depends(get_db)):
    from ..models import OtpSession
    session = db.scalar(select(OtpSession).where(OtpSession.session_token == body.session_token))
    if not session:
        raise invalid("Invalid session.", "Start the sign-in process again.")
    user = db.get(User, session.user_id)
    if not user:
        raise invalid("Account not found.")

    db.delete(session)
    db.commit()

    new_token, plaintext_code = otp.create_otp(db, user)
    resp: dict = {"otp_session_id": new_token, "email": user.email}
    if plaintext_code:
        resp["otp_code"] = plaintext_code
    return resp


@router.post("/auth/set-password")
def set_password(body: SetPasswordBody, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not user.must_change_password:
        raise invalid("Your password does not need to be changed.")
    user.password_hash = hash_password(body.new_password)
    user.must_change_password = False
    db.commit()
    record(db, user.email, "password_changed", "auth", user.id, "Password set after first login")
    db.commit()

    token = issue_token(user)
    return {"access_token": token, "user": serialize.user_full(db, user)}


@router.post("/auth/admin/create-user", status_code=201)
def admin_create_user(body: AdminCreateUserBody, admin: User = Depends(current_user), db: Session = Depends(get_db)):
    if admin.role != "admin":
        raise forbidden("Only administrators can create accounts.")
    if body.role not in ADMIN_CREATABLE_ROLES:
        raise invalid(f"Invalid role. Choose from: {', '.join(sorted(ADMIN_CREATABLE_ROLES))}.")
    email = body.email.strip().lower()
    if db.scalar(select(User.id).where(User.email == email)):
        raise conflict("An account with this email already exists.")

    temp_password = secrets.token_urlsafe(12)
    user = User(
        email=email,
        name=body.name.strip(),
        role=body.role,
        department=body.department.strip(),
        country=body.country.strip(),
        password_hash=hash_password(temp_password),
        must_change_password=True,
        email_verified=False,
    )
    db.add(user)
    db.commit()

    record(db, admin.email, "create_user", "auth", user.id,
           f"Created {body.role} account for {email}", approved_by=admin.email)
    db.commit()

    otp._send_credentials_email(email, body.name.strip(), temp_password)

    return {
        "message": f"Account created for {body.name.strip()}. Credentials sent to {email}.",
        "user": serialize.user_lite(user),
    }
