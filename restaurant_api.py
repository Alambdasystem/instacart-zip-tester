"""Server-side proxy for X-Byte restaurant listing and menu endpoints."""
import json
import os
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
from telemetry import emit


UPSTREAM = "https://dl295.xbyteapi.com"
PROVIDERS = {
    "ubereats": ("Ubereats", {"ubereats.com"}),
    "doordash": ("Doordash", {"doordash.com"}),
}


class RestaurantAPIError(Exception):
    def __init__(self, http_status, code, message, upstream_status=None, upstream_message=None,
                 upstream_request_id=None):
        super().__init__(message)
        self.http_status = http_status
        self.code = code
        self.message = message
        self.upstream_status = upstream_status
        self.upstream_message = upstream_message
        self.upstream_request_id = upstream_request_id


def _credentials():
    return (os.getenv("XBYTE_RESTAURANT_API_KEY") or
            os.getenv("XBYTE_API_KEY") or
            os.getenv("XBYTE_GROCERY_API_KEY") or "").strip()


def _sanitize_upstream(value):
    """Never return the upstream diagnostic URL, which may include legacy credentials."""
    if isinstance(value, dict):
        return {key: _sanitize_upstream(item) for key, item in value.items()
                if str(key).lower().replace("_", "") not in {"requesturl", "requestsurl"}}
    if isinstance(value, list):
        return [_sanitize_upstream(item) for item in value]
    if isinstance(value, str):
        return re.sub(r"(?i)([?&]apikey=)[^&\s]+", r"\1<redacted>", value)
    return value


def _provider_error_details(exc, key):
    try:
        raw = exc.read(8192)
    except OSError:
        raw = b""
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        payload = None
    request_id = None
    message = ""
    if isinstance(payload, dict):
        request_log = payload.get("request_log")
        if isinstance(request_log, dict):
            candidate = request_log.get("request_id")
            if isinstance(candidate, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", candidate):
                request_id = candidate
        for field in ("message", "error", "detail", "reason"):
            value = payload.get(field)
            if isinstance(value, str) and value.strip():
                message = value.strip()
                break
        if not message:
            response = payload.get("response")
            rows = response if isinstance(response, list) else [response]
            for row in rows:
                if not isinstance(row, dict):
                    continue
                for field in ("error", "message", "detail", "reason"):
                    value = row.get(field)
                    if isinstance(value, str) and value.strip():
                        message = value.strip()
                        break
                if message:
                    break
    if not message and raw:
        message = f"X-Byte returned HTTP {exc.code}."
    if key:
        message = message.replace(key, "<redacted>")
    message = re.sub(r"(?i)(apikey=)[^&\s]+", r"\1<redacted>", message)
    message = re.sub(r"https?://\S+", "<redacted-url>", message)
    return message[:300] or None, request_id


_PRICE_LIMIT = re.compile(
    r"\b(?:under|below|less\s+than|up\s+to|at\s+most|max(?:imum)?(?:\s+price)?|no\s+more\s+than)\s*\$?\s*(\d+(?:\.\d{1,2})?)\b",
    re.IGNORECASE,
)
_SEARCH_FILLER = re.compile(
    r"\b(?:the|best|place|places|restaurant|restaurants|to|have|find|show|me|with|serving|serves)\b",
    re.IGNORECASE,
)
_RESTAURANT_KEYWORD_ALIASES = {
    "burger": "Burgers",
    "burgers": "Burgers",
    "hamburger": "Burgers",
    "hamburgers": "Burgers",
}


def normalize_search_keyword(keyword):
    """Separate a simple menu-price ceiling and map verified X-Byte aliases."""
    text = keyword.strip()
    price_limits = [float(match.group(1)) for match in _PRICE_LIMIT.finditer(text)]
    if len(set(price_limits)) > 1:
        raise RestaurantAPIError(422, "invalid_request", "Use one maximum menu-item price per restaurant search.")
    text = _PRICE_LIMIT.sub(" ", text)
    text = re.sub(r"\b(?:near\s+me|nearby)\b", " ", text, flags=re.IGNORECASE)
    text = _SEARCH_FILLER.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip(" ,.-")
    if not text:
        raise RestaurantAPIError(422, "invalid_request", "Include a restaurant dish or category in the search.")
    canonical = _RESTAURANT_KEYWORD_ALIASES.get(text.casefold())
    if canonical is None:
        canonical = text[:1].upper() + text[1:]
    constraints = {"maximum_menu_item_price": price_limits[0], "currency": "USD"} if price_limits else None
    return canonical, constraints


def _provider(provider):
    if not isinstance(provider, str) or provider.lower() not in PROVIDERS:
        raise RestaurantAPIError(422, "invalid_provider", "provider must be ubereats or doordash.")
    return provider.lower(), PROVIDERS[provider.lower()]


def _fetch(path, params):
    key = _credentials()
    if not key:
        raise RestaurantAPIError(503, "provider_not_configured", "Restaurant search is not configured.")
    query = urlencode(params)
    request = Request(f"{UPSTREAM}/{path}?{query}", headers={"Accept": "*/*", "User-Agent": "Mozilla/5.0 (compatible; AlambdaRestaurantAPI/1.0)"})
    request.add_unredirected_header("X-API-Key", key)
    try:
        with urlopen(request, timeout=20) as response:
            raw = response.read(5_000_001)
            if len(raw) > 5_000_000:
                raise RestaurantAPIError(502, "provider_response_too_large", "The restaurant provider returned an oversized response.")
    except RestaurantAPIError:
        raise
    except HTTPError as exc:
        message, upstream_request_id = _provider_error_details(exc, key)
        chain = str(params.get("Chain", "")).casefold()
        keyword_not_found = (
            exc.code == 400 and message is not None
            and "keyword" in message.casefold()
            and any(term in message.casefold() for term in ("not found", "not supported", "invalid"))
        )
        zip_not_found = (path == "restaurant_list" and exc.code == 400 and message
                         and re.search(r"zip\s*code.*not found", message, re.I))
        status = "unsupported_zip" if zip_not_found else "unsupported_keyword" if keyword_not_found else "provider_http_error"
        emit(
            "restaurant_provider_error",
            provider=chain,
            status=status,
            upstream_status=exc.code,
            upstream_request_id=upstream_request_id,
        )
        if zip_not_found:
            raise RestaurantAPIError(
                404, "unsupported_zip", "Restaurant listings are unavailable for this ZIP. Try another ZIP.",
                upstream_status=exc.code, upstream_request_id=upstream_request_id,
            ) from exc
        if keyword_not_found:
            raise RestaurantAPIError(
                422, "unsupported_keyword",
                "X-Byte does not support this restaurant search keyword. Try a supported dish category.",
                upstream_status=exc.code, upstream_message=message,
                upstream_request_id=upstream_request_id,
            ) from exc
        raise RestaurantAPIError(
            502, "provider_http_error", "The restaurant provider could not complete the request.",
            upstream_status=exc.code, upstream_message=message,
            upstream_request_id=upstream_request_id,
        ) from exc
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
    upstream_keyword, menu_price_filter = normalize_search_keyword(keyword)
    data = _fetch("restaurant_list", {"Chain": chain, "Keyword": upstream_keyword, "Zipcode": zip_code, "Page": page})
    result = {
        "provider": provider,
        "keyword": keyword,
        "provider_keyword": upstream_keyword,
        "zip": zip_code,
        "page": page,
        "location": {"requested_zip": zip_code, "verified": False,
                     "message": "ZIP is search context; restaurant branch location and delivery eligibility are not verified."},
        "data": data,
    }
    if menu_price_filter:
        result["menu_price_filter"] = menu_price_filter
    return result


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
