from __future__ import annotations

import unittest
from unittest.mock import Mock, patch

from app.services.hithink_rest_provider import RATE_LIMIT_BACKOFF_SECONDS, HithinkRestProvider
from app.services.market_data_provider import ProviderError


def _envelope_response(code: int, message: str = "", data: dict | None = None) -> Mock:
    response = Mock()
    response.status_code = 200
    response.json.return_value = {"code": code, "message": message, "data": data, "request_id": "req-1"}
    return response


class RateLimitRetryTests(unittest.TestCase):
    def setUp(self):
        self.provider = HithinkRestProvider(api_key="test-key")

    def tearDown(self):
        self.provider.close()

    def test_a_429_retries_after_the_configured_backoff_and_then_succeeds(self):
        """A rate-limited response must be transparently retried (not
        surfaced as an error) once the vendor's own limiter has had a
        chance to clear -- see RATE_LIMIT_BACKOFF_SECONDS' own comment for
        why that's a short, empirically-measured gap rather than a long
        fixed penalty."""
        responses = [_envelope_response(429, "request limit exceeded"), _envelope_response(0, data={"item": []})]
        get_mock = Mock(side_effect=responses)
        with patch.object(self.provider._client, "get", get_mock), patch("time.sleep") as sleep_mock:
            envelope = self.provider._get("/api/a-share/prices/snapshot", {"thscodes": "600519.SH"})
        self.assertEqual(envelope["code"], 0)
        self.assertEqual(get_mock.call_count, 2)
        sleep_mock.assert_called_once_with(RATE_LIMIT_BACKOFF_SECONDS)

    def test_a_429_retry_prints_so_it_is_observable_in_production(self):
        """This retry used to be a completely silent 20s stall -- see
        _get's own comment on why this needs to leave a trace (stdout is
        journald-captured for both the web service and the job scripts)."""
        responses = [_envelope_response(429, "request limit exceeded"), _envelope_response(0, data={"item": []})]
        with patch.object(self.provider._client, "get", Mock(side_effect=responses)), \
                patch("time.sleep"), patch("builtins.print") as print_mock:
            self.provider._get("/api/a-share/prices/snapshot", {"thscodes": "600519.SH"})
        self.assertTrue(print_mock.called)
        self.assertIn("429", print_mock.call_args[0][0])

    def test_persistent_429_across_every_retry_still_raises(self):
        responses = [_envelope_response(429, "request limit exceeded")] * 10
        with patch.object(self.provider._client, "get", Mock(side_effect=responses)), patch("time.sleep"):
            with self.assertRaises(ProviderError):
                self.provider._get("/api/a-share/prices/snapshot", {"thscodes": "600519.SH"})

    def test_non_retryable_code_raises_immediately_without_sleeping(self):
        response = _envelope_response(3004, "目标类型不支持该能力")
        with patch.object(self.provider._client, "get", Mock(return_value=response)), patch("time.sleep") as sleep_mock:
            with self.assertRaises(ProviderError):
                self.provider._get("/api/a-share/prices/snapshot", {"thscodes": "600519.SH"})
        sleep_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
