"""Bounded, deduplicated, secret-sanitized logging for VenusPilot.

Three-layer KISS logging architecture (zero external dependencies):
1. In-memory thread-safe ring buffer (`RingBufferLogHandler`, `deque(maxlen=500)`):
   captures WARNING/ERROR/CRITICAL plus explicitly marked INFO milestone events
   (`extra={"event": "..."}` or `extra={"milestone": True}`), deduplicates repeats
   within 5 minutes, truncates tracebacks to the last 15 lines, and masks secrets.
2. Bounded persistent SQLite `event_log` table (max 1,000 rows, max 30 days)
   updated only on important/milestone events (never on the hot 30s poll loop).
3. Docker `json-file` log rotation (`max-size: 10m`, `max-file: 5`).
"""

from __future__ import annotations

from collections import deque
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import queue
import re
import sys
import threading
import time
import traceback
from typing import TYPE_CHECKING, Any, Callable, Sequence

if TYPE_CHECKING:
    from venuspilot.core.storage import Storage

RING_BUFFER_MAXLEN = 500
DEDUP_WINDOW_S = 300.0
MAX_TRACEBACK_LINES = 15
EVENT_LOG_MAX_ROWS = 1000
EVENT_LOG_RETENTION_DAYS = 30

LEVEL_ORDER: dict[str, int] = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}

_LEVEL_ALIASES: dict[str, str] = {
    "WARN": "WARNING",
    "FATAL": "CRITICAL",
}

# Patterns that mask common secret headers, tokens, JSON/dict keys, and env-var values.
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # X-API-Key: <val>, X-API-Key=<val>, or JSON/dict {"X-API-Key": "<val>"}
    (re.compile(r"(?i)(x-api-key['\"]?\s*[:=]\s*['\"]?)([^\s'\",;}\]&]+)"), r"\1***"),
    # Authorization: Bearer/Basic <val>, JSON {"Authorization": "Bearer/Basic <val>"}
    (
        re.compile(r"(?i)((?:authorization['\"]?\s*[:=]\s*['\"]?)?(?:bearer|basic)\s+)([^\s'\",;}\]&]+)"),
        r"\1***",
    ),
    # URL credentials: scheme://user:pass@host -> scheme://***:***@host
    (
        re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s:@]+):([^/\s@]+)@"),
        r"\1***:***@",
    ),
    # token=<val>, securityToken=<val>, ENTSOE_API_KEY=<val>, WEBHOOK_SECRET=<val>, api_key=<val>, etc.
    (
        re.compile(
            r"(?i)(\b(?:webhook_secret|homey_api_key|epexpredictor_entsoe_api_key|entsoe_api_key|securitytoken|api_key|token|secret|password|passwd)['\"]?\s*[:=]\s*['\"]?)([^\s'\",;}\]&]+)"
        ),
        r"\1***",
    ),
)

_active_handler_lock = threading.Lock()
_active_ring_handler: RingBufferLogHandler | None = None


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_component(logger_name: str) -> str:
    """Shorten `venuspilot.<module>` logger names into clean component identifiers."""
    if not logger_name:
        return "root"
    if logger_name.startswith("venuspilot."):
        return logger_name.removeprefix("venuspilot.")
    return logger_name


def sanitize_secrets(text: str, extra_secrets: Sequence[str] = ()) -> str:
    """Replace sensitive tokens, API keys, and registered secret literals with `***`."""
    if not text:
        return text
    cleaned = text
    for pattern, repl in _SECRET_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    for secret in extra_secrets:
        if secret and len(secret) >= 4:
            cleaned = cleaned.replace(secret, "***")
    return cleaned


def format_compact_traceback(
    exc_info: Any,
    *,
    max_lines: int = MAX_TRACEBACK_LINES,
    extra_secrets: Sequence[str] = (),
) -> str | None:
    """Format an exception traceback without locals, keeping at most the last `max_lines` lines."""
    if not exc_info:
        return None
    if exc_info is True:
        exc_info = sys.exc_info()
    if isinstance(exc_info, BaseException):
        exc_info = (type(exc_info), exc_info, exc_info.__traceback__)
    if not isinstance(exc_info, tuple) or len(exc_info) != 3 or exc_info[0] is None:
        return None

    formatted = "".join(traceback.format_exception(*exc_info))
    lines = [line.rstrip("\r\n") for line in formatted.splitlines() if line.strip() != ""]
    if not lines:
        return None
    if len(lines) > max_lines:
        lines = lines[-max_lines:]
    return sanitize_secrets("\n".join(lines), extra_secrets=extra_secrets)


@dataclass
class _RingEntry:
    logger_name: str
    component: str
    level: str
    event: str | None
    message: str
    traceback: str | None
    first_seen_utc: str
    last_seen_utc: str
    last_seen_mono: float
    count: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": "memory",
            "first_seen_utc": self.first_seen_utc,
            "last_seen_utc": self.last_seen_utc,
            "count": self.count,
            "level": self.level,
            "component": self.component,
            "event": self.event,
            "message": self.message,
            "traceback": self.traceback,
        }


class SanitizingFormatter(logging.Formatter):
    """Standard log formatter that masks secrets before writing to stdout/stderr."""

    def __init__(
        self,
        fmt: str = "%(asctime)s %(levelname)s [%(name)s] %(message)s",
        *,
        secrets_provider: Callable[[], tuple[str, ...]] | None = None,
    ) -> None:
        super().__init__(fmt)
        self._secrets_provider = secrets_provider

    def format(self, record: logging.LogRecord) -> str:
        rendered = super().format(record)
        secrets = self._secrets_provider() if self._secrets_provider else ()
        return sanitize_secrets(rendered, extra_secrets=secrets)


class RingBufferLogHandler(logging.Handler):
    """Thread-safe in-memory ring buffer with 5-minute deduplication and optional SQLite persistence."""

    def __init__(
        self,
        *,
        maxlen: int = RING_BUFFER_MAXLEN,
        dedup_window_s: float = DEDUP_WINDOW_S,
        max_traceback_lines: int = MAX_TRACEBACK_LINES,
        storage: Storage | None = None,
        secrets: Sequence[str] = (),
        clock_mono: Callable[[], float] = time.monotonic,
        clock_utc: Callable[[], datetime] | None = None,
    ) -> None:
        super().__init__(level=logging.INFO)
        self._maxlen = max(1, int(maxlen))
        self._dedup_window_s = max(0.0, float(dedup_window_s))
        self._max_traceback_lines = max(1, int(max_traceback_lines))
        self._entries: deque[_RingEntry] = deque(maxlen=self._maxlen)
        self._data_lock = threading.RLock()
        self._storage: Storage | None = storage
        self._secrets: set[str] = {s for s in secrets if s and len(s) >= 4}
        self._clock_mono = clock_mono
        self._clock_utc = clock_utc or (lambda: datetime.now(timezone.utc))
        self._local = threading.local()
        self._write_queue: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=1024)
        self._writer_thread: threading.Thread | None = None
        if storage is not None:
            self._ensure_writer_thread()

    def _ensure_writer_thread(self) -> None:
        if self._writer_thread is not None and self._writer_thread.is_alive():
            return
        t = threading.Thread(
            target=self._writer_loop,
            name="vp-event-log-writer",
            daemon=True,
        )
        t.start()
        self._writer_thread = t

    def _writer_loop(self) -> None:
        while True:
            item = self._write_queue.get()
            try:
                if item is None:
                    return
                storage = item["storage"]
                secrets = item["secrets"]
                try:
                    storage.save_event_log(
                        level=item["level"],
                        component=item["component"],
                        event=item["event"],
                        message=item["message"],
                        traceback_text=item["traceback_text"],
                        now_utc=item["now_utc"],
                        dedup_window_s=self._dedup_window_s,
                        max_rows=EVENT_LOG_MAX_ROWS,
                        retention_days=EVENT_LOG_RETENTION_DAYS,
                    )
                except Exception as exc:
                    safe_err = sanitize_secrets(str(exc), extra_secrets=secrets)
                    with suppress(OSError):
                        sys.stderr.write(f"VenusPilot event_log persistence error: {safe_err}\n")
            finally:
                self._write_queue.task_done()

    def flush(self, timeout_s: float = 2.0) -> None:
        """Wait briefly for queued background SQLite event_log writes to drain."""
        deadline = time.monotonic() + max(0.05, timeout_s)
        while not self._write_queue.empty() and time.monotonic() < deadline:
            time.sleep(0.01)
        # Wait for in-flight item in writer thread
        with self._write_queue.all_tasks_done:
            remaining = deadline - time.monotonic()
            while self._write_queue.unfinished_tasks and remaining > 0:
                self._write_queue.all_tasks_done.wait(timeout=remaining)
                remaining = deadline - time.monotonic()

    def attach_storage(self, storage: Storage | None) -> None:
        if storage is None:
            self.flush(timeout_s=2.0)
        with self._data_lock:
            self._storage = storage
            if storage is not None:
                self._ensure_writer_thread()

    def register_secrets(self, *secrets: str) -> None:
        with self._data_lock:
            for s in secrets:
                if s and len(s) >= 4:
                    self._secrets.add(s)

    def registered_secrets(self) -> tuple[str, ...]:
        with self._data_lock:
            return tuple(self._secrets)

    def clear(self) -> None:
        with self._data_lock:
            self._entries.clear()

    def _should_capture(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.WARNING:
            return True
        if record.levelno >= logging.INFO:
            return bool(getattr(record, "event", None) or getattr(record, "milestone", False))
        return False

    def emit(self, record: logging.LogRecord) -> None:
        if not self._should_capture(record):
            return
        try:
            raw_message = record.getMessage()
        except Exception:
            raw_message = str(record.msg)

        raw_level = record.levelname.upper()
        level_name = _LEVEL_ALIASES.get(raw_level, raw_level)
        if level_name not in LEVEL_ORDER:
            level_name = "INFO"
        component = normalize_component(record.name)
        raw_event = getattr(record, "event", None)
        event_name = str(raw_event).strip() if raw_event else None

        now_mono = self._clock_mono()
        now_utc = self._clock_utc()
        ts_iso = _iso_utc(now_utc)

        with self._data_lock:
            secrets = tuple(self._secrets)
            message = sanitize_secrets(raw_message, extra_secrets=secrets)
            tb_text = format_compact_traceback(
                record.exc_info,
                max_lines=self._max_traceback_lines,
                extra_secrets=secrets,
            )

            matched_idx: int | None = None
            for idx in range(len(self._entries) - 1, -1, -1):
                entry = self._entries[idx]
                if (
                    entry.logger_name == record.name
                    and entry.level == level_name
                    and entry.message == message
                ):
                    if 0.0 <= (now_mono - entry.last_seen_mono) <= self._dedup_window_s:
                        matched_idx = idx
                    break

            if matched_idx is not None:
                entry = self._entries[matched_idx]
                entry.count += 1
                entry.last_seen_utc = ts_iso
                entry.last_seen_mono = now_mono
                if event_name and not entry.event:
                    entry.event = event_name
                if tb_text:
                    entry.traceback = tb_text
                # Move refreshed entry to the newest end of the deque
                if matched_idx != len(self._entries) - 1:
                    del self._entries[matched_idx]
                    self._entries.append(entry)
            else:
                self._entries.append(
                    _RingEntry(
                        logger_name=record.name,
                        component=component,
                        level=level_name,
                        event=event_name,
                        message=message,
                        traceback=tb_text,
                        first_seen_utc=ts_iso,
                        last_seen_utc=ts_iso,
                        last_seen_mono=now_mono,
                        count=1,
                    )
                )
            storage = self._storage

        # Enqueue important/milestone events for non-blocking background SQLite persistence (H7)
        if storage is not None and not getattr(self._local, "persisting", False):
            self._local.persisting = True
            try:
                self._ensure_writer_thread()
                try:
                    self._write_queue.put_nowait(
                        {
                            "storage": storage,
                            "secrets": secrets,
                            "level": level_name,
                            "component": component,
                            "event": event_name,
                            "message": message,
                            "traceback_text": tb_text,
                            "now_utc": now_utc,
                        }
                    )
                except queue.Full:
                    pass
            finally:
                self._local.persisting = False

    def query(
        self,
        *,
        min_level: str = "WARNING",
        component: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Return matching ring-buffer items sorted newest first (`last_seen_utc DESC`)."""
        min_rank = LEVEL_ORDER.get(min_level.upper(), logging.WARNING)
        comp_filter = component.strip().lower() if component else None
        max_items = max(1, min(int(limit), RING_BUFFER_MAXLEN))

        with self._data_lock:
            matched: list[dict[str, Any]] = []
            for entry in reversed(self._entries):
                if LEVEL_ORDER.get(entry.level, 0) < min_rank:
                    continue
                if comp_filter and (
                    entry.component.lower() != comp_filter
                    and entry.logger_name.lower() != comp_filter
                ):
                    continue
                matched.append(entry.to_dict())

        matched.sort(key=lambda item: item["last_seen_utc"], reverse=True)
        return matched[:max_items]


def merge_and_deduplicate_logs(
    memory_items: list[dict[str, Any]],
    db_items: list[dict[str, Any]],
    *,
    limit: int = 100,
    dedup_window_s: float = DEDUP_WINDOW_S,
) -> list[dict[str, Any]]:
    """Combine memory and SQLite log items without duplicates, sorted newest first."""
    merged: list[dict[str, Any]] = []

    def _parse_ts(ts_str: str) -> float:
        text = ts_str[:-1] + "+00:00" if ts_str.endswith("Z") else ts_str
        try:
            return datetime.fromisoformat(text).timestamp()
        except ValueError:
            return 0.0

    # Seed with memory items first (freshest live state), then fold in non-overlapping DB rows
    for item in memory_items:
        merged.append(dict(item))

    for db_item in db_items:
        db_last = _parse_ts(db_item["last_seen_utc"])
        db_first = _parse_ts(db_item["first_seen_utc"])
        duplicate = False
        for existing in merged:
            if (
                existing["component"] == db_item["component"]
                and existing["level"] == db_item["level"]
                and existing["message"] == db_item["message"]
            ):
                ex_last = _parse_ts(existing["last_seen_utc"])
                ex_first = _parse_ts(existing["first_seen_utc"])
                # Same deduplication episode if time spans overlap or lie within dedup_window_s
                if (
                    abs(ex_last - db_last) <= dedup_window_s
                    or abs(ex_first - db_first) <= dedup_window_s
                ):
                    existing["count"] = max(int(existing["count"]), int(db_item["count"]))
                    if db_item["first_seen_utc"] < existing["first_seen_utc"]:
                        existing["first_seen_utc"] = db_item["first_seen_utc"]
                    if db_item["last_seen_utc"] > existing["last_seen_utc"]:
                        existing["last_seen_utc"] = db_item["last_seen_utc"]
                    if not existing.get("event") and db_item.get("event"):
                        existing["event"] = db_item["event"]
                    if not existing.get("traceback") and db_item.get("traceback"):
                        existing["traceback"] = db_item["traceback"]
                    duplicate = True
                    break
        if not duplicate:
            merged.append(dict(db_item))

    merged.sort(key=lambda item: (item["last_seen_utc"], item["first_seen_utc"]), reverse=True)
    return merged[: max(1, min(int(limit), RING_BUFFER_MAXLEN))]


def attach_ring_buffer_handler(
    handler: RingBufferLogHandler,
    *,
    logger_name: str = "venuspilot",
) -> RingBufferLogHandler:
    """Attach `handler` to `logger_name`, replacing any prior `RingBufferLogHandler`."""
    global _active_ring_handler
    target_logger = logging.getLogger(logger_name)
    if target_logger.getEffectiveLevel() > logging.INFO:
        target_logger.setLevel(logging.INFO)
    with _active_handler_lock:
        for existing in list(target_logger.handlers):
            if isinstance(existing, RingBufferLogHandler):
                target_logger.removeHandler(existing)
        target_logger.addHandler(handler)
        _active_ring_handler = handler
    return handler


def detach_ring_buffer_handler(
    handler: RingBufferLogHandler,
    *,
    logger_name: str = "venuspilot",
) -> None:
    """Remove `handler` from `logger_name` if currently attached."""
    global _active_ring_handler
    target_logger = logging.getLogger(logger_name)
    with _active_handler_lock:
        if handler in target_logger.handlers:
            target_logger.removeHandler(handler)
        if _active_ring_handler is handler:
            _active_ring_handler = None


def get_active_ring_handler() -> RingBufferLogHandler | None:
    with _active_handler_lock:
        return _active_ring_handler


def configure_logging(
    level_name: str = "INFO",
    *,
    storage: Storage | None = None,
    secrets: Sequence[str] = (),
    attach_ring_buffer: bool = True,
) -> RingBufferLogHandler:
    """Configure sanitized console logging and install the VenusPilot `RingBufferLogHandler`."""
    level = getattr(logging, level_name.upper(), logging.INFO)
    handler = RingBufferLogHandler(storage=storage, secrets=secrets)

    root = logging.getLogger()
    root.setLevel(level)
    formatter = SanitizingFormatter(secrets_provider=handler.registered_secrets)
    if not root.handlers:
        stream_handler = logging.StreamHandler()
        stream_handler.setLevel(level)
        stream_handler.setFormatter(formatter)
        root.addHandler(stream_handler)
    else:
        for h in root.handlers:
            if isinstance(h, logging.StreamHandler) and not isinstance(h, RingBufferLogHandler):
                h.setLevel(level)
                h.setFormatter(formatter)

    if attach_ring_buffer:
        attach_ring_buffer_handler(handler, logger_name="venuspilot")

    # Suppress noisy per-poll HTTP request INFO logs unless explicitly running at DEBUG
    if level > logging.DEBUG:
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)

    return handler
