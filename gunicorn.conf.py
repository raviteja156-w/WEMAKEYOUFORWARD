"""Web server settings. gunicorn reads this file by itself when it is started from this folder, so the Azure App
Service startup command is simply:  gunicorn app:app
(procfile and render.yaml pass the same values on the command line, which take priority there.)"""
import os

bind = f"0.0.0.0:{os.environ.get('PORT', '8000')}"
worker_class = "gthread"
# Worker processes per server. App Service Basic/Standard B1/S1 has 1 CPU: set WEB_CONCURRENCY=2 there.
workers = int(os.environ.get("WEB_CONCURRENCY") or 4)
threads = 8
timeout = 60                    # the AI calls answer within 35 seconds or give up
graceful_timeout = 30
keepalive = 5
max_requests = 2000             # recycle workers now and then (guards against slow memory leaks)
max_requests_jitter = 200
worker_tmp_dir = "/dev/shm" if os.path.isdir("/dev/shm") else None  # nosec B108 - avoids stalls on slow disks
errorlog = "-"
accesslog = None                # addresses can contain private codes; Application Insights records requests without them
