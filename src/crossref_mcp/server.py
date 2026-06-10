"""Crossref MCP server.

Exposes two tools backed by the Crossref REST API:

- ``get_work_by_doi``: fetch metadata for a single work by its DOI.
- ``search_works``: search works by free text / title / author.

Set the ``CROSSREF_MAILTO`` environment variable to your email address to join
Crossref's "polite pool", which offers more reliable service. See
https://www.crossref.org/documentation/retrieve-metadata/rest-api/
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any
from urllib.parse import quote

import httpx
from mcp.server.fastmcp import FastMCP

from . import __version__

API_BASE = "https://api.crossref.org"
USER_AGENT = f"crossref-mcp/{__version__} (https://github.com/ebiyu/crossref-mcp)"

# Max attempts (incl. the first) when the API answers 429 Too Many Requests.
MAX_RETRIES = 5

mcp = FastMCP("crossref-mcp")


class _RateLimiter:
    """Self-pacing limiter that honours Crossref's rate-limit headers.

    Crossref returns ``X-Rate-Limit-Limit`` (requests allowed) and
    ``X-Rate-Limit-Interval`` (e.g. ``"1s"``) per response, plus a
    ``X-Concurrency-Limit``. We space requests by ``interval / limit`` seconds
    and serialise them through a lock so we never exceed either bound.

    See https://www.crossref.org/documentation/retrieve-metadata/rest-api/access-and-authentication/
    """

    def __init__(self, limit: int = 50, interval: float = 1.0) -> None:
        # Conservative defaults until the first response teaches us the real
        # values. (Crossref's public pool has historically been ~50/sec.)
        self._limit = limit
        self._interval = interval
        self._lock = asyncio.Lock()
        self._next_at = 0.0  # monotonic time the next request may start

    def update_from_headers(self, headers: Any) -> None:
        """Refresh limit/interval from a Crossref response's headers."""
        raw_limit = headers.get("X-Rate-Limit-Limit")
        raw_interval = headers.get("X-Rate-Limit-Interval")
        if raw_limit:
            try:
                self._limit = max(1, int(raw_limit))
            except ValueError:
                pass
        if raw_interval:
            # Format is like "1s"; tolerate a bare number too.
            try:
                self._interval = max(0.0, float(raw_interval.rstrip("sS").strip()))
            except ValueError:
                pass

    async def acquire(self) -> None:
        """Block until it is safe to issue the next request."""
        async with self._lock:
            gap = self._interval / self._limit if self._limit else 0.0
            now = time.monotonic()
            wait = self._next_at - now
            if wait > 0:
                await asyncio.sleep(wait)
                now = time.monotonic()
            self._next_at = now + gap


_limiter = _RateLimiter()


def _headers() -> dict[str, str]:
    """Build request headers, appending the mailto for the polite pool."""
    ua = USER_AGENT
    mailto = os.environ.get("CROSSREF_MAILTO")
    if mailto:
        ua = f"{ua} mailto:{mailto}"
    return {"User-Agent": ua, "Accept": "application/json"}


def _params(extra: dict[str, Any] | None = None) -> dict[str, Any]:
    params: dict[str, Any] = {}
    mailto = os.environ.get("CROSSREF_MAILTO")
    if mailto:
        params["mailto"] = mailto
    if extra:
        params.update({k: v for k, v in extra.items() if v is not None})
    return params


def _retry_after_seconds(resp: httpx.Response, attempt: int) -> float:
    """How long to wait before retrying a 429, honouring ``Retry-After``."""
    retry_after = resp.headers.get("Retry-After")
    if retry_after:
        try:
            return max(0.0, float(retry_after))  # delta-seconds form
        except ValueError:
            pass  # HTTP-date form is rare here; fall through to backoff.
    return min(2.0 ** attempt, 30.0)  # 1, 2, 4, 8, 16 ... capped at 30s


async def _get(path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    url = f"{API_BASE}{path}"
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
        for attempt in range(MAX_RETRIES):
            await _limiter.acquire()
            resp = await client.get(url, headers=_headers(), params=_params(params))
            _limiter.update_from_headers(resp.headers)
            if resp.status_code == 429 and attempt < MAX_RETRIES - 1:
                await asyncio.sleep(_retry_after_seconds(resp, attempt))
                continue
            resp.raise_for_status()
            return resp.json()
    # Exhausted retries on repeated 429s.
    resp.raise_for_status()
    return resp.json()


def _join_date(parts: dict[str, Any] | None) -> str | None:
    """Turn a Crossref ``date-parts`` object into an ISO-ish string."""
    if not parts:
        return None
    dp = parts.get("date-parts")
    if not dp or not dp[0]:
        return None
    return "-".join(f"{n:02d}" if i else str(n) for i, n in enumerate(dp[0]))


def _format_authors(authors: list[dict[str, Any]] | None) -> list[str]:
    result: list[str] = []
    for a in authors or []:
        if "family" in a:
            given = a.get("given", "")
            result.append(f"{given} {a['family']}".strip())
        elif "name" in a:  # organisations
            result.append(a["name"])
    return result


def _format_work(msg: dict[str, Any]) -> dict[str, Any]:
    """Reduce a raw Crossref work object to the fields that matter."""
    title = msg.get("title") or []
    container = msg.get("container-title") or []
    issued = (
        _join_date(msg.get("issued"))
        or _join_date(msg.get("published"))
        or _join_date(msg.get("published-print"))
        or _join_date(msg.get("published-online"))
    )
    return {
        "doi": msg.get("DOI"),
        "title": title[0] if title else None,
        "authors": _format_authors(msg.get("author")),
        "type": msg.get("type"),
        "container_title": container[0] if container else None,
        "publisher": msg.get("publisher"),
        "published": issued,
        "volume": msg.get("volume"),
        "issue": msg.get("issue"),
        "page": msg.get("page"),
        "issn": msg.get("ISSN"),
        "isbn": msg.get("ISBN"),
        "abstract": msg.get("abstract"),
        "url": msg.get("URL"),
        "referenced_by_count": msg.get("is-referenced-by-count"),
        "references_count": msg.get("references-count"),
        "subject": msg.get("subject"),
    }


@mcp.tool()
async def get_work_by_doi(doi: str) -> dict[str, Any]:
    """Retrieve bibliographic metadata for a single work by its DOI.

    Args:
        doi: The Digital Object Identifier, e.g. "10.1145/3292500.3330701".
            A full URL such as "https://doi.org/10.1145/..." is also accepted.

    Returns:
        A dictionary of the work's metadata (title, authors, journal, year,
        DOI, abstract when available, citation counts, etc.).
    """
    doi = doi.strip()
    for prefix in ("https://doi.org/", "http://doi.org/", "doi:"):
        if doi.lower().startswith(prefix):
            doi = doi[len(prefix):]
            break

    try:
        data = await _get(f"/works/{quote(doi, safe='')}")
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 404:
            return {"error": f"DOI not found: {doi}"}
        return {"error": f"Crossref API error {e.response.status_code}: {e.response.text[:200]}"}

    return _format_work(data["message"])


@mcp.tool()
async def search_works(
    query: str | None = None,
    title: str | None = None,
    author: str | None = None,
    rows: int = 5,
) -> dict[str, Any]:
    """Search Crossref for works by free text, title, and/or author.

    At least one of ``query``, ``title``, or ``author`` must be provided.

    Args:
        query: Free-text bibliographic search across all fields.
        title: Restrict the search to the work's title.
        author: Restrict the search to author names.
        rows: Number of results to return (1-50, default 5).

    Returns:
        A dictionary with ``total_results`` and a ``works`` list of metadata
        dictionaries, each in the same shape as ``get_work_by_doi``.
    """
    rows = max(1, min(rows, 50))
    params: dict[str, Any] = {"rows": rows}
    if query:
        params["query.bibliographic"] = query
    if title:
        params["query.title"] = title
    if author:
        params["query.author"] = author

    if "query.bibliographic" not in params and "query.title" not in params and "query.author" not in params:
        return {"error": "Provide at least one of: query, title, author."}

    try:
        data = await _get("/works", params)
    except httpx.HTTPStatusError as e:
        return {"error": f"Crossref API error {e.response.status_code}: {e.response.text[:200]}"}

    message = data["message"]
    return {
        "total_results": message.get("total-results"),
        "works": [_format_work(item) for item in message.get("items", [])],
    }


def main() -> None:
    """Console-script entry point: run the MCP server over stdio."""
    mcp.run()


if __name__ == "__main__":
    main()
