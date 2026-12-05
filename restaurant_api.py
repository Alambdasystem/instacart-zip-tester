"""Server-side proxy for X-Byte restaurant listing and menu endpoints."""
import json
import os
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen


UPSTREAM = "https://dl295.xbyteapi.com"
PROVIDERS = {
    "ubereats": ("Ubereats", {"ubereats.com"}),
    "doordash": ("Doordash", {"doordash.com"}),
}


class RestaurantAPIError(Exception):
    def __init__(self, http_status, code, message, upstream_status=None, upstream_message=None):
        super().__init__(message)
        self.http_status = http_status
        self.code = code
        self.message = message
        self.upstream_status = upstream_status
        self.upstream_message = upstream_message


def _credentials():
    return (os.getenv("XBYTE_RESTAURANT_API_KEY") or
            os.getenv("XBYTE_API_KEY") or
            os.getenv("XBYTE_GROCERY_API_KEY") or "").strip()


def _sanitize_upstream(value):
    """Never return the upstream diagnostic URL, which includes the API key."""
    if isinstance(value, dict):
        return {key: _sanitize_upstream(item) for key, item in value.items()
                if str(key).lower().replace("_", "") not in {"requesturl", "requestsurl"}}
    if isinstance(value, list):
        return [_sanitize_upstream(item) for item in value]
    if isinstance(value, str):
        return re.sub(r"(?i)([?&]apikey=)[^&\s]+", r"\1<redacted>", value)
    return value


def _provider_error_message(exc, key):
    try:
        raw = exc.read(4096)
    except OSError:
        raw = b""
    message = ""
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        payload = None
    if isinstance(payload, dict):
        for field in ("message", "error", "detail", "reason"):
            value = payload.get(field)
            if isinstance(value, str) and value.strip():
                message = value.strip()
                break
    if not message:
        message = raw.decode("utf-8", errors="replace").strip()
    if key:
        message = message.replace(key, "<redacted>")
    message = re.sub(r"(?i)(apikey=)[^&\s]+", r"\1<redacted>", message)
    return message[:300] or None


def _provider(provider):
    if not isinstance(provider, str) or provider.lower() not in PROVIDERS:
        raise RestaurantAPIError(422, "invalid_provider", "provider must be ubereats or doordash.")
    return provider.lower(), PROVIDERS[provider.lower()]


def _fetch(path, params):
    key = _credentials()
    if not key:
        raise RestaurantAPIError(503, "provider_not_configured", "Restaurant search is not configured.")
    query = urlencode({"apikey": key, **params})
    request = Request(f"{UPSTREAM}/{path}?{query}", headers={"Accept": "*/*", "User-Agent": "Mozilla/5.0 (compatible; AlambdaRestaurantAPI/1.0)"})
    try:
        with urlopen(request, timeout=20) as response:
            raw = response.read(5_000_001)
            if len(raw) > 5_000_000:
                raise RestaurantAPIError(502, "provider_response_too_large", "The restaurant provider returned an oversized response.")
    except RestaurantAPIError:
        raise
    except HTTPError as exc:
        message = _provider_error_message(exc, key)
        raise RestaurantAPIError(502, "provider_http_error", "The restaurant provider could not complete the request.", upstream_status=exc.code, upstream_message=message) from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise RestaurantAPIError(502, "provider_unavailable", "The restaurant provider is temporarily unavailable.") from exc
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RestaurantAPIError(502, "provider_invalid_response", "The restaurant provider returned invalid JSON.") from exc
    if not isinstance(data, (dict, list)):
        raise RestaurantAPIError(502, "provider_invalid_response", "The restaurant provider returned an unexpected response.")
    if isinstance(data, dict) and "status_code" in data:
        try:
            status = int(data["status_code"])
        except (TypeError, ValueError):
            status = 0
        if not 200 <= status < 300:
            raise RestaurantAPIError(502, "provider_request_rejected", "The restaurant provider rejected the request.")
    return _sanitize_upstream(data)


def search(provider, keyword, zip_code, page=1):
    provider, (chain, _) = _provider(provider)
    if not isinstance(keyword, str) or not keyword.strip() or len(keyword.strip()) > 100:
        raise RestaurantAPIError(422, "invalid_request", "keyword must contain 1–100 characters.")
    keyword = keyword.strip()
    if not isinstance(zip_code, str) or len(zip_code) != 5 or not zip_code.isdigit():
        raise RestaurantAPIError(422, "invalid_request", "zip must contain five digits.")
    try:
        page = int(page)
    except (TypeError, ValueError) as exc:
        raise RestaurantAPIError(422, "invalid_request", "page must be a positive integer.") from exc
    if page < 1 or page > 100:
        raise RestaurantAPIError(422, "invalid_request", "page must be between 1 and 100.")
    upstream_keyword = keyword[:1].upper() + keyword[1:]
    if upstream_keyword.casefold() in {"burger", "hamburger", "burgers", "hamburgers"}:
        # X-Byte exposes this category under the plural taxonomy label.
        upstream_keyword = "Burgers"
    data = _fetch("restaurant_list", {"Chain": chain, "Keyword": upstream_keyword, "Zipcode": zip_code, "Page": page})
    return {
        "provider": provider,
        "keyword": keyword,
        "zip": zip_code,
        "page": page,
        "location": {"requested_zip": zip_code, "verified": False,
                     "message": "ZIP is search context; restaurant branch location and delivery eligibility are not verified."},
        "data": data,
    }


def menu(provider, restaurant_url):
    provider, (_, allowed_domains) = _provider(provider)
    if not isinstance(restaurant_url, str) or not restaurant_url.strip() or len(restaurant_url) > 2048:
        raise RestaurantAPIError(422, "invalid_request", "restaurant_url must be a valid provider URL.")
    restaurant_url = restaurant_url.strip()
    try:
        parsed = urlsplit(restaurant_url)
        port = parsed.port
    except ValueError as exc:
        raise RestaurantAPIError(422, "invalid_restaurant_url", "restaurant_url must be a valid HTTPS URL for the selected provider.") from exc
    host = (parsed.hostname or "").lower()
    if (parsed.scheme != "https" or parsed.username or parsed.password or port not in (None, 443)
            or not any(host == domain or host.endswith("." + domain) for domain in allowed_domains)):
        raise RestaurantAPIError(422, "invalid_restaurant_url", "restaurant_url must be an HTTPS URL for the selected provider.")
    data = _fetch("restaurant_menu", {"Chain": PROVIDERS[provider][0], "Restaurant_Url": restaurant_url})
    return {"provider": provider, "restaurant_url": restaurant_url, "data": data}
