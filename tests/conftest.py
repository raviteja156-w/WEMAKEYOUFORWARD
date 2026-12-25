"""Runs before any test module is imported: cuts every connection to real services.

python-dotenv never overrides variables that already exist, so setting them here means a developer's real .env
(live database, Stripe, email, AI) can never be used by the tests. Every Supabase client becomes FakeSupabase.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.update({
    "SECRET_KEY": "t" * 40,
    "DATA_ENCRYPTION_KEY": "unit-test-encryption-key-0123456789",
    "SUPABASE_URL": "https://offline.supabase.invalid",
    "SUPABASE_SERVICE_ROLE_KEY": "offline-service-key",
    "SUPABASE_ANON_KEY": "offline-public-key",
    "JOBFLEX_DEMO_MODE": "", "SESSION_COOKIE_SECURE": "0", "ADMIN_ENV": "", "WEBSITE_SITE_NAME": "",
    "JOBFLEX_SEED_DEMO": "", "NEXORA_SEED_DEMO": "", "PUBLIC_BASE_URL": "", "ALLOWED_HOSTS": "",
    "SUPABASE_PASSWORD_RESET_REDIRECT_URL": "", "SUPABASE_EMPLOYER_CONFIRM_REDIRECT_URL": "",
    "GROQ_API_KEY": "", "SMTP_HOST": "", "STRIPE_SECRET_KEY": "", "STRIPE_WEBHOOK_SECRET": "",
    "APPLICATIONINSIGHTS_CONNECTION_STRING": "", "ADMIN_ALLOWED_IPS": "", "ADMIN_URL_PATH": "",
    "AUTH_RATE_LIMIT_PER_MINUTE": "1000",        # test_cybersecurity checks the limiter with its own value
})

import supabase  # noqa: E402

from tests.fake_supabase import FakeSupabase  # noqa: E402

FAKE = FakeSupabase()
supabase.create_client = lambda url, key, *a, **k: FAKE      # must happen before `import db`

import app as app_module  # noqa: E402  (also copies the sample job board into FAKE, as a first local run does)
import auth_common  # noqa: E402
import employer_auth  # noqa: E402
import job_alerts  # noqa: E402
import job_store  # noqa: E402
import price_plans  # noqa: E402
import security  # noqa: E402
import settings_store  # noqa: E402
import seeker_auth  # noqa: E402



class RunNow:
    """Emails and alerts normally run in the background. In the tests they run at once, in order."""

    def submit(self, work):
        work()


auth_common._background = RunNow()
job_alerts.CHECK_EVERY = float("inf")       # page views start no alerts; the tests call run_due() themselves

with app_module.app.app_context():
    assert employer_auth.seed_demo("OfflineDemo123") == 1    # the older tests sign in as employer 1 / seeker 1
    assert seeker_auth.seed_demo("OfflineDemo123") == 1


@pytest.fixture(autouse=True)
def _clean_state():
    """Every test starts from the same data, whatever the test before it changed or deleted."""
    state = FAKE.snapshot()
    hosts = os.environ.get("ALLOWED_HOSTS", "")
    yield
    FAKE.restore(state)
    os.environ["ALLOWED_HOSTS"] = hosts
    job_store._cache.update(at=-1e9, jobs=None)
    security._hits.clear()
    price_plans.clear_cache()
    settings_store._cache.clear()
    settings_store._local.clear()


@pytest.fixture
def fake_db():
    return FAKE
