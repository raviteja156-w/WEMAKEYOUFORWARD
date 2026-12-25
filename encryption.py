"""
Field-level encryption for sensitive personal data (AES-128-CBC + HMAC-SHA256 via Fernet).

* Data is encrypted *before* it is written to Supabase and decrypted only inside the Flask server,
  after the role checks (seeker / employer / admin) have passed. A database leak, a Supabase dashboard
  export or a SQL backup therefore only contains ciphertext.
* Every encrypted value is stored as  enc:v1:<token>.  Values without that prefix are treated as legacy
  plaintext and returned unchanged, so existing rows keep working and are encrypted lazily on next save
  (or all at once with  python tools/encrypt_existing_data.py).
* Keys:  DATA_ENCRYPTION_KEY  (one key) or  DATA_ENCRYPTION_KEYS  (comma-separated, NEWEST FIRST) -
  the first key encrypts, every key can decrypt, which allows key rotation without downtime.
  A key can be a Fernet key (python -c "from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())")
  or any long random string (it is stretched with SHA-256).
* NEVER commit the key and NEVER lose it: encrypted data cannot be recovered without it.
"""
import base64
import hashlib
import json
import logging
import os
import threading

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

log = logging.getLogger(__name__)
PREFIX = "enc:v1:"
_lock = threading.Lock()
_cache = {"sig": None, "fernet": None}
_warned = False


def _to_fernet(secret):
    secret = secret.strip()
    try:
        return Fernet(secret.encode())
    except (ValueError, TypeError):
        return Fernet(base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest()))


def _fernet():
    global _warned
    raw = os.environ.get("DATA_ENCRYPTION_KEYS") or os.environ.get("DATA_ENCRYPTION_KEY") or ""
    keys = [k for k in (p.strip() for p in raw.split(",")) if k]
    if not keys:
        fallback = os.environ.get("SECRET_KEY", "")
        if not fallback:
            raise RuntimeError("DATA_ENCRYPTION_KEY is not set. Generate one and add it to your environment (see .env.example).")
        if not _warned:
            log.warning("DATA_ENCRYPTION_KEY not set - deriving the encryption key from SECRET_KEY. "
                        "Set a dedicated DATA_ENCRYPTION_KEY in production and back it up.")
            _warned = True
        keys = ["jobflex-data::" + fallback]
    sig = tuple(keys)
    with _lock:
        if _cache["sig"] != sig:
            _cache["fernet"] = MultiFernet([_to_fernet(k) for k in keys])
            _cache["sig"] = sig
        return _cache["fernet"]


def is_encrypted(value):
    return isinstance(value, str) and value.startswith(PREFIX)


def encrypt(value):
    """Encrypt a string. None / '' / already-encrypted values are returned unchanged."""
    if value is None or value == "" or is_encrypted(value):
        return value
    return PREFIX + _fernet().encrypt(str(value).encode("utf-8")).decode("ascii")


def decrypt(value):
    """Decrypt a value written by encrypt(). Legacy plaintext is returned as-is. Unreadable data -> ''."""
    if not is_encrypted(value):
        return value
    try:
        return _fernet().decrypt(value[len(PREFIX):].encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError):
        log.error("Could not decrypt a stored value - wrong or rotated DATA_ENCRYPTION_KEY?")
        return ""


def encrypt_json(obj):
    """Encrypt a list/dict (for jsonb columns). Stored as a JSON string holding the ciphertext."""
    if obj in (None, "", [], {}):
        return obj
    if isinstance(obj, str) and is_encrypted(obj):
        return obj
    return encrypt(json.dumps(obj, ensure_ascii=False))


def decrypt_json(value, default=None):
    """Inverse of encrypt_json(); also accepts legacy plaintext lists / JSON strings."""
    default = [] if default is None else default
    if value is None or value == "":
        return default
    if isinstance(value, (list, dict)):
        return value
    text = decrypt(value)
    if isinstance(text, (list, dict)):
        return text
    try:
        out = json.loads(text or "")
        return out if out is not None else default
    except (ValueError, TypeError):
        return default


# Which columns hold personal data. Used by the stores and by tools/encrypt_existing_data.py
SENSITIVE = {
    "seekers": {"pk": "id", "text": ["full_name"], "json": []},
    "seeker_profiles": {"pk": "seeker_id", "text": ["phone", "linkedin", "portfolio"], "json": ["education", "experience"]},
    "seeker_resumes": {"pk": "seeker_id", "text": ["summary"], "json": []},
    "applications": {"pk": "id", "text": ["cover_note", "interview_details", "feedback"], "json": ["answers"]},
    "messages": {"pk": "id", "text": ["body"], "json": []},
    "seeker_cvs": {"pk": "seeker_id", "text": ["file_name"], "json": []},
    "companies": {"pk": "employer_id", "text": ["abn", "contact_first", "contact_last", "phone"], "json": []},
}


def encrypt_row(table, values):
    """Return a copy of `values` with the sensitive columns of `table` encrypted (columns not present are ignored)."""
    spec = SENSITIVE.get(table)
    out = dict(values)
    if not spec:
        return out
    for col in spec["text"]:
        if col in out and out[col] not in (None, ""):
            out[col] = encrypt(str(out[col]))
    for col in spec["json"]:
        if col in out and not (isinstance(out[col], str) and is_encrypted(out[col])):
            val = out[col]
            if isinstance(val, str):
                try:
                    val = json.loads(val or "[]")
                except ValueError:
                    val = []
            out[col] = encrypt_json(val) if val else val
    return out


def decrypt_row(table, row):
    """Return a copy of a database row with sensitive columns decrypted (legacy plaintext passes through)."""
    if not row:
        return row
    spec = SENSITIVE.get(table)
    out = dict(row)
    if not spec:
        return out
    for col in spec["text"]:
        if col in out:
            out[col] = decrypt(out[col])
    for col in spec["json"]:
        if col in out:
            out[col] = decrypt_json(out[col], [])
    return out
