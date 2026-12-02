from fastapi import Depends, FastAPI, Request, Query, HTTPException, UploadFile, File
from fastapi.responses import PlainTextResponse, JSONResponse, RedirectResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
import hmac
import hashlib
import os
import sys
import time
import uuid
from urllib.parse import urlencode

# Allow `uvicorn main:app` from inside backend/ as well as `uvicorn backend.main:app`
# from the project root: without a parent package the relative imports below fail.
if not __package__:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    __package__ = "backend"

from .config import (
    VERIFY_TOKEN, APP_SECRET, IG_APP_SECRET, UPLOAD_DIR, PUBLIC_BASE_URL, REQUIRED_SCOPES,
    FRONTEND_DIST, FRONTEND_URL,
)
from . import instagram_client as ig
from . import oauth
from . import db
from . import session
from .db import (
    init_db, log_activity, log_reply, get_account, save_account, clear_account,
)

app = FastAPI(title="LimbuAI Instagram Automation Dashboard")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

init_db()


@app.exception_handler(ig.NotConnectedError)
def _not_connected(request: Request, exc: ig.NotConnectedError):
    return JSONResponse({"detail": str(exc)}, status_code=401)


@app.get("/healthz")
def healthz():
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Dashboard data endpoints
# ---------------------------------------------------------------------------

@app.get("/api/profile")
def api_profile():
    try:
        return ig.get_profile()
    except ig.NotConnectedError:
        raise
    except Exception as e:
        raise HTTPException(500, str(e))


@app.get("/api/media")
def api_media(limit: int = 12):
    try:
        return ig.get_media(limit=limit)
    except ig.NotConnectedError:
        raise
    except Exception as e:
        raise HTTPException(500, str(e))


@app.get("/api/media/{media_id}/insights")
def api_media_insights(media_id: str, media_type: str | None = None):
    # Try the richest metric set for this media type, then degrade: some media
    # (older posts, albums) reject individual metrics.
    attempts = [ig.EXTENDED_METRICS.get(media_type or ""), ig.BASE_METRICS, "reach"]
    last_error = None
    for metrics in filter(None, attempts):
        try:
            return ig.get_media_insights(media_id, metrics=metrics)
        except ig.NotConnectedError:
            raise
        except Exception as e:
            last_error = e
    raise HTTPException(500, str(last_error))


@app.get("/api/media/{media_id}/comments")
def api_media_comments(media_id: str):
    try:
        return ig.get_comments(media_id)
    except ig.NotConnectedError:
        raise
    except Exception as e:
        raise HTTPException(500, str(e))


@app.get("/api/stats")
def api_stats():
    """Counts for the overview cards - all local, no Instagram call."""
    return {
        "comment_replies": db.count_activity("manual_comment_reply", "success"),
        "dm_replies": db.count_activity("manual_dm_reply", "success"),
        "failures": db.count_activity(status="failed"),
    }


@app.post("/api/comments/{comment_id}/reply")
def api_reply_comment(comment_id: str, payload: dict):
    message = payload.get("message", "")
    if not message:
        raise HTTPException(400, "message is required")
    context = {
        "media_id": payload.get("media_id"),
        "comment_id": comment_id,
        "from_username": payload.get("username"),
        "incoming_text": payload.get("comment_text"),
    }
    try:
        result = ig.reply_to_comment(comment_id, message)
        log_activity("manual_comment_reply", f"comment_id={comment_id} message={message}")
        log_reply("comment", "manual", message, **context)
        return result
    except Exception as e:
        log_activity("manual_comment_reply", str(e), status="failed")
        log_reply("comment", "manual", message, status="failed", error=str(e), **context)
        raise HTTPException(500, str(e))


@app.post("/api/comments/{comment_id}/hide")
def api_hide_comment(comment_id: str, payload: dict):
    hide = payload.get("hide", True)
    try:
        result = ig.hide_comment(comment_id, hide=hide)
        log_activity("manual_hide_comment", f"comment_id={comment_id} hide={hide}")
        return result
    except Exception as e:
        log_activity("manual_hide_comment", str(e), status="failed")
        raise HTTPException(500, str(e))


@app.delete("/api/comments/{comment_id}")
def api_delete_comment(comment_id: str):
    try:
        result = ig.delete_comment(comment_id)
        log_activity("manual_delete_comment", f"comment_id={comment_id}")
        return result
    except Exception as e:
        log_activity("manual_delete_comment", str(e), status="failed")
        raise HTTPException(500, str(e))


# ---------------------------------------------------------------------------
# Direct messages - read and answered by hand from the dashboard. Nothing here is
# ever sent without someone pressing Send.
# ---------------------------------------------------------------------------

IG_SESSION = "ig_session"
MAX_DM_BYTES = 1000


def require_ig_session(request: Request):
    account = get_account()
    if not account:
        raise ig.NotConnectedError("No Instagram account connected.")
    session.require(request, IG_SESSION, str(account.get("ig_user_id") or ""), IG_APP_SECRET)


def _dm_error(e: Exception) -> HTTPException:
    return HTTPException(502, str(e) if isinstance(e, ig.InstagramAPIError) else "Could not reach Instagram, please try again")


@app.get("/api/dms", dependencies=[Depends(require_ig_session)])
def api_dms():
    try:
        return ig.get_conversations()
    except Exception as e:
        raise _dm_error(e)


@app.get("/api/dms/{conversation_id}", dependencies=[Depends(require_ig_session)])
def api_dm_messages(conversation_id: str):
    try:
        return ig.get_messages(conversation_id)
    except Exception as e:
        raise _dm_error(e)


@app.post("/api/dms/{recipient_id}/send", dependencies=[Depends(require_ig_session)])
def api_send_dm(recipient_id: str, payload: dict):
    message = str(payload.get("message") or "").strip()
    if not message:
        raise HTTPException(400, "message is required")
    if len(message.encode()) > MAX_DM_BYTES:
        raise HTTPException(400, f"Instagram messages are limited to {MAX_DM_BYTES} bytes")
    try:
        result = ig.send_dm_reply(recipient_id, message)
    except Exception as e:
        log_activity("manual_dm_reply", str(e) if isinstance(e, ig.InstagramAPIError) else "send failed", status="failed")
        raise _dm_error(e)
    # The activity log is readable without a session, so message text stays out of it.
    log_activity("manual_dm_reply", "direct message sent")
    return result


# ---------------------------------------------------------------------------
# Reply history (comment replies only: older DM entries hold private text)
# ---------------------------------------------------------------------------

@app.get("/api/replies")
def api_replies(media_id: str | None = None, limit: int = 100):
    return db.list_replies(kind="comment", media_id=media_id, limit=limit)


# ---------------------------------------------------------------------------
# Activity log
# ---------------------------------------------------------------------------

@app.get("/api/activity")
def api_activity(limit: int = 50):
    logs = db.list_activity(limit=limit)
    # Older entries of these types stored private message text.
    for log in logs:
        if log["event_type"] in ("webhook_received", "auto_dm_reply"):
            log["detail"] = ""
    return logs


# ---------------------------------------------------------------------------
# Instagram Business Login (OAuth)
# This is the flow Meta's App Review screencasts must open with.
# ---------------------------------------------------------------------------

def _redirect_uri(request: Request) -> str:
    """Callback URL for this deployment - must match the App Dashboard entry."""
    base = PUBLIC_BASE_URL or str(request.base_url).rstrip("/")
    return f"{base}/auth/callback"


@app.get("/api/auth/status")
def auth_status(request: Request):
    account = get_account()
    status = {
        "connected": bool(account),
        "app_configured": oauth.is_configured(),
        "scopes": REQUIRED_SCOPES,
        "redirect_uri": _redirect_uri(request),
    }
    if account:
        status["ig_user_id"] = account.get("ig_user_id")
        status["username"] = account.get("username")
        status["source"] = account.get("source", "login")
        expires_at = account.get("expires_at")
        if expires_at:
            status["expires_in_days"] = max(0, round((expires_at - time.time()) / 86400))
    return status


def _back_to_dashboard(**params) -> RedirectResponse:
    """Return to the dashboard (the Vite dev server when FRONTEND_URL is set)."""
    return RedirectResponse(f"{FRONTEND_URL}/?{urlencode(params)}")


@app.get("/auth/login")
def auth_login(request: Request):
    """Send the user to Instagram's permission screen."""
    try:
        return RedirectResponse(oauth.build_authorize_url(_redirect_uri(request)))
    except oauth.OAuthError as e:
        raise HTTPException(500, str(e))


@app.get("/auth/callback")
def auth_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    error_description: str | None = None,
):
    """Instagram redirects here after the user presses Allow (or Cancel)."""
    if error:
        log_activity("login", error_description or error, status="failed")
        return _back_to_dashboard(login_error=error_description or error)
    if not code:
        return _back_to_dashboard(login_error="No authorization code was returned")
    if not oauth.consume_state(state):
        return _back_to_dashboard(login_error="Login session expired, please try again")

    redirect_uri = _redirect_uri(request)
    try:
        short = oauth.exchange_code(code, redirect_uri)
        long_lived = oauth.exchange_for_long_lived(short["access_token"])
    except oauth.OAuthError as e:
        log_activity("login", str(e), status="failed")
        return _back_to_dashboard(login_error=str(e))

    token = long_lived["access_token"]
    expires_in = long_lived.get("expires_in")
    ig_user_id = str(short.get("user_id") or "")
    save_account(ig_user_id=ig_user_id, access_token=token, expires_in=expires_in)

    # Now that a token is stored, fill in the username for the header.
    try:
        profile = ig.get_profile()
        save_account(
            ig_user_id=profile.get("id", ig_user_id),
            access_token=token,
            expires_in=expires_in,
            username=profile.get("username"),
        )
        log_activity("login", "connected @" + str(profile.get("username")))
    except Exception as e:
        log_activity("login", f"token saved but profile fetch failed: {e}", status="failed")

    # Subscribes this specific account to webhook events. The app-level Callback
    # URL/verify-token being saved is not enough on its own - without this call
    # Meta silently sends no events for this account, even though the dashboard
    # shows the webhook as verified.
    try:
        ig.subscribe_webhooks()
        log_activity("webhook_subscribe", "subscribed to comments,messages")
    except Exception as e:
        log_activity("webhook_subscribe", str(e), status="failed")

    response = _back_to_dashboard(login="success")
    session.start(response, IG_SESSION, str((get_account() or {}).get("ig_user_id") or ""),
                  IG_APP_SECRET, secure=redirect_uri.startswith("https"))
    return response


@app.post("/api/auth/logout")
def auth_logout():
    clear_account()
    log_activity("logout", "account disconnected")
    return {"status": "disconnected"}


@app.post("/api/auth/refresh")
def auth_refresh():
    """Extend the long-lived token by another 60 days."""
    account = get_account()
    if not account:
        raise HTTPException(400, "No account connected")
    try:
        data = oauth.refresh_long_lived(account["access_token"])
    except oauth.OAuthError as e:
        raise HTTPException(500, str(e))
    save_account(
        ig_user_id=account["ig_user_id"],
        access_token=data["access_token"],
        expires_in=data.get("expires_in"),
        username=account.get("username"),
    )
    log_activity("token_refresh", "long-lived token extended")
    return {"status": "refreshed", "expires_in": data.get("expires_in")}


@app.post("/api/webhooks/subscribe")
def api_subscribe_webhooks():
    """Re-run the per-account webhook subscription without a full re-login -
    useful if it was never done, or Meta silently drops it."""
    try:
        result = ig.subscribe_webhooks()
        log_activity("webhook_subscribe", "subscribed to comments,messages")
        return result
    except Exception as e:
        log_activity("webhook_subscribe", str(e), status="failed")
        raise HTTPException(500, str(e))


# ---------------------------------------------------------------------------
# Content publishing (instagram_business_content_publish)
# ---------------------------------------------------------------------------

ALLOWED_IMAGE_TYPES = {"image/jpeg": ".jpg", "image/jpg": ".jpg", "image/png": ".png"}
MAX_UPLOAD_BYTES = 8 * 1024 * 1024


@app.post("/api/upload")
async def api_upload(request: Request, file: UploadFile = File(...)):
    """Store an image locally and hand back a public URL that Instagram can fetch.

    Instagram downloads the image itself, so this URL must be reachable from the
    internet - on localhost, paste an already-hosted image URL instead.
    """
    ext = ALLOWED_IMAGE_TYPES.get((file.content_type or "").lower())
    if not ext:
        raise HTTPException(400, "Only JPEG and PNG images can be published to Instagram")
    body = await file.read()
    if len(body) > MAX_UPLOAD_BYTES:
        raise HTTPException(400, "Image is larger than 8 MB")

    os.makedirs(UPLOAD_DIR, exist_ok=True)
    name = f"{uuid.uuid4().hex}{ext}"
    with open(os.path.join(UPLOAD_DIR, name), "wb") as f:
        f.write(body)

    base = PUBLIC_BASE_URL or str(request.base_url).rstrip("/")
    return {"image_url": f"{base}/uploads/{name}", "filename": name}


@app.post("/api/publish")
def api_publish(payload: dict):
    """Create a media container, wait for it to finish processing, then publish it."""
    image_url = (payload.get("image_url") or "").strip()
    caption = payload.get("caption", "")
    if not image_url:
        raise HTTPException(400, "image_url is required")
    if not image_url.startswith(("http://", "https://")):
        raise HTTPException(400, "image_url must be a public http(s) URL")

    try:
        container = ig.create_media_container(image_url=image_url, caption=caption)
        creation_id = container.get("id")
        if not creation_id:
            raise ig.InstagramAPIError("Instagram did not return a media container id")

        # Instagram processes the image asynchronously; wait for FINISHED.
        for _ in range(15):
            status = ig.get_container_status(creation_id)
            code = status.get("status_code")
            if code == "FINISHED":
                break
            if code in ("ERROR", "EXPIRED"):
                raise ig.InstagramAPIError(
                    "Instagram could not process this image "
                    f"({status.get('status', code)})"
                )
            time.sleep(2)

        result = ig.publish_media(creation_id)
        log_activity("publish_post", f"media_id={result.get('id')} caption={caption[:120]}")
        return {"status": "published", "media_id": result.get("id")}
    except ig.InstagramAPIError as e:
        log_activity("publish_post", str(e), status="failed")
        raise HTTPException(500, str(e))


@app.get("/api/publish/limit")
def api_publish_limit():
    try:
        return ig.get_publishing_limit()
    except ig.NotConnectedError:
        raise
    except ig.InstagramAPIError as e:
        raise HTTPException(500, str(e))


# ---------------------------------------------------------------------------
# Webhook: receives comment/message events. Events are only recorded - replies are
# always sent by hand from the dashboard.
# Point your Meta App's webhook URL to: https://your-domain.com/webhook
# ---------------------------------------------------------------------------

@app.get("/webhook")
def verify_webhook(
    hub_mode: str = Query(None, alias="hub.mode"),
    hub_challenge: str = Query(None, alias="hub.challenge"),
    hub_verify_token: str = Query(None, alias="hub.verify_token"),
):
    if hub_mode == "subscribe" and hub_verify_token == VERIFY_TOKEN:
        return PlainTextResponse(hub_challenge)
    raise HTTPException(403, "Verification failed")


def _verify_signature(raw_body: bytes, signature_header: str | None) -> bool:
    # "Instagram API with Instagram Login" signs webhook payloads with the
    # Instagram app secret, not the Facebook one shown on App Settings > Basic -
    # try both so this works regardless of which product sent it.
    secrets = [s for s in (IG_APP_SECRET, APP_SECRET) if s]
    if not secrets:
        return True  # skip check if neither secret is configured (dev mode)
    if not signature_header:
        return False
    for secret in secrets:
        expected = "sha256=" + hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
        if hmac.compare_digest(expected, signature_header):
            return True
    return False


@app.post("/webhook")
async def receive_webhook(request: Request):
    raw_body = await request.body()
    signature = request.headers.get("X-Hub-Signature-256")
    if not _verify_signature(raw_body, signature):
        raise HTTPException(403, "Invalid signature")

    payload = await request.json()
    # Record only what kind of event arrived: payloads carry private message text.
    for entry in payload.get("entry", []):
        kinds = [c.get("field", "change") for c in entry.get("changes", [])]
        kinds += ["message"] * len(entry.get("messaging", []))
        log_activity("webhook_received", ", ".join(kinds) or "event")

    return JSONResponse({"status": "ok"})


# ---------------------------------------------------------------------------
# Serve the dashboard frontend
# ---------------------------------------------------------------------------
os.makedirs(UPLOAD_DIR, exist_ok=True)
app.mount("/uploads", StaticFiles(directory=UPLOAD_DIR), name="uploads")

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

# The review guide and API docs live in backend/static regardless of which UI is served.
def _static_page(name: str):
    def serve():
        return FileResponse(os.path.join(STATIC_DIR, name))
    return serve


for _page in ("app-review-guide.html", "api-docs.html"):
    app.add_api_route(f"/{_page}", _static_page(_page), include_in_schema=False)

# Prefer the built React app; fall back to the single-file dashboard.
UI_DIR = FRONTEND_DIST if os.path.isfile(os.path.join(FRONTEND_DIST, "index.html")) else STATIC_DIR
app.mount("/", StaticFiles(directory=UI_DIR, html=True), name="ui")
