from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from app.api.deps import CurrentUser, client_ip
from app.core import ratelimit
from app.core.config import get_settings
from app.core.security import create_access_token, hash_password, verify_password
from app.db.models import User
from app.db.session import SessionDep
from app.schemas import MAX_PASSWORD_LENGTH, Token, UserCreate, UserOut

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/register", response_model=UserOut, status_code=status.HTTP_201_CREATED)
async def register(body: UserCreate, session: SessionDep, request: Request) -> User:
    limit = get_settings().rate_limit_auth_per_minute
    await ratelimit.hit("register", client_ip(request), limit)
    # Argon2 is deliberately slow; keep it off the event loop.
    password_hash = await run_in_threadpool(hash_password, body.password)
    user = User(email=body.email, password_hash=password_hash)
    session.add(user)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "Email is already registered") from None
    await session.refresh(user)
    return user


@router.post("/login", response_model=Token)
async def login(
    form: Annotated[OAuth2PasswordRequestForm, Depends()], session: SessionDep, request: Request
) -> Token:
    """OAuth2 password flow: send `username` (the email) and `password` as form fields."""
    # Limit both per IP and per account, so one IP can't spray many accounts and many
    # IPs can't hammer one account.
    limit = get_settings().rate_limit_auth_per_minute
    await ratelimit.hit("login-ip", client_ip(request), limit)
    await ratelimit.hit("login-account", form.username.lower(), limit)
    user = await session.scalar(select(User).where(User.email == form.username.lower()))
    stored_hash = user.password_hash if user else None
    # No account can have a password over the registration limit, so don't spend Argon2
    # time on one (a megabyte-long password would be a cheap way to burn server CPU).
    too_long = len(form.password) > MAX_PASSWORD_LENGTH
    if too_long or not await run_in_threadpool(verify_password, form.password, stored_hash):
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    token, expires_in = create_access_token(user.id)
    return Token(access_token=token, expires_in=expires_in)


@router.get("/me", response_model=UserOut)
async def me(user: CurrentUser) -> User:
    return user
