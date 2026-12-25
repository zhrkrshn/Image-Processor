from typing import Annotated

from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer

from app.core.security import InvalidTokenError, decode_access_token
from app.db.models import User
from app.db.session import SessionDep

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/login")

_unauthorized = HTTPException(
    status_code=status.HTTP_401_UNAUTHORIZED,
    detail="Invalid or expired token",
    headers={"WWW-Authenticate": "Bearer"},
)


async def get_current_user(
    token: Annotated[str, Depends(oauth2_scheme)], session: SessionDep
) -> User:
    try:
        user_id = decode_access_token(token)
    except InvalidTokenError:
        raise _unauthorized from None
    user = await session.get(User, user_id)
    if user is None:  # account deleted after the token was issued
        raise _unauthorized
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]
