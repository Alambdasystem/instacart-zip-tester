"""Focused contract tests for server-side restaurant API proxying."""
import json
import os
import unittest
import io
from urllib.parse import parse_qs, urlsplit
from urllib.error import HTTPError
from unittest.mock import patch

import restaurant_api as api


class Response:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, _limit):
        return json.dumps(self.body).encode()


class RestaurantAPITests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"XBYTE_RESTAURANT_API_KEY": "test-secret"}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)

    @patch.object(api, "urlopen")
    def test_search_wraps_upstream_and_marks_zip_unverified(self, urlopen):
        payload = {"status_code": 200, "response": {"results": [{"Restaurant Name": "Sample", "Restaurant Url": "https://www.ubereats.com/store/sample"}]}, "request_log": {"requests_url": "https://dl295.xbyteapi.com/restaurant_list?apikey=test-secret", "request_id": "REQ_TEST"}}
        urlopen.return_value = Response(payload)
        result = api.search("ubereats", "burgers", "63131", "1")
        urlopen.assert_called_once()
        request = urlopen.call_args.args[0]
        self.assertEqual(request.get_header("X-api-key"), "test-secret")
        self.assertNotIn("test-secret", request.full_url)
        self.assertNotIn("apikey=", request.full_url.lower())
        self.assertNotIn("X-api-key", request.headers)
        self.assertEqual(result["provider"], "ubereats")
        self.assertEqual(result["data"]["response"]["results"][0]["Restaurant Name"], "Sample")
        self.assertNotIn("requests_url", result["data"]["request_log"])
        self.assertNotIn("test-secret", json.dumps(result))
        self.assertFalse(result["location"]["verified"])
        request_url = urlopen.call_args.args[0].full_url
        self.assertIn("Chain=Ubereats", request_url)
        self.assertIn("Zipcode=63131", request_url)
        self.assertEqual(parse_qs(urlsplit(request_url).query)["Keyword"], ["Burgers"])

    @patch.object(api, "urlopen")
    def test_search_normalizes_voice_query_burger_to_provider_category(self, urlopen):
        urlopen.return_value = Response({"status_code": 200, "response": {"results": []}})
        result = api.search("doordash", "burger", "63131")
        request_url = urlopen.call_args.args[0].full_url
        self.assertEqual(result["keyword"], "burger")
        self.assertEqual(parse_qs(urlsplit(request_url).query)["Keyword"], ["Burgers"])

    @patch.object(api, "urlopen")
    def test_search_separates_price_limit_from_burger_keyword(self, urlopen):
        urlopen.return_value = Response({"status_code": 200, "response": {"results": []}})
        result = api.search("ubereats", "best place to have burger under $20", "63131")
        request_url = urlopen.call_args.args[0].full_url
        self.assertEqual(parse_qs(urlsplit(request_url).query)["Keyword"], ["Burgers"])
        self.assertEqual(result["keyword"], "best place to have burger under $20")
        self.assertEqual(result["provider_keyword"], "Burgers")
        self.assertEqual(result["menu_price_filter"], {"maximum_menu_item_price": 20.0, "currency": "USD"})

    @patch.object(api, "urlopen")
    def test_search_capitalizes_provider_category_keyword(self, urlopen):
        urlopen.return_value = Response({"status_code": 200, "response": {"results": []}})
        api.search("ubereats", "pizza", "63131")
        request_url = urlopen.call_args.args[0].full_url
        self.assertEqual(parse_qs(urlsplit(request_url).query)["Keyword"], ["Pizza"])

    @patch.object(api, "urlopen")
    def test_menu_preserves_vendor_menu_and_sends_url_server_side(self, urlopen):
        payload = {"Menu Status": "Available", "categories": [{"name": "Burgers", "items": [{"name": "Burger", "price": 14.39, "image_url": "https://img.example/item.jpg"}]}]}
        urlopen.return_value = Response(payload)
        url = "https://www.ubereats.com/store/sample/abc"
        result = api.menu("ubereats", url)
        self.assertEqual(result["data"], payload)
        self.assertEqual(result["restaurant_url"], url)
        request = urlopen.call_args.args[0]
        self.assertEqual(request.get_header("X-api-key"), "test-secret")
        self.assertNotIn("test-secret", request.full_url)
        self.assertNotIn("apikey=", request.full_url.lower())
        self.assertNotIn("X-api-key", request.headers)
        self.assertIn("Restaurant_Url=", urlopen.call_args.args[0].full_url)

    def test_rejects_provider_mismatched_menu_url(self):
        with self.assertRaises(api.RestaurantAPIError) as raised:
            api.menu("ubereats", "https://www.doordash.com/store/sample")
        self.assertEqual(raised.exception.code, "invalid_restaurant_url")

    def test_rejects_malformed_menu_url_without_server_error(self):
        with self.assertRaises(api.RestaurantAPIError) as raised:
            api.menu("ubereats", "https://www.ubereats.com:bad/store/sample")
        self.assertEqual(raised.exception.http_status, 422)

    def test_rejects_invalid_search_inputs(self):
        with self.assertRaises(api.RestaurantAPIError):
            api.search("ubereats", "burgers", "6313", 1)
        with self.assertRaises(api.RestaurantAPIError):
            api.search("instacart", "burgers", "63131", 1)

    @patch.object(api, "urlopen")
    def test_missing_key_is_a_safe_configuration_error(self, urlopen):
        with patch.dict(os.environ, {"XBYTE_RESTAURANT_API_KEY": "", "XBYTE_API_KEY": "", "XBYTE_GROCERY_API_KEY": ""}):
            with self.assertRaises(api.RestaurantAPIError) as raised:
                api.search("ubereats", "burgers", "63131", 1)
        self.assertEqual(raised.exception.http_status, 503)
        urlopen.assert_not_called()

    @patch.object(api, "urlopen")
    def test_rejects_non_success_supplier_payload_status(self, urlopen):
        urlopen.return_value = Response({"status_code": 401, "message": "unauthorized"})
        with self.assertRaises(api.RestaurantAPIError) as raised:
            api.search("doordash", "pizza", "63103", 1)
        self.assertEqual(raised.exception.http_status, 502)
        self.assertEqual(raised.exception.code, "provider_request_rejected")

    @patch.object(api, "urlopen")
    def test_reports_only_numeric_upstream_http_status(self, urlopen):
        body = b'{"error":"bad request; apikey=leaked"}'
        urlopen.side_effect = HTTPError("https://dl295.xbyteapi.com/restaurant_list", 401, "Unauthorized", {}, io.BytesIO(body))
        with self.assertRaises(api.RestaurantAPIError) as raised:
            api.search("ubereats", "pizza", "63131", 1)
        self.assertEqual(raised.exception.upstream_status, 401)
        self.assertNotIn("test-secret", str(raised.exception))
        self.assertNotIn("leaked", raised.exception.upstream_message)

    @patch.object(api, "urlopen")
    def test_missing_zip_distinct_from_keyword_or_provider_outage(self, urlopen):
        body = json.dumps({"response": [{"error": "Zipcode '63139' not found for Chain 'Ubereats'."}]}).encode()
        urlopen.side_effect = HTTPError(api.UPSTREAM, 400, "Bad Request", {}, io.BytesIO(body))
        with self.assertRaises(api.RestaurantAPIError) as raised:
            api.search("ubereats", "burger", "63139")
        self.assertEqual((raised.exception.http_status, raised.exception.code), (404, "unsupported_zip"))

    @patch.object(api, "emit")
    @patch.object(api, "urlopen")
    def test_keyword_not_found_is_a_clear_422_with_vendor_reference(self, urlopen, emit):
        payload = {
            "request_log": {"request_id": "REQ_TEST_123", "requests_url": "https://dl295.xbyteapi.com/?apikey=test-secret"},
            "response": [{"error": "Keyword 'Hot dogs' not found"}],
        }
        body = json.dumps(payload).encode()
        urlopen.side_effect = HTTPError("https://dl295.xbyteapi.com/restaurant_list", 400, "Bad Request", {}, io.BytesIO(body))
        with self.assertRaises(api.RestaurantAPIError) as raised:
            api.search("ubereats", "hot dogs", "63131", 1)
        error = raised.exception
        self.assertEqual(error.http_status, 422)
        self.assertEqual(error.code, "unsupported_keyword")
        self.assertEqual(error.upstream_status, 400)
        self.assertEqual(error.upstream_message, "Keyword 'Hot dogs' not found")
        self.assertEqual(error.upstream_request_id, "REQ_TEST_123")
        self.assertNotIn("test-secret", error.upstream_message)
        emit.assert_called_once_with(
            "restaurant_provider_error", provider="ubereats", status="unsupported_keyword",
            upstream_status=400, upstream_request_id="REQ_TEST_123",
        )


if __name__ == "__main__":
    unittest.main()
