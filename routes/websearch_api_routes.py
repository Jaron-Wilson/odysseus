"""Plain web search for programs: /api/v1/websearch/*.

    POST /api/v1/websearch          {query, count?: 1..20}  -> {query, results: [{title, url, snippet}], count}
    POST /api/v1/websearch/fetch    {url}                   -> {url, title, text, success, error}

The search is the configured provider chain (SearXNG first, services/search/core.searxng_search_results, cached).
Unlike /api/search it fetches NO result pages: the caller gets titles, links and snippets and decides itself which
pages it may open. That is what a caller with a policy needs (JD Admin's applicant research opens only professional
pages, never personal social media), and it keeps the search cheap.

/fetch opens ONE public http(s) page and returns its text (services/search/content.fetch_webpage_content: public
addresses only, private and internal hosts refused at every redirect). Text is capped at MAX_TEXT characters.

A bearer token needs the "websearch" scope. A token scoped only "websearch" reaches /api/v1/websearch and nothing
else (app.py, via core.middleware.websearch_token_fenced), like the "research" token. A signed-in browser user may
call it too. Queries and URLs are not logged here.
"""

from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from src.auth_helpers import require_user

WEBSEARCH_SCOPE = "websearch"
PATH_PREFIX = "/api/v1/websearch"
MAX_QUERY = 400
MAX_COUNT = 20
MAX_TEXT = 20000
FETCH_TIMEOUT = 8


def websearch_caller(request: Request) -> str:
    """Who the call is for: a token with the websearch scope (its owner), or a signed-in user."""
    if getattr(request.state, "api_token", False):
        if WEBSEARCH_SCOPE not in (getattr(request.state, "api_token_scopes", None) or []):
            raise HTTPException(403, f"API token missing required scope: {WEBSEARCH_SCOPE}")
        owner = (getattr(request.state, "api_token_owner", None) or "").strip()
        if not owner:
            raise HTTPException(403, "API token has no owner")
        return owner
    return require_user(request)


class SearchRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=MAX_QUERY)
    count: Optional[int] = Field(default=10, ge=1, le=MAX_COUNT)


class FetchRequest(BaseModel):
    url: str = Field(..., min_length=8, max_length=2000)


def _search(query: str, count: int):
    from services.search.core import searxng_search_results
    return searxng_search_results(query, count=count)


def _fetch(url: str) -> Dict[str, Any]:
    from services.search.content import fetch_webpage_content
    return fetch_webpage_content(url, FETCH_TIMEOUT)


def setup_websearch_api_routes(search=None, fetch=None) -> APIRouter:
    """search(query, count) -> [{title, url, snippet}]; fetch(url) -> fetch_webpage_content's dict. Tests pass fakes."""
    search = search or _search
    fetch = fetch or _fetch
    router = APIRouter(prefix=PATH_PREFIX, tags=["websearch"])

    @router.post("")
    def web_search(req: SearchRequest, request: Request):
        websearch_caller(request)
        q = " ".join(req.query.split())
        if not q:
            raise HTTPException(400, "query is required")
        try:
            raw = search(q, int(req.count or 10)) or []
        except Exception:
            raise HTTPException(502, "The search provider did not answer")
        results = []
        for r in raw[: int(req.count or 10)]:
            if not isinstance(r, dict) or not r.get("url"):
                continue
            results.append({"title": str(r.get("title") or "")[:300], "url": str(r["url"])[:2000],
                            "snippet": str(r.get("snippet") or r.get("content") or "")[:600]})
        return {"query": q, "results": results, "count": len(results)}

    @router.post("/fetch")
    def web_fetch(req: FetchRequest, request: Request):
        websearch_caller(request)
        url = req.url.strip()
        if not url.lower().startswith(("http://", "https://")):
            raise HTTPException(400, "only http and https pages")
        try:
            page = fetch(url) or {}
        except Exception:
            page = {"success": False, "error": "fetch failed"}
        text = str(page.get("content") or "")
        return {"url": url, "title": str(page.get("title") or "")[:300], "text": text[:MAX_TEXT],
                "truncated": len(text) > MAX_TEXT, "success": bool(page.get("success")) and bool(text),
                "error": str(page.get("error") or "")[:300]}

    return router
