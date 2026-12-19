"""Outgoing mail: implicit TLS on port 465 (VentraIP), STARTTLS on 587, never plain text."""
import os
import ssl
import unittest
from unittest import mock

from flask import Flask

import auth_common


class FakeSMTP:
    instances = []

    def __init__(self, host, port, timeout=None, context=None):
        self.host, self.port, self.context = host, port, context
        self.started_tls = None
        self.logged_in = None
        self.sent = []
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, context=None):
        self.started_tls = context

    def login(self, user, password):
        self.logged_in = (user, password)

    def send_message(self, msg):
        self.sent.append(msg)


class FakeSMTPSSL(FakeSMTP):
    pass


ENV = {"SMTP_HOST": "ventraip.email", "SMTP_USER": "info@jobflex.com.au", "SMTP_PASSWORD": "x",
       "MAIL_FROM": "JOBFLEX <noreply@jobflex.com.au>"}


class SmtpSecurityTests(unittest.TestCase):
    def setUp(self):
        FakeSMTP.instances = []
        self.app = Flask(__name__)

    def send(self, **env):
        values = dict(ENV, **env)
        with mock.patch.dict(os.environ, values, clear=False), \
                mock.patch.object(auth_common.smtplib, "SMTP", FakeSMTP), \
                mock.patch.object(auth_common.smtplib, "SMTP_SSL", FakeSMTPSSL), \
                self.app.app_context():
            for key in ("SMTP_PORT", "SMTP_SECURITY"):
                if key not in env:
                    os.environ.pop(key, None)
            auth_common.send_email("someone@example.com", "Hello", "Body")
        self.assertEqual(len(FakeSMTP.instances), 1)
        return FakeSMTP.instances[0]

    def test_port_465_uses_implicit_tls_with_certificate_check(self):
        smtp = self.send(SMTP_PORT="465")
        self.assertIsInstance(smtp, FakeSMTPSSL)
        self.assertEqual((smtp.host, smtp.port), ("ventraip.email", 465))
        self.assertIsInstance(smtp.context, ssl.SSLContext)
        self.assertEqual(smtp.context.verify_mode, ssl.CERT_REQUIRED)
        self.assertIsNone(smtp.started_tls)
        self.assertEqual(smtp.logged_in, ("info@jobflex.com.au", "x"))
        self.assertEqual(len(smtp.sent), 1)

    def test_port_587_uses_starttls_with_certificate_check(self):
        smtp = self.send(SMTP_PORT="587")
        self.assertNotIsInstance(smtp, FakeSMTPSSL)
        self.assertIsInstance(smtp.started_tls, ssl.SSLContext)
        self.assertEqual(smtp.started_tls.verify_mode, ssl.CERT_REQUIRED)
        self.assertEqual(len(smtp.sent), 1)

    def test_default_port_is_587_starttls(self):
        smtp = self.send()
        self.assertEqual(smtp.port, 587)
        self.assertIsNotNone(smtp.started_tls)

    def test_explicit_security_overrides_port_guess(self):
        smtp = self.send(SMTP_PORT="2465", SMTP_SECURITY="SSL")
        self.assertIsInstance(smtp, FakeSMTPSSL)
        smtp_values = auth_common.smtp_settings
        with mock.patch.dict(os.environ, {"SMTP_PORT": "465", "SMTP_SECURITY": "starttls"}):
            self.assertEqual(smtp_values(), (465, "starttls"))

    def test_unknown_security_value_never_means_plain_text(self):
        with mock.patch.dict(os.environ, {"SMTP_PORT": "25", "SMTP_SECURITY": "none"}):
            self.assertEqual(auth_common.smtp_settings(), (25, "starttls"))

    def test_failure_is_logged_without_raising(self):
        def boom(*a, **k):
            raise OSError("down")
        with mock.patch.dict(os.environ, dict(ENV, SMTP_PORT="465")), \
                mock.patch.object(auth_common.smtplib, "SMTP_SSL", boom), \
                self.app.app_context(), \
                mock.patch.object(self.app.logger, "exception") as logged:
            auth_common.send_email("someone@example.com", "Hello", "Body")
        logged.assert_called_once()


if __name__ == "__main__":
    unittest.main()
