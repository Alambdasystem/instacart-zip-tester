"""Allowlisted operational events with no raw restaurant searches or URLs."""
import contextvars
import json
import time

REQUEST_ID = contextvars.ContextVar("request_id", default=None)


def emit(event, **fields):
    allowed = {
        "status", "provider", "http_status", "duration_ms",
        "upstream_status", "upstream_request_id",
    }
    row = {"event": event, "at": round(time.time(), 3), "request_id": REQUEST_ID.get()}
    row.update({key: value for key, value in fields.items() if key in allowed})
    print(json.dumps(row, separators=(",", ":")), flush=True)
