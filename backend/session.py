"""
Signed browser session, set when someone completes a login in this browser.

The dashboard stores one connected account server-side, so without this anyone who
knows the URL could read that account's private messages.
"""
import hashlib
import hmac
import time

from fastapi import HTTPException, Request, Response

SESSION_TTL = 60 * 60 * 24 * 30


def _sign(payload: str, secret: str) -> str:
    return hmac.new(secret.encode(), f"session:{payload}".encode(), hashlib.sha256).hexdigest()


def start(response: Response, cookie: str, account_id: str, secret: str, secure: bool) -> None:
    payload = f"{int(time.time())}.{account_id}"
    response.set_cookie(
        cookie, f"{payload}.{_sign(payload, secret)}", max_age=SESSION_TTL,
        httponly=True, secure=secure, samesite="lax",
    )


def is_valid(request: Request, cookie: str, account_id: str, secret: str) -> bool:
    payload, _, sig = request.cookies.get(cookie, "").rpartition(".")
    if not (secret and account_id and payload) or not hmac.compare_digest(sig.encode(), _sign(payload, secret).encode()):
        return False
    issued, _, owner = payload.partition(".")
    return owner == account_id and 0 <= time.time() - int(issued) <= SESSION_TTL


def require(request: Request, cookie: str, account_id: str, secret: str) -> None:
    if not is_valid(request, cookie, account_id, secret):
        raise HTTPException(403, "Please log in again in this browser to continue.")
