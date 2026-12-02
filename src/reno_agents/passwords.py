"""Password hashing with stdlib scrypt. No new dependency.

Stored form: ``scrypt$<n>$<r>$<p>$<salt b64>$<hash b64>``, so the cost can be raised later
without breaking stored hashes. ``web.security`` re-exports these for the web layer; services
import them from here so the worker never loads the web stack.
"""

import base64
import hashlib
import hmac
import secrets
from functools import lru_cache

SCRYPT_N = 2**15
SCRYPT_R = 8
SCRYPT_P = 1
DKLEN = 64
SALT_BYTES = 16
MIN_CHARS = 12
MAX_CHARS = 256
# Upper bound on a stored cost we're willing to compute (twice today's cost, about 128 MiB):
# a corrupted row can't exhaust memory on every login.
_MAX_N = 2**16
_MAX_R = 8
_MAX_P = 2


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        dklen=DKLEN,
        maxmem=256 * n * r * p + 2**20,
    )


def check_password_rule(password: str) -> None:
    """Raise ``ValueError`` unless the password is 12 to 256 characters."""
    if not MIN_CHARS <= len(password) <= MAX_CHARS:
        raise ValueError(f"a password must be {MIN_CHARS} to {MAX_CHARS} characters")


def hash_password(password: str) -> str:
    """A fresh salted scrypt hash. Raises ``ValueError`` if the password breaks the rule."""
    check_password_rule(password)
    salt = secrets.token_bytes(SALT_BYTES)
    n = SCRYPT_N
    digest = _scrypt(password, salt, n, SCRYPT_R, SCRYPT_P)
    return "$".join(
        [
            "scrypt",
            str(n),
            str(SCRYPT_R),
            str(SCRYPT_P),
            base64.b64encode(salt).decode("ascii"),
            base64.b64encode(digest).decode("ascii"),
        ]
    )


@lru_cache(maxsize=4)
def _dummy_hash(n: int) -> str:
    # Verified against when there's no real hash, so a missing user costs one scrypt like a real
    # one. Cached per cost (tests lower ``SCRYPT_N``).
    return hash_password(secrets.token_urlsafe(24))


def _parse(stored: str) -> tuple[bytes, int, int, int, bytes] | None:
    parts = stored.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return None
    try:
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt = base64.b64decode(parts[4], validate=True)
        digest = base64.b64decode(parts[5], validate=True)
    except ValueError:
        return None
    if not (2 <= n <= _MAX_N and n & (n - 1) == 0 and 1 <= r <= _MAX_R and 1 <= p <= _MAX_P):
        return None
    if len(salt) < 8 or len(digest) != DKLEN:
        return None
    return salt, n, r, p, digest


def needs_rehash(stored: str | None) -> bool:
    """Whether ``stored`` uses other parameters than today's (rehash it at the next login)."""
    parsed = _parse(stored) if stored else None
    return parsed is None or parsed[1:4] != (SCRYPT_N, SCRYPT_R, SCRYPT_P)


def verify_password(password: str, stored: str | None) -> bool:
    """Constant-time check. Always runs exactly one scrypt, so timing doesn't reveal whether
    the account exists or has a usable hash: a missing or malformed hash (or an over-long
    password) is checked against a dummy hash and returns False."""
    parsed = _parse(stored) if stored else None
    usable = parsed is not None and len(password) <= MAX_CHARS
    if not usable or parsed is None:
        dummy = _parse(_dummy_hash(SCRYPT_N))
        assert dummy is not None
        salt, n, r, p, digest = dummy
        _scrypt(password[:MAX_CHARS], salt, n, r, p)
        return False
    salt, n, r, p, digest = parsed
    return hmac.compare_digest(_scrypt(password, salt, n, r, p), digest)
