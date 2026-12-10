"""Structured request telemetry with explicit field allowlisting and redaction."""
import contextvars
import json
import time
from urllib.parse import urlsplit, urlunsplit

REQUEST_ID = contextvars.ContextVar("request_id", default=None)

_ALLOWED = {
    "status", "provider", "http_status", "duration_ms", "upstream_status",
    "upstream_request_id", "method", "path", "stage", "error_type",
    "error_code", "error_codes", "provider_error", "query_count", "queries",
    "search_query", "zip", "postal_code", "selected_store_id", "store_id",
    "retailer", "mode", "app_mode", "search_mode", "browse_mode", "flow",
    "department", "category", "providers", "keyword", "page", "page_count",
    "offset", "limit", "search_id", "checkout_id", "line_count", "item_ids",
    "item_count", "image_count", "missing_image_count", "image_hosts",
    "coverage_complete", "missing_queries", "cache_hit", "cache_sources",
    "source_provider", "source_providers", "result_index", "product_id",
    "product_name", "product_url", "image_url", "image_host", "image_present", "external_id",
    "price", "size", "brand", "currency", "response_bytes", "request_bytes",
    "store_count", "record_count", "record_collection", "input_fields",
    "partial_errors", "upstream_page_count", "upstream_cache_hit", "in_stock",
    "availability", "filtered_count", "raw_record_count", "matched_count",
    "pagination_complete", "location_match_count", "store_match_count",
    "rejected_location_count", "rejected_store_count", "total_records",
}
_URL_FIELDS = {"image_url", "product_url"}
_LIST_FIELDS = {"queries", "providers", "item_ids", "missing_queries", "source_providers", "input_fields", "partial_errors", "error_codes"}
_MAX_TEXT = 500
_MAX_LIST = 100


def _clean_url(value):
    if not isinstance(value, str) or not value:
        return value
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return "<invalid-url>"
        # Keep the public host and path for image/product debugging, but drop
        # query strings and fragments, which can carry signed or tracking data.
        host = parsed.hostname
        if parsed.port:
            host = f"{host}:{parsed.port}"
        return urlunsplit((parsed.scheme, host, parsed.path[:1000], "", ""))[:1200]
    except (TypeError, ValueError):
        return "<invalid-url>"


def _clean_value(key, value):
    if key in _URL_FIELDS:
        return _clean_url(value)
    if key in _LIST_FIELDS and isinstance(value, (list, tuple)):
        return [str(item)[:_MAX_TEXT] for item in value[:_MAX_LIST]]
    if key == "image_hosts" and isinstance(value, dict):
        return {str(host)[:200]: int(count) for host, count in list(value.items())[:50] if isinstance(count, (int, float))}
    if isinstance(value, str):
        return value[:_MAX_TEXT]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return None


def emit(event, **fields):
    row = {"event": str(event)[:100], "at": round(time.time(), 3), "request_id": REQUEST_ID.get()}
    row.update({key: _clean_value(key, value) for key, value in fields.items() if key in _ALLOWED})
    print(json.dumps(row, separators=(",", ":")), flush=True)
