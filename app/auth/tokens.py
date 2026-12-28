import uuid
from datetime import datetime, timedelta, timezone
from jose import jwt, JWTError, ExpiredSignatureError

from app.core.config import settings

ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 15


def create_access_token(user_id: uuid.UUID) -> str:
    if user_id is None:
        raise ValueError("user_id cannot be None")
    
    payload = {
        "sub": str(user_id),  # JWT spec requires 'sub' to be a string
        "iat": datetime.now(timezone.utc),
        "exp": datetime.now(timezone.utc) + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES),
    }
    return jwt.encode(payload, settings.SECRET_KEY, algorithm=ALGORITHM)


def decode_access_token(token: str) -> dict:
    # Let ExpiredSignatureError and JWTError propagate naturally to the caller
    payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[ALGORITHM], options={"require_exp": True})
    
    if datetime.now(timezone.utc).timestamp() >= int(payload["exp"]):
        raise ExpiredSignatureError("Signature has expired.")

    if "sub" not in payload:
        raise ValueError("Token missing sub claim")
        
    return payload
