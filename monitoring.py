"""Logs and Application Insights, without personal data.

start(app) always cleans log messages. When APPLICATIONINSIGHTS_CONNECTION_STRING is set it also reports requests,
database calls, errors and logs to Azure. What is deliberately NOT sent: query strings (they can hold emails,
reset codes and search text), visitor addresses, request bodies, cookies, and the secret admin URL.
"""
import logging
import os
import re

ENV_NAME = "APPLICATIONINSIGHTS_CONNECTION_STRING"
QUIET_PATHS = "healthz,readyz,static/.*"

_SECRETS = [
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), "[email]"),
    (re.compile(r"\beyJ[\w-]+\.[\w-]+\.[\w-]*"), "[token]"),                                       # login tokens (JWT)
    (re.compile(r"\b(?:sb_secret_|gsk_|[sr]k_(?:live|test)_|whsec_)[\w-]+"), "[key]"),
    (re.compile(r"(?i)\b(token|token_hash|access_token|refresh_token|code|password|apikey)=[^\s&\"']+"), r"\1=[hidden]"),
]


_admin_path = ""


def hide_admin_address(path):
    global _admin_path
    _admin_path = (path or "").strip("/")


def clean(text):
    """Remove emails, login tokens, keys and the secret admin address from a piece of text."""
    if _admin_path:
        text = text.replace(_admin_path, "[admin]")
    for pattern, replacement in _SECRETS:
        text = pattern.sub(replacement, text)
    return text


# ------------------------------------------------------------------- logs --
def _install_log_cleaner():
    """Every log record in the process is cleaned when it is created, so no handler can see the original."""
    previous = logging.getLogRecordFactory()
    if getattr(previous, "cleans", False):
        return

    def factory(*args, **kwargs):
        record = previous(*args, **kwargs)
        try:
            message = record.getMessage()
        except (TypeError, ValueError):
            return record                       # malformed log call: let logging report it as usual
        cleaned = clean(message)
        if cleaned != message:
            record.msg, record.args = cleaned, None
        if record.exc_info and record.exc_info[1] is not None:
            kind, error, trace = record.exc_info
            cleaned = clean(str(error))
            if cleaned != str(error):           # e.g. a database error quoting the row it refused
                record.exc_info = (kind, Exception(f"{kind.__name__}: {cleaned}"), trace)
        return record

    factory.cleans = True
    logging.setLogRecordFactory(factory)
    logging.getLogger("httpx").setLevel(logging.WARNING)        # its INFO lines print full database addresses


# ------------------------------------------------------------------ traces --
_URL_KEYS = {"http.url", "url.full", "http.target", "url.path", "http.route"}
_IP_KEYS = {"net.peer.ip", "net.sock.peer.addr", "network.peer.address", "http.client_ip",
                "client.address"}


def _private(key, value):
    if key in _IP_KEYS:
        return "0.0.0.0"  # nosec B104 - a placeholder address, nothing listens on it
    if key == "url.query":
        return ""
    if not isinstance(value, str):
        return value
    return clean(value.split("?")[0] if key in _URL_KEYS else value)


def span_cleaner():
    """Span processor that removes private data from every finished request/call before it can be exported.

    It works on the finished span because the instrumentation adds some details (route, address) only at the end.
    OpenTelemetry has no public way to change a finished span, hence the underscore names; tests cover this.
    """
    from opentelemetry.sdk.trace import SpanProcessor

    class SpanCleaner(SpanProcessor):
        def on_end(self, span):
            span._name = clean(span.name)
            span._attributes = {k: _private(k, v) for k, v in (span.attributes or {}).items()}
            for event in span.events:                       # recorded errors
                event._attributes = {k: _private(k, v) for k, v in (event.attributes or {}).items()}
            if span.status.description:
                span.status._description = clean(span.status.description)

    return SpanCleaner()


def instrument(app):
    """Trace page requests and outgoing calls (Supabase, Groq). Metrics are off: they would carry raw addresses."""
    from opentelemetry.instrumentation.flask import FlaskInstrumentor
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.metrics import NoOpMeterProvider
    FlaskInstrumentor().instrument_app(app, excluded_urls=QUIET_PATHS, meter_provider=NoOpMeterProvider())
    HTTPXClientInstrumentor().instrument(meter_provider=NoOpMeterProvider())


def start(app):
    import admin_auth
    hide_admin_address(admin_auth.url_path())
    _install_log_cleaner()
    if not os.environ.get(ENV_NAME, "").strip():
        return False
    try:
        from azure.monitor.opentelemetry import configure_azure_monitor
        # instrument() adds Flask and httpx itself (without metrics); the app does not need the others.
        off = {name: {"enabled": False} for name in
               ("flask", "httpx", "httpx2", "django", "fastapi", "psycopg2", "requests", "urllib", "urllib3", "azure_sdk")}
        configure_azure_monitor(instrumentation_options=off, span_processors=[span_cleaner()])
        instrument(app)
        return True
    except Exception as exc:                    # monitoring must never stop the website
        logging.getLogger(__name__).error("Application Insights could not start (%s)", type(exc).__name__)
        return False
