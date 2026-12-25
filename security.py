"""Additional baseline security controls for JOBFLEX Flask."""
from collections import defaultdict, deque
from functools import wraps
import os
import secrets
import time
from flask import abort, g, request, current_app

_hits = defaultdict(deque)

def too_often(key, limit, seconds=60):
    """Count one use of `key`. True when there were already `limit` uses in the last `seconds` (per server process)."""
    now = time.time()
    q = _hits[key]
    while q and now - q[0] > seconds:
        q.popleft()
    if len(q) >= limit:
        return True
    q.append(now)
    if len(_hits) > 10000:
        for k in [k for k, times in list(_hits.items()) if not times or now - times[-1] > 3600]:
            _hits.pop(k, None)
    return False


def csp_nonce():
    """One random value per page. Inline <script> tags that carry it may run on the admin pages; injected ones can't."""
    if "csp_nonce" not in g:
        g.csp_nonce = secrets.token_urlsafe(18)
    return g.csp_nonce


def _policy(admin):
    if admin:
        # Admin pages: no inline code without this page's nonce, no onclick="..." attributes, no other hosts.
        script, connect, frame, form = f"script-src 'self' 'nonce-{csp_nonce()}'", "", "frame-src 'none'", ""
        ancestors = "frame-ancestors 'none'"
    else:
        # Public, employer and seeker templates still use inline <script> and onclick, so 'unsafe-inline' stays.
        # Stripe origins allow the hosted Checkout redirect.
        script = "script-src 'self' 'unsafe-inline' https://js.stripe.com"
        connect = " https://api.stripe.com"
        frame = "frame-src 'self' https://js.stripe.com https://checkout.stripe.com https://hooks.stripe.com"
        form = " https://checkout.stripe.com"
        ancestors = "frame-ancestors 'self'"
    return "; ".join([
        "default-src 'self'",
        script,
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
        "font-src 'self' data: https://fonts.gstatic.com",
        "img-src 'self' data: blob: https:",
        "connect-src 'self'" + connect,
        frame,
        "form-action 'self'" + form,
        "object-src 'none'",
        "base-uri 'self'",
        ancestors,
    ])


def install_security(app, admin_prefix=None):
    app.jinja_env.globals["csp_nonce"] = csp_nonce

    # Restrict request body size, protect cookies and disable JSON key sorting surprises.
    app.config.setdefault("MAX_CONTENT_LENGTH", 2 * 1024 * 1024)
    app.config.setdefault("SESSION_COOKIE_HTTPONLY", True)
    app.config.setdefault("SESSION_COOKIE_SAMESITE", "Lax")
    app.config.setdefault("WTF_CSRF_ENABLED", True)

    @app.before_request
    def validate_host_header():
        allowed_str = os.environ.get("ALLOWED_HOSTS", "").strip()
        # Azure's health probe calls the server by its internal address, not by the website's name.
        if not allowed_str or request.path == "/healthz":
            return
        allowed = {h.strip().lower() for h in allowed_str.split(",") if h.strip()}
        host = (request.host or "").strip().lower()
        if any(c in host for c in (";", "@", " ", "\t", "\\")):
            abort(400)
        host_no_port = host.split(":")[0] if ":" in host else host
        if host not in allowed and host_no_port not in allowed:
            abort(400)

    @app.before_request
    def refuse_cross_site_changes():
        """No other website may change anything here. Second layer behind the SameSite cookies and form tokens; it
        also covers the JSON addresses. Browsers always send this header; servers (Stripe webhook) never do."""
        if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get("Sec-Fetch-Site") == "cross-site":
            abort(403)

    @app.before_request
    def basic_rate_limit():
        # Per-IP limit on credential endpoints only (sign in / register / password reset / admin sign-in).
        # Normal page views are NOT limited here: many real users can share one office/mobile-carrier IP, and
        # the old rule (every /seeker and /employer page, 60 a minute) returned 429 to them under load.
        path = request.path.lower()
        if request.method == "POST" and (
                path.endswith(("/login", "/register", "/forgot", "/verify")) or "/reset" in path
                or path.startswith(("/auth", "/api/auth"))):
            if too_often((request.remote_addr or "unknown", path), int(os.getenv("AUTH_RATE_LIMIT_PER_MINUTE", "20"))):
                abort(429)

    @app.after_request
    def add_security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        admin = bool(admin_prefix) and (request.path == admin_prefix or request.path.startswith(admin_prefix + "/"))
        response.headers.setdefault("Content-Security-Policy", _policy(admin))
        if request.is_secure:
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return response
