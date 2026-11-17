"""Small auth/crypto helpers shared by the REST and command servers."""

from __future__ import annotations

import hashlib
import secrets

# Same constant the vendor app uses for the login/register form signature.
SIGN_SALT = "EKDB_ni&Hb&Zt&zz^7qn9"
PASSWORD_SALT = "aiwit-local-backend"


def md5_hex(value: str) -> str:
    return hashlib.md5(value.encode("utf-8")).hexdigest()


def login_sign(username: str, password: str) -> str:
    return md5_hex(f"{username}/{password}{SIGN_SALT}")


def hash_password(password: str) -> str:
    return hashlib.sha256(f"{PASSWORD_SALT}{password}".encode("utf-8")).hexdigest()


def new_session_token() -> str:
    return secrets.token_urlsafe(32)


def new_pairing_key() -> str:
    # The camera QR field is short; 8 URL-safe chars match the vendor format.
    return secrets.token_urlsafe(6)[:8]


def new_pk() -> str:
    return secrets.token_urlsafe(6)[:8]


def constant_time_equal(a: str, b: str) -> bool:
    return secrets.compare_digest(a, b)
