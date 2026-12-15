from __future__ import annotations

import unittest

from fastapi.testclient import TestClient

from app.main import app


class StaticCachingTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def test_imported_modules_must_be_revalidated(self):
        # market-emotion.js is imported by main.js without a ?v= version, so
        # only this header stops browsers reusing a stale copy after deploys.
        response = self.client.get("/static/js/market-emotion.js")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-cache")
        self.assertIn("etag", response.headers)

    def test_unchanged_file_revalidates_with_a_cheap_304(self):
        first = self.client.get("/static/app.css")
        second = self.client.get("/static/app.css", headers={"If-None-Match": first.headers["etag"]})
        self.assertEqual(second.status_code, 304)
        self.assertEqual(second.headers["cache-control"], "no-cache")


if __name__ == "__main__":
    unittest.main()
