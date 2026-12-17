"""Official X API adapter. Credentials are used only with the fixed API origin."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlencode, urlsplit

from .policy import WebAccessError, normalize_public_url, normalize_search_text
from .content_http import fetch_public

_X_HOSTS = {"x.com", "www.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"}
_ID = re.compile(r"[0-9]{1,25}")
_USERNAME = re.compile(r"[A-Za-z0-9_]{1,15}")
_STATUS = re.compile(r"/(?:[A-Za-z0-9_]{1,15}|i/web)/status/([0-9]{1,25})(?:/(?:photo|video)/[1-9][0-9]*)?/?")
_FIELDS = {"tweet.fields": "author_id,created_at,lang,note_tweet", "expansions": "author_id", "user.fields": "username"}


class XWebClient:
    def __init__(self, bearer_token: str, *, timeout: float, max_bytes: int) -> None:
        self._token = bearer_token
        self._timeout = timeout
        self._max_bytes = max_bytes

    async def _request(self, path: str, params: dict[str, str]) -> dict[str, Any]:
        response = await fetch_public(
            f"https://api.x.com/2/{path}?{urlencode({**_FIELDS, **params})}",
            timeout=self._timeout, max_bytes=self._max_bytes, max_redirects=0,
            headers={"Authorization": f"Bearer {self._token}", "Accept": "application/json"},
            accepts=lambda mime: mime == "application/json",
        )
        if response.status == 429:
            raise WebAccessError("X is temporarily rate limited")
        if response.status in {401, 403}:
            raise WebAccessError("The configured X credential does not have access to this resource")
        if not response.body:
            raise WebAccessError("X did not return a readable public resource")
        return response.json_object()

    @staticmethod
    def _authors(payload: dict[str, Any]) -> dict[str, str]:
        included = payload.get("includes")
        if not isinstance(included, dict) or not isinstance(included.get("users"), list):
            return {}
        return {
            user["id"]: user["username"] for user in included["users"]
            if isinstance(user, dict) and isinstance(user.get("id"), str)
            and isinstance(user.get("username"), str) and _USERNAME.fullmatch(user["username"])
        }

    @staticmethod
    def _post(raw: object, authors: dict[str, str], max_chars: int) -> dict[str, Any] | None:
        if not isinstance(raw, dict) or not isinstance(raw.get("id"), str) or not _ID.fullmatch(raw["id"]):
            return None
        note = raw.get("note_tweet")
        text = note.get("text") if isinstance(note, dict) else raw.get("text")
        if not isinstance(text, str) or not text.strip():
            return None
        author_id = raw.get("author_id")
        author = authors.get(author_id, "") if isinstance(author_id, str) else ""
        handle = author or "i/web"
        result = {
            "url": f"https://x.com/{handle}/status/{raw['id']}",
            "content": text.strip()[:max_chars], "author": author, "source_type": "x_api",
        }
        if isinstance(raw.get("created_at"), str):
            result["posted_at"] = raw["created_at"][:40]
        return result

    async def read(self, url: str, *, max_chars: int) -> dict[str, Any]:
        parsed = urlsplit(normalize_public_url(url))
        status = _STATUS.fullmatch(parsed.path)
        if parsed.hostname not in _X_HOSTS or not status or parsed.port not in (None, 80, 443):
            raise WebAccessError("A public X post URL is required")
        data = await self._request(f"tweets/{status[1]}", {})
        post = self._post(data.get("data"), self._authors(data), max_chars)
        if post is None or post["url"].rsplit("/", 1)[-1] != status[1]:
            raise WebAccessError("X returned no readable content for that post")
        return post

    async def search(self, query: str, *, max_results: int, max_chars: int) -> dict[str, Any]:
        query = normalize_search_text(query, field="query")
        payload = await self._request("tweets/search/recent", {"query": query, "max_results": "10"})
        posts = payload.get("data")
        if posts is None and not payload.get("errors"):
            return {"query": query, "results": []}
        if not isinstance(posts, list):
            raise WebAccessError("X returned an invalid search response")
        authors = self._authors(payload)
        results = []
        seen: set[str] = set()
        for raw in posts:
            if (post := self._post(raw, authors, max_chars)) is not None and post["url"] not in seen:
                results.append(post)
                seen.add(post["url"])
                if len(results) >= max_results:
                    break
        return {"query": query, "results": results}
