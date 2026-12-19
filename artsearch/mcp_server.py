"""
MCP server, so AI assistants (Claude, ChatGPT, Cursor, ...) can search the
collection: streamable HTTP at /mcp, stateless, plain JSON responses (#175).

It runs inside the Django WSGI app: the official MCP SDK's ASGI app, wrapped
for WSGI with a2wsgi, and routed to by mcp_router() in djangoconfig/wsgi.py
before Django sees the request. The tools are a thin layer over the same
service functions as the REST API, with compact results so one call doesn't
fill the assistant's context.

Cost control: only search_artworks can cost money (one Jina text embedding
per query). All tool calls share an MCP-only per-IP rate limit, higher than the API's because connectors in Claude.ai and ChatGPT call
from the provider's servers, so many users share a few IPs. Every
search_artworks call is logged in SearchLog (source "mcp") and counts towards
MCP_DAILY_SEARCH_CAP, which bounds the cost however the per-IP limit is got
around.
"""

import asyncio
import functools
import logging
import secrets
from typing import Annotated, Literal
from urllib.parse import quote

from a2wsgi import ASGIMiddleware
from django.core.exceptions import DisallowedHost
from django.core.handlers.wsgi import WSGIRequest
from django.db import close_old_connections
from django.http import HttpRequest
from django.utils import timezone
from django_ratelimit.core import is_ratelimited
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field, StringConstraints

from artsearch.models import RequestSource, SearchLog
from artsearch.sitemaps import URL_SAFE_CHARS, artwork_page_path
from artsearch.src.config import config
from artsearch.src.constants.search import MAX_QUERY_LENGTH
from artsearch.src.constants.work_types import SEARCHABLE_WORK_TYPES
from artsearch.src.services.qdrant_service import QdrantService
from artsearch.src.services.search_service import (
    MAX_ABS_YEAR,
    handle_search,
    parse_year_range,
)
from artsearch.src.utils.get_museums import get_museum_slugs
from artsearch.src.utils.qdrant_formatting import format_payload
from artsearch.views.log_utils import narrowing_filter_lists, save_search_log
from artsearch.views.views import get_client_ip

logger = logging.getLogger(__name__)

MCP_PATH = "/mcp"
MAX_LIMIT = 24  # as in the REST API
DEFAULT_LIMIT = 10
# Deep offsets make Postgres (random_artworks) and Qdrant skip huge result sets
MAX_OFFSET = 10_000
# Per-IP limits shared by all tools
RATE_LIMITS = ("60/m", "600/h")
RATE_LIMIT_GROUP = "mcp"
# Site-wide cap on search_artworks calls per UTC day (each may cost a Jina call)
MCP_DAILY_SEARCH_CAP = 1000

RATE_LIMITED_MESSAGE = (
    "Rate limit reached: too many requests from this address. "
    "Please wait a minute and try again."
)
DAILY_CAP_MESSAGE = (
    "Text search through this server has reached its daily limit. Please try "
    "again tomorrow. Looking up artworks, similar artworks and random artworks "
    "still works."
)

# Enums in the tool schemas, so assistants see the valid values
MuseumSlug = Literal[tuple(get_museum_slugs())]  # type: ignore[valid-type]
WorkType = Literal[tuple(sorted(SEARCHABLE_WORK_TYPES))]  # type: ignore[valid-type]

Museums = Annotated[
    list[MuseumSlug] | None,
    Field(description="Only these museums (default: all)."),
]
WorkTypes = Annotated[
    list[WorkType] | None,
    Field(description="Only these work types (default: all)."),
]
YearFrom = Annotated[
    int | None,
    Field(
        ge=-MAX_ABS_YEAR,
        le=MAX_ABS_YEAR,
        description="Only artworks made in or after this year. Undated artworks "
        "are left out once a year bound is set.",
    ),
]
YearTo = Annotated[
    int | None,
    Field(
        ge=-MAX_ABS_YEAR,
        le=MAX_ABS_YEAR,
        description="Only artworks made in or before this year.",
    ),
]
Limit = Annotated[
    int, Field(ge=1, le=MAX_LIMIT, description="Number of results (max 24).")
]
Offset = Annotated[
    int,
    Field(
        ge=0,
        le=MAX_OFFSET,
        description="Skip this many results, to get the next page.",
    ),
]
MuseumParam = Annotated[MuseumSlug, Field(description='Museum slug, e.g. "smk".')]
ObjectNumber = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1),
    Field(
        description='The museum\'s object number (accession number), e.g. "KMS1".',
    ),
]


class Artwork(BaseModel):
    title: str
    artist: str
    date: str = Field(description="Production date as the museum gives it")
    museum: str = Field(description="Museum slug, for the other tools")
    museum_name: str
    object_number: str
    work_types: list[str]
    url: str = Field(
        description="The artwork's page on Semantic Art Search, with a larger "
        "image and similar artworks. Use this link when showing the artwork."
    )
    thumbnail_url: str


class ArtworkDetail(Artwork):
    museum_page_url: str = Field(
        description="The artwork's page on the museum's own site, for when the "
        "user asks for the museum's page; otherwise link `url`"
    )


class ArtworkList(BaseModel):
    total_works: int = Field(
        description="Number of artworks matching the filters (results are ranked, "
        "so this is not a count of matches)"
    )
    offset: int
    results: list[Artwork]


class RandomArtworks(ArtworkList):
    seed: str = Field(description="Pass it again with a higher offset for more")


mcp = MCPServer(
    name="semantic-art-search",
    instructions=(
        "Semantic Art Search finds artworks by meaning and appearance across seven "
        "museums' open collections: Statens Museum for Kunst (smk), Cleveland "
        "Museum of Art (cma), Rijksmuseum (rma), Metropolitan Museum of Art (met), "
        "Art Institute of Chicago (aic), National Gallery of Art (nga) and Finnish "
        "National Gallery (fng); mostly paintings, prints and drawings. Every "
        "result has a `url` to the artwork's page on semantic-art-search.com: "
        "link it when you show the user an artwork."
    ),
    # No `subscriptions/listen` (protocol 2026-07-28): the SDK always answers it
    # with a notification stream that never ends, even with json_response=True,
    # and Claude Code opens one on connect, so each connection held prod's single
    # sync worker until the gunicorn timeout. Our tools never change anyway.
    subscriptions=False,
)

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)


def django_tool(fn):
    """
    Close DB connections around a tool call, as Django does around a request.

    The SDK runs sync tools in its own thread pool, outside Django's request
    cycle, so without this each pool thread keeps its connection open for good.
    """

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        close_old_connections()
        try:
            return fn(*args, **kwargs)
        finally:
            close_old_connections()

    return wrapper


def http_request(ctx: Context) -> HttpRequest:
    """
    A Django HttpRequest with the headers and client address of the HTTP
    request carrying this tool call, so get_client_ip(), django-ratelimit and
    build_absolute_uri() (host validation, proxy HTTPS header) work as in views.
    """
    source = ctx.request_context.request
    if source is None:  # not over HTTP (e.g. the SDK's in-memory client)
        raise ToolError("This server only works over HTTP.")
    request = HttpRequest()
    request.method = "POST"
    request.path = request.path_info = MCP_PATH
    request.META = {
        "HTTP_" + name.upper().replace("-", "_"): value
        for name, value in source.headers.items()
    }
    request.META["REMOTE_ADDR"] = source.client.host if source.client else ""
    request.META["SERVER_NAME"] = source.url.hostname or ""
    request.META["SERVER_PORT"] = str(source.url.port or "")
    return request


def check_rate_limit(request: HttpRequest) -> None:
    for rate in RATE_LIMITS:
        if is_ratelimited(
            request,
            group=RATE_LIMIT_GROUP,
            key=get_client_ip,
            rate=rate,
            increment=True,
        ):
            raise ToolError(RATE_LIMITED_MESSAGE)


def mcp_searches_today(up_to_id: int) -> int:
    """MCP searches logged since midnight UTC, up to and including up_to_id."""
    midnight = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
    return SearchLog.objects.filter(
        source=RequestSource.MCP, timestamp__gte=midnight, id__lte=up_to_id
    ).count()


def log_search_within_cap(
    query: str,
    search_mode: str,
    museums: list[str] | None,
    work_types: list[str] | None,
    year_from: int | None,
    year_to: int | None,
) -> SearchLog:
    """
    Log an MCP search, or refuse it once today's cap is used up.

    The row is written first and only rows up to it are counted, so concurrent
    calls can't all slip in under the cap. A refused search's row is deleted.
    If the database is down this raises, and nothing is searched. Object
    number queries (no Jina call) count too, which keeps this simple.
    """
    logged_museums, logged_work_types = narrowing_filter_lists(museums, work_types)
    entry = save_search_log(
        query=query,
        source=RequestSource.MCP,
        search_mode=search_mode,
        museums=logged_museums,
        work_types=logged_work_types,
        year_from=year_from,
        year_to=year_to,
    )
    if mcp_searches_today(entry.id) > MCP_DAILY_SEARCH_CAP:
        entry.delete()
        raise ToolError(DAILY_CAP_MESSAGE)
    return entry


def to_artwork(item: dict, request: HttpRequest) -> dict:
    """Compact result from a format_payload() dict."""
    return {
        "title": item["title"],
        "artist": item["artist"],
        "date": item["production_date"] or "",
        "museum": item["museum_slug"],
        "museum_name": item["museum"],
        "object_number": item["object_number"],
        "work_types": item["work_types"],
        "url": request.build_absolute_uri(
            artwork_page_path(item["museum_slug"], item["object_number"])
        ),
        # Bucket keys contain the raw object number (spaces etc.); quote it
        # like `url` so clients that use the URL as given can fetch it.
        "thumbnail_url": quote(item["thumbnail_url"], safe=URL_SAFE_CHARS),
    }


def run_search(request: HttpRequest, offset: int, **search_kwargs) -> ArtworkList:
    result = handle_search(offset=offset, **search_kwargs)
    if result["error_message"]:
        raise ToolError(result["error_message"])
    return ArtworkList(
        total_works=result["total_works"],
        offset=offset,
        results=[Artwork(**to_artwork(item, request)) for item in result["results"]],
    )


def year_range(year_from: int | None, year_to: int | None) -> tuple[int | None, int | None]:
    """Same rules as the website and API (a reversed range is swapped)."""
    return parse_year_range(
        None if year_from is None else str(year_from),
        None if year_to is None else str(year_to),
    )


def checked_request(ctx: Context) -> HttpRequest:
    request = http_request(ctx)
    try:
        request.get_host()
    except DisallowedHost:
        raise ToolError("Invalid host")
    return request


@mcp.tool(annotations=READ_ONLY)
@django_tool
def search_artworks(
    ctx: Context,
    query: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True, min_length=1, max_length=MAX_QUERY_LENGTH
        ),
        Field(
            description="What to look for. In image mode, describe the picture.",
        ),
    ],
    mode: Annotated[
        Literal["image", "title"],
        Field(description='"image" (default) or "title". See the tool description.'),
    ] = "image",
    museums: Museums = None,
    work_types: WorkTypes = None,
    year_from: YearFrom = None,
    year_to: YearTo = None,
    limit: Limit = DEFAULT_LIMIT,
    offset: Offset = 0,
) -> ArtworkList:
    """Search artworks across seven museums by meaning and appearance.

    Two modes:
    - "image" (Visual Search, the default) matches the query against what the
      artworks look like. Describe the picture rather than asking a question:
      "a stormy sea at night", "woman reading a letter by a window", "red and
      gold abstract shapes". Works in most languages.
    - "title" (Title Search) matches the query against titles and descriptions
      instead. Use it for named subjects, people, places or events that can't
      be seen in the picture, e.g. "Napoleon", "cholera", "London".

    Write the query as one short description, not a list of synonyms or
    alternatives: "skaters on a frozen lake" works better than "winter
    landscape, people skating, frozen lake, snow-covered trees". Leave out
    "painting of", "depiction of" and the like. If the query names a museum,
    a work type that `work_types` offers, or a period, set that filter
    instead of putting it in the query. Words for a medium or technique the
    filter doesn't offer (e.g. "woodcut", "etching") can stay in the
    query. To try another wording, search again; to see more results for
    the same query, use `offset`.

    An object number (e.g. "KMS1") or "museum:object_number" (e.g. "smk:KMS1")
    as the query returns artworks that look like that artwork.

    Results are ranked by similarity; there is always a next page, so stop
    when the results stop being relevant.

    When you show the user an artwork, link its `url` (its page on Semantic
    Art Search).
    """
    request = checked_request(ctx)
    check_rate_limit(request)
    year_from, year_to = year_range(year_from, year_to)
    entry = log_search_within_cap(
        query, mode, museums, work_types, year_from, year_to
    )
    try:
        return run_search(
            request,
            offset=offset,
            query=query,
            limit=limit,
            museums=museums,
            work_types=work_types,
            search_mode=mode,
            year_from=year_from,
            year_to=year_to,
        )
    except ToolError:
        # Unknown object numbers and failed searches don't use up the cap
        entry.delete()
        raise


@mcp.tool(annotations=READ_ONLY)
@django_tool
def get_artwork(
    ctx: Context, museum: MuseumParam, object_number: ObjectNumber
) -> ArtworkDetail:
    """Get one artwork by museum and object number. Link its `url` (its page
    on Semantic Art Search) when showing it; `museum_page_url` is the museum's
    own page, for when the user asks for that."""
    request = checked_request(ctx)
    check_rate_limit(request)
    qdrant = QdrantService(collection_name=config.qdrant_collection_name_app)
    items = qdrant.get_items_by_object_number(
        object_number=object_number, object_museum=museum, with_payload=True, limit=1
    )
    if not items or items[0].payload is None:
        raise ToolError(f"No artwork {object_number} found in {museum}.")
    item = format_payload(items[0].payload)
    return ArtworkDetail(
        **to_artwork(item, request), museum_page_url=item["source_url"]
    )


@mcp.tool(annotations=READ_ONLY)
@django_tool
def find_similar_artworks(
    ctx: Context,
    museum: MuseumParam,
    object_number: ObjectNumber,
    museums: Museums = None,
    work_types: WorkTypes = None,
    year_from: YearFrom = None,
    year_to: YearTo = None,
    limit: Limit = DEFAULT_LIMIT,
    offset: Offset = 0,
) -> ArtworkList:
    """Find artworks that resemble a given artwork in meaning and appearance,
    across all seven museums (or only those in the filters). The artwork
    itself comes first, unless the filters leave it out. When you show the
    user an artwork, link its `url` (its page on Semantic Art Search)."""
    request = checked_request(ctx)
    check_rate_limit(request)
    year_from, year_to = year_range(year_from, year_to)
    return run_search(
        request,
        offset=offset,
        query=f"{museum}:{object_number}",
        limit=limit,
        museums=museums,
        work_types=work_types,
        year_from=year_from,
        year_to=year_to,
    )


@mcp.tool(annotations=READ_ONLY)
@django_tool
def random_artworks(
    ctx: Context,
    seed: Annotated[
        str | None,
        Field(
            max_length=100,
            description="Any string; the same seed gives the same order. Omit "
            "for a new random selection.",
        ),
    ] = None,
    museums: Museums = None,
    work_types: WorkTypes = None,
    year_from: YearFrom = None,
    year_to: YearTo = None,
    limit: Limit = DEFAULT_LIMIT,
    offset: Offset = 0,
) -> RandomArtworks:
    """Random artworks, optionally filtered, e.g. for inspiration or to explore
    what a museum or period holds. When you show the user an artwork, link
    its `url` (its page on Semantic Art Search)."""
    request = checked_request(ctx)
    check_rate_limit(request)
    seed = seed or secrets.token_hex(8)
    year_from, year_to = year_range(year_from, year_to)
    artworks = run_search(
        request,
        offset=offset,
        query="",
        seed=seed,
        limit=limit,
        museums=museums,
        work_types=work_types,
        year_from=year_from,
        year_to=year_to,
    )
    return RandomArtworks(**artworks.model_dump(), seed=seed)


# Stateless + plain JSON responses: no long-lived SSE streams, which would tie up
# prod's single sync gunicorn worker. The SDK's DNS rebinding protection is off
# because mcp_router() validates the Host header against ALLOWED_HOSTS instead.
asgi_app = mcp.streamable_http_app(
    streamable_http_path=MCP_PATH,
    stateless_http=True,
    json_response=True,
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)


async def _send_empty(send, status: int, headers: list[tuple[bytes, bytes]]) -> None:
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [*headers, (b"content-length", b"0")],
    })
    await send({"type": "http.response.body", "body": b""})


def _with_session_manager(app):
    """
    Start the SDK's session manager once, on the first request.

    a2wsgi doesn't run ASGI lifespan events, which is where the SDK normally
    starts it ("Task group is not initialized"). a2wsgi keeps one event loop
    in a background thread, so a task created here lives as long as the worker.
    """
    started: asyncio.Event | None = None
    failed = False

    async def run_forever(ready: asyncio.Event) -> None:
        nonlocal failed
        try:
            async with mcp.session_manager.run():
                ready.set()
                await asyncio.Event().wait()
        except Exception:
            # run() works only once per server, so it can't be retried; without
            # this, every later request would wait forever on `ready`
            logger.exception("The MCP session manager stopped")
            failed = True
            ready.set()
            raise

    async def wrapped(scope, receive, send):
        nonlocal started
        # Only POST. The SDK answers GET with an SSE stream that never ends, even
        # when stateless, which would hold prod's single sync worker until the
        # gunicorn timeout. The MCP spec allows 405 here. OPTIONS (CORS
        # preflight) is refused too: browser-based clients on other sites
        # aren't supported.
        if scope["method"] != "POST":
            await _send_empty(send, 405, [(b"allow", b"POST")])
            return
        if started is None:
            started = asyncio.Event()
            asyncio.get_running_loop().create_task(run_forever(started))
        await started.wait()
        if failed:
            await _send_empty(send, 500, [])
            return
        await app(scope, receive, send)

    return wrapped


wsgi_app = ASGIMiddleware(_with_session_manager(asgi_app))


def mcp_router(django_application):
    """
    WSGI app sending /mcp (and /mcp/) to the MCP server, everything else to Django.

    The MCP app never passes through Django's middleware, so the Host header
    is checked against ALLOWED_HOSTS here. /mcp/ is served directly rather
    than redirected, since behind prod's proxies the SDK's redirect would
    point to http://.
    """

    def application(environ, start_response):
        if environ.get("PATH_INFO", "").rstrip("/") != MCP_PATH:
            return django_application(environ, start_response)
        try:
            WSGIRequest(environ).get_host()
        except DisallowedHost:
            start_response("400 Bad Request", [("Content-Length", "0")])
            return [b""]
        environ["PATH_INFO"] = MCP_PATH
        return wsgi_app(environ, start_response)

    return application
