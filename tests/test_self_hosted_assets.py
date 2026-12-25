"""No page may run code from another website, and the admin pages may not run inline code without this page's nonce."""
import re
from pathlib import Path

import pytest

import app as app_module

ROOT = Path(__file__).resolve().parent.parent
TEMPLATES = ROOT / "templates"
ADMIN = "/" + app_module.ADMIN_PATH
# Everything that can be shown under the admin address.
ADMIN_TEMPLATES = [TEMPLATES / "base.html", TEMPLATES / "admin.html", TEMPLATES / "404.html",
                   *sorted((TEMPLATES / "admin_auth").glob("*.html")), *sorted((TEMPLATES / "admin_manage").glob("*.html"))]


@pytest.fixture
def client():
    return app_module.app.test_client()


def script_src(response):
    policy = response.headers["Content-Security-Policy"]
    return next(p for p in policy.split("; ") if p.startswith("script-src "))


def test_no_template_loads_a_script_from_another_host():
    for path in TEMPLATES.rglob("*.html"):
        found = re.findall(r"<script[^>]*\ssrc=[\"'](?:https?:)?//[^\"']*", path.read_text(encoding="utf-8"))
        assert not found, f"{path.name}: {found}"


def test_local_files_are_served(client):
    html = client.get("/").get_data(as_text=True)
    for name in ("css/tailwind.css", "js/vendor/lucide-0.468.0.min.js"):
        assert f"/static/{name}" in html
        assert client.get(f"/static/{name}").status_code == 200


def test_public_policy_allows_only_stripe_as_other_host(client):
    assert script_src(client.get("/")) == "script-src 'self' 'unsafe-inline' https://js.stripe.com"


@pytest.mark.parametrize("path", ["/login", "/recover", "/setup", "/no-such-page"])
def test_admin_policy_needs_a_nonce(client, path):
    first, second = client.get(ADMIN + path), client.get(ADMIN + path)
    nonce = re.fullmatch(r"script-src 'self' 'nonce-([\w-]{20,})'", script_src(first)).group(1)
    assert script_src(first) != script_src(second)                 # a new value on every page
    html = first.get_data(as_text=True)
    inline = re.findall(r"<script(?![^>]*\ssrc=)([^>]*)>", html)
    assert inline and all(f'nonce="{nonce}"' in tag for tag in inline)


def test_admin_policy_is_not_used_for_lookalike_addresses(client):
    assert "'unsafe-inline'" in script_src(client.get(ADMIN + "x"))


@pytest.mark.parametrize("path", ADMIN_TEMPLATES, ids=lambda p: p.name)
def test_admin_templates_have_no_inline_code(path):
    """The admin policy blocks onclick="..." and plain <script> blocks: use data-... attributes and static/js instead."""
    text = path.read_text(encoding="utf-8")
    assert not re.findall(r"\son[a-z]+\s*=\s*[\"']|javascript:", text)
    for tag in re.findall(r"<script(?![^>]*\ssrc=)([^>]*)>", text):
        assert "csp_nonce()" in tag or "application/json" in tag


def test_authenticator_qr_code_stays_on_white():
    """The dark theme repaints .bg-white dark blue, which made the black QR code nearly invisible."""
    text = (TEMPLATES / "admin_auth" / "enroll.html").read_text(encoding="utf-8")
    tag = re.search(r'<img src="{{ qr }}"[^>]*>', text).group(0)
    assert "background:#fff !important" in tag
