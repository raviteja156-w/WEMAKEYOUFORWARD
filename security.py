"""Additional baseline security controls for JOBFLEX Flask."""
from collections import defaultdict, deque
from functools import wraps
import os
import time
from flask import abort, request, current_app

_hits = defaultdict(deque)

def install_security(app):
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
            now = time.time()
            key = (request.remote_addr or "unknown", path)
            q = _hits[key]
            while q and now - q[0] > 60:
                q.popleft()
            if len(q) >= int(os.getenv("AUTH_RATE_LIMIT_PER_MINUTE", "20")):
                abort(429)
            q.append(now)
            if len(_hits) > 10000:
                cutoff = now - 60
                for k in list(_hits):
                    while _hits[k] and _hits[k][0] < cutoff:
                        _hits[k].popleft()
                    if not _hits[k]:
                        _hits.pop(k, None)

    @app.after_request
    def add_security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        # The templates rely on inline <script>/<style> and the Tailwind/Lucide CDNs, so 'unsafe-inline' is
        # required (without it the whole UI - splash screen, menus, forms - stops working). Everything else
        # is locked to the exact origins the app uses. Stripe origins allow the hosted Checkout redirect.
        response.headers.setdefault("Content-Security-Policy", "; ".join([
            "default-src 'self'",
            "script-src 'self' 'unsafe-inline' https://cdn.tailwindcss.com https://unpkg.com https://js.stripe.com",
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
            "font-src 'self' data: https://fonts.gstatic.com",
            "img-src 'self' data: blob: https:",
            "connect-src 'self' https://api.stripe.com",
            "frame-src 'self' https://js.stripe.com https://checkout.stripe.com https://hooks.stripe.com",
            "form-action 'self' https://checkout.stripe.com",
            "object-src 'none'",
            "base-uri 'self'",
            "frame-ancestors 'self'",
        ]))
        if request.is_secure:
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return response
