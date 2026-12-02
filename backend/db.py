import time
from datetime import datetime, timezone

from pymongo import MongoClient, DESCENDING

from .config import MONGODB_URI, IG_ACCESS_TOKEN, IG_USER_ID

_client = MongoClient(MONGODB_URI, serverSelectionTimeoutMS=8000) if MONGODB_URI else None
_db = _client["limbuai_ig_dashboard"] if _client is not None else None

_ACCOUNT_ID = "account"


def init_db():
    # Nothing to do: Mongo creates collections lazily on first write, and _id
    # (used for all the "newest first" sorts below) is indexed by default.
    pass


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _serialize(doc: dict | None) -> dict | None:
    """Mongo's _id (ObjectId) -> a plain "id" string, so the frontend/API never
    has to know Mongo is involved."""
    if doc is None:
        return None
    doc = dict(doc)
    doc["id"] = str(doc.pop("_id"))
    return doc


# ---------------------------------------------------------------------------
# Connected Instagram account (populated by the OAuth login flow).
# Falls back to the .env token so local testing works before anyone logs in.
# ---------------------------------------------------------------------------

def save_account(ig_user_id: str, access_token: str, expires_in: int | None = None,
                 username: str | None = None):
    expires_at = int(time.time()) + expires_in if expires_in else None
    _db.ig_account.update_one(
        {"_id": _ACCOUNT_ID},
        {"$set": {
            "ig_user_id": ig_user_id,
            "username": username,
            "access_token": access_token,
            "expires_at": expires_at,
            "connected_at": _now_iso(),
        }},
        upsert=True,
    )


def get_account() -> dict | None:
    """Stored account, or the .env fallback, or None if nothing is configured.

    The .env fallback only applies when nobody has ever logged in or out through
    the UI (no document at all) - once one exists, its access_token is the source
    of truth. That's what lets an explicit "Log out" actually stick even though
    IG_ACCESS_TOKEN is still set in the environment."""
    doc = _db.ig_account.find_one({"_id": _ACCOUNT_ID}) if _db is not None else None
    if doc:
        return doc if doc.get("access_token") else None
    if IG_ACCESS_TOKEN:
        return {
            "ig_user_id": IG_USER_ID,
            "username": None,
            "access_token": IG_ACCESS_TOKEN,
            "expires_at": None,
            "connected_at": None,
            "source": "env",
        }
    return None


def clear_account():
    """Mark the account logged out. Writes a tombstone doc (empty access_token)
    instead of deleting it, so get_account() won't fall back to the .env token -
    without this, "Log out" would look like it did nothing."""
    _db.ig_account.update_one(
        {"_id": _ACCOUNT_ID},
        {"$set": {
            "ig_user_id": "", "username": None, "access_token": "",
            "expires_at": None, "connected_at": _now_iso(),
        }},
        upsert=True,
    )


# ---------------------------------------------------------------------------
# Activity log
# ---------------------------------------------------------------------------

def log_activity(event_type: str, detail: str, status: str = "success"):
    _db.activity_log.insert_one({
        "event_type": event_type, "detail": detail, "status": status, "created_at": _now_iso(),
    })


def list_activity(limit: int = 50) -> list[dict]:
    docs = _db.activity_log.find().sort("_id", DESCENDING).limit(limit)
    return [_serialize(d) for d in docs]


def count_activity(event_type: str | None = None, status: str | None = None) -> int:
    query = {}
    if event_type:
        query["event_type"] = event_type
    if status:
        query["status"] = status
    return _db.activity_log.count_documents(query)


# ---------------------------------------------------------------------------
# Reply history (comment replies and DM replies we sent) - the Instagram API
# has no endpoint that lists sent DMs, so this is the only record of them.
# ---------------------------------------------------------------------------

def log_reply(kind: str, source: str, reply_text: str, *, media_id=None, comment_id=None,
              from_id=None, from_username=None, incoming_text=None, status="success", error=None):
    """kind: 'comment' | 'dm'; source: 'auto' | 'manual'."""
    _db.reply_log.insert_one({
        "kind": kind, "source": source, "media_id": media_id, "comment_id": comment_id,
        "from_id": from_id, "from_username": from_username, "incoming_text": incoming_text,
        "reply_text": reply_text, "status": status, "error": error, "created_at": _now_iso(),
    })


def list_replies(kind: str | None = None, media_id: str | None = None, limit: int = 100) -> list[dict]:
    query = {}
    if kind:
        query["kind"] = kind
    if media_id:
        query["media_id"] = media_id
    docs = _db.reply_log.find(query).sort("_id", DESCENDING).limit(limit)
    return [_serialize(d) for d in docs]
