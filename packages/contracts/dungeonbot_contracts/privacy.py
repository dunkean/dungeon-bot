"""Protect ticket-bearing WebSocket URLs even in Uvicorn's error logger."""

import logging
import re


class RedactSocketTickets(logging.Filter):
    def filter(self, record):
        message = record.getMessage()
        record.msg = re.sub(
            r'([?&](?:ticket|token)=)[^&\s"\']+', r"\1[REDACTED]", message, flags=re.IGNORECASE
        )
        record.args = ()
        return True


def configure_private_logging():
    for name in ("uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        if not any(isinstance(filter_, RedactSocketTickets) for filter_ in logger.filters):
            logger.addFilter(RedactSocketTickets())
