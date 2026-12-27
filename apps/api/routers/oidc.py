"""Sign-in through the instance's OpenID Connect provider (off unless configured)."""
import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import TypeAdapter, ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import settings
from ..database import get_db
from ..middleware.auth import get_current_user, get_optional_user
from ..middleware.rate_limit import rate_limit
from ..models.user import User, UserStatus
from ..schemas.auth import DisplayName, NewUserEmail, TokenResponse
from ..schemas.oidc import OidcCallback, OidcStartRequest, OidcStartResponse
from ..services import oidc_service, s3_service
from ..services.auth_service import get_email_owner, get_user_by_id
from ..services.avatar_keys import avatar_prefix, delete_own_avatar
from ..services.session_cookies import require_same_origin_for_web
from .auth import INVITE_NOT_ACCEPTED_DETAIL, _issue_tokens
from .users import AVATAR_CONTENT_TYPES, AVATAR_MAX_BYTES

logger = logging.getLogger(__name__)

# Coded, because the web app answers it with the way to connect, not as an error.
NOT_CONNECTED_DETAIL = {
    "code": "oidc_not_connected",
    "message": "Sign in once with your password or a code, then click Connect in your profile.",
}
NO_EMAIL_DETAIL = (
    "Your login has no usable email address, and an account here needs one. "
    "Add it at the sign-in provider, then try again."
)

_EMAIL = TypeAdapter(NewUserEmail)
_NAME = TypeAdapter(DisplayName)


def _require_configured() -> None:
    if not settings.oidc_enabled:
        raise HTTPException(status_code=404, detail="Single sign-on is not set up on this server.")


router = APIRouter(prefix="/auth/oidc", tags=["auth"], dependencies=[Depends(_require_configured)])


# A failed sign-in is never a 401 here: the web app takes that as a lapsed
# session, refreshes, and sends the request again with a code that only works
# once. A 401 means the caller's own session is over.


@router.post("/start", response_model=OidcStartResponse, dependencies=[Depends(rate_limit("oidc_start", 30, 60))])
def start(body: OidcStartRequest, current_user: User | None = Depends(get_optional_user)):
    """Anyone, to sign in; signed-in users, to connect their account."""
    if body.purpose == "login":
        url, ticket = oidc_service.start("login")
    elif current_user:
        url, ticket = oidc_service.start("connect", current_user.id)
    else:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    return OidcStartResponse(authorization_url=url, ticket=ticket)


@router.post("/login", response_model=TokenResponse, response_model_exclude_none=True, dependencies=[Depends(require_same_origin_for_web), Depends(rate_limit("oidc_login", 30, 60))])
def login(body: OidcCallback, request: Request, response: Response, db: Session = Depends(get_db)):
    """Sign in the account connected to this login. With OIDC_SIGNUP_GROUP, a
    login without one gets a new account or accepts its open invite."""
    identity, profile = oidc_service.redeem(body.ticket, body.state, body.code, "login")
    user = _connected_user(db, identity)
    if not user and settings.oidc_signup_group:
        user = _sign_up(db, identity, profile)
        if user:
            _adopt_picture(db, user, profile)
    if not user:
        raise HTTPException(status_code=403, detail=NOT_CONNECTED_DETAIL)
    if user.status == UserStatus.deactivated:
        raise HTTPException(status_code=403, detail="This account is deactivated. Please contact an admin.")
    # The same rule as verify_magic_code: a pending account whose email is
    # verified is a working one that an earlier release let in by code.
    if user.status == UserStatus.pending_invite and not user.email_verified:
        raise HTTPException(status_code=403, detail=INVITE_NOT_ACCEPTED_DETAIL)
    return _issue_tokens(request, response, user)


def _connected_user(db: Session, identity: tuple[str, str]) -> User | None:
    issuer, subject = identity
    return db.query(User).filter(
        User.oidc_issuer == issuer,
        User.oidc_subject == subject,
        User.deleted_at.is_(None),
    ).first()


def _sign_up(db: Session, identity: tuple[str, str], profile: dict) -> User | None:
    """The account this login gets with its first sign-in, or None where its
    address belongs to an account already. The provider may not have confirmed
    the address, so it never opens an account someone uses, or an admin's invite."""
    try:
        email = _EMAIL.validate_python(profile.get("email"))
    except ValidationError:
        raise HTTPException(status_code=403, detail=NO_EMAIL_DETAIL) from None
    issuer, subject = identity
    owner = get_email_owner(db, email)
    try:
        if owner is None:
            db.add(User(
                email=email, name=_display_name(profile, email),
                status=UserStatus.active, email_verified=True,
                oidc_issuer=issuer, oidc_subject=subject,
            ))
        else:
            # The conditions are part of the UPDATE, so of two logins that claim
            # one invite at the same moment only the first gets it.
            db.query(User).filter(
                User.id == owner.id,
                User.status == UserStatus.pending_invite,
                User.email_verified.is_(False),
                User.deleted_at.is_(None),
                User.is_superadmin.is_(False),
                User.oidc_subject.is_(None),
            ).update({
                "status": UserStatus.active, "email_verified": True,
                "invite_token": None, "invite_token_expires_at": None,
                "oidc_issuer": issuer, "oidc_subject": subject,
            })
        db.commit()
    except IntegrityError:
        # Another request was faster: with this login, which then has its
        # account, or with the address, which then is taken.
        db.rollback()
    return _connected_user(db, identity)


def _display_name(profile: dict, email: str) -> str:
    for claim in ("name", "preferred_username"):
        try:
            name = _NAME.validate_python(profile.get(claim))
        except ValidationError:
            continue
        if "\x00" not in name:  # which Postgres cannot store
            return name
    return email.partition("@")[0]


def _adopt_picture(db: Session, user: User, profile: dict) -> None:
    """Give an account without a picture the one from the provider. Only when it
    gets connected, or whoever removes theirs would find it back the next time.
    Nothing that goes wrong here stops the sign-in."""
    if user.avatar_url:
        return
    user_id = user.id
    # Hands the connection back to the pool while the picture travels.
    db.rollback()
    try:
        found = oidc_service.picture(profile, AVATAR_MAX_BYTES)
        if not found:
            return
        content, content_type = found
        key = f"{avatar_prefix(user_id)}{uuid.uuid4()}.{AVATAR_CONTENT_TYPES[content_type]}"
        s3_service.put_object(key, content, content_type=content_type, quick=True)
        adopted = db.query(User).filter(
            User.id == user_id, User.avatar_url.is_(None), User.deleted_at.is_(None),
        ).update({"avatar_url": key})
        db.commit()
    except Exception as exc:
        logger.warning("OIDC: could not take over a profile picture (%s)", type(exc).__name__)
        db.rollback()
        return
    if not adopted:
        delete_own_avatar(user_id, key)


@router.post("/connect", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(rate_limit("oidc_connect", 30, 60))])
def connect(body: OidcCallback, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Connect the signed-in account to this login."""
    user_id = current_user.id
    # Hands the connection back to the pool while the provider takes its time.
    db.rollback()
    identity, profile = oidc_service.redeem(body.ticket, body.state, body.code, "connect", user_id)
    # Read again: the account may have been deleted or deactivated meanwhile.
    user = get_user_by_id(db, user_id)
    if not user or user.status == UserStatus.deactivated:
        raise HTTPException(status_code=401, detail="User not found or deactivated")
    if user.oidc_connected and identity != (user.oidc_issuer, user.oidc_subject):
        raise HTTPException(status_code=409, detail="Your account is already connected to another login. Disconnect that one first.")
    user.oidc_issuer, user.oidc_subject = identity
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="This login is already connected to another account.") from None
    _adopt_picture(db, user, profile)


@router.post("/disconnect", status_code=status.HTTP_204_NO_CONTENT)
def disconnect(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Forget the login the signed-in account is connected to."""
    current_user.oidc_issuer = None
    current_user.oidc_subject = None
    db.commit()
