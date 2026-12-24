"""Start-up safety checks. Called once from app.py before anything else is configured.

Production (see admin_store.is_production) stops with a clear message instead of running in an unsafe state.
Only variable NAMES are ever printed, never values.
"""
import logging
import os

import admin_store

log = logging.getLogger(__name__)

# Settings without which a production site is unsafe or cannot work at all.
REQUIRED = {
    "SECRET_KEY": "signs login cookies",
    "SUPABASE_URL": "database address",
}
# Settings the site can start without, but that an operator should know about.
RECOMMENDED = {
    "DATA_ENCRYPTION_KEY": "personal data is encrypted with a key derived from SECRET_KEY instead",
    "SUPABASE_ANON_KEY": "email/password and Google sign-in will not work",
    "PUBLIC_BASE_URL": "links in emails and payments use the address of the incoming request",
    "ALLOWED_HOSTS": "requests for any host name are accepted",
    "STRIPE_SECRET_KEY": "employers can't pay, so new jobs can't be published",
    "SMTP_HOST": "no emails are sent: notifications, job alerts and administrator invitations",
    "APPLICATIONINSIGHTS_CONNECTION_STRING": "monitoring is off",
}
ALTERNATIVES = {
    "DATA_ENCRYPTION_KEY": ("DATA_ENCRYPTION_KEYS",),
    "SUPABASE_SERVICE_ROLE_KEY": ("SUPABASE_SECRET_KEY",),
    "SUPABASE_ANON_KEY": ("SUPABASE_PUBLISHABLE_KEY",),
}
MIN_SECRET_LENGTH = 32
PLACEHOLDERS = {"change-me-to-a-long-random-string", "changeme", "secret", "dev"}


class ConfigError(RuntimeError):
    """The environment is not safe to run in production."""


def _value(name):
    for key in (name, *ALTERNATIVES.get(name, ())):
        if value := os.environ.get(key, "").strip():
            return value
    return ""


def problems():
    """(errors, warnings) for the current environment."""
    errors, warnings = [], []
    # App Service leaves the reference text in place when Key Vault cannot be read. Using that text as a secret
    # would sign cookies with a guessable value, so it is always an error.
    unresolved = sorted(k for k, v in os.environ.items() if v.strip().startswith("@Microsoft.KeyVault("))
    if unresolved:
        errors.append("Key Vault reference not resolved for: " + ", ".join(unresolved) +
                      " (check the app's managed identity and its 'Key Vault Secrets User' role)")
    for name, why in REQUIRED.items():
        if not _value(name):
            errors.append(f"{name} is not set ({why})")
    if not _value("SUPABASE_SERVICE_ROLE_KEY"):
        errors.append("SUPABASE_SERVICE_ROLE_KEY is not set (server access to the database)")
    secret = _value("SECRET_KEY")
    if secret and (len(secret) < MIN_SECRET_LENGTH or secret.lower() in PLACEHOLDERS):
        errors.append(f"SECRET_KEY must be a random value of at least {MIN_SECRET_LENGTH} characters")
    for name, effect in RECOMMENDED.items():
        if not _value(name):
            warnings.append(f"{name} is not set: {effect}")
    return errors, warnings


def check():
    """Stop a misconfigured production start; do nothing on a developer's computer."""
    if not admin_store.is_production():
        return
    errors, warnings = problems()
    for message in warnings:
        log.warning("CONFIG %s", message)
    if errors:
        raise ConfigError("JOBFLEX cannot start in production:\n  - " + "\n  - ".join(errors))
