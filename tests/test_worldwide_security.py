"""Tests for: worldwide location API, field encryption, candidate search access, deletion permissions, admin guard.
Pure unit/route tests - no database needed (data-layer functions are exercised through encryption/geo directly)."""
import os
import unittest

os.environ.setdefault("SECRET_KEY", "t" * 40)
os.environ.setdefault("DATA_ENCRYPTION_KEY", "unit-test-encryption-key-0123456789")

import encryption as enc
import geo
import settings_store
import validators as v
from flask import Flask


class GeoApiTests(unittest.TestCase):
    def setUp(self):
        settings_store._cache.clear()
        settings_store.set_location_scope("WORLD")       # these tests cover the worldwide data set
        self.addCleanup(lambda: (settings_store._cache.clear(), settings_store._local.clear()))
        app = Flask(__name__)
        app.register_blueprint(geo.bp)
        self.c = app.test_client()

    def get(self, url):
        return self.c.get(url).get_json()

    def test_country_typeahead(self):
        names = [x["name"] for x in self.get("/api/geo/countries?q=aus")]
        self.assertEqual(names[:2], ["Australia", "Austria"])

    def test_india_hierarchy_state_district_city(self):
        meta = self.get("/api/geo/meta/IN")
        self.assertEqual(meta["labels"], ["State / UT", "District", "City / Area"])
        self.assertIn("Telangana", self.get("/api/geo/states?country=IN&q=tel"))
        self.assertIn("Hyderabad", self.get("/api/geo/districts?country=IN&state=Telangana&q=hyd"))
        self.assertIn("Banjara Hills", self.get("/api/geo/cities?country=IN&state=Telangana&district=Hyderabad&q=banj"))

    def test_australia_mel_gives_melbourne(self):
        self.assertIn("Melbourne", self.get("/api/geo/cities?country=AU&state=Victoria&q=mel"))

    def test_labels_change_per_country(self):
        self.assertEqual(self.get("/api/geo/meta/US")["labels"][1], "County")
        self.assertFalse(self.get("/api/geo/meta/VN")["has_district"])

    def test_global_search_hyd(self):
        labels = [x["label"] for x in self.get("/api/geo/search?q=hyd")]
        self.assertEqual(labels[0], "Hyderabad, Telangana, India")

    def test_every_country_has_data_file(self):
        self.assertGreaterEqual(len(geo.countries()), 240)

    def test_location_matching(self):
        self.assertTrue(geo.location_matches("Hyderabad, Telangana, India", "Hyderabad, Telangana, India"))
        self.assertTrue(geo.location_matches("Sydney, New South Wales, Australia", "Sydney, NSW"))
        self.assertFalse(geo.location_matches("Mumbai", "Sydney, NSW"))

    def test_all_countries_available_to_company_setup(self):
        self.assertGreater(len(v.COUNTRIES), 200)
        self.assertEqual(v.COUNTRIES[0]["code"], "AU")
        self.assertIn("IN", v.COUNTRY_BY_CODE)


class EncryptionTests(unittest.TestCase):
    def test_roundtrip_and_prefix(self):
        token = enc.encrypt("+91 98765 43210")
        self.assertTrue(token.startswith("enc:v1:"))
        self.assertNotIn("98765", token)
        self.assertEqual(enc.decrypt(token), "+91 98765 43210")

    def test_legacy_plaintext_passthrough(self):
        self.assertEqual(enc.decrypt("0400 000 000"), "0400 000 000")

    def test_never_double_encrypts(self):
        once = enc.encrypt("secret")
        self.assertEqual(enc.encrypt(once), once)

    def test_json_columns(self):
        row = enc.encrypt_row("seeker_profiles", {"education": [{"school": "MIT"}], "skills": ["a"]})
        self.assertTrue(row["education"].startswith("enc:v1:"))
        self.assertEqual(row["skills"], ["a"])
        self.assertEqual(enc.decrypt_row("seeker_profiles", row)["education"], [{"school": "MIT"}])

    def test_wrong_key_does_not_crash_and_leaks_nothing(self):
        token = enc.encrypt("hello")
        old = os.environ["DATA_ENCRYPTION_KEY"]
        try:
            os.environ["DATA_ENCRYPTION_KEY"] = "a-completely-different-key-9876543210"
            self.assertEqual(enc.decrypt(token), "")
        finally:
            os.environ["DATA_ENCRYPTION_KEY"] = old

    def test_key_rotation(self):
        token = enc.encrypt("rotate me")
        old = os.environ["DATA_ENCRYPTION_KEY"]
        try:
            os.environ["DATA_ENCRYPTION_KEYS"] = "brand-new-key-aaaaaaaaaaaaaaaaaaaa," + old
            self.assertEqual(enc.decrypt(token), "rotate me")
        finally:
            os.environ.pop("DATA_ENCRYPTION_KEYS", None)


class AccessControlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
        os.environ.setdefault("SUPABASE_SERVICE_ROLE_KEY", "k" * 20)
        import app as application
        cls.app = application.app
        cls.app.config["TESTING"] = True

    def test_guests_cannot_use_candidate_search_or_deletes(self):
        c = self.app.test_client()
        for method, url in [("get", "/api/employer/candidates"), ("post", "/api/employer/applications/1/delete"),
                            ("post", "/api/admin/applications/1/delete"), ("post", "/api/admin/users/seeker/1/resume/delete"),
                            ("post", "/api/admin/jobs/1/delete"), ("post", "/api/admin/users/seeker/1/delete")]:
            self.assertIn(getattr(c, method)(url).status_code, (302, 401, 403, 404), url)

    def test_admin_cannot_be_self_assigned(self):
        c = self.app.test_client()
        self.assertEqual(c.post("/api/demo-role", json={"role": "admin"}).status_code, 403)
        self.assertEqual(c.get("/admin").status_code, 404)          # no public admin URL
        self.assertEqual(c.get("/admin/login").status_code, 404)

    def test_pricing_hidden_before_login(self):
        c = self.app.test_client()
        self.assertEqual(c.get("/pricing").status_code, 302)
        self.assertNotIn(b"/pricing", c.get("/").data)


if __name__ == "__main__":
    unittest.main()
