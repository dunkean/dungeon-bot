"""Request correlation without body, query, identities or credential logging."""
import json
import logging
from time import perf_counter
from uuid import uuid4

logger = logging.getLogger("dungeonbot.requests")


def configure_request_audit():
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
    logger.propagate = False
    logger.setLevel(logging.INFO)


async def audit_request(request, call_next):
    request_id = uuid4().hex  # Never trust a caller's arbitrary header as a log field.
    request.state.request_id = request_id
    began, status = perf_counter(), 500
    try:
        response = await call_next(request)
        status = response.status_code
        response.headers["X-Request-ID"] = request_id
        return response
    finally:
        route = request.scope.get("route")
        method = request.method if request.method in {"GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE"} else "OTHER"
        logger.info(json.dumps({"request_id": request_id, "method": method,
            "route": getattr(route, "path", "unmatched"), "status": status,
            "response_header_ms": round((perf_counter() - began) * 1000, 2)}, separators=(",", ":")))
