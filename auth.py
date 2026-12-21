"""Single-password login.

Set APP_PASSWORD (in Railway's variables) to switch it on. With no password set
the app stays open, and every page shows a warning saying so.

The session cookie is "<expiry>.<signature>", signed with a key derived from the
password, so changing the password signs every device out.
"""
import hashlib
import hmac
import os
import time

COOKIE = "vax_session"
LIFETIME = 30 * 24 * 3600
_MAX_FAILS = 5
_LOCK_SECONDS = 15 * 60
_fails: dict = {}   # client ip -> [count, first_failure_at]


def password() -> str:
    return os.getenv("APP_PASSWORD", "").strip()


def enabled() -> bool:
    return bool(password())


def _sign(expiry: str) -> str:
    key = hashlib.pbkdf2_hmac("sha256", password().encode(), b"vax-dca-session", 200_000)
    return hmac.new(key, expiry.encode(), hashlib.sha256).hexdigest()


def make_token() -> str:
    expiry = str(int(time.time()) + LIFETIME)
    return f"{expiry}.{_sign(expiry)}"


def valid_token(token: str) -> bool:
    expiry, _, sig = (token or "").partition(".")
    if not expiry.isdigit() or int(expiry) < time.time():
        return False
    return hmac.compare_digest(sig, _sign(expiry))


def client_ip(request) -> str:
    # The last X-Forwarded-For entry is the one added by Railway's proxy, so it can't be faked
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[-1].strip()
    return request.client.host if request.client else "?"


def locked_out(ip: str) -> bool:
    count, since = _fails.get(ip, (0, 0))
    if time.time() - since > _LOCK_SECONDS:
        _fails.pop(ip, None)
        return False
    return count >= _MAX_FAILS


def check_password(ip: str, attempt: str) -> bool:
    if hmac.compare_digest(attempt.encode(), password().encode()):
        _fails.pop(ip, None)
        return True
    count, since = _fails.get(ip, (0, time.time()))
    _fails[ip] = (count + 1, since)
    return False
