"""Password gate for `jobbot serve --share` (settings.share=true, binds 0.0.0.0 for Tailscale).
Default (127.0.0.1, no --share) never touches this module - it runs on your machine, not a website.

hashlib.scrypt instead of bcrypt: stdlib, no new dependency, and this is a single shared
dashboard password (not per-user accounts) so a fixed salt is fine - there's nothing to
rainbow-table against beyond "is this the one password everyone with the link already has".

Session is a signed cookie (HMAC-SHA256 over a timestamp, stdlib hmac/hashlib) rather than
Starlette's SessionMiddleware, which needs itsdangerous - not installed here and not worth
adding for one boolean flag."""

from __future__ import annotations

import hashlib
import hmac
import time

COOKIE_NAME = "jobbot_session"
SESSION_MAX_AGE = 60 * 60 * 24 * 14  # 14 days
_SALT = b"jobbot-dashboard-v1"  # fixed: one shared password, not per-user accounts


def hash_password(password: str) -> str:
    """`python -c "from jobbot.web.auth import hash_password as h; print(h('...'))"` ->
    paste the result into settings.dashboard_password."""
    return hashlib.scrypt(password.encode(), salt=_SALT, n=2**14, r=8, p=1).hex()


def verify_password(password: str, expected_hash: str) -> bool:
    return hmac.compare_digest(hash_password(password), expected_hash)


def make_session_cookie(secret: str) -> str:
    value = str(int(time.time()))
    mac = hmac.new(secret.encode(), value.encode(), hashlib.sha256).hexdigest()
    return f"{value}.{mac}"


def verify_session_cookie(token: str | None, secret: str, max_age: int = SESSION_MAX_AGE) -> bool:
    if not token or "." not in token:
        return False
    value, _, mac = token.partition(".")
    expected = hmac.new(secret.encode(), value.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, mac):
        return False
    try:
        issued = int(value)
    except ValueError:
        return False
    return time.time() - issued <= max_age


def _demo() -> None:
    h = hash_password("correct horse")
    assert verify_password("correct horse", h)
    assert not verify_password("wrong", h)
    secret = "s3cr3t"
    cookie = make_session_cookie(secret)
    assert verify_session_cookie(cookie, secret)
    assert not verify_session_cookie(cookie, "other-secret")
    assert not verify_session_cookie("garbage", secret)
    assert not verify_session_cookie(None, secret)
    assert not verify_session_cookie(cookie, secret, max_age=-1), "expired cookie must fail"
    print("auth self-check OK")


if __name__ == "__main__":
    _demo()
