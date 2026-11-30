"""Ingestion sources: the High Court middleware HTTP API and the CSV snapshot.

Both produce validated ``MiddlewareCase`` records. The API source selects by
``updated_at`` (``?by=updated``) rather than by the marking timestamp: a
record can be *marked* a government case minutes before the middleware
*creates* it (WP/47321/2026: marked 15:52, created 16:07) - a marked-window
fetch at 16:00 saw nothing, and the next marked-window fetch never selected it
again. Selecting by updated_at with an overlap makes that record arrive on the
very next run.
"""
from __future__ import annotations

import csv
import logging
import random
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

import httpx

from app.services.ingestion.records import MiddlewareCase

log = logging.getLogger("ccms.ingestion")


class IngestSourceError(Exception):
    """Raised when a source cannot be fetched after all retries."""


class ApiSource:
    """HTTP client for the High Court middleware ``/api/cases`` endpoint.

    Retries with exponential backoff on network errors, timeouts and 5xx/429
    responses. The mock middleware hangs 35s on some failures, so the request
    timeout must stay well below that.
    """

    def __init__(
        self,
        base_url: str,
        *,
        timeout_seconds: float = 15.0,
        max_attempts: int = 5,
        backoff_base: float = 1.0,
        backoff_cap: float = 30.0,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.max_attempts = max_attempts
        self.backoff_base = backoff_base
        self.backoff_cap = backoff_cap
        self.timeout = timeout_seconds
        self._sleep = sleep  # injectable for tests
        self._client = client

    def _get_client(self) -> httpx.Client:
        return self._client if self._client is not None else httpx.Client(timeout=self.timeout)

    def fetch_window(self, since: datetime, until: datetime) -> tuple[list[MiddlewareCase], int]:
        """Fetch cases with ``updated_at`` in ``(since, until]``.

        Returns (records, attempts). Raises ``IngestSourceError`` after
        ``max_attempts`` failed attempts.
        """
        params = {
            "since": since.strftime("%Y-%m-%dT%H:%M"),
            "until": until.strftime("%Y-%m-%dT%H:%M"),
            "by": "updated",
        }
        last_error: Exception | None = None
        owns_client = self._client is None
        client = self._get_client()
        try:
            for attempt in range(1, self.max_attempts + 1):
                try:
                    resp = client.get(f"{self.base_url}/api/cases", params=params)
                    if resp.status_code >= 500 or resp.status_code == 429:
                        raise httpx.HTTPStatusError(
                            f"middleware returned {resp.status_code}",
                            request=resp.request,
                            response=resp,
                        )
                    resp.raise_for_status()
                    payload = resp.json()
                    records = [
                        MiddlewareCase.from_feed(row)
                        for row in payload
                        if isinstance(row, dict)
                    ]
                    return records, attempt
                except httpx.HTTPError as exc:
                    last_error = exc
                except ValueError as exc:  # invalid JSON payload
                    last_error = exc
                if attempt < self.max_attempts:
                    delay = min(self.backoff_cap, self.backoff_base * (2 ** (attempt - 1)))
                    delay = delay * (1 + random.uniform(0, 0.25))  # jitter
                    log.warning(
                        "fetch attempt %d/%d failed (%s); retrying in %.1fs",
                        attempt, self.max_attempts, last_error, delay,
                    )
                    self._sleep(delay)
        finally:
            if owns_client:
                client.close()
        raise IngestSourceError(
            f"middleware fetch failed after {self.max_attempts} attempts: {last_error}"
        ) from last_error

    def health(self) -> bool:
        client = self._get_client()
        try:
            return client.get(f"{self.base_url}/health").status_code == 200
        except httpx.HTTPError:
            return False
        finally:
            if self._client is None:
                client.close()


class CsvSource:
    """Snapshot adapter over ``data/hc_middleware_cases.csv``.

    Used for historical backfill and periodic reconciliation. Importing the
    same snapshot repeatedly is idempotent: the ingestor upserts by
    (cnr, sr_no) / cnr, so a repeated import changes nothing.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        if not self.path.exists():
            raise FileNotFoundError(f"CSV snapshot not found: {self.path}")

    def _rows(self) -> list[dict[str, str]]:
        with self.path.open(encoding="utf-8", newline="") as fh:
            return list(csv.DictReader(fh))

    def fetch_all(self) -> list[MiddlewareCase]:
        records = []
        for row in self._rows():
            try:
                records.append(MiddlewareCase.from_feed(row))
            except Exception as exc:  # invalid row: counted by the ingestor, never crashes the batch
                log.error("invalid CSV row (sr_no=%s): %s", row.get("sr_no"), exc)
        return records

    def fetch_window(self, since: datetime | None, until: datetime | None) -> tuple[list[MiddlewareCase], int]:
        """Records with ``source_updated_at`` in ``(since, until]`` (parity with ApiSource)."""
        if since is None and until is None:
            return self.fetch_all(), 1
        lo = since or datetime.min
        hi = until or datetime.max
        out = []
        for rec in self.fetch_all():
            ts = rec.source_updated_at or rec.source_created_at
            if ts is not None and lo < ts <= hi:
                out.append(rec)
        return out, 1


def window_bounds(
    watermark: datetime | None,
    now: datetime,
    *,
    window_hours: int = 2,
    overlap: timedelta = timedelta(minutes=120),
    epoch: datetime = datetime(2026, 1, 1),
) -> tuple[datetime, datetime]:
    """Compute the (since, until] fetch window.

    ``since`` reaches *back* before the watermark by the overlap; upserts are
    idempotent so the overlap can only help (a record whose updated_at landed
    within the overlap of a failed run is picked up anyway).
    """
    base = watermark if watermark is not None else epoch
    since = min(base - overlap, now)
    return since, now
