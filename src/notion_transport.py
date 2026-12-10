"""Paced Notion requests and selective retries for the sync writer."""

import json
import math
import time
from threading import Lock

from httpx import TransportError
from notion_client import Client
from notion_client.errors import HTTPResponseError, RequestTimeoutError


class SyncNotionClient(Client):
    """Never replay a write when the server may already have applied it."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._pacing = Lock()
        self._next_request = 0

    def _wait(self):
        while True:
            with self._pacing:
                now = time.monotonic()
                delay = self._next_request - now
                if delay <= 0:
                    # About 2.9 starts per second across worker threads.
                    self._next_request = now + 0.35
                    return
            time.sleep(delay)

    def request(self, path, method, query=None, body=None, auth=None):
        read_only = method == "GET" or (method == "POST" and path.endswith("/query"))
        for attempt in range(4):
            self._wait()
            try:
                return super().request(path, method, query=query, body=body, auth=auth)
            except HTTPResponseError as exc:
                wait = 2 ** attempt
                explicitly_rejected = exc.status in (429, 529)
                if explicitly_rejected:
                    try:
                        details = json.loads(exc.body).get("additional_data") or {}
                    except (ValueError, AttributeError):
                        details = {}
                    if isinstance(details, dict) and details.get("rate_limit_reason") == "public_api_request_blocked":
                        raise
                if attempt == 3 or not (explicitly_rejected or read_only and exc.status in (500, 502, 503, 504)):
                    raise
                try:
                    retry_after = float(exc.headers.get("Retry-After", ""))
                    if not math.isfinite(retry_after) or retry_after > 90:
                        raise exc
                    wait = max(wait, retry_after)
                except ValueError:
                    pass
            except (RequestTimeoutError, TransportError):
                if attempt == 3 or not read_only:
                    raise
                wait = 2 ** attempt
            with self._pacing:
                self._next_request = max(self._next_request, time.monotonic() + wait)
            print(f"[NOTION] Transient request failure; retrying in {wait:g}s")
