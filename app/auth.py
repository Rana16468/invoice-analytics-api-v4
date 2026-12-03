import jwt
from bson import ObjectId
from fastapi import Header, HTTPException

from .config import settings

_CLAIMS = ("id", "userId", "user_id", "_id", "sub")


async def current_user_id(authorization: str | None = Header(default=None)) -> ObjectId:
    """Decode the JWT and return the user's ObjectId. Every query is scoped by this id."""
    if authorization is None or not authorization.strip():
        raise HTTPException(401, "Missing authorization token")
    token = authorization.strip()
    if token[:7].lower() == "bearer ":
        token = token[7:].strip()
    try:
        payload = jwt.decode(
            token,
            settings.jwt_access_secret,
            algorithms=["HS256", "HS384", "HS512"],
        )
    except jwt.ExpiredSignatureError:
        raise HTTPException(401, "Token expired")
    except jwt.InvalidTokenError:
        raise HTTPException(401, "Invalid token")

    claims = (settings.jwt_user_claim,) if settings.jwt_user_claim else _CLAIMS
    raw = next((payload[c] for c in claims if payload.get(c)), None)
    if raw is None or not ObjectId.is_valid(str(raw)):
        raise HTTPException(401, "Token does not contain a valid user id")
    return ObjectId(str(raw))
