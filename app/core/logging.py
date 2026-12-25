import logging
from contextvars import ContextVar

request_id_var: ContextVar[str] = ContextVar("request_id", default="-")


class _RequestIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get()
        return True


def configure_logging(level: str = "INFO") -> None:
    """Log to stderr with the current request ID on every line."""
    handler = logging.StreamHandler()
    handler.addFilter(_RequestIdFilter())
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s [%(request_id)s] %(name)s: %(message)s")
    )
    handler._image_processor = True  # type: ignore[attr-defined]
    root = logging.getLogger()
    # Replace only our own handler (safe to call twice); leave any others in place.
    root.handlers = [h for h in root.handlers if not getattr(h, "_image_processor", False)]
    root.addHandler(handler)
    root.setLevel(level)
