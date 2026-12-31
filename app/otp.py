"""OTP generation, storage, verification and email delivery (SMTP only)."""

import hashlib
import logging
import secrets
import smtplib
from datetime import timedelta
from email.message import EmailMessage

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from .config import get_settings
from .errors import AppError, invalid
from .models import OtpSession, User, utcnow

log = logging.getLogger("hiredesk.otp")

OTP_LENGTH = 6
OTP_EXPIRY_MINUTES = 5
MAX_ATTEMPTS = 3
COOLDOWN_SECONDS = 60


def _hash(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def _generate_code() -> str:
    return "".join(str(secrets.randbelow(10)) for _ in range(OTP_LENGTH))


def _smtp_connect():
    """Open an authenticated SMTP connection.

    Port 465 uses implicit SSL; any other port (587, 2525) uses STARTTLS.
    On Render's free tier use a relay that listens on 2525 (e.g. Brevo).
    """
    settings = get_settings()
    host, port = settings.smtp_host, int(settings.smtp_port)
    log.info("Connecting to SMTP %s:%s", host, port)

    if port == 465:
        smtp = smtplib.SMTP_SSL(host, port, timeout=15)
        smtp.ehlo()
    else:
        smtp = smtplib.SMTP(host, port, timeout=15)
        smtp.ehlo()
        smtp.starttls()
        smtp.ehlo()

    if settings.smtp_user:
        smtp.login(settings.smtp_user, settings.smtp_password)
    return smtp


def _send_mail(to_email: str, subject: str, body: str) -> None:
    settings = get_settings()
    mail = EmailMessage()
    mail["From"] = settings.smtp_from
    mail["To"] = to_email
    mail["Subject"] = subject
    mail.set_content(body)
    with _smtp_connect() as smtp:
        smtp.send_message(mail)


def _send_otp_email(to_email: str, to_name: str, code: str) -> None:
    settings = get_settings()
    if not settings.smtp_host:
        log.warning("SMTP not configured — OTP for %s: %s", to_email, code)
        return
    body = (
        f"Hi {to_name},\n\n"
        f"Your one-time verification code is: {code}\n\n"
        f"This code expires in {OTP_EXPIRY_MINUTES} minutes.\n"
        "If you didn't request this, please ignore this email.\n\n"
        "— HireDesk"
    )
    try:
        _send_mail(to_email, "HireDesk - Your verification code", body)
    except (OSError, smtplib.SMTPException):
        log.exception("Failed to send OTP email to %s", to_email)
        raise AppError(503, "Could not send the verification code.", "Check your email settings or try again shortly.")


def _send_credentials_email(to_email: str, to_name: str, temp_password: str) -> None:
    settings = get_settings()
    if not settings.smtp_host:
        log.warning("SMTP not configured — temp password for %s: %s", to_email, temp_password)
        return
    body = (
        f"Hi {to_name},\n\n"
        "Your HireDesk account has been created by an administrator.\n\n"
        f"Email: {to_email}\n"
        f"Temporary password: {temp_password}\n\n"
        "Please sign in and you'll be asked to set a new password after OTP verification.\n\n"
        "— HireDesk"
    )
    try:
        _send_mail(to_email, "HireDesk - Your account has been created", body)
    except (OSError, smtplib.SMTPException):
        log.exception("Failed to send credentials email to %s", to_email)
        raise AppError(503, "Account created but could not send the email.", "Share the credentials manually.")


def create_otp(db: Session, user: User) -> tuple[str, str | None]:
    """Generate OTP, store it, send via email, and return (session_token, plaintext_code_or_None).

    When SMTP is not configured the plaintext code is returned so the caller
    can surface it to the frontend (dev / demo convenience).
    """
    now = utcnow()
    recent = db.scalar(select(OtpSession).where(
        OtpSession.user_id == user.id,
        OtpSession.created_at > now - timedelta(seconds=COOLDOWN_SECONDS),
        OtpSession.verified.is_(False),
    ))
    if recent:
        raise AppError(429, "A code was already sent.", f"Check your email or wait {COOLDOWN_SECONDS} seconds to resend.")

    db.execute(delete(OtpSession).where(OtpSession.user_id == user.id, OtpSession.verified.is_(False)))

    code = _generate_code()
    session_token = secrets.token_hex(32)
    session = OtpSession(
        user_id=user.id,
        session_token=session_token,
        code_hash=_hash(code),
        expires_at=now + timedelta(minutes=OTP_EXPIRY_MINUTES),
    )
    db.add(session)
    db.commit()

    smtp_configured = bool(get_settings().smtp_host)
    _send_otp_email(user.email, user.name, code)
    return session_token, None if smtp_configured else code


def verify_otp(db: Session, session_token: str, code: str) -> OtpSession:
    """Verify the OTP code for the given session token."""
    session = db.scalar(select(OtpSession).where(OtpSession.session_token == session_token))
    if not session:
        raise invalid("Invalid or expired session.", "Start the sign-in process again.")

    now = utcnow()
    if now > session.expires_at:
        db.delete(session)
        db.commit()
        raise invalid("This code has expired.", "Sign in again to get a new code.")

    if session.verified:
        raise invalid("This code was already used.", "Sign in again to get a new code.")

    if session.attempts >= MAX_ATTEMPTS:
        db.delete(session)
        db.commit()
        raise invalid("Too many failed attempts.", "Sign in again to get a new code.")

    if _hash(code) != session.code_hash:
        session.attempts += 1
        db.commit()
        remaining = MAX_ATTEMPTS - session.attempts
        if remaining <= 0:
            db.delete(session)
            db.commit()
            raise invalid("Too many failed attempts.", "Sign in again to get a new code.")
        raise invalid(f"Incorrect code. {remaining} attempt(s) remaining.", "Check your email and try again.")

    session.verified = True
    db.commit()
    return session


def cleanup_expired(db: Session) -> int:
    result = db.execute(delete(OtpSession).where(OtpSession.expires_at < utcnow()))
    return result.rowcount
