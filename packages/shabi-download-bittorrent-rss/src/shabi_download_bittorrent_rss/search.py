"""Compare independently loaded subject and release results in a Theatre Act."""

import asyncio
from datetime import datetime
from typing import TYPE_CHECKING
from urllib.parse import urlencode

from celeb.theatre import Act, Auditorium
from celeb.theatre.forms import LocalForms
from jinja2 import PackageLoader
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.routing import Route

from .feed import Subscription
from .filters import Filters
from .indexers import ERRORS, FACETS, SITES, Indexes, facets, feed_url, same_site

if TYPE_CHECKING:
    from . import BittorrentRssDownloader


def parse_query(values):
    terms = values.get("q", "").strip().split()
    if values.get("dates"):
        terms.append("date:" + values["dates"].strip())
    if values.get("lang"):
        terms.append("lang:" + values["lang"])
    if len(" ".join(terms)) > 300:
        raise ValueError("Query too long")
    filters = Filters(" ".join(terms))
    query = []
    selectors = {}
    for term in filters.terms:
        kind, _, value = term.partition(":")
        if kind in FACETS:
            if not value.isascii() or not value.isdigit():
                raise ValueError("Invalid filter")
            selectors[kind] = value
        else:
            query.append(term)
    if not query:
        raise ValueError("Missing keyword")
    for key in FACETS:
        if key in values:
            value = values[key]
            if value:
                if not value.isascii() or not value.isdigit():
                    raise ValueError("Invalid selector")
                selectors[key] = value
            else:
                selectors.pop(key, None)
    expression = " ".join(t for t in terms if t.startswith(("date:", "lang:")))
    return " ".join(query), expression, selectors


def search_act(actor: "BittorrentRssDownloader", hosting: Auditorium) -> Act:
    templates = hosting.make_templates(PackageLoader(__package__, "templates"))
    forms = LocalForms(hosting)
    indexes = Indexes()

    def render(request, template, **context):
        return templates.TemplateResponse(
            request,
            template + ".html.jinja",
            context={
                "title": "Search",
                "token": forms.token,
                "sites": SITES,
                "facets": FACETS,
                "local_time": datetime.fromtimestamp,
                "encode": urlencode,
                **context,
            },
            headers={"Cache-Control": "no-store", "X-Frame-Options": "SAMEORIGIN"},
        )

    async def index(request: Request):
        forms.check_host(request)
        params = request.query_params
        error = ""
        sources = {}
        query = ""
        if params.get("q"):
            try:
                query, expression, selectors = parse_query(params)
                for site in SITES:
                    if params.get("site") in ("", None, site):
                        sources[site] = urlencode(
                            {
                                "q": query,
                                "filters": expression,
                                "include": params.get("include", "").strip(),
                                **(selectors if site == "dmhy" else {}),
                            }
                        )
            except (ValueError, OverflowError):
                error = "Check the keyword, subtitle language and date range."
        template = "compare" if request.headers.get("HX-Request") == "true" else "search"
        return render(request, template, query=query, sources=sources, values=params, error=error)

    async def subjects(request: Request):
        forms.check_host(request)
        q = request.query_params.get("q", "").strip()[:200]
        search = getattr(actor.scraper, "search_subjects", None)
        results = []
        error = ""
        if q and search:
            try:
                async with asyncio.timeout(12):
                    results = await search(q)
            except ERRORS:
                error = "Bangumi is unavailable. Try again or paste a subject URL."
        return render(request, "subjects", q=q, subjects=results, error=error)

    async def results(request: Request):
        forms.check_host(request)
        site = request.path_params["site"]
        if site not in SITES:
            raise HTTPException(404)
        params = request.query_params
        try:
            q, _, selectors = parse_query(params)
            page = int(params.get("page", 1))
            if not 1 <= page <= 500:
                raise ValueError
            query = " ".join([q, *(f"{k}:{v}" for k, v in selectors.items())])
            include = params.get("include", "").strip()
            expression = params.get("filters", "")
            feed = Subscription(url=feed_url(site, query), filters=expression, include=include)
            filters = Filters(expression)
        except (ValueError, OverflowError):
            raise HTTPException(400)
        error = ""
        items = []
        fallback = False
        try:
            items, fallback = await indexes.search(await actor.http_client(), site, query, page)
        except ERRORS:
            error = "Source unavailable. Try again shortly."
        options, tags = facets(items)
        matches = [
            item
            for item in items
            if filters.accepts(item.title, item.published)
            and include.casefold() in item.title.casefold()
        ]
        return render(
            request,
            "results",
            site=site,
            q=q,
            query=query,
            feed=feed,
            params=dict(params),
            page=page,
            matches=matches,
            options=options,
            tags=tags,
            selected=selectors,
            error=error,
            fallback=fallback,
            has_more=bool(items) and not fallback,
        )

    async def action(request: Request):
        data = await forms.read(request)
        site = data.get("site")
        if site not in SITES:
            raise HTTPException(400)
        bgm = data.get("subject", "").strip() or data.get("bgm_url", "")
        message = error = ""
        try:
            if data.get("action") == "download":
                source = data.get("source", "")
                if not (source.startswith("magnet:?") or same_site(source, feed_url(site, ""))):
                    raise ValueError
                enqueue = getattr(actor.downloader, "enqueue", None)
                if enqueue is None:
                    raise ValueError
                created = await enqueue(source, data.get("title", ""), bgm)
                message = "Queued in BitTorrent." if created else "Already queued or downloaded."
            elif data.get("action") == "subscribe":
                query = data["query"].strip()
                if not query or len(query) > 400:
                    raise ValueError
                actor.update_subscription(
                    "",
                    {
                        "url": feed_url(site, query),
                        "name": data.get("name", "") or query[:120],
                        "bgm_url": bgm,
                        "filters": data.get("filters", ""),
                        "include": data.get("include", ""),
                    },
                )
                message = "Subscription saved. Checking now."
            else:
                raise HTTPException(400)
        except (ValueError, RuntimeError, LookupError, OverflowError) as exc:
            error = (
                "Already subscribed."
                if str(exc) == "Duplicate subscription"
                else "Check the source, subject URL and filters."
            )
        except OSError:
            error = "Could not save. Check storage."
        return render(request, "feedback", message=message, error=error)

    return Act(
        "/search",
        "search",
        "Search",
        routes=[
            Route("/", index, name="index"),
            Route("/subjects", subjects, name="subjects"),
            Route("/results/{site}", results, name="results"),
            Route("/action", action, methods=["POST"], name="action"),
        ],
    )
