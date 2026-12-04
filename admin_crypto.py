"""Encryption keys for the admin authentication system.

The admin key is SEPARATE from DATA_ENCRYPTION_KEY (Supabase field encryption) and SECRET_KEY (cookie signing),
and is never stored next to the data it protects (TOTP secrets live in the admin store, the key in the hosting environment / Key Vault).

Where the key comes from (first match wins):
  1. ADMIN_ENCRYPTION_KEYS / ADMIN_ENCRYPTION_KEY - comma-separated Fernet keys, NEWEST FIRST (rotation).
     On Azure App Service set the value to a Key Vault reference, e.g.
        @Microsoft.KeyVault(SecretUri=https://<vault>.vault.azure.net/secrets/jobflex-admin-encryption-key/)
     App Service resolves it with its managed identity; the plain key never appears in configuration.
  2. ADMIN_KEY_VAULT_URL (+ ADMIN_KEY_VAULT_SECRET_NAME, default "jobflex-admin-encryption-key") - fetched at
     runtime with DefaultAzureCredential (managed identity).
  3. Development only: a key generated once into instance/admin_dev_encryption.key. Refused in production.

Generate a key:  python -c "from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())"
"""
import base64
import hashlib
import logging
import os
import secrets
import threading

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from werkzeug.security import check_password_hash, generate_password_hash

import admin_store

log = logging.getLogger("jobflex.admin.crypto")
PREFIX = "akv1:"
_lock = threading.Lock()
_cache = {"sig": None, "fernet": None}


class KeyConfigError(Exception):
    pass


_kv_cache = {"key": None, "value": None, "at": 0.0}
KV_CACHE_SECONDS = 600            # re-read Key Vault every 10 minutes so a rotated key is picked up


def _from_key_vault(url):
    import time
    name = (os.environ.get("ADMIN_KEY_VAULT_SECRET_NAME") or "jobflex-admin-encryption-key").strip()
    with _lock:
        if _kv_cache["key"] == (url, name) and time.time() - _kv_cache["at"] < KV_CACHE_SECONDS:
            return _kv_cache["value"]
    try:
        from azure.identity import DefaultAzureCredential
        from azure.keyvault.secrets import SecretClient
        value = SecretClient(vault_url=url, credential=DefaultAzureCredential()).get_secret(name).value or ""
    except Exception as exc:
        raise KeyConfigError(f"Could not read the admin key from Key Vault ({type(exc).__name__}).") from exc
    with _lock:
        _kv_cache.update(key=(url, name), value=value, at=time.time())
    return value


def _dev_key():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "instance", "admin_dev_encryption.key")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if not os.path.exists(path):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(Fernet.generate_key().decode())
        log.warning("Generated a DEVELOPMENT admin encryption key at %s (never use this in production).", path)
    with open(path) as fh:
        return fh.read().strip()


def _raw_keys():
    raw = (os.environ.get("ADMIN_ENCRYPTION_KEYS") or os.environ.get("ADMIN_ENCRYPTION_KEY") or "").strip()
    source = "env"
    if not raw and os.environ.get("ADMIN_KEY_VAULT_URL"):
        raw, source = _from_key_vault(os.environ["ADMIN_KEY_VAULT_URL"].strip()), "keyvault"
    if not raw:
        if admin_store.is_production():
            raise KeyConfigError("ADMIN_ENCRYPTION_KEYS (Key Vault reference) or ADMIN_KEY_VAULT_URL is required in production.")
        raw, source = _dev_key(), "dev"
    return [k.strip() for k in raw.split(",") if k.strip()], source


def _fernet():
    keys, source = _raw_keys()
    sig = (tuple(keys), source)
    with _lock:
        if _cache["sig"] == sig:
            return _cache["fernet"]
        forbidden = {x.strip() for x in ((os.environ.get("DATA_ENCRYPTION_KEYS") or os.environ.get("DATA_ENCRYPTION_KEY") or "")
                                         .split(",") + [os.environ.get("SECRET_KEY") or ""]) if x.strip()}
        fernets = []
        for k in keys:
            if k in forbidden:
                raise KeyConfigError("The admin encryption key must be different from DATA_ENCRYPTION_KEY and SECRET_KEY.")
            try:
                fernets.append(Fernet(k.encode()))
            except (ValueError, TypeError) as exc:
                raise KeyConfigError("ADMIN_ENCRYPTION_KEYS must contain valid Fernet keys.") from exc
        _cache["sig"], _cache["fernet"] = sig, MultiFernet(fernets)
        return _cache["fernet"]


def check_config():
    """Raises KeyConfigError when the key cannot be loaded."""
    _fernet()
    return True


def encrypt(text):
    return PREFIX + _fernet().encrypt(text.encode()).decode()


def decrypt(value):
    if not value or not value.startswith(PREFIX):
        raise KeyConfigError("Value is not an admin-encrypted secret.")
    try:
        return _fernet().decrypt(value[len(PREFIX):].encode()).decode()
    except InvalidToken as exc:
        raise KeyConfigError("Admin secret could not be decrypted (wrong or rotated-out key).") from exc


# ------------------------------------------------------------------------------- hashing helpers --
def token():
    """A 256-bit URL-safe random token (invitations, sessions, challenge handles)."""
    return secrets.token_urlsafe(32)


def token_id(value):
    """Storage id for a high-entropy token: only the SHA-256 is stored, never the token itself."""
    return hashlib.sha256(("jfadm|" + (value or "")).encode()).hexdigest()


_RC_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"


def new_recovery_codes(count=10):
    """Returns (plaintext codes shown once, scrypt hashes to store). ~59 bits of entropy per code."""
    codes = ["-".join("".join(secrets.choice(_RC_ALPHABET) for _ in range(4)) for _ in range(3)) for _ in range(count)]
    return codes, [generate_password_hash(normalise_code(c), method="scrypt") for c in codes]


def normalise_code(code):
    return "".join(ch for ch in (code or "").lower() if ch.isalnum())


def check_recovery_code(code_hash, code):
    try:
        return check_password_hash(code_hash, normalise_code(code))
    except Exception:
        return False


def b64(data):
    return base64.urlsafe_b64encode(data).decode().rstrip("=")
