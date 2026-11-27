import base64
import hashlib
import hmac
import re
import secrets

HASH = re.compile(r"scrypt:([A-Za-z0-9_-]{22}):([A-Za-z0-9_-]{43})")


def encode(value):
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def decode(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def valid_password_hash(value):
    return HASH.fullmatch(value) is not None


def password_hash(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    key = hashlib.scrypt(
        password.encode(),
        salt=salt,
        n=2**15,
        r=8,
        p=1,
        dklen=32,
        maxmem=64 * 1024 * 1024,
    )
    return f"scrypt:{encode(salt)}:{encode(key)}"


def verify_password(password, value):
    match = HASH.fullmatch(value)
    if not match or len(password) > 512:
        return False
    return hmac.compare_digest(password_hash(password, decode(match[1])), value)
