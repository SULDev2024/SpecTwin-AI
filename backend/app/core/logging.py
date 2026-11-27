import json
import logging


class SafeFormatter(logging.Formatter):
    """Only emit explicit event codes; never interpolate arbitrary exception content."""

    def format(self, record):
        event = record.msg if record.msg in {"request_failed", "service_started"} else "event"
        return json.dumps({"level": record.levelname, "event": event})


def configure_logging(level):
    handler = logging.StreamHandler()
    handler.setFormatter(SafeFormatter())
    logger = logging.getLogger("spectwin")
    logger.handlers = [handler]
    logger.setLevel(level)
    logger.propagate = False
    # HTTP client debug logs may include request headers or URLs.
    for name in ("httpx", "httpcore", "httpx2", "httpcore2", "google_genai", "google.genai"):
        logging.getLogger(name).setLevel(logging.CRITICAL)
