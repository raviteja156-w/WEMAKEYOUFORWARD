"""Real visitor address behind Cloudflare -> Azure App Service.

Rate limits, login lockouts, the admin IP allow-list and the admin audit log all read request.remote_addr.
After ProxyFix that is the last hop written by Azure, which is Cloudflare's own address (often with ":port"),
so every visitor would look the same. This middleware puts the real visitor address there instead.

CF-Connecting-IP is believed ONLY when the request really arrived from a Cloudflare address; anyone can type
that header when calling the server directly.
"""
import ipaddress

# https://www.cloudflare.com/ips/ (read 14 Dec 2026; the list changes very rarely). If Cloudflare adds a range that
# is missing here, visitors through it share one address for rate limits - annoying, but never less secure.
CLOUDFLARE_RANGES = [ipaddress.ip_network(n) for n in (
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22", "141.101.64.0/18",
    "108.162.192.0/18", "190.93.240.0/20", "188.114.96.0/20", "197.234.240.0/22", "198.41.128.0/17",
    "162.158.0.0/15", "104.16.0.0/13", "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22",
    "2400:cb00::/32", "2606:4700::/32", "2803:f800::/32", "2405:b500::/32", "2405:8100::/32",
    "2a06:98c0::/29", "2c0f:f248::/32")]


def parse_ip(value):
    """'1.2.3.4', '1.2.3.4:5678', '[2400::1]:443' or '2400::1' -> ip_address, else None."""
    value = (value or "").strip()
    if value.startswith("["):
        value = value[1:].split("]")[0]
    elif value.count(":") == 1:
        value = value.split(":")[0]
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return None
    return getattr(ip, "ipv4_mapped", None) or ip


def is_cloudflare(ip):
    return any(ip.version == net.version and ip in net for net in CLOUDFLARE_RANGES)


class ClientIPMiddleware:
    """Must sit INSIDE ProxyFix, so REMOTE_ADDR already holds the address of the last proxy hop."""

    def __init__(self, wsgi_app):
        self.wsgi_app = wsgi_app

    def __call__(self, environ, start_response):
        peer = parse_ip(environ.get("REMOTE_ADDR"))
        if peer:
            visitor = parse_ip(environ.get("HTTP_CF_CONNECTING_IP")) if is_cloudflare(peer) else None
            environ["REMOTE_ADDR"] = str(visitor or peer)
        return self.wsgi_app(environ, start_response)
