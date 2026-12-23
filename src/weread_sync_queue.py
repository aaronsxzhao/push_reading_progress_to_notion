"""Plan bounded cloud syncs from official shelf and notebook change signals."""

import hmac
import json
import math
import time

import requests


STATE_FILE = "weread_sync_state.json"
SHELF_FIELDS = ("title", "author", "readUpdateTime", "updateTime", "finishReading")
NOTEBOOK_FIELDS = ("sort", "noteCount", "reviewCount", "bookmarkCount", "readingProgress", "markedStatus")


class GistSyncState:
    """Use the existing heatmap Gist for queue state, in a separate file."""

    def __init__(self, token, gist_id):
        if not token or not gist_id:
            raise RuntimeError("Incremental sync requires GH_TOKEN and COOKIE_GIST_ID to persist the queue")
        self.url = f"https://api.github.com/gists/{gist_id}"
        self.headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}

    def request(self, send, **kwargs):
        # The only write replaces the same named file with the same bytes. It
        # is safe to retry inside the workflow's serialized concurrency group.
        for attempt in range(3):
            delay = 2 ** attempt
            try:
                response = send(self.url, headers=self.headers, timeout=20, **kwargs)
                if response.status_code not in (429, 500, 502, 503, 504) or attempt == 2:
                    return response
                try:
                    retry_after = float(response.headers.get("Retry-After", ""))
                    if not math.isfinite(retry_after) or retry_after > 60:
                        return response
                    delay = max(delay, retry_after)
                except ValueError:
                    pass
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
                if attempt == 2:
                    raise RuntimeError("Cannot reach GitHub Gist to persist the sync queue") from None
            time.sleep(delay)

    def load(self):
        response = self.request(requests.get)
        if response.status_code != 200:
            raise RuntimeError(f"Cannot read WeRead sync queue from Gist (HTTP {response.status_code})")
        entry = response.json()["files"].get(STATE_FILE)
        if entry is None:
            return {"version": 1, "round": 0, "books": {}}
        if entry.get("truncated"):
            raise RuntimeError("WeRead sync queue in Gist was truncated")
        return json.loads(entry["content"])

    def save(self, state):
        response = self.request(requests.patch,
                                json={"files": {STATE_FILE: {"content": json.dumps(state, separators=(",", ":"))}}})
        if response.status_code != 200:
            raise RuntimeError(f"Cannot save WeRead sync queue to Gist (HTTP {response.status_code})")


class SyncQueue:
    """Persist only keyed digests and round numbers, not book IDs or reading data."""

    def __init__(self, state, api_key, database_id):
        if (not isinstance(state, dict) or state.get("version") != 1
                or type(state.get("round")) is not int or state["round"] < 0
                or not isinstance(state.get("books"), dict)):
            raise ValueError("Invalid WeRead sync queue state")
        for record in state["books"].values():
            if (not isinstance(record, dict) or not isinstance(record.get("fingerprint"), str)
                    or any(type(record.get(field)) is not int or not 0 <= record[field] <= state["round"]
                           for field in ("checked", "pending"))):
                raise ValueError("Invalid WeRead sync queue record")
        self.state = state
        self.key = hmac.digest(api_key.encode(), f"weread-sync-queue:{database_id}".encode(), "sha256")

    def _digest(self, kind, value):
        return hmac.digest(self.key, f"{kind}:{value}".encode(), "sha256").hex()

    def plan(self, books, notebooks, existing_ids, *, batch_size=16, now=None):
        """Reserve a few slots for the oldest checks, even when there are many changes."""
        now = time.time() if now is None else now
        pending, new, changed, audit = [], [], [], []
        previous = self.state["books"]
        current = {}
        self.selected = {}
        for item in books:
            book_id = str(item["bookId"])
            shelf = item.get("book", {})
            notes = notebooks.get(book_id, {})
            source = json.dumps([
                [shelf.get(field) for field in SHELF_FIELDS],
                [notes.get(field) for field in NOTEBOOK_FIELDS],
            ], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            key = self._digest("book", book_id)
            fingerprint = self._digest("source", source)
            record = previous.get(key, {"fingerprint": fingerprint, "checked": 0, "pending": 0})
            current[key] = record
            activity = max(
                (value for value in (shelf.get("readUpdateTime"), notes.get("sort"))
                 if type(value) in (float, int) and 0 < value <= now),
                default=0,
            )
            candidate = (item, key, fingerprint)
            if record["pending"]:
                pending.append((record["pending"], candidate))
            elif book_id not in existing_ids:
                new.append((-activity, candidate))
            elif record["fingerprint"] != fingerprint or (
                    not record["checked"] and activity >= now - 7 * 86400):
                changed.append((-activity, candidate))
            else:
                audit.append((record["checked"], candidate))

        priorities = [candidate for group in (pending, new, changed)
                      for _, candidate in sorted(group, key=lambda pair: pair[0])]
        audit_slots = min(len(audit), batch_size // 4)
        first = priorities[:batch_size - audit_slots]
        rolling = [candidate for _, candidate in sorted(audit, key=lambda pair: pair[0])]
        selected = first + rolling[:batch_size - len(first)]

        self.recovery_ids = {str(candidate[0]["bookId"]) for _, candidate in pending}
        self.state["books"] = current
        self.state["round"] += 1
        for item, key, fingerprint in selected:
            current[key]["pending"] = self.state["round"]
            self.selected[str(item["bookId"])] = (key, fingerprint)
        print(
            f"[QUEUE] Catalog: {len(books)} | Retry: {len(pending)} | New: {len(new)} | "
            f"Changed/recent: {len(changed)} | Selected: {len(selected)} "
            f"({len(first)} priority, {len(selected) - len(first)} rolling check)"
        )
        return [item for item, _, _ in selected]

    def _history_tag(self, key, day):
        return self._digest("history", f"{key}:{day.isoformat()}")

    def history_matches(self, book_id, day):
        """The old Notion source label alone cannot confirm a history lookup."""
        key, _ = self.selected[str(book_id)]
        return day is not None and self.state["books"][key].get("history") == self._history_tag(key, day)

    def complete(self, book_id, *, history_start=None):
        key, fingerprint = self.selected[str(book_id)]
        record = self.state["books"][key]
        record.update({
            "fingerprint": fingerprint,
            "checked": self.state["round"],
            "pending": 0,
        })
        if history_start is not None:
            record["history"] = self._history_tag(key, history_start)
