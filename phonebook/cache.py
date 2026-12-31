from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from .errors import ConfigurationError, UpstreamError


LOGGER = logging.getLogger("phonebook")
BACKGROUND_REFRESH_WINDOW_SECONDS = 10 * 60


@dataclass
class _Refresh:
    snapshot: dict[str, Any] | None = None
    error: str | None = None


class ExtensionCache:
    def __init__(
        self, fetch: Callable[[], list[dict[str, str]]], ttl_seconds: int,
        fetch_metadata: Callable[[], dict[str, Any]] | None = None,
    ):
        self.fetch = fetch
        self.fetch_metadata = fetch_metadata
        self._metadata: dict[str, Any] = {}
        self.ttl_seconds = ttl_seconds
        self._condition = threading.Condition()
        self._refreshing: _Refresh | None = None
        self._extensions: list[dict[str, str]] | None = None
        self._updated_at: str | None = None
        self._expires_at = 0.0
        self._sync_after = 0.0
        self._last_error: str | None = None

    def get(self) -> dict[str, Any]:
        with self._condition:
            now = time.monotonic()
            if self._extensions is not None and now < self._expires_at:
                return self._snapshot(stale=self._last_error is not None)
            if self._extensions is not None and now <= self._sync_after:
                if self._refreshing is None:
                    refresh = _Refresh()
                    threading.Thread(
                        target=self._refresh, args=(refresh,), name="phonebook-refresh", daemon=True,
                    ).start()
                    self._refreshing = refresh
                return self._snapshot(stale=True)

            # A retry can start before a waiter reacquires the lock.
            if self._refreshing is not None:
                refresh = self._refreshing
                self._condition.wait_for(lambda: self._refreshing is not refresh)
                if refresh.snapshot is None:
                    raise UpstreamError(refresh.error or "Could not load phonebook")
                return refresh.snapshot
            refresh = self._refreshing = _Refresh()

        return self._refresh(refresh)

    def _fetch_snapshot(self) -> tuple[list[dict[str, str]], dict[str, Any]]:
        try:
            extensions = self.fetch()
            metadata = self.fetch_metadata() if self.fetch_metadata else {}
            return extensions, metadata
        except (ConfigurationError, UpstreamError):
            raise
        except Exception as error:
            # Keep unexpected fetch errors on the same retry schedule without exposing their contents.
            LOGGER.error("Unexpected phonebook fetch failure (%s)", type(error).__name__)
            raise UpstreamError("Could not load phonebook") from None

    def _refresh(self, refresh: _Refresh) -> dict[str, Any]:
        try:
            extensions, metadata = self._fetch_snapshot()
            with self._condition:
                self._extensions = extensions
                self._metadata = metadata
                self._updated_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                self._expires_at = time.monotonic() + self.ttl_seconds
                self._sync_after = self._expires_at + BACKGROUND_REFRESH_WINDOW_SECONDS
                self._last_error = None
                refresh.snapshot = self._snapshot(stale=False)
                return refresh.snapshot
        except (ConfigurationError, UpstreamError) as error:
            with self._condition:
                refresh.error = self._last_error = str(error)
                if self._extensions is None:
                    raise
                self._expires_at = time.monotonic() + self.ttl_seconds
                refresh.snapshot = self._snapshot(stale=True)
            LOGGER.warning("Serving stale phonebook: %s", error)
            return refresh.snapshot
        finally:
            with self._condition:
                self._refreshing = None
                self._condition.notify_all()

    def status(self) -> dict[str, Any]:
        with self._condition:
            return {
                "status": "degraded" if self._last_error else "ok",
                "has_snapshot": self._extensions is not None,
                "last_error": self._last_error,
            }

    def _snapshot(self, stale: bool) -> dict[str, Any]:
        return {
            **self._metadata,
            "updated_at": self._updated_at,
            "stale": stale,
            "extensions": self._extensions,
        }
