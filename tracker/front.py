"""
Minimal Front Core API client — read-only.

Stateless apart from the token, so it's safe to share across threads (each call
opens its own urllib request). Add methods here (tags, custom fields, ...) to
expand what the tool can pull from or push to Front.
"""

import json
import time
import urllib.error
import urllib.request
from urllib.parse import quote


class FrontClient:
    def __init__(self, api_key, base_url="https://api2.frontapp.com"):
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")

    @property
    def enabled(self):
        return bool(self.api_key)

    def _get(self, url, max_retries=5):
        """GET a Front URL -> parsed JSON, backing off on 429 rate limits."""
        req = urllib.request.Request(
            url, headers={"Authorization": f"Bearer {self.api_key}",
                          "Accept": "application/json"})
        for attempt in range(max_retries):
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < max_retries - 1:
                    time.sleep(int(e.headers.get("Retry-After", "2") or 2))
                    continue
                raise
        raise RuntimeError("exceeded Front API retries")

    def conversations(self, after_ts=None):
        """Yield conversation dicts with activity on/after `after_ts` (unix)."""
        if after_ts:
            url = (f"{self.base_url}/conversations/search/"
                   f"{quote(f'after:{int(after_ts)}')}?limit=100")
        else:
            url = f"{self.base_url}/conversations?limit=100"
        while url:
            data = self._get(url)
            for conv in data.get("_results", []):
                yield conv
            url = (data.get("_pagination") or {}).get("next")

    def messages(self, conversation_id):
        """Return a conversation's messages, oldest first."""
        url = (f"{self.base_url}/conversations/"
               f"{quote(conversation_id)}/messages?limit=100")
        msgs = []
        while url:
            data = self._get(url)
            msgs.extend(data.get("_results", []))
            url = (data.get("_pagination") or {}).get("next")
        msgs.sort(key=lambda m: m.get("created_at") or 0)
        return msgs
