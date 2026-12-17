import bcrypt
DUMMY_HASH = "$2b$12$rpgM7bX6TxVn/E0rNQj7ZOJ0DD6KVAGa20LMuKHklfurXDcsfAxKm"
def get_password_hash(password: str) -> str:
    """
    Hashes a plain text password using bcrypt.
    Blueprint §4.4 & §10.1: bcrypt cost factor must be >= 12.
    """
    # gensalt(rounds=12) ensures the computational cost is high enough 
    # to resist GPU brute-forcing, while remaining viable for a 1-vCPU container.
    salt = bcrypt.gensalt(rounds=12)
    return bcrypt.hashpw(password.encode("utf-8"), salt).decode("utf-8")

def verify_password(plain_password: str, hashed_password: str) -> bool:
    """
    Verifies a plain text password against a stored bcrypt hash.
    """
    return bcrypt.checkpw(
        plain_password.encode("utf-8"), 
        hashed_password.encode("utf-8")
    )
